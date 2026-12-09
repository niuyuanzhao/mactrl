"""Hybrid retrieval over vault notes and memory events: FTS5 + CJK substrings + vectors, RRF, rerank.

Embeddings come from an OpenAI-compatible ``/v1/embeddings`` endpoint (the primary sends
``{"input": [...]}``; the fallback adds ``"model"``) and the cross-encoder from a
``/v1/rerank`` endpoint (``{"query", "documents", "top_n"}`` -> ``results[index,
relevance_score]``). Vectors are keyed by chunk SHA-256 and an embed tag (model identity
plus dimension) so two models are never compared. The derived index is local state, never
inside the vault.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import hashlib
import io
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any

import httpx
import numpy as np

from mpcore.sqlite import Migration, SqliteStore
from mpknowledge.notes import chunk_note_markdown, note_meta

_CJK_CHARS = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_CJK_RUN_RE = re.compile(f"[{_CJK_CHARS}]+")
_WORD_TOKEN_RE = re.compile(f"[^\\W{_CJK_CHARS}]{{2,}}")
_RRF_K = 60.0
_VECTOR_MIN_SIMILARITY = 0.32
_RERANK_MIN_SCORE = 0.2
_CANDIDATES = 40
_EMBED_BATCH = 32
_SCHEMA = """
CREATE TABLE chunks (
    chunk_id TEXT PRIMARY KEY, doc_type TEXT NOT NULL, source_id TEXT NOT NULL, title TEXT NOT NULL,
    category TEXT NOT NULL, text TEXT NOT NULL, sha256 TEXT NOT NULL
);
CREATE INDEX chunks_by_source ON chunks(doc_type, source_id);
CREATE INDEX chunks_by_sha ON chunks(sha256);
CREATE VIRTUAL TABLE chunks_fts USING fts5(text, title, category, content='chunks', content_rowid='rowid');
CREATE TRIGGER chunk_added AFTER INSERT ON chunks BEGIN
    INSERT INTO chunks_fts(rowid, text, title, category) VALUES (new.rowid, new.text, new.title, new.category);
END;
CREATE TRIGGER chunk_removed AFTER DELETE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, text, title, category)
    VALUES ('delete', old.rowid, old.text, old.title, old.category);
END;
CREATE TABLE sources (doc_type TEXT NOT NULL, source_id TEXT NOT NULL, sha256 TEXT NOT NULL,
    PRIMARY KEY (doc_type, source_id));
CREATE TABLE embeddings (chunk_hash TEXT NOT NULL, embed_tag TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL,
    PRIMARY KEY (chunk_hash, embed_tag));
"""
_EXCLUSIONS_SCHEMA = """
CREATE TABLE rag_source_exclusions (
    doc_type TEXT NOT NULL,
    source_id TEXT NOT NULL,
    PRIMARY KEY (doc_type, source_id)
) WITHOUT ROWID;
"""

PostJson = Callable[[str, dict[str, Any], float], dict[str, Any]]


def sha256_text(text: str) -> str:
    """Return the SHA-256 hex digest of UTF-8 text (chunk identity shared with vector snapshots)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def embed_tag(model_id: str, dim: int) -> str:
    """Return the vector-space key: a filesystem-safe model slug, a model hash and the dimension."""
    model = (model_id or "").strip() or "unknown"
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", model).strip("-")[:48] or "model"
    return f"{slug}-{hashlib.sha256(model.encode('utf-8')).hexdigest()[:8]}__dim_{int(dim)}"


