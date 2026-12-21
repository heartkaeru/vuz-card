"""Native and scanned PDFs with page-level provenance."""

import hashlib
import io
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from pypdf import PdfReader

from .models import DocumentFragment, SourceDocument, utc_now
from .utils import sentence_boundaries


class PDFSourceError(ValueError):
    """Safe diagnostic code for the API and parser report."""


class PageOCR:
    """Share results between report ranking and extraction, within one PDF."""

    def __init__(self, content, limit=20):
        self.content = content
        self.limit = limit
        self.texts = {}
        self.errors = {}
        self.deadline = None

    def read(self, number, page, text):
        if text.strip() and not re.fullmatch(r"\s*\d{1,4}\s*", text):
            return text
        if number in self.texts:
            return self.texts[number] or text
        if number in self.errors or page.get("/Contents") is None:
            return text
        if os.getenv("PARSER_OCR", "1").lower() in {"0", "false", "no", "off"}:
            return text
        if self.deadline is None:
            self.deadline = time.monotonic() + 120
        remaining = self.deadline - time.monotonic()
        if len(self.texts) + len(self.errors) >= self.limit or remaining <= 0:
            self.errors[number] = "pdf_ocr_limit_exceeded"
            return text
        try:
            result = subprocess.run(
                [sys.executable, str(Path(__file__).with_name("ocr_worker.py")), str(number)],
                input=self.content, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=min(20, remaining), check=False,
                env={**os.environ, "OMP_THREAD_LIMIT": "1"},
            )
            if result.returncode:
                self.errors[number] = "pdf_ocr_languages_missing" if result.returncode == 2 else "pdf_ocr_failed"
            else:
                self.texts[number] = result.stdout.decode("utf-8").strip()
        except subprocess.TimeoutExpired:
            self.errors[number] = "pdf_ocr_timeout"
        except (OSError, UnicodeError):
            self.errors[number] = "pdf_ocr_failed"
        return self.texts.get(number) or text


def semantic_spans(text):
    for paragraph in re.finditer(r"\S[\s\S]*?(?=\n[ \t]*\n|\Z)", text):
        value = paragraph.group()
        boundaries = [paragraph.start()]
        # Сокращения (г., им., т.е.) и инициалы не являются границей предложения.
        boundaries.extend(paragraph.start() + start for start in sentence_boundaries(value))
        boundaries.extend(paragraph.start() + match.end() for match in re.finditer(
            r"\n[ \t]*(?=[•–−]\s)", value))
        boundaries.append(paragraph.end())
        boundaries = sorted(set(boundaries))
        yield from zip(boundaries, boundaries[1:])


def pdf_document(content, *, url, pages=None, retrieved_at=None, max_chars=120000,
                 max_bytes=5_000_000, max_pages=300, max_selected_pages=20, ocr=None):
    if len(content) > max_bytes:
        raise PDFSourceError("pdf_file_too_large")
    if not content.startswith(b"%PDF-"):
        raise PDFSourceError("invalid_pdf_signature")
    try:
        reader = PdfReader(io.BytesIO(content))
        if reader.is_encrypted:
            raise PDFSourceError("encrypted_pdf_not_supported")
        count = len(reader.pages)
        if count > max_pages:
            raise PDFSourceError("pdf_page_limit_exceeded")
        selected = sorted(set(pages if pages is not None else range(1, min(count, max_selected_pages) + 1)))
        if not selected or len(selected) > max_selected_pages or any(
            isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= count for number in selected
        ):
            raise PDFSourceError("invalid_pdf_page_selection")
        ocr = ocr or PageOCR(content)
        parts, fragments, offset, blank_pages = [], [], 0, []
        for number in selected:
            page = reader.pages[number - 1]
            stream = page.get_contents()
            if stream is not None and len(stream.get_data()) > 5_000_000:
                raise PDFSourceError("pdf_page_content_too_large")
            text = (page.extract_text(extraction_mode="layout", layout_mode_strip_rotated=False) or "").strip()
            text = ocr.read(number, page, text)
            if not text:
                blank_pages.append(number)
                continue
            if offset + len(text) + (2 if parts else 0) > max_chars:
                raise PDFSourceError("pdf_text_limit_exceeded_select_fewer_pages")
            if parts:
                offset += 2
            base = offset
            parts.append(text)
            # Retain line alignment inside tables and original extracted offsets.
            for start, end in semantic_spans(text):
                while start < end:
                    stop = min(end, start + 1800)
                    if stop < end:
                        split = text.rfind("\n", start, stop)
                        stop = split if split > start else stop
                    trimmed_end = stop
                    while trimmed_end > start and text[trimmed_end - 1].isspace():
                        trimmed_end -= 1
                    if trimmed_end > start:
                        fragments.append(DocumentFragment(fragment_id=f"p{number:04d}_f{len(fragments) + 1:04d}",
                            start=base + start, end=base + trimmed_end, page_number=number))
                    start = stop
                    while start < end and text[start].isspace():
                        start += 1
            offset = base + len(text)
        if not parts:
            if ocr.errors:
                raise PDFSourceError(next(iter(ocr.errors.values())))
            raise PDFSourceError("pdf_text_not_found_ocr_required")
        text = "\n\n".join(parts)
        digest = hashlib.sha256(content).hexdigest()
        identity = url + "|" + ",".join(map(str, selected))
        return SourceDocument(source_id="pdf_" + hashlib.sha256(identity.encode()).hexdigest()[:24],
            url=url, title=(str(reader.metadata.title) if reader.metadata and reader.metadata.title else "Отчёт учреждения (PDF)"),
            section="about", category="organization", content_type="application/pdf", text=text,
            retrieved_at=retrieved_at or utc_now(), text_hash=hashlib.sha256(text.encode()).hexdigest(),
            file_sha256=digest, fragments=fragments, metadata={
                "pdf_page_count": str(count), "pdf_selected_pages": ",".join(map(str, selected)),
                "partial_pdf": str(len(selected) < count).lower(),
                "pdf_pages_without_text": ",".join(map(str, blank_pages)),
                "pdf_ocr_pages": ",".join(str(n) for n in selected if ocr.texts.get(n)),
                "pdf_ocr_errors": ",".join(f"{n}:{code}" for n, code in ocr.errors.items()),
                "pdf_layout_review_required": "true",
            })
    except PDFSourceError:
        raise
    except Exception as exc:
        # Corrupt PDFs raise different exceptions across parser versions.
        raise PDFSourceError("pdf_text_extraction_failed") from exc
