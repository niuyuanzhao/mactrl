"""Tornado gzip output transform that leaves streams, partial and pre-encoded responses alone."""

from __future__ import annotations

from typing import Any

from tornado import httputil, web


class SafeGZipContentEncoding(web.GZipContentEncoding):
    """Gzip compressible 200 responses for clients that accept it (level 4).

    Never compressed: ``text/event-stream`` (chunk buffering would delay events), non-200
    statuses, ``Content-Range`` partial content, responses that already carry
    ``Content-Encoding``, and downloads (``Content-Disposition``) that would pin the event loop.
    """

    GZIP_LEVEL = 4

    def _compressible_type(self, ctype: str) -> bool:
        if ctype == "text/event-stream":
            return False
        return super()._compressible_type(ctype)

    def transform_first_chunk(
        self,
        status_code: int,
        headers: httputil.HTTPHeaders,
        chunk: bytes,
        finishing: bool,
    ) -> tuple[int, Any, bytes]:
        """Disable compression for the excluded response shapes, then defer to Tornado."""
        if (status_code != 200 or "Content-Range" in headers
                or "Content-Encoding" in headers or "Content-Disposition" in headers):
            self._gzipping = False
        return super().transform_first_chunk(status_code, headers, chunk, finishing)
