"""RAG document pipeline: pinned-egress fetch, PDF/HTML conversion with OCR fallback, caches, chunks, vectors."""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import math
import os
import re
import ssl
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, TypeVar

import httpcore
import httpx
import numpy as np

from mpcore.attempts import CooldownLedger
from mpcore.cache import WorkPool
from mpcore.fs import write_file_locked
from mpcore.http_guard import EgressPolicy, ResolverFn, create_pinned_transport, resolve_egress_url

from .policy import PolicyStore
from .rerank import RerankService

_LOG = logging.getLogger("mpsearchrag.documents")
_REDIRECTS = (301, 302, 303, 307, 308)
_USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
_TEXT_LIKE = ("text/html", "application/xhtml", "text/plain", "text/markdown", "text/x-markdown",
              "application/xml", "text/xml", "application/rss", "application/atom")
_PDF_MARKERS = ("endstream", "endobj", "/Filter", "/FlateDecode", "/Indexed/DeviceCMYK", "/Length ", "stream\n")
_PLACEHOLDER = re.compile(r"\*\*==>.*?<==\*\*", re.S)
_MD_NOISE = re.compile(r"[\s#*_>`~\-\|\[\]\(\)!]+")
LEXICAL_EMBED_MODEL = "lexical-md5-64"
_DOMAIN_SCOPE = "fetch-domain"
_EMBED_SCOPE = "embed-model"
# Downloads run blocking pinned transports on their own threads, never on the default executor that
# PDF conversion and OCR share. The pool holds this many searches at full FETCH_CONCURRENCY; further
# downloads wait for a slot inside their own deadline.
_DOWNLOAD_POOL_SEARCHES = 4


class EmbeddingUnavailable(RuntimeError):
    """Online embedding failed for every model and the policy forbids the lexical fallback."""


class _ProbeFailed(RuntimeError):
    """The pre-flight embedding request of one model failed."""


_T = TypeVar("_T")


def bind_dataclass_env(
    cls: type[_T],
    env: Mapping[str, str],
    spec: Mapping[str, str | tuple[str, Callable[[str | None, Any], Any]]],
) -> _T:
    """Construct dataclass ``cls`` from ``env`` using field defaults as the single source of truth.

    Only fields named in ``spec`` read from ``env``; non-env fields keep their dataclass defaults.
    Each ``spec`` entry is either an env variable name (parsed via the default's type) or a
    ``(env_name, parser)`` pair where ``parser(raw, default)`` handles field-specific grammar.
    """
    defaults = {f.name: f.default for f in fields(cls)}  # type: ignore[arg-type]
    kwargs: dict[str, Any] = {}
    for field_name, binding in spec.items():
        default = defaults[field_name]
        if isinstance(binding, tuple):
            env_name, parser = binding
            kwargs[field_name] = parser(env.get(env_name), default)
        else:
            raw = env.get(binding)
            if isinstance(default, Path):
                kwargs[field_name] = Path(raw or default)
            elif isinstance(default, int) and not isinstance(default, bool):
                kwargs[field_name] = int(raw or default)
            elif isinstance(default, float):
                kwargs[field_name] = float(raw or default)
            else:
                kwargs[field_name] = raw or default
    return cls(**kwargs)


def _strip_slash(raw: str | None, default: str) -> str:
    return (raw or default).rstrip("/")


def _allow_private_flag(raw: str | None, _default: bool) -> bool:
    return (raw or "").strip().lower() in ("1", "true", "yes")


def _ocr_enabled_flag(raw: str | None, _default: bool) -> bool:
    return (raw or "1").strip().lower() not in ("0", "false", "no", "")


