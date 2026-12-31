"""Hardened magic-byte attachment extractor (PDF subprocess, OOXML, text/ICS/EML, safe images)."""

from __future__ import annotations

import asyncio
import base64
import email
import io
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from email import policy
from email.message import EmailMessage
from pathlib import Path
from typing import Any

_TRAILING_NUM_RE = re.compile(r"(\d+)\.xml$", re.IGNORECASE)
_PROJECT_ROOT = str(Path(__file__).resolve().parents[3])


def _ooxml_numeric_sort_key(name: str) -> tuple[int, str]:
    m = _TRAILING_NUM_RE.search(name)
    return (int(m.group(1)) if m else 0, name)

from atrium.modules.mail.providers.base import decode_bytes_with_fallback, html_to_plain_text

PDF_TIMEOUT_SECONDS = 20.0
MAX_RAW_ATTACHMENT_BYTES = 25 * 1024 * 1024  # 25 MB input guard
MAX_OOXML_INFLATED_BYTES = 20 * 1024 * 1024  # 20 MB decompressed XML guard
MAX_IMAGE_LONG_EDGE = 1568
MAX_IMAGE_OUTPUT_BYTES = 3 * 1024 * 1024  # 3 MB JPEG output cap
MAX_IMAGE_PIXELS = 25_000_000  # Decompression-bomb guard


def sniff_attachment_kind(data: bytes, filename: str = "", content_type: str = "") -> str:
    """Detect attachment format using magic bytes first (ignoring untrusted MIME headers)."""
    head = data[:64]
    low_name = (filename or "").lower()
    low_ctype = (content_type or "").lower()

    if head.startswith(b"%PDF-"):
        return "pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image"
    if head.startswith(b"\xff\xd8\xff"):
        return "image"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image"

    if head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        # Inspect ZIP member names to classify OOXML archives accurately.
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = set(zf.namelist())
                if any(n.startswith("word/") for n in names):
                    return "docx"
                if any(n.startswith("xl/") for n in names):
                    return "xlsx"
                if any(n.startswith("ppt/") for n in names):
                    return "pptx"
        except zipfile.BadZipFile:
            return "unsupported"
        return "zip"

    stripped = data[:512].lstrip()
    if stripped.upper().startswith(b"BEGIN:VCALENDAR"):
        return "ics"
    if low_name.endswith(".eml") or low_ctype == "message/rfc822":
        return "eml"
    if stripped.lower().startswith((b"<!doctype html", b"<html")):
        return "html"
    if low_name.endswith((".html", ".htm")) or low_ctype == "text/html":
        return "html"
    if low_name.endswith(".csv") or low_ctype == "text/csv":
        return "csv"
    if low_name.endswith(".ics") or low_ctype == "text/calendar":
        return "ics"
    if low_name.endswith((".txt", ".md", ".log", ".json", ".xml")) or low_ctype.startswith("text/"):
        return "text"
    # Fallback: treat small printable UTF-8/ASCII payloads as text.
    sample = data[:1024]
    if sample and b"\x00" not in sample:
        try:
            sample.decode("utf-8")
            return "text"
        except UnicodeDecodeError:
            pass
    return "unsupported"


