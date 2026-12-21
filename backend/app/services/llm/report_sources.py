"""Choose substantive pages in official reports while retaining page-level evidence."""

import io
import json
import re
from urllib.parse import urlsplit

from pypdf import PdfReader
from parser.pdf_source import PDFSourceError, PageOCR, pdf_document
from parser.utils import is_same_domain

from .models import FactField, MetricContext
from .official_sources import disclosure_name_matches, institutional_candidate
from .evidence import literal_value_in_text


COUNT_TOPIC = re.compile(
    r"общая\s+численность|общий\s+контингент|численность\s+(?:студент\w*|обучающ\w*)|"
    r"контингент\s+обучающ\w*|численность\s+педагогическ\w*|профессорско-преподавательск\w*\s+состав",
    re.I,
)
PROFILE_TOPIC = re.compile(r"специализир\w*|отраслев\w*\s+профил|мисси\w*|"
                           r"профиль\s+(?:вуза|университета|колледжа)|направлени\w*\s+подготовки|"
                           r"подготовк\w*\s+(?:кадров|специалистов)|готовит\s+специалистов|"
                           r"структур\w*\s+университета", re.I)
PROJECT_TOPIC = re.compile(r"национальн\w*\s+проект|стратегическ\w*\s+проект|"
                           r"проект\w*\s+(?:реализу\w*|совместно)|реализаци\w*\s+проект|"
                           r"исследовательск\w*\s+проект|консорциум\w*|приоритет[- ]?2030|"
                           r"тема\s+фундаментальн\w*\s+научн\w*", re.I)
DATED_ENROLLMENT_STATEMENT = re.compile(
    r"\b(?:общий\s+контингент|общая\s+численность)\s+(?:обучающихся|студентов)\s+"
    r"(?P<owner>[^,;:\d]{2,160}?)\s+в\s+(?P<period>20\d{2}/20\d{2}\s+учебном\s+году)\s+"
    r"(?P<scope>по\s+[^,;:]{5,160}?)\s+(?P<coverage>(?:с\s+уч[её]том|без\s+уч[её]та)\s+филиалов)\s+"
    r"составил[аи]?\s+(?P<value>\d{1,3}(?:\s\d{3})+|\d+)\s+(?P<unit>чел\.|человек)(?!\w)",
    re.I,
)


def report_page_groups(texts):
    """Rank actual page text, rather than assuming statistics occur on early pages."""
    groups = {"identity": [], "profile": [], "metrics": [], "projects": []}
    for number, text in texts.items():
        flat = " ".join(text.split())
        if not flat or ("оглавление" in flat[:100].casefold() and len(flat) < 4500):
            continue
        if number <= 5 and re.search(r"полное\s+наименование|(?:отч[её]т|о\s+т\s+ч\s+[её]\s+т)\s+о\s+(?:результатах\s+)?самообследовани", flat, re.I):
            groups["identity"].append((4, number))
        profile = len(PROFILE_TOPIC.findall(flat))
        if profile:
            groups["profile"].append((min(profile, 6) + (12 if number <= 15 else 0), number))
        count = len(COUNT_TOPIC.findall(flat))
        if count and re.search(r"\d", flat):
            score = min(count, 5)
            score += 12 if re.search(r"общая\s+численность\s+(?:студент\w*|обучающ\w*)", flat, re.I) else 0
            score += 18 if re.search(r"(?:контингент|численност\w*)\s+(?:обучающ\w*|студент\w*).{0,240}"
                                     r"(?:составля\w*|равня\w*)\s+\d[\d\s]*\s*(?:чел\.|человек)", flat, re.I) else 0
            score += 10 if re.search(r"\bитого\b|\bвсего\b", flat, re.I) else 0
            score += 6 if re.search(r"по\s+данным\s+на|по\s+состоянию\s+на|\b\d{2}\.\d{2}\.20\d{2}\b", flat, re.I) else 0
            score -= 5 if re.search(r"планируем\w*\s+результат|привед[её]нн\w*\s+численност|значение\s+показателя\s*\(план\)", flat, re.I) else 0
            groups["metrics"].append((score, number))
        projects = len(PROJECT_TOPIC.findall(flat))
        if projects:
            groups["projects"].append((min(projects, 8), number))
    limits = {"identity": 2, "profile": 3, "metrics": 5, "projects": 3}
    result = {kind: [number for _, number in sorted(items, key=lambda x: (-x[0], x[1]))[:limits[kind]]]
              for kind, items in groups.items()}
    if not result["identity"]:
        result["identity"] = [number for number, text in texts.items() if text.strip()][:2]
    return result