_RAG_ENV_SPEC: dict[str, str | tuple[str, Callable[[str | None, Any], Any]]] = {
    "cache_dir": "CACHE_DIR",
    "embed_cache_ttl_s": "EMBED_CACHE_TTL_S",
    "pdf_cache_ttl_s": "PDF_CACHE_TTL_S",
    "html_cache_file_ttl_s": "HTML_CACHE_FILE_TTL_S",
    "sweep_interval_s": "CACHE_SWEEP_INTERVAL_S",
    "fetch_timeout_s": "FETCH_TIMEOUT_S",
    "fetch_concurrency": "FETCH_CONCURRENCY",
    "fetch_max_bytes": "FETCH_MAX_BYTES",
    "fetch_hard_deadline_s": "FETCH_HARD_DEADLINE_S",
    "domain_cooldown_s": "DOMAIN_COOLDOWN_S",
    "allow_private": ("FETCH_ALLOW_PRIVATE", _allow_private_flag),
    "chunk_size": "CHUNK_SIZE",
    "chunk_overlap": "CHUNK_OVERLAP",
    "bifrost_base": ("BIFROST_BASE", _strip_slash),
    "embed_batch_size": "EMBED_BATCH_SIZE",
    "embed_timeout_s": "EMBED_TIMEOUT_S",
    "probe_timeout_s": "ONLINE_PROBE_TIMEOUT_S",
    "online_cooldown_s": "ONLINE_COOLDOWN_S",
    "ocr_enabled": ("OCR_ENABLED", _ocr_enabled_flag),
    "ocr_lang": "OCR_LANG",
    "ocr_dpi": "OCR_DPI",
    "ocr_max_pages": "OCR_MAX_PAGES",
    "ocr_concurrency": "OCR_CONCURRENCY",
    "ocr_min_text_chars": "OCR_MIN_TEXT_CHARS",
    "ocr_garble_ratio": "OCR_GARBLE_RATIO",
}


@dataclass(frozen=True)
class RagSettings:
    """Pipeline limits and endpoints, read from the legacy environment variable names."""

    cache_dir: Path = Path("/data/cache")
    html_read_ttl_s: float = 6 * 3600
    embed_cache_ttl_s: float = 14 * 86400
    pdf_cache_ttl_s: float = 30 * 86400
    html_cache_file_ttl_s: float = 2 * 86400
    sweep_interval_s: float = 6 * 3600
    fetch_timeout_s: float = 10.0
    fetch_concurrency: int = 12
    fetch_max_bytes: int = 2 * 1024 * 1024
    fetch_hard_deadline_s: float = 12.0
    domain_cooldown_s: float = 300.0
    allow_private: bool = False
    chunk_size: int = 800
    chunk_overlap: int = 120
    bifrost_base: str = "http://bifrost-gateway:8080"
    embed_batch_size: int = 32
    embed_timeout_s: float = 25.0
    probe_timeout_s: float = 3.0
    online_cooldown_s: float = 300.0
    ocr_enabled: bool = True
    ocr_lang: str = "chi_sim+chi_tra+eng"
    ocr_dpi: int = 200
    ocr_max_pages: int = 6
    ocr_concurrency: int = 2
    ocr_min_text_chars: int = 24
    ocr_garble_ratio: float = 0.10

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> RagSettings:
        """Bind environment variables onto RagSettings using dataclass field defaults."""
        return bind_dataclass_env(cls, env, _RAG_ENV_SPEC)


@dataclass
class Chunk:
    text: str
    source_url: str
    source_title: str
    chunk_index: int = 0
    embedding: np.ndarray | None = field(default=None, repr=False)
    score: float = 0.0


def _sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _remaining_time(deadline: float, timeout: float | None = None) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Document fetch deadline exceeded.")
    return remaining if timeout is None else min(remaining, timeout)