def _safe_xml_fromstring(xml_bytes: bytes) -> ET.Element:
    """Reject DTD/entity declarations before parsing OOXML XML."""
    head = xml_bytes[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
        raise ValueError("Unsupported XML declaration in Office attachment.")
    return ET.fromstring(xml_bytes)


def _read_zip_member_capped(zf: zipfile.ZipFile, info: zipfile.ZipInfo, budget: list[int]) -> bytes:
    """Read a single ZIP member while enforcing the aggregate 20 MB inflation budget."""
    remaining = MAX_OOXML_INFLATED_BYTES - budget[0]
    if remaining <= 0:
        raise ValueError("Office attachment exceeds maximum decompressed size (20 MB).")
    chunks: list[bytes] = []
    read_total = 0
    with zf.open(info, "r") as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            read_total += len(chunk)
            if read_total > remaining:
                raise ValueError("Office attachment exceeds maximum decompressed size (20 MB).")
            chunks.append(chunk)
    budget[0] += read_total
    return b"".join(chunks)


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def extract_ooxml_text(data: bytes, kind: str) -> str:
    """Extract text from `.docx`, `.xlsx`, or `.pptx` using stdlib zipfile + XML with a 20 MB cap."""
    budget = [0]
    lines: list[str] = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        infos = {info.filename: info for info in zf.infolist()}

        if kind == "docx":
            doc_info = infos.get("word/document.xml")
            if doc_info is None:
                raise ValueError("Invalid Word attachment structure.")
            xml_bytes = _read_zip_member_capped(zf, doc_info, budget)
            root = _safe_xml_fromstring(xml_bytes)
            for elem in root.iter():
                tag = _local_tag(elem.tag)
                if tag == "p":
                    parts = [
                        t.text
                        for t in elem.iter()
                        if _local_tag(t.tag) == "t" and t.text
                    ]
                    if parts:
                        lines.append("".join(parts))

        elif kind == "pptx":
            slide_names = sorted(
                (n for n in infos if n.startswith("ppt/slides/slide") and n.endswith(".xml")),
                key=_ooxml_numeric_sort_key,
            )
            for s_idx, s_name in enumerate(slide_names, start=1):
                xml_bytes = _read_zip_member_capped(zf, infos[s_name], budget)
                root = _safe_xml_fromstring(xml_bytes)
                parts = [
                    t.text.strip()
                    for t in root.iter()
                    if _local_tag(t.tag) == "t" and t.text and t.text.strip()
                ]
                if parts:
                    lines.append(f"--- Slide {s_idx} ---")
                    lines.append("\n".join(parts))

        elif kind == "xlsx":
            shared_strings: list[str] = []
            ss_info = infos.get("xl/sharedStrings.xml")
            if ss_info is not None:
                ss_bytes = _read_zip_member_capped(zf, ss_info, budget)
                ss_root = _safe_xml_fromstring(ss_bytes)
                for si in ss_root.iter():
                    if _local_tag(si.tag) == "si":
                        txt = "".join(
                            t.text for t in si.iter() if _local_tag(t.tag) == "t" and t.text
                        )
                        shared_strings.append(txt)

            sheet_names = sorted(
                (n for n in infos if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")),
                key=_ooxml_numeric_sort_key,
            )
            for sh_idx, sh_name in enumerate(sheet_names[:20], start=1):
                xml_bytes = _read_zip_member_capped(zf, infos[sh_name], budget)
                root = _safe_xml_fromstring(xml_bytes)
                lines.append(f"--- Sheet {sh_idx} ---")
                row_count = 0
                for row in root.iter():
                    if _local_tag(row.tag) != "row":
                        continue
                    row_count += 1
                    if row_count > 5000:
                        lines.append("(sheet truncated at 5000 rows)")
                        break
                    cells: list[str] = []
                    # Cap cells per row to protect against sparse column-XFD abuse.
                    for cell in list(row)[:200]:
                        if _local_tag(cell.tag) != "c":
                            continue
                        ctype = cell.attrib.get("t", "")
                        val = ""
                        if ctype == "inlineStr":
                            val = "".join(
                                t.text for t in cell.iter() if _local_tag(t.tag) == "t" and t.text
                            )
                        else:
                            v_elem = next((ch for ch in cell if _local_tag(ch.tag) == "v"), None)
                            if v_elem is not None and v_elem.text is not None:
                                if ctype == "s":
                                    idx = int(v_elem.text) if v_elem.text.isdigit() else -1
                                    val = shared_strings[idx] if 0 <= idx < len(shared_strings) else ""
                                else:
                                    val = v_elem.text
                        cells.append(val)
                    while cells and not cells[-1]:
                        cells.pop()
                    if cells:
                        lines.append("\t".join(cells))
        else:
            raise ValueError("Unsupported Office attachment format.")
    return "\n".join(lines).strip()


def _extract_eml_text(data: bytes) -> str:
    msg = email.message_from_bytes(data, policy=policy.default)
    assert isinstance(msg, EmailMessage)
    header_lines = [
        f"From: {msg.get('From') or ''}",
        f"To: {msg.get('To') or ''}",
        f"Date: {msg.get('Date') or ''}",
        f"Subject: {msg.get('Subject') or ''}",
    ]
    body_chunks: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_disposition() == "attachment":
                continue
            ctype = (part.get_content_type() or "").lower()
            if ctype == "text/plain":
                payload = part.get_payload(decode=True) or b""
                body_chunks.append(decode_bytes_with_fallback(payload, part.get_content_charset()))
            elif ctype == "text/html" and not body_chunks:
                payload = part.get_payload(decode=True) or b""
                body_chunks.append(html_to_plain_text(decode_bytes_with_fallback(payload, part.get_content_charset())))
    else:
        payload = msg.get_payload(decode=True) or b""
        raw_text = decode_bytes_with_fallback(payload, msg.get_content_charset())
        if (msg.get_content_type() or "").lower() == "text/html":
            raw_text = html_to_plain_text(raw_text)
        body_chunks.append(raw_text)
    return "\n".join(header_lines) + "\n\n" + "\n\n".join(body_chunks).strip()


def process_image_attachment(data: bytes) -> dict[str, Any]:
    """Safely validate, resize (<=1568px), and compress an image attachment to <=3 MB JPEG."""
    from PIL import Image

    prev_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        with Image.open(io.BytesIO(data)) as img:
            width, height = img.size
            if width * height > MAX_IMAGE_PIXELS:
                raise ValueError("Image attachment exceeds maximum allowed pixel budget.")
            img.load()
            if img.mode in ("RGBA", "LA", "P"):
                bg = Image.new("RGB", img.size, (255, 255, 255))
                rgba = img.convert("RGBA")
                bg.paste(rgba, mask=rgba.split()[-1])
                rgb = bg
            else:
                rgb = img.convert("RGB")

            if max(rgb.size) > MAX_IMAGE_LONG_EDGE:
                rgb.thumbnail((MAX_IMAGE_LONG_EDGE, MAX_IMAGE_LONG_EDGE), Image.Resampling.LANCZOS)

            quality = 85
            encoded = b""
            while quality >= 40:
                buf = io.BytesIO()
                rgb.save(buf, format="JPEG", quality=quality, optimize=True)
                encoded = buf.getvalue()
                if len(encoded) <= MAX_IMAGE_OUTPUT_BYTES:
                    break
                quality -= 15

            if len(encoded) > MAX_IMAGE_OUTPUT_BYTES:
                raise ValueError("Image attachment could not be compressed below 3 MB.")

            return {
                "kind": "image",
                "format": "jpeg",
                "mime_type": "image/jpeg",
                "width": rgb.size[0],
                "height": rgb.size[1],
                "size_bytes": len(encoded),
                "data_base64": base64.b64encode(encoded).decode("ascii"),
            }
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Image attachment could not be decoded safely.") from exc
    finally:
        Image.MAX_IMAGE_PIXELS = prev_max


async def extract_pdf_subprocess(
    data: bytes,
    *,
    offset: int = 0,
    max_chars: int = 8000,
    timeout_seconds: float = PDF_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Run PDF extraction in an isolated subprocess with bounded timeout and zero secret env vars."""
    sanitized_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": _PROJECT_ROOT,
        "HOME": "/tmp",
        "LC_ALL": "C.UTF-8",
        "PYTHONNOUSERSITE": "1",
    }
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "atrium.modules.mail.pdf_worker",
        str(max(0, int(offset))),
        str(max(1, int(max_chars))),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=sanitized_env,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(input=data),
            timeout=timeout_seconds,
        )
    except TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise ValueError("PDF extraction timed out.") from exc

    if proc.returncode != 0:
        err_text = stderr.decode("utf-8", errors="replace").strip()[:200]
        raise ValueError(err_text or "PDF extraction failed.")
    try:
        return json.loads(stdout.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError("PDF extraction returned invalid output.") from exc


def _paginate_text(full_text: str, *, fmt: str, offset: int, max_chars: int) -> dict[str, Any]:
    start = max(0, int(offset))
    limit = max(1, min(int(max_chars), 50_000))
    window = full_text[start : start + limit]
    next_offset = (start + limit) if (start + limit) < len(full_text) else None
    return {
        "kind": "text",
        "format": fmt,
        "total_chars": len(full_text),
        "offset": start,
        "next_offset": next_offset,
        "truncated": next_offset is not None,
        "text": window,
    }


async def extract_attachment_content(
    data: bytes,
    *,
    filename: str = "",
    content_type: str = "",
    offset: int = 0,
    max_chars: int = 8000,
) -> dict[str, Any]:
    """Safely extract attachment content using magic-byte sniffing and hard resource caps.

    Error messages intentionally never quote untrusted filenames.
    """
    if len(data) > MAX_RAW_ATTACHMENT_BYTES:
        raise ValueError("Attachment exceeds maximum supported size (25 MB).")

    kind = sniff_attachment_kind(data, filename=filename, content_type=content_type)
    if kind == "pdf":
        return await extract_pdf_subprocess(data, offset=offset, max_chars=max_chars)
    if kind in {"docx", "xlsx", "pptx"}:
        try:
            text = await asyncio.to_thread(extract_ooxml_text, data, kind)
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("Office attachment could not be parsed safely.") from exc
        return _paginate_text(text, fmt=kind, offset=offset, max_chars=max_chars)
    if kind == "image":
        return await asyncio.to_thread(process_image_attachment, data)
    if kind == "html":
        text = html_to_plain_text(decode_bytes_with_fallback(data))
        return _paginate_text(text, fmt="html", offset=offset, max_chars=max_chars)
    if kind == "eml":
        text = _extract_eml_text(data)
        return _paginate_text(text, fmt="eml", offset=offset, max_chars=max_chars)
    if kind in {"ics", "csv", "text"}:
        text = decode_bytes_with_fallback(data)
        return _paginate_text(text, fmt=kind, offset=offset, max_chars=max_chars)
    raise ValueError(f"Unsupported attachment format ({kind}).")