def http_post_json(url: str, payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
    """POST JSON and return the decoded object; non-2xx responses raise."""
    response = httpx.post(url, json=payload, timeout=timeout_s)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("Service returned a non-object JSON body.")
    return data


@dataclass(frozen=True)
class RetrievalEndpoints:
    """Embedding and rerank endpoints; an empty URL disables that stage."""

    embed_url: str = ""
    embed_backend: str = "auto"
    fallback_embed_url: str = ""
    fallback_embed_model: str = ""
    rerank_url: str = ""
    embed_timeout_s: float = 15.0
    rerank_timeout_s: float = 6.0


class KnowledgeIndex:
    """Derived chunk, FTS and vector index of notes and memories with hybrid search."""

    def __init__(self, db_path: Path | str, endpoints: RetrievalEndpoints, *, post_json: PostJson = http_post_json) -> None:
        self._store = SqliteStore(db_path, (
            Migration(1, "knowledge_rag", _SCHEMA),
            Migration(2, "rag_source_exclusions", _EXCLUSIONS_SCHEMA),
        ))
        self._endpoints = endpoints
        self._post = post_json
        self._lock = threading.Lock()
        self.last_error: dict[str, str] = {}

    def close(self) -> None:
        """Close the index database."""
        self._store.close()

    def set_source_excluded(self, doc_type: str, source_id: str, excluded: bool) -> dict[str, Any]:
        """Persist or clear one manual RAG source exclusion in SQLite."""
        if doc_type not in ("note", "memory") or not isinstance(source_id, str) or not source_id.strip() or type(excluded) is not bool:
            raise ValueError("Invalid RAG source exclusion")
        clean_id = source_id.strip()

        def apply(conn: sqlite3.Connection) -> bool:
            if excluded:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO rag_source_exclusions(doc_type, source_id) VALUES (?, ?)",
                    (doc_type, clean_id),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM rag_source_exclusions WHERE doc_type = ? AND source_id = ?",
                    (doc_type, clean_id),
                )
            return cur.rowcount > 0

        changed = self._store.transaction(apply)
        return {"doc_type": doc_type, "source_id": clean_id, "excluded": excluded, "changed": changed}

    def list_source_exclusions(self, doc_type: str | None = None) -> frozenset[tuple[str, str]]:
        """Return persisted ``(doc_type, source_id)`` RAG exclusions, optionally filtered by doc_type."""
        if doc_type is not None:
            rows = self._store.read(lambda conn: conn.execute(
                "SELECT doc_type, source_id FROM rag_source_exclusions WHERE doc_type = ?",
                (doc_type,),
            ).fetchall())
        else:
            rows = self._store.read(lambda conn: conn.execute(
                "SELECT doc_type, source_id FROM rag_source_exclusions",
            ).fetchall())
        return frozenset((str(r["doc_type"]), str(r["source_id"])) for r in rows)

    def rename_source_exclusion(self, doc_type: str, old_source_id: str, new_source_id: str) -> bool:
        """Transfer a persisted exclusion when a note is renamed; return True if moved."""
        if doc_type not in ("note", "memory") or not old_source_id or not new_source_id or old_source_id == new_source_id:
            return False

        def apply(conn: sqlite3.Connection) -> bool:
            cur = conn.execute(
                "DELETE FROM rag_source_exclusions WHERE doc_type = ? AND source_id = ?",
                (doc_type, old_source_id),
            )
            if cur.rowcount <= 0:
                return False
            conn.execute(
                "INSERT OR IGNORE INTO rag_source_exclusions(doc_type, source_id) VALUES (?, ?)",
                (doc_type, new_source_id),
            )
            return True

        return self._store.transaction(apply)

    def import_source_exclusions(self, rows: Sequence[tuple[str, str]]) -> int:
        """Insert ``(doc_type, source_id)`` exclusion rows from legacy storage; return valid row count."""
        clean = [
            (str(dt), str(sid).strip())
            for dt, sid in rows
            if str(dt) in ("note", "memory") and isinstance(sid, str) and sid.strip()
        ]
        if not clean:
            return 0
        self._store.transaction(lambda conn: conn.executemany(
            "INSERT OR IGNORE INTO rag_source_exclusions(doc_type, source_id) VALUES (?, ?)", clean,
        ))
        return len(clean)

    def sync(self, notes: Sequence[tuple[str, str]], memories: Sequence[dict[str, Any]]) -> dict[str, int]:
        """Reconcile chunks with the current notes ``(rel_path, markdown)`` and live memory events."""
        desired: dict[tuple[str, str], tuple[str, list[tuple[str, str, str, str, str]]]] = {}
        for rel, text in notes:
            meta = note_meta(rel, text)
            chunks = [(f"note:{rel}:{i}", meta["title"], meta["category"], chunk, sha256_text(chunk))
                      for i, chunk in enumerate(chunk_note_markdown(text, meta["title"]))]
            desired[("note", rel)] = (sha256_text(text), chunks)
        for event in memories:
            event_id = str(event.get("id") or "")
            body = f"{event.get('title') or ''}\n{event.get('content') or ''}".strip()
            if not event_id or not body:
                continue
            title = str(event.get("title") or event.get("kind") or "memory")
            chunk_sha = str(event.get("sha256") or sha256_text(body))
            desired[("memory", event_id)] = (
                chunk_sha,
                [(f"mem:{event_id}", title, str(event.get("domain") or ""), body, chunk_sha)],
            )

        def apply(conn: sqlite3.Connection) -> dict[str, int]:
            known = {(r["doc_type"], r["source_id"]): r["sha256"] for r in conn.execute("SELECT * FROM sources")}
            changed = removed = 0
            for key in set(known) - set(desired):
                conn.execute("DELETE FROM chunks WHERE doc_type = ? AND source_id = ?", key)
                conn.execute("DELETE FROM sources WHERE doc_type = ? AND source_id = ?", key)
                removed += 1
            for (doc_type, source_id), (digest, chunks) in desired.items():
                if known.get((doc_type, source_id)) == digest:
                    continue
                conn.execute("DELETE FROM chunks WHERE doc_type = ? AND source_id = ?", (doc_type, source_id))
                conn.executemany(
                    "INSERT INTO chunks(chunk_id, doc_type, source_id, title, category, text, sha256) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [(cid, doc_type, source_id, title, category, text, csha)
                     for cid, title, category, text, csha in chunks],
                )
                conn.execute("INSERT OR REPLACE INTO sources VALUES (?, ?, ?)", (doc_type, source_id, digest))
                changed += 1
            return {"changed": changed, "removed": removed}

        return self._store.transaction(apply)

    def import_embeddings(self, rows: Sequence[tuple[str, str, int, bytes]]) -> int:
        """Insert ``(chunk_hash, embed_tag, dim, float32 vector bytes)`` rows; existing keys are kept."""
        clean = [(str(h), str(t), int(d), bytes(v)) for h, t, d, v in rows if len(bytes(v)) == int(d) * 4]
        self._store.transaction(lambda conn: conn.executemany(
            "INSERT OR IGNORE INTO embeddings(chunk_hash, embed_tag, dim, vec) VALUES (?, ?, ?, ?)", clean,
        ))
        return len(clean)

    def import_vector_snapshot(self, path: Path) -> int:
        """Load a ``<embed_tag>.npz`` snapshot (``hashes``, ``vectors``) so known chunks need no re-embedding."""
        tag = path.stem
        with np.load(io.BytesIO(path.read_bytes()), allow_pickle=False) as npz:
            hashes = [str(h) for h in npz["hashes"].tolist()]
            matrix = npz["vectors"].astype(np.float32)
        if matrix.ndim != 2 or len(hashes) != matrix.shape[0]:
            raise ValueError(f"Malformed vector snapshot: {path.name}")
        dim = int(matrix.shape[1])
        return self.import_embeddings([(h, tag, dim, matrix[i].tobytes()) for i, h in enumerate(hashes)])

    def _embed(self, texts: list[str]) -> tuple[str, list[np.ndarray]]:
        endpoints = self._endpoints

        def decode(data: dict[str, Any], payload: dict[str, Any], url: str) -> tuple[str, list[np.ndarray]]:
            items = sorted(data.get("data") or [], key=lambda item: item.get("index", 0))
            vectors = [np.asarray(item["embedding"], dtype=np.float32) for item in items if item.get("embedding")]
            if len(vectors) != len(texts):
                raise ValueError("embedding count mismatch")
            dim = int(vectors[0].shape[0])
            if any(int(v.shape[0]) != dim for v in vectors):
                raise ValueError("embedding dimension mismatch")
            return embed_tag(str(data.get("model") or payload.get("model") or f"endpoint:{url}"), dim), vectors

        body: dict[str, Any] = {"input": texts}
        if endpoints.embed_backend == "bifrost":
            body["backend"] = "bifrost"
        try:
            return decode(self._post(endpoints.embed_url, body, endpoints.embed_timeout_s), body, endpoints.embed_url)
        except (httpx.HTTPError, ValueError, KeyError):
            if not endpoints.fallback_embed_url or endpoints.fallback_embed_url == endpoints.embed_url:
                raise
            fallback = {"model": endpoints.fallback_embed_model, "input": texts}
            data = self._post(endpoints.fallback_embed_url, fallback, endpoints.embed_timeout_s)
            return decode(data, fallback, endpoints.fallback_embed_url)

    def _embed_missing(self, tag: str) -> None:
        rows = self._store.read(lambda conn: conn.execute(
            "SELECT DISTINCT sha256, text FROM chunks WHERE sha256 NOT IN "
            "(SELECT chunk_hash FROM embeddings WHERE embed_tag = ?) LIMIT ?", (tag, _EMBED_BATCH),
        ).fetchall())
        if not rows:
            return
        got_tag, vectors = self._embed([r["text"] for r in rows])
        if got_tag != tag:
            return
        self._store.transaction(lambda conn: conn.executemany(
            "INSERT OR IGNORE INTO embeddings(chunk_hash, embed_tag, dim, vec) VALUES (?, ?, ?, ?)",
            [(r["sha256"], tag, int(v.shape[0]), v.astype(np.float32).tobytes()) for r, v in zip(rows, vectors)],
        ))

    def _vector_hits(self, query: str, types: tuple[str, ...]) -> list[str]:
        if not self._endpoints.embed_url:
            return []
        tag, (query_vec,) = self._embed([query])
        self._embed_missing(tag)
        marks = ",".join("?" * len(types))
        rows = self._store.read(lambda conn: conn.execute(
            f"SELECT ch.chunk_id, e.vec, e.dim FROM chunks ch JOIN embeddings e ON e.chunk_hash = ch.sha256 "
            f"WHERE e.embed_tag = ? AND ch.doc_type IN ({marks})", (tag, *types),
        ).fetchall())
        rows = [r for r in rows if r["dim"] == query_vec.shape[0]]
        if not rows:
            return []
        matrix = np.vstack([np.frombuffer(r["vec"], dtype=np.float32) for r in rows])
        matrix = matrix / (np.linalg.norm(matrix, axis=1, keepdims=True) + 1e-9)
        sims = matrix @ (query_vec / (float(np.linalg.norm(query_vec)) + 1e-9))
        order = np.argsort(-sims)[:_CANDIDATES]
        return [rows[i]["chunk_id"] for i in order if sims[i] > _VECTOR_MIN_SIMILARITY]

    def _lexical_hits(self, query: str, types: tuple[str, ...]) -> tuple[list[str], list[str]]:
        words = _WORD_TOKEN_RE.findall(query)[:12]
        marks = ",".join("?" * len(types))
        fts: list[str] = []
        if words:
            expression = " OR ".join('"' + w.replace('"', '""') + '"' for w in words)
            fts = [r[0] for r in self._store.read(lambda conn: conn.execute(
                f"SELECT ch.chunk_id FROM chunks_fts JOIN chunks ch ON ch.rowid = chunks_fts.rowid "
                f"WHERE chunks_fts MATCH ? AND ch.doc_type IN ({marks}) ORDER BY rank LIMIT ?",
                (expression, *types, _CANDIDATES),
            ).fetchall())]
        substring: list[str] = []
        runs = _CJK_RUN_RE.findall(query)
        if runs:
            terms: list[str] = []
            for run in runs:
                terms.extend([run] if len(run) == 1 else [run[i : i + 2] for i in range(len(run) - 1)])
            terms = list(dict.fromkeys(terms + [w.lower() for w in words]))[:24]
            score = " + ".join("(instr(lower(text), ?) > 0)" for _ in terms)
            substring = [r[0] for r in self._store.read(lambda conn: conn.execute(
                f"SELECT chunk_id FROM (SELECT chunk_id, ({score}) AS s FROM chunks WHERE doc_type IN ({marks})) "
                f"WHERE s >= ? ORDER BY s DESC LIMIT ?", (*terms, *types, min(2, len(terms)), _CANDIDATES),
            ).fetchall())]
        return fts, substring

    def search(self, query: str, *, top_k: int = 8, doc_types: tuple[str, ...] = ("note", "memory"),
               exclude: frozenset[tuple[str, str]] = frozenset(), use_rerank: bool = True) -> list[dict[str, Any]]:
        """Return up to ``top_k`` hits (doc_type, source_id, title, category, text, score), one per source."""
        q = (query or "").strip()
        if not q:
            return []
        errors: dict[str, str] = {}
        fts, substring = self._lexical_hits(q, doc_types)
        try:
            vectors = self._vector_hits(q, doc_types)
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            errors["embed"] = type(exc).__name__
            vectors = []
        fused: dict[str, float] = {}
        for hits in (fts, substring, vectors):
            for rank, chunk_id in enumerate(hits):
                fused[chunk_id] = fused.get(chunk_id, 0.0) + 1.0 / (_RRF_K + rank)
        top = [cid for cid, _ in sorted(fused.items(), key=lambda kv: kv[1], reverse=True)[:30]]
        if not top:
            self.last_error = errors
            return []
        marks = ",".join("?" * len(top))
        rows = {r["chunk_id"]: r for r in self._store.read(lambda conn: conn.execute(
            f"SELECT * FROM chunks WHERE chunk_id IN ({marks})", top,
        ).fetchall())}
        ordered: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for chunk_id in top:
            row = rows.get(chunk_id)
            if row is None:
                continue
            key = (row["doc_type"], row["source_id"])
            if key in seen or key in exclude:
                continue
            seen.add(key)
            ordered.append({"chunk_id": chunk_id, "doc_type": row["doc_type"], "source_id": row["source_id"],
                            "title": row["title"], "category": row["category"], "text": row["text"],
                            "score": fused[chunk_id]})
        if use_rerank and self._endpoints.rerank_url and ordered:
            try:
                reranked = self._rerank(q, [h["text"] for h in ordered], min(top_k, len(ordered)))
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                errors["rerank"] = type(exc).__name__
                reranked = None
            if reranked:
                out = []
                for index, score in reranked:
                    if 0 <= index < len(ordered) and score >= _RERANK_MIN_SCORE:
                        out.append({**ordered[index], "score": score})
                self.last_error = errors
                return out[:top_k]
        self.last_error = errors
        return ordered[:top_k]

    def _rerank(self, query: str, documents: list[str], top_n: int) -> list[tuple[int, float]] | None:
        data = self._post(self._endpoints.rerank_url, {"query": query, "documents": documents, "top_n": top_n},
                          self._endpoints.rerank_timeout_s)
        if data.get("fallback"):
            return None
        return [(int(x["index"]), float(x.get("relevance_score", 0.0))) for x in data.get("results") or []
                if "index" in x]


def snapshot_files(vault_dir: Path) -> list[Path]:
    """Return the vault's ``.kb-sync/vec-snapshots/*.npz`` files."""
    directory = vault_dir / ".kb-sync" / "vec-snapshots"
    try:
        return sorted(directory / name for name in os.listdir(directory) if name.endswith(".npz"))
    except FileNotFoundError:
        return []