def official_report_document(client, url, website, *, max_chars, max_bytes):
    if not is_same_domain(url, website) or urlsplit(url).scheme not in {"http", "https"}:
        raise PDFSourceError("pdf_source_must_belong_to_official_domain")
    response = client.get(url)
    if response is None:
        raise PDFSourceError("pdf_file_too_large" if getattr(client, "last_error_code", "") == "response_too_large"
                             else "pdf_download_failed")
    if not is_same_domain(response.final_url or url, website):
        raise PDFSourceError("pdf_redirect_must_belong_to_official_domain")
    content = response.content
    if len(content) > max_bytes:
        raise PDFSourceError("pdf_file_too_large")
    if not content.startswith(b"%PDF-"):
        raise PDFSourceError("invalid_pdf_signature")
    try:
        reader = PdfReader(io.BytesIO(content))
        if reader.is_encrypted:
            raise PDFSourceError("encrypted_pdf_not_supported")
        if len(reader.pages) > 300:
            raise PDFSourceError("pdf_page_limit_exceeded")
        texts = {}
        ocr = PageOCR(content)
        for number, page in enumerate(reader.pages, 1):
            stream = page.get_contents()
            if stream is not None and len(stream.get_data()) > 5_000_000:
                continue
            texts[number] = ocr.read(number, page, page.extract_text() or "")
    except PDFSourceError:
        raise
    except Exception as exc:
        raise PDFSourceError("pdf_text_extraction_failed") from exc
    groups = report_page_groups(texts)
    # Interleave the topics, keeping the title/identity and strongest metrics.
    ordered = list(dict.fromkeys(groups["identity"] + groups["metrics"] + groups["profile"] + groups["projects"]))
    if not ordered:
        if ocr.errors:
            raise PDFSourceError(next(iter(ocr.errors.values())))
        raise PDFSourceError("pdf_text_not_found_ocr_required")
    selected = []
    estimated_chars = 0
    for page in ordered:
        length = len(texts[page])
        if estimated_chars + length < max_chars * 0.75:
            selected.append(page)
            estimated_chars += length
    while selected:
        try:
            document = pdf_document(content, url=response.final_url or url, pages=selected,
                                    max_chars=max_chars, max_bytes=max_bytes, ocr=ocr)
            document.metadata["report_page_groups"] = json.dumps(
                {kind: [number for number in pages if number in selected] for kind, pages in groups.items()},
                ensure_ascii=False)
            return document
        except PDFSourceError as exc:
            if str(exc) != "pdf_text_limit_exceeded_select_fewer_pages" or len(selected) == 1:
                raise
            selected.pop()
    raise PDFSourceError("pdf_text_limit_exceeded_select_fewer_pages")


def official_student_totals(documents, institution, existing):
    """Project explicitly dated and scoped enrollment totals from the report."""
    for document in documents:
        if not document.file_sha256:
            continue
        by_id = {fragment.fragment_id: fragment for fragment in document.fragments}
        for fragment in document.fragments:
            quote = document.text[fragment.start:fragment.end]
            match = DATED_ENROLLMENT_STATEMENT.search(" ".join(quote.split()))
            anchor = by_id.get(fragment.institution_anchor_id)
            if not match or not anchor:
                continue
            anchor_text = document.text[anchor.start:anchor.end]
            owner = match["owner"].strip()
            if not disclosure_name_matches(institution.name, anchor_text):
                continue
            if not (disclosure_name_matches(institution.name, owner) or (
                    re.search(r"сокращ[её]нн\w*\s+наименовани\w*", anchor_text, re.I)
                    and literal_value_in_text(owner, anchor_text))):
                continue
            value = match["value"]
            metric = MetricContext(period=match["period"], scope=match["scope"],
                                   unit=match["unit"], coverage=match["coverage"])
            if not literal_value_in_text(value, quote) or any(
                    f.field == FactField.STUDENTS and f.value == value and f.metric_context == metric
                    and f.validation_status == "passed" and not f.issues for f in existing):
                continue
            yield institutional_candidate(document, institution, FactField.STUDENTS, value,
                                          [fragment, anchor], metric_context=metric)
        for index, header in enumerate(document.fragments[:-1]):
            text = document.text[header.start:header.end]
            flat = " ".join(text.split())
            period = re.search(r"(?:по\s+данным\s+на|по\s+состоянию\s+на)\s+(\d{1,2}\.\d{1,2}\.20\d{2}\s*(?:г\.)?)", flat, re.I)
            unit = re.search(r"количество\s+(обучающихся|студентов)", flat, re.I)
            forms = re.findall(r"\b(?:очно\s*[-–]\s*заочная|заочная|очная)\s+форма\b", flat, re.I)
            if not (period and unit and re.search(r"численност\w*\s+обучающ\w*|численност\w*\s+студент\w*", flat, re.I)
                    and re.search(r"(?im)\bвсего[ \t]*$", text)
                    and re.search(r"формам\s+обучения", flat, re.I) and forms
                    and not re.search(r"\bплан\b|\bпрогноз\b", flat, re.I)):
                continue
            preceding = document.fragments[max(0, index - 2):index]
            scope = next((f for f in reversed(preceding) if f.page_number == header.page_number
                          and re.search(r"общая\s+численность\s+(?:студентов|обучающихся)", document.text[f.start:f.end], re.I)
                          and re.search(r"\bв\s+целом\b", document.text[f.start:f.end], re.I)), None)
            if not scope:
                continue
            anchor = by_id.get(header.institution_anchor_id)
            if not anchor or not disclosure_name_matches(institution.name, document.text[anchor.start:anchor.end]):
                continue
            for body in document.fragments[index + 1:index + 4]:
                if body.page_number != header.page_number or body.institution_anchor_id != anchor.fragment_id:
                    break
                body_text = document.text[body.start:body.end]
                total = re.search(r"(?im)^[ \t]*(?:итого|всего)[ \t]{2,}(?:\d+[ \t]{2,}){%d}(\d+)[ \t]*$" % len(forms), body_text)
                if not total:
                    continue
                value = total[1]
                scope_text = " ".join(document.text[scope.start:scope.end].split())
                metric = MetricContext(period=period[1].strip(), scope=scope_text,
                                       unit=unit[1], coverage="в целом")
                if any(f.field == FactField.STUDENTS and f.value == value and f.metric_context == metric
                       and f.validation_status == "passed" and not f.issues for f in existing):
                    break
                if not literal_value_in_text(value, body_text):
                    continue
                yield institutional_candidate(document, institution, FactField.STUDENTS, value,
                                              [body, header, scope, anchor], metric_context=metric)
                break
