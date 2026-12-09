"""Offline MIME-to-HTML command used by the MHTML conversion profile."""

from __future__ import annotations

import base64
import sys
from email import policy
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import unquote, urljoin

_MAX_BYTES = 64 * 1024 * 1024
# Exit statuses read by conversion.py for its user-facing messages.
_EXIT_NO_HTML, _EXIT_TOO_LARGE = 3, 4


class _NoHtmlRoot(ValueError):
    pass


class _TooLarge(ValueError):
    pass


def _render(source: Path) -> bytes:
    import lxml.html
    import tinycss2
    from tinycss2.serializer import serialize_string_value

    with source.open("rb") as handle:
        raw = handle.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise _TooLarge("MHTML archives must not exceed 64 MiB.")
    message = BytesParser(policy=policy.default).parsebytes(raw)
    parts = [part for part in message.walk() if not part.is_multipart()]
    by_location = {str(part["Content-Location"]).strip(): part for part in parts if part["Content-Location"]}
    by_id = {str(part["Content-ID"]).strip().strip("<>"): part for part in parts if part["Content-ID"]}
    start = str(message.get_param("start") or "").strip("<>")
    root = by_id.get(start) if start else next((part for part in parts if part.get_content_type() == "text/html"), None)
    if root is None or root.get_content_type() != "text/html":
        raise _NoHtmlRoot("MHTML archive has no HTML root.")

    # Budget the original archive plus every emitted resource URL, including nested ones.
    remaining = _MAX_BYTES - len(raw)

    # Resource resolution uses only the MIME part table. References without an archived part are kept
    # unchanged, exactly as the page saved them; the isolated preview frame decides what may load.
    def find(ref, base, seen):
        stripped = ref.strip()
        if not stripped or stripped.startswith(("#", "data:", "javascript:")):
            return ref
        if stripped[:4].lower() == "cid:":
            part = by_id.get(unquote(stripped[4:]))
        else:
            part = by_location.get(urljoin(base, stripped)) or by_location.get(stripped)
        if part is None:
            return ref
        if len(seen) >= 5 or id(part) in seen:
            return ""
        return inline(part, seen)

    def rewrite_css(css, base, seen):
        def css_url(ref):
            # CSS is embedded in HTML raw text as well as in standalone stylesheets.
            escaped = serialize_string_value(find(ref, base, seen)).replace("<", r"\3c ")
            return f'"{escaped}"'

        def update(tokens):
            importing = False
            for token in tokens:
                if token.type in ("whitespace", "comment"):
                    continue
                if token.type == "at-keyword":
                    importing = token.lower_value == "import"
                    continue
                if token.type == "url":
                    token.representation = f"url({css_url(token.value)})"
                elif token.type == "string" and importing:
                    token.representation = css_url(token.value)
                elif token.type == "function" and token.lower_name == "url":
                    args = [arg for arg in token.arguments if arg.type not in ("whitespace", "comment")]
                    ref = args[0].value if len(args) == 1 and args[0].type == "string" else ""
                    token.arguments = tinycss2.parse_component_value_list(css_url(ref))
                elif hasattr(token, "content"):
                    update(token.content)
                elif token.type == "function":
                    update(token.arguments)
                importing = False

        tokens = tinycss2.parse_component_value_list(css)
        update(tokens)
        return tinycss2.serialize(tokens)

    def inline(part, seen):
        nonlocal remaining
        media_type = part.get_content_type()
        data = part.get_payload(decode=True) or b""
        if media_type == "text/css":
            text = data.decode(part.get_content_charset() or "utf-8", errors="replace")
            data = rewrite_css(text, str(part.get("Content-Location", "")), seen | {id(part)}).encode("utf-8")
        elif media_type == "text/html":
            data = render_html(part, seen)
        prefix = f"data:{media_type};base64,"
        remaining -= len(prefix) + 4 * ((len(data) + 2) // 3)
        if remaining < 0:
            raise _TooLarge("MHTML resource expansion exceeds 64 MiB.")
        return prefix + base64.b64encode(data).decode("ascii")

    def render_html(part, seen):
        seen = seen | {id(part)}
        base = str(part.get("Content-Location", ""))
        parser = lxml.html.HTMLParser(no_network=True)
        doc = lxml.html.document_fromstring(part.get_content(), parser=parser)
        for el in doc.iter():
            if not isinstance(el.tag, str):
                continue
            for attr in ("src", "href", "poster", "background", "data"):
                if attr in el.attrib and (attr != "href" or el.tag == "link"):
                    ref = find(el.get(attr), base, seen)
                    if ref:
                        el.set(attr, ref)
                    else:
                        del el.attrib[attr]
            # Archives usually hold one resolution only; a srcset would fetch the others remotely.
            el.attrib.pop("srcset", None)
            if el.get("style"):
                el.set("style", rewrite_css(el.get("style"), base, seen))
            if el.tag == "style" and el.text:
                el.text = rewrite_css(el.text, base, seen)
        # This is a renderer, not a sanitizer. Serve the output in the isolated preview frame.
        return lxml.html.tostring(doc, encoding="utf-8", method="html", doctype="<!DOCTYPE html>")

    rendered = render_html(root, set())
    if len(rendered) > _MAX_BYTES:
        raise _TooLarge("MHTML output exceeds 64 MiB.")
    return rendered


if __name__ == "__main__":
    try:
        Path(sys.argv[2]).write_bytes(_render(Path(sys.argv[1])))
    except _NoHtmlRoot as exc:
        print(exc, file=sys.stderr)
        sys.exit(_EXIT_NO_HTML)
    except _TooLarge as exc:
        print(exc, file=sys.stderr)
        sys.exit(_EXIT_TOO_LARGE)
