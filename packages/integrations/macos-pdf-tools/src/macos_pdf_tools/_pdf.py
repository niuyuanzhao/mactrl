"""Strict validation of local PDF inputs and staged artifacts."""

from __future__ import annotations

from typing import BinaryIO, Literal


def _pdf_problem(stream: BinaryIO) -> Literal["invalid_pdf", "pdf_validator_unavailable"] | None:
    """Require an unencrypted PDF with a valid catalog and at least one page."""
    try:
        from pypdf import PdfReader
    except ImportError:
        return "pdf_validator_unavailable"

    # pypdf may accept a truncated EOF marker even in strict mode.
    stream.seek(0, 2)
    stream.seek(max(0, stream.tell() - 1024))
    if not stream.read().rstrip(b"\x00\t\n\f\r ").endswith(b"%%EOF"):
        return "invalid_pdf"
    stream.seek(0)
    try:
        with PdfReader(stream, strict=True) as pdf:
            if pdf.is_encrypted:
                return "invalid_pdf"
            catalog = pdf.trailer["/Root"]
            if catalog.get("/Type") != "/Catalog" or catalog["/Pages"].get("/Type") != "/Pages":
                return "invalid_pdf"
            if not pdf.pages:
                return "invalid_pdf"
            for page in pdf.pages:
                # Resolve lazy page data before accepting the artifact.
                _ = page.mediabox
                page.get_contents()
    except MemoryError:
        raise
    except Exception:
        # Malformed objects can also trigger built-in exceptions, including invalid seeks.
        return "invalid_pdf"
    return None