class _DeadlineStream(httpcore.NetworkStream):
    """Refresh the absolute budget even for reads internal to HTTP framing."""

    def __init__(self, stream: httpcore.NetworkStream, deadline: float) -> None:
        self._stream = stream
        self._deadline = deadline

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._stream.read(max_bytes, timeout=_remaining_time(self._deadline, timeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._stream.write(buffer, timeout=_remaining_time(self._deadline, timeout))

    def start_tls(
        self, ssl_context: ssl.SSLContext, server_hostname: str | None = None, timeout: float | None = None,
    ) -> _DeadlineStream:
        try:
            stream = self._stream.start_tls(ssl_context, server_hostname, timeout=_remaining_time(self._deadline, timeout))
        except BaseException:
            self.close()
            raise
        return _DeadlineStream(stream, self._deadline)

    def close(self) -> None:
        self._stream.close()

    def get_extra_info(self, info: str) -> Any:
        return self._stream.get_extra_info(info)


class _DeadlineBackend(httpcore.SyncBackend):
    def __init__(self, deadline: float) -> None:
        self._deadline = deadline

    def connect_tcp(
        self, host: str, port: int, timeout: float | None = None, local_address: str | None = None,
        socket_options: Any = None,
    ) -> _DeadlineStream:
        stream = super().connect_tcp(host, port, _remaining_time(self._deadline, timeout), local_address, socket_options)
        return _DeadlineStream(stream, self._deadline)


def is_pdf(body: bytes, url: str, content_type: str | None) -> bool:
    return body[:4] == b"%PDF" or url.lower().split("?", 1)[0].endswith(".pdf") or (
        bool(content_type) and "application/pdf" in content_type.lower())


def is_text_like(content_type: str | None) -> bool:
    return bool(content_type) and content_type.lower().startswith(_TEXT_LIKE)


def looks_like_pdf_object_dump(text: str) -> bool:
    return bool(text) and sum(1 for marker in _PDF_MARKERS if marker in text[:8192]) >= 2


def html_to_markdown(raw_html: str) -> str:
    """Readability main content converted to ATX Markdown; falls back to the plain text of the page."""
    try:
        from readability import Document

        summary = Document(raw_html).summary(html_partial=True)
    except Exception:
        summary = raw_html
    try:
        from markdownify import markdownify

        return markdownify(summary, heading_style="ATX").strip()
    except Exception:
        try:
            from lxml import html as lxml_html

            return lxml_html.fromstring(raw_html).text_content().strip()
        except Exception:
            return ""


def pdf_to_markdown(pdf_bytes: bytes) -> str:
    """pymupdf4llm Markdown of a PDF; rejects output that is a raw PDF object stream."""
    import pymupdf4llm

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as handle:
        handle.write(pdf_bytes)
        path = handle.name
    try:
        options = {"use_ocr": False} if getattr(pymupdf4llm, "_use_layout", False) else {}
        markdown = pymupdf4llm.to_markdown(path, **options)
    finally:
        os.unlink(path)
    if looks_like_pdf_object_dump(markdown):
        raise RuntimeError("pymupdf returned a PDF object stream, not text")
    return markdown


def resolve_tessdata(env: Mapping[str, str]) -> str | None:
    """Directory holding chi_sim.traineddata, from TESSDATA_PREFIX or the usual Debian locations."""
    candidates = [env.get("TESSDATA_PREFIX") or "", "/usr/share/tesseract-ocr/5/tessdata",
                  "/usr/share/tesseract-ocr/4.00/tessdata", "/usr/share/tessdata", "/usr/local/share/tessdata"]
    for candidate in candidates:
        if candidate and (Path(candidate) / "chi_sim.traineddata").exists():
            return candidate
    for base in ("/usr/share/tesseract-ocr", "/usr/share", "/usr/local/share"):
        root = Path(base)
        if not root.is_dir():
            continue
        try:
            for candidate in root.glob("**/tessdata"):
                if (candidate / "chi_sim.traineddata").exists():
                    return str(candidate)
        except OSError:
            continue
    return None


def lexical_vector(text: str, dim: int = 64) -> np.ndarray:
    """MD5-hashed bag-of-words vector; only for the lexical fallback and never mixed with model vectors."""
    vector = np.zeros(dim, dtype=np.float32)
    for word in re.findall(r"\w+", text.lower()):
        vector[int(hashlib.md5(word.encode("utf-8")).hexdigest()[:8], 16) % dim] += 1.0
    return (vector / (np.linalg.norm(vector) + 1e-9)).astype(np.float32)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _parse_embeddings(response: httpx.Response, count: int) -> list[np.ndarray]:
    """Vectors of an OpenAI-style embeddings body; RuntimeError for any malformed shape or value."""
    try:
        body = response.json()
    except ValueError as exc:
        raise RuntimeError("embedding response is not JSON") from exc
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list):
        raise RuntimeError("embedding response has no 'data' list")
    if len(data) != count:
        raise RuntimeError(f"embedding count mismatch: got {len(data)}, want {count}")
    vectors = []
    for item in data:
        values = item.get("embedding") if isinstance(item, dict) else None
        if not isinstance(values, list) or not values or not all(_is_number(value) for value in values):
            raise RuntimeError("embedding item is not a non-empty list of numbers")
        vector = np.asarray(values, dtype=np.float32)
        if not np.all(np.isfinite(vector)):
            raise RuntimeError("embedding vector is not finite")
        vectors.append(vector)
    if len({vector.shape for vector in vectors}) > 1:
        raise RuntimeError("embedding vectors have mixed dimensions")
    return vectors


def cosine_topk(query: np.ndarray, chunks: list[Chunk], k: int) -> list[Chunk]:
    if not chunks:
        return []
    matrix = np.vstack([chunk.embedding for chunk in chunks]).astype(np.float32)
    q = query.astype(np.float32)
    similarity = (matrix @ q) / ((np.linalg.norm(matrix, axis=1) + 1e-9) * (np.linalg.norm(q) + 1e-9))
    picked = []
    for index in np.argsort(-similarity)[:k]:
        chunks[index].score = float(similarity[index])
        picked.append(chunks[index])
    return picked


def sweep_cache_dir(directory: Path, ttl_s: float, now: float) -> tuple[int, int]:
    """Delete files older than ttl_s; returns (files removed, bytes freed)."""
    if ttl_s <= 0 or not directory.is_dir():
        return 0, 0
    removed = freed = 0
    for path in directory.iterdir():
        try:
            if not path.is_file():
                continue
            info = path.stat()
            if now - info.st_mtime < ttl_s:
                continue
            path.unlink()
        except OSError:
            continue
        removed += 1
        freed += info.st_size
    return removed, freed


class RagPipeline:
    """Fetch, convert, cache, chunk, embed and rerank documents with the legacy limits and cache layout."""

    def __init__(self, settings: RagSettings, policy: PolicyStore, reranker: RerankService, *,
                 env: Mapping[str, str], resolver: ResolverFn | None = None,
                 fetch_transport: Callable[[float], httpx.BaseTransport] | None = None,
                 clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time,
                 splitter: Callable[[str, int, int], list[str]] | None = None) -> None:
        self.settings = settings
        self._policy = policy
        self._reranker = reranker
        self._resolver = resolver
        self._fetch_transport = fetch_transport
        self._wall = wall
        self._splitter = splitter
        self.ledger = CooldownLedger(clock=clock)
        self._tessdata = resolve_tessdata(env) if settings.ocr_enabled else None
        self._ocr_gate: asyncio.Semaphore | None = None
        self._download_pool = WorkPool(max_workers=max(1, settings.fetch_concurrency) * _DOWNLOAD_POOL_SEARCHES,
                                       queue_capacity=0)
        if settings.ocr_enabled and self._tessdata:
            _LOG.info("OCR enabled lang=%s dpi=%d max_pages=%d tessdata=%s", settings.ocr_lang, settings.ocr_dpi,
                      settings.ocr_max_pages, self._tessdata)
        else:
            _LOG.info("OCR disabled (OCR_ENABLED=%s tessdata=%s)", settings.ocr_enabled, self._tessdata)

    def shutdown(self) -> None:
        """Reject new downloads and join the download threads; blocking, call off the event loop."""
        self._download_pool.shutdown()

    # ----- cache layout -------------------------------------------------------------------------

    @property
    def pdf_cache(self) -> Path:
        return self.settings.cache_dir / "pdf"

    @property
    def html_cache(self) -> Path:
        return self.settings.cache_dir / "html"

    @property
    def embed_cache(self) -> Path:
        return self.settings.cache_dir / "embed"

    def ensure_cache_dirs(self) -> None:
        for directory in (self.pdf_cache, self.html_cache, self.embed_cache):
            directory.mkdir(parents=True, exist_ok=True)

    def _read_cached(self, path: Path, ttl_s: float | None = None) -> str | None:
        try:
            if ttl_s is not None and self._wall() - path.stat().st_mtime > ttl_s:
                return None
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return None

    def _read_cached_document(self, pdf_path: Path, html_path: Path) -> tuple[str, str] | None:
        cached = self._read_cached(pdf_path)
        if cached:
            return cached, "pdf"
        cached = self._read_cached(html_path, ttl_s=self.settings.html_read_ttl_s)
        return (cached, "html") if cached else None

    def _write_cached(self, path: Path, data: bytes) -> None:
        try:
            # Content-addressed and regenerable: an atomic replace without a companion lock suffices.
            write_file_locked(path, data, already_locked=True)
        except OSError as exc:
            _LOG.warning("cache write failed %s: %s", path.name, type(exc).__name__)

    # ----- fetch --------------------------------------------------------------------------------

    def _domain(self, url: str) -> str:
        try:
            return (httpx.URL(url).host or "").lower()
        except (httpx.InvalidURL, ValueError):
            return ""

    def _cooling(self, url: str) -> bool:
        host = self._domain(url)
        return bool(host) and not self.ledger.check(_DOMAIN_SCOPE, host).allowed

    def _cool(self, url: str) -> None:
        host = self._domain(url)
        if host:
            self.ledger.record_failure(_DOMAIN_SCOPE, host, reason="fetch failed",
                                       ttl_seconds=self.settings.domain_cooldown_s)

    def _hop_client(self, url: str, deadline: float) -> httpx.Client | None:
        if self._fetch_transport is not None:
            return httpx.Client(transport=self._fetch_transport(deadline), follow_redirects=False, trust_env=False)
        decision = resolve_egress_url(url, policy=EgressPolicy(allow_private=self.settings.allow_private),
                                      resolver=self._resolver)
        if not decision.allowed or not decision.resolved_ips:
            return None
        transport = create_pinned_transport(decision, backend_factory=lambda: _DeadlineBackend(deadline))
        return httpx.Client(transport=transport, follow_redirects=False, trust_env=False)

    def download(self, url: str, deadline: float) -> tuple[int, bytes, str, str | None]:
        """(status, body, content type, charset); every hop is re-admitted and DNS-pinned. Oversize -> empty body."""
        current = url
        for _ in range(5):
            if not isinstance(current, str) or len(current) > 4096 or not current.startswith(("http://", "https://")):
                return 403, b"", "", None
            client = self._hop_client(current, deadline)
            if client is None:
                return 403, b"", "", None
            with client, client.stream("GET", current, headers={"User-Agent": _USER_AGENT},
                                       timeout=_remaining_time(deadline, self.settings.fetch_timeout_s)) as response:
                if response.status_code in _REDIRECTS:
                    location = (response.headers.get("location") or "").strip()
                    if not location:
                        return response.status_code, b"", "", None
                    current = str(httpx.URL(current).join(location))
                    continue
                content_type = response.headers.get("content-type", "")
                charset = response.charset_encoding
                if response.status_code >= 400:
                    return response.status_code, b"", content_type, charset
                body = bytearray()
                for piece in response.iter_bytes():
                    _remaining_time(deadline)
                    if len(body) + len(piece) > self.settings.fetch_max_bytes:
                        return response.status_code, b"", content_type, charset
                    body.extend(piece)
                return response.status_code, bytes(body), content_type, charset
        return 400, b"", "", None

    async def fetch_body(self, url: str, deadline: float) -> tuple[int, bytes, str, str | None]:
        """download() on the dedicated download threads, so conversion and OCR work cannot delay a fetch."""
        return await self._download_pool.submit(self.download, url, deadline, timeout=_remaining_time(deadline))

    def text_is_bad(self, markdown: str) -> bool:
        """Too little text, or too many replacement/private-use characters: the PDF needs OCR."""
        cleaned = _MD_NOISE.sub("", _PLACEHOLDER.sub("", markdown))
        if len(cleaned) < self.settings.ocr_min_text_chars:
            return True
        suspicious = sum(1 for ch in cleaned if ch == "�" or ord(ch) < 0x20 or 0xE000 <= ord(ch) <= 0xF8FF
                         or 0xF0000 <= ord(ch) <= 0x10FFFD)
        return suspicious / len(cleaned) > self.settings.ocr_garble_ratio

    def ocr_pdf(self, pdf_bytes: bytes) -> str:
        """Tesseract OCR of the first pages through pymupdf; empty when OCR is unavailable."""
        if not (self.settings.ocr_enabled and self._tessdata):
            return ""
        import pymupdf

        try:
            document = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        except Exception as exc:
            _LOG.warning("ocr open failed: %s", type(exc).__name__)
            return ""
        parts = []
        try:
            for index in range(min(document.page_count, self.settings.ocr_max_pages)):
                page = document[index]
                try:
                    textpage = page.get_textpage_ocr(language=self.settings.ocr_lang, dpi=self.settings.ocr_dpi,
                                                     full=True, tessdata=self._tessdata)
                    parts.append(page.get_text(textpage=textpage))
                except Exception as exc:
                    _LOG.warning("ocr page %d failed: %s", index, type(exc).__name__)
        finally:
            document.close()
        return "\n\n".join(part for part in parts if part and part.strip()).strip()

    async def fetch_and_parse(self, url: str) -> tuple[str, str]:
        """(markdown, kind) with kind pdf/html/error; PDFs are cached without a read TTL, HTML for six hours."""
        key = _sha1(url)
        pdf_path, html_path = self.pdf_cache / f"{key}.md", self.html_cache / f"{key}.md"
        cached = await asyncio.to_thread(self._read_cached_document, pdf_path, html_path)
        if cached is not None:
            return cached
        domain = self._domain(url)
        if self._cooling(url):
            _LOG.info("fetch skip cooldown %s", domain)
            return "", "error"
        deadline = time.monotonic() + self.settings.fetch_hard_deadline_s
        try:
            status, body, content_type, charset = await self.fetch_body(url, deadline)
        except (httpx.HTTPError, TimeoutError, OSError, ValueError) as exc:
            _LOG.info("fetch error %s: %s", domain, type(exc).__name__)
            self._cool(url)
            return "", "error"
        if status >= 400:
            _LOG.info("fetch status %d %s", status, domain)
            if status != 404:
                self._cool(url)
            return "", "error"
        if not body:
            _LOG.info("fetch oversize or empty (limit %d B) %s", self.settings.fetch_max_bytes, domain)
            self._cool(url)
            return "", "error"
        if is_pdf(body, url, content_type):
            try:
                markdown = await asyncio.to_thread(pdf_to_markdown, body)
            except Exception as exc:
                _LOG.info("pdf parse failed %s: %s", domain, type(exc).__name__)
                markdown = ""
            if self.settings.ocr_enabled and self._tessdata is not None and self.text_is_bad(markdown):
                if self._ocr_gate is None:
                    self._ocr_gate = asyncio.Semaphore(self.settings.ocr_concurrency)
                async with self._ocr_gate:
                    recovered = await asyncio.to_thread(self.ocr_pdf, body)
                if recovered.strip():
                    _LOG.info("ocr recovered %d chars from %s", len(recovered), domain)
                if recovered.strip() and not self.text_is_bad(recovered):
                    markdown = recovered
            if not markdown.strip():
                return "", "error"
            await asyncio.to_thread(self._write_cached, pdf_path, markdown.encode("utf-8"))
            return markdown, "pdf"
        if not is_text_like(content_type):
            _LOG.info("fetch skip non-text content type %r %s", content_type, domain)
            return "", "error"
        try:
            text = body.decode(charset or "utf-8", errors="replace")
        except LookupError:
            text = body.decode("utf-8", errors="replace")
        if not text.strip():
            return "", "error"
        markdown = await asyncio.to_thread(html_to_markdown, text)
        if not markdown.strip():
            return "", "error"
        await asyncio.to_thread(self._write_cached, html_path, markdown.encode("utf-8"))
        return markdown, "html"

    async def fetch_many(self, urls: Iterable[tuple[str, str]]) -> list[tuple[str, str, str, str]]:
        """(url, title, markdown, kind) for every URL under the concurrency limit and per-URL hard deadline."""
        gate = asyncio.Semaphore(self.settings.fetch_concurrency)
        found: list[tuple[str, str, str, str]] = []

        async def worker(url: str, title: str) -> None:
            async with gate:
                try:
                    markdown, kind = await asyncio.wait_for(self.fetch_and_parse(url),
                                                            timeout=self.settings.fetch_hard_deadline_s)
                except TimeoutError:
                    _LOG.info("fetch hard deadline %.0fs exceeded %s", self.settings.fetch_hard_deadline_s,
                              self._domain(url))
                    markdown, kind = "", "error"
                found.append((url, title, markdown, kind))

        await asyncio.gather(*(worker(url, title) for url, title in urls))
        return found

    # ----- chunks, vectors and ranking ----------------------------------------------------------

    def _split(self, text: str) -> list[str]:
        if self._splitter is not None:
            return self._splitter(text, self.settings.chunk_size, self.settings.chunk_overlap)
        from langchain_text_splitters import RecursiveCharacterTextSplitter

        return RecursiveCharacterTextSplitter(chunk_size=self.settings.chunk_size,
                                              chunk_overlap=self.settings.chunk_overlap,
                                              separators=["\n\n", "\n", " ", ""]).split_text(text)

    def chunk_markdown(self, text: str, source_url: str, source_title: str) -> list[Chunk]:
        if not text.strip():
            return []
        return [Chunk(text=part.strip(), source_url=source_url, source_title=source_title, chunk_index=index)
                for index, part in enumerate(self._split(text)) if part.strip()]

    def _embed_path(self, text: str, model: str) -> Path:
        return self.embed_cache / f"{model.replace('/', '_')}_{_sha1(text)}.npy"

    def _read_embedding(self, text: str, model: str) -> np.ndarray | None:
        try:
            vector = np.load(self._embed_path(text, model), allow_pickle=False)
        except (OSError, ValueError, EOFError):
            return None
        usable = vector.ndim == 1 and vector.size > 0 and vector.dtype.kind == "f" and np.all(np.isfinite(vector))
        return vector if usable else None

    def _read_embeddings(self, texts: list[str], model: str) -> list[np.ndarray | None]:
        return [self._read_embedding(text, model) for text in texts]

    def _write_embeddings(self, pairs: list[tuple[str, np.ndarray]], model: str) -> None:
        for text, vector in pairs:
            buffer = io.BytesIO()
            np.save(buffer, vector, allow_pickle=False)
            self._write_cached(self._embed_path(text, model), buffer.getvalue())

    async def _embed_request(self, client: httpx.AsyncClient, inputs: list[str], model: str) -> list[np.ndarray]:
        response = await client.post(f"{self.settings.bifrost_base}/v1/embeddings",
                                     json={"model": model, "input": inputs}, timeout=self.settings.embed_timeout_s)
        if response.status_code >= 400:
            raise RuntimeError(f"embedding upstream {response.status_code}")
        return _parse_embeddings(response, len(inputs))

    async def _probe(self, client: httpx.AsyncClient, model: str) -> str:
        """Empty when the model answers a one-input request below HTTP 400, else the failure reason."""
        try:
            response = await client.post(f"{self.settings.bifrost_base}/v1/embeddings",
                                         json={"model": model, "input": ["ping"]},
                                         timeout=self.settings.probe_timeout_s)
        except Exception as exc:  # Any failed exchange means the model is unusable for this call.
            return f"probe failed ({type(exc).__name__})"
        return "" if response.status_code < 400 else f"probe failed (HTTP {response.status_code})"

    async def _embed_indices(self, client: httpx.AsyncClient, texts: list[str], indices: list[int], model: str,
                             batch_size: int) -> dict[int, np.ndarray]:
        found: dict[int, np.ndarray] = {}
        for start in range(0, len(indices), batch_size):
            batch = indices[start:start + batch_size]
            vectors = await self._embed_request(client, [texts[i] for i in batch], model)
            found.update(zip(batch, vectors, strict=True))
            await asyncio.to_thread(self._write_embeddings, [(texts[i], found[i]) for i in batch], model)
        return found

    async def _embed_with_model(self, client: httpx.AsyncClient, texts: list[str], model: str,
                                batch_size: int) -> list[np.ndarray] | None:
        """One model's vectors for every text, None while its breaker is open; raises on any failure.

        Cached vectors whose dimension differs from the model's current output are re-embedded and
        overwritten, so a dimension change never mixes stale and fresh vectors or blocks the model.
        """
        results = await asyncio.to_thread(self._read_embeddings, texts, model)
        if len({vector.shape for vector in results if vector is not None}) > 1:
            results = [None] * len(texts)
        pending = [index for index, vector in enumerate(results) if vector is None]
        if not pending:
            return [vector for vector in results if vector is not None]
        if not self.ledger.check(_EMBED_SCOPE, model).allowed:
            return None
        failure = await self._probe(client, model)
        if failure:
            raise _ProbeFailed(failure)
        fresh = await self._embed_indices(client, texts, pending, model, batch_size)
        shape = fresh[pending[0]].shape
        stale = [index for index, vector in enumerate(results) if vector is not None and vector.shape != shape]
        if stale:
            _LOG.info("re-embedding %d cached vectors of %s with a stale dimension", len(stale), model)
            fresh.update(await self._embed_indices(client, texts, stale, model, batch_size))
        for index, vector in fresh.items():
            results[index] = vector
        vectors = [vector for vector in results if vector is not None]
        if len(vectors) != len(texts) or len({vector.shape for vector in vectors}) != 1:
            raise RuntimeError("embedding vectors have mixed dimensions")
        return vectors

    async def embed_texts(self, client: httpx.AsyncClient, texts: list[str], *,
                          policy_doc: Mapping[str, Any] | None = None) -> tuple[list[np.ndarray], str]:
        """Vectors from exactly one policy model (cached per model), else lexical vectors if the policy allows."""
        if not texts:
            return [], ""
        resolved_policy = policy_doc if policy_doc is not None else await asyncio.to_thread(self._policy.get)
        policy = resolved_policy.get("embed") or {}
        models = list(policy.get("online_models") or [])
        batch_size = int(policy.get("batch_size") or self.settings.embed_batch_size)
        fallback = policy.get("fallback_lexical", True)
        fallback = fallback if isinstance(fallback, bool) else False
        reasons: list[str] = [] if models else ["policy embed.online_models is empty"]
        for model in models:
            try:
                vectors = await self._embed_with_model(client, texts, model, batch_size)
            except Exception as exc:  # Transport faults, malformed bodies and cache faults all cool this model.
                probe = isinstance(exc, _ProbeFailed)
                failure = str(exc) if probe else type(exc).__name__
                reasons.append(f"{model}: {failure}")
                self.ledger.record_failure(_EMBED_SCOPE, model, reason=failure,
                                           ttl_seconds=self.settings.online_cooldown_s)
                _LOG.info("online embedding %s unavailable (%s); cooling off for %.0fs", model,
                          failure if probe else f"{failure}: {str(exc)[:200]}", self.settings.online_cooldown_s)
                continue
            if vectors is None:
                reasons.append(f"{model}: circuit breaker open")
                continue
            return vectors, model
        reason = "; ".join(reasons)
        if not fallback:
            raise EmbeddingUnavailable(
                f"online embedding unavailable ({reason}) and policy embed.fallback_lexical is false")
        _LOG.info("using lexical fallback vectors (%s)", reason)
        return [lexical_vector(text) for text in texts], LEXICAL_EMBED_MODEL

    async def rerank_chunks(self, query: str, chunks: list[Chunk], *,
                            policy_doc: Mapping[str, Any] | None = None,
                            key_snapshot: Any = None) -> list[Chunk]:
        """Listwise rerank; keeps the cosine order unless scores align exactly with the chunks."""
        if len(chunks) <= 1:
            return chunks
        found = await self._reranker.rerank(query, [chunk.text for chunk in chunks],
                                            policy_doc=policy_doc, key_snapshot=key_snapshot)
        scores = found.get("scores")
        if not scores or len(scores) != len(chunks) or not all(math.isfinite(s) for s in scores):
            _LOG.info("rerank fallback to cosine order (errors: %s)", found.get("errors"))
            return chunks
        for chunk, score in zip(chunks, scores):
            chunk.score = float(score)
        _LOG.info("reranked %d chunks via %s:%s", len(chunks), found.get("tier"), found.get("model"))
        return [chunks[i] for i in sorted(range(len(chunks)), key=lambda i: chunks[i].score, reverse=True)]

    # ----- maintenance --------------------------------------------------------------------------

    def sweep_caches(self) -> tuple[int, int]:
        now = self._wall()
        files = freed = 0
        for directory, ttl in ((self.embed_cache, self.settings.embed_cache_ttl_s),
                               (self.pdf_cache, self.settings.pdf_cache_ttl_s),
                               (self.html_cache, self.settings.html_cache_file_ttl_s)):
            removed, size = sweep_cache_dir(directory, ttl, now)
            files += removed
            freed += size
        return files, freed

    async def cache_sweeper(self) -> None:
        while True:
            try:
                files, freed = await asyncio.to_thread(self.sweep_caches)
                if files:
                    _LOG.info("cache sweep removed %d files, freed %.1f MB", files, freed / 1048576)
            except Exception as exc:  # One failed pass must not end the sweeper; the next pass retries.
                _LOG.warning("cache sweep failed: %s: %s", type(exc).__name__, exc)
            await asyncio.sleep(self.settings.sweep_interval_s)
