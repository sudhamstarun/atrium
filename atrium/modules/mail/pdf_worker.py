"""Isolated subprocess worker for bounded PDF text extraction via pypdf."""

from __future__ import annotations

import io
import json
import sys
from typing import Any

MAX_PDF_BYTES = 25 * 1024 * 1024  # 25 MB raw input cap
MAX_MEMORY_BYTES = 64 * 1024 * 1024  # 64 MB cap


def _apply_memory_limit() -> None:
    try:
        import resource

        # Prefer RLIMIT_DATA (works reliably on macOS & Linux) and fall back cleanly.
        if hasattr(resource, "RLIMIT_DATA"):
            soft, hard = resource.getrlimit(resource.RLIMIT_DATA)
            target = MAX_MEMORY_BYTES if hard in (-1, resource.RLIM_INFINITY) else min(MAX_MEMORY_BYTES, hard)
            if soft == -1 or soft > target:
                resource.setrlimit(resource.RLIMIT_DATA, (target, hard))
    except Exception:
        # Never crash the worker solely because the host kernel restricts setrlimit.
        pass


def extract_pdf_text(data: bytes, *, offset: int = 0, max_chars: int = 8000) -> dict[str, Any]:
    if len(data) > MAX_PDF_BYTES:
        raise ValueError("PDF attachment exceeds maximum supported size.")
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data), strict=False)
    if reader.is_encrypted:
        # Only attempt empty-password decryption; never hang or prompt.
        try:
            reader.decrypt("")
        except Exception as exc:
            raise ValueError("PDF attachment is encrypted and cannot be extracted.") from exc

    page_count = len(reader.pages)
    chunks: list[str] = []
    total_chars = 0
    for idx, page in enumerate(reader.pages, start=1):
        text = (page.extract_text() or "").strip()
        if not text:
            continue
        section = f"--- Page {idx} ---\n{text}\n"
        chunks.append(section)
        total_chars += len(section)
        # Hard safety cap so huge PDFs cannot blow up memory.
        if total_chars >= 2_000_000:
            break

    full_text = "\n".join(chunks).strip()
    start = max(0, int(offset))
    limit = max(1, min(int(max_chars), 50_000))
    window = full_text[start : start + limit]
    next_offset = (start + limit) if (start + limit) < len(full_text) else None
    return {
        "kind": "text",
        "format": "pdf",
        "page_count": page_count,
        "total_chars": len(full_text),
        "offset": start,
        "next_offset": next_offset,
        "truncated": next_offset is not None,
        "text": window,
    }


def main(argv: list[str] | None = None) -> int:
    _apply_memory_limit()
    args = argv if argv is not None else sys.argv[1:]
    offset = int(args[0]) if len(args) >= 1 else 0
    max_chars = int(args[1]) if len(args) >= 2 else 8000
    try:
        raw = sys.stdin.buffer.read(MAX_PDF_BYTES + 1)
        if len(raw) > MAX_PDF_BYTES:
            raise ValueError("PDF attachment exceeds maximum supported size.")
        result = extract_pdf_text(raw, offset=offset, max_chars=max_chars)
        sys.stdout.write(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        sys.stderr.write(str(exc)[:300])
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
