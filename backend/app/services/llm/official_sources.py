"""Supplement the LLM input with explicit institutional disclosure pages."""

from html import escape
import re
from urllib.parse import unquote, urljoin, urlsplit
from uuid import uuid4

from bs4 import BeautifulSoup
from parser.cleaner import HTMLCleaner
from parser.institution_context import mark_institution_context
from parser.specialties import dedupe_specialties, parse_specialties
from parser.utils import canonical_url, is_same_domain

from .evidence import literal_value_in_text
from .institution_names import institution_name_in_request
from .models import EntitySubject, Evidence, Fact, FactField


PROGRAM_TITLE = re.compile(r"^(?P<code>\d{2}\.\d{2}\.\d{2})\.?\s+(?P<name>\S.*)$")
PROGRAM_CODE = re.compile(r"(?<![\d.])\d{2}\.\d{2}\.\d{2}(?![\d.])")
SELF_STUDY = re.compile(r"(?:отч[её]т\w*\s+(?:о\s+)?(?:результатах\s+)?самообследовани\w*|самообследовани\w*\s+за\s+20\d{2})", re.I)
BRANCH_REPORT = re.compile(r"\b(?:филиал\w*|представительств\w*)\b", re.I)
PROGRAM_LIMIT = 12
BASIC_FIELDS = {"regDate": FactField.FOUNDED, "address": FactField.LOCATION, "type": FactField.TYPE}
DISCLOSURE_ROW_LABELS = {
    "full_name": re.compile(r"полное наименование образовательной организации", re.I),
    "short_name": re.compile(r"сокращ[её]нное наименование образовательной организации(?: \(при наличии\))?", re.I),
    "regDate": re.compile(r"дата создания образовательной организации", re.I),
    "address": re.compile(r"адрес (?:местонахождения|места нахождения) образовательной организации", re.I),
}

# Legal qualifiers may be absent from an employee's informal institution name.
# Match all other words in order against the explicitly disclosed full name.
LEGAL_QUALIFIERS = re.compile(r"\b(?:государственн\w*|федеральн\w*|муниципальн\w*)\b", re.I)


def disclosure_name_matches(name, full_name):
    if institution_name_in_request(name, full_name):
        return True
    reduced = LEGAL_QUALIFIERS.sub(" ", full_name)
    return len(re.findall(r"[А-Яа-яЁёA-Za-z]+", name)) >= 3 and institution_name_in_request(name, reduced)


def mark_official_institution_context(document, name):
    """Find a literal institutional identifier in a disclosure/profile/report."""
    if document.section not in {"about", "organization"}:
        return False
    candidates = []
    for fragment in document.fragments:
        text = document.text[fragment.start:fragment.end]
        if (len(text) <= 1500 and disclosure_name_matches(name, text)
                and not re.search(r"cookie|персональн\w*\s+данн|сервис\s+веб-аналитик|"
                                  r"передачи\s+данн", text, re.I)):
            candidates.append(fragment)
    if not candidates:
        return False
    anchor = next((f for f in candidates if re.search(r"полное\s+наименование|отч[её]т\s+о\s+самообследовани",
                                                      document.text[f.start:f.end], re.I)), candidates[0])
    for fragment in document.fragments:
        fragment.institution_anchor_id = anchor.fragment_id
    return True


def enrich_official_catalog(card, website):
    """Parse the standard catalog already fetched as a reference document."""
    entries = list(card.specialties)
    for document in card.documents:
        if (urlsplit(document.url).path.rstrip("/") == "/sveden/education"
                and is_same_domain(document.url, website) and document.main_html):
            entries.extend(parse_specialties(document.main_html, document.url))
    card.specialties = dedupe_specialties(entries)


def official_self_study_url(client, website):
    response = client.get(urljoin(website, "/sveden/document/"))
    if response is None or not is_same_domain(response.final_url, website):
        return None
    soup = BeautifulSoup(response.text, "html.parser")
    reports = []
    for link in soup.select("a[href]"):
        url = urljoin(response.final_url, link["href"].replace("\\", "/"))
        if urlsplit(url).scheme not in {"http", "https"} or not is_same_domain(url, website):
            continue
        if not urlsplit(url).path.lower().endswith(".pdf"):
            continue
        labels = [link.get_text(" ", strip=True), link.get("title", ""),
                  unquote(urlsplit(url).path.rsplit("/", 1)[-1]).replace("_", " ")]
        labels.extend(node.get("title", "") for node in link.select("[title]"))
        # Disclosure tables frequently put the report title in a sibling cell
        # and represent the link as a PDF icon. Only inspect a container with
        # exactly one PDF so neighbouring reports cannot supply its title/year.
        for parent in list(link.parents)[:3]:
            links = {urljoin(response.final_url, a["href"].replace("\\", "/"))
                     for a in parent.select("a[href]")
                     if urlsplit(a["href"]).path.lower().endswith(".pdf")}
            if len(links) != 1:
                break
            label = parent.get_text(" ", strip=True)
            if len(label) <= 500:
                labels.append(label)
            if SELF_STUDY.search(label):
                break
        label = " ".join(labels)
        if not SELF_STUDY.search(label) or BRANCH_REPORT.search(label) or re.search(r"\bпроект\s+отч[её]та\b", label, re.I):
            continue
        year = re.search(r"\bза\s+(20\d{2})", label, re.I) or re.search(r"\b(20\d{2})\b", label)
        reports.append((int(year[1]) if year else 0, url))
    return max(reports, key=lambda item: item[0])[1] if reports else None


def official_leadership_document(client, website, documents, *, max_chars):
    if any(urlsplit(doc.url).path.startswith("/sveden/managers") for doc in documents):
        return None
    response = client.get(urljoin(website, "/sveden/managers/"))
    if response is None or not is_same_domain(response.final_url, website):
        return None
    document = HTMLCleaner(max_chars=max_chars).to_document(response.text, url=response.final_url,
                                                           section="leadership")
    document.url = urljoin(response.final_url, document.url)
    if not is_same_domain(document.url, website):
        return None
    return document if any(f.contact_hints or f.leadership_position for f in document.fragments) else None


def official_reference_document(client, url, website, name, *, max_chars, profile_page=False):
    if not is_same_domain(url, website):
        return None
    response = client.get(url)
    if response is None or not is_same_domain(response.final_url, website):
        return None
    cleaner = HTMLCleaner(max_chars=max_chars)
    document = cleaner.to_document(response.text, url=response.final_url, section="about")
    # The query can select a program even when the site declares a generic canonical URL.
    document.url = (response.final_url if urlsplit(response.final_url).query else
                    urljoin(response.final_url, document.url))
    if not is_same_domain(document.url, website):
        return None
    soup = BeautifulSoup(response.text, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    has_anchor = mark_institution_context(document, name)
    program = PROGRAM_TITLE.fullmatch(title.partition("|")[0].strip())
    basics = {}
    if re.match(r"^/sveden/common(?:/|$)", urlsplit(response.final_url).path, re.I):
        owner = soup.select_one('[itemprop~="fullName"]')
        full_name = owner.get_text(" ", strip=True) if owner else ""
        source_lines = [full_name] if disclosure_name_matches(name, full_name) else []
        if source_lines:
            for key in ("regDate", "address"):
                node = soup.select_one(f'[itemprop~="{key}"]')
                if node is None:
                    continue
                value = node.get_text(" ", strip=True)
                if not value or len(value) > 400 or (key == "regDate" and not re.search(r"\b\d{4}\b", value)):
                    continue
                block = node.parent.get_text(" ", strip=True)
                source_lines.append(block if len(block) <= 500 else value)
                basics[key] = value
            kind = re.search(r"\b(?:образовательное учреждение|образовательная организация)\s+высшего образования\b",
                             full_name, re.I)
            if kind:
                basics["type"] = kind[0]
    elif literal_value_in_text(name, title) and (program or not has_anchor):
        source_lines = [title]
    elif urlsplit(response.final_url).path.startswith("/sveden/education/"):
        source_lines = disclosure_program_lines(soup, name)
        program = PROGRAM_TITLE.fullmatch(source_lines[-1]) if source_lines else None
    else:
        source_lines = []
    if profile_page and not source_lines:
        # A profile page may have a generic heading ("О вузе") and publish its
        # full institution name in the footer. Preserve that literal identifier.
        for footer in soup.select("footer, [role=contentinfo], [itemprop~=fullName]"):
            text = footer.get_text(" ", strip=True)
            candidates = re.findall(r"«([^»]+)»", text) + [text]
            owner = next((value for value in candidates if len(value) <= 500
                          and disclosure_name_matches(name, value)), None)
            if owner:
                source_lines = [owner]
                break
    if not source_lines:
        if profile_page:
            mark_official_institution_context(document, name)
        return document
    prefix = "".join(f"<p>{escape(line)}</p>" for line in source_lines)
    html = f'<div id="vuz-reference">{prefix}{document.main_html}</div>'
    published_at = document.published_at
    document = HTMLCleaner(content_selectors=("#vuz-reference",), max_chars=max_chars).to_document(
        html, url=document.url, section="about",
    )
    document.published_at = published_at
    # The full disclosed name is itself part of the frozen page text.
    if profile_page:
        mark_official_institution_context(document, name)
    else:
        mark_institution_context(document, source_lines[0] if basics else name)
    for key, value in basics.items():
        fragment = next((f for f in document.fragments if f.institution_anchor_id
                         and literal_value_in_text(value, document.text[f.start:f.end])), None)
        if fragment:
            document.metadata[f"basic_{key}_fragment"] = fragment.fragment_id
            document.metadata[f"basic_{key}_value"] = value
    if program:
        for fragment in document.fragments:
            if fragment.institution_anchor_id and literal_value_in_text(
                program[0], document.text[fragment.start:fragment.end],
            ):
                document.metadata["program_title_fragment"] = fragment.fragment_id
                break
    return document


def institutional_candidate(document, institution, field, value, proofs, *, metric_context=None):
    return Fact(
        fact_id=f"fact_{uuid4().hex}", institution_id=institution.id,
        subject=EntitySubject(entity_id=institution.id, entity_kind="institution", entity_name=institution.name),
        field=field, value=value, origin="parser_projection", metric_context=metric_context,
        evidence=[Evidence(
            source_id=document.source_id, url=document.url, quote=document.text[proof.start:proof.end],
            retrieved_at=document.retrieved_at, published_at=document.published_at,
            content_sha256=document.text_hash, chunk_id=f"parser:{proof.fragment_id}",
            fragment_id=proof.fragment_id, start_offset=proof.start, end_offset=proof.end,
            page_number=proof.page_number, file_sha256=document.file_sha256,
        ) for proof in proofs], validation_status="passed", verification_status="pending",
    )


def disclosure_table_basics(document, name):
    """Use explicit rows of the standard disclosure page, including its published aliases."""
    if urlsplit(document.url).path.rstrip("/") != "/sveden/common":
        return {}
    rows = {key: {} for key in DISCLOSURE_ROW_LABELS}
    for fragment in document.fragments:
        label, separator, value = document.text[fragment.start:fragment.end].partition(" | ")
        if not separator or not value.strip() or " | " in value:
            continue
        for key, pattern in DISCLOSURE_ROW_LABELS.items():
            if pattern.fullmatch(" ".join(label.split())):
                rows[key][value.strip()] = fragment
                break
    if len(rows["full_name"]) != 1:
        return {}
    full_name, full_name_fragment = next(iter(rows["full_name"].items()))
    anchor = full_name_fragment if disclosure_name_matches(name, full_name) else None
    if anchor is None and len(rows["short_name"]) == 1:
        short_names, short_name_fragment = next(iter(rows["short_name"].items()))
        if disclosure_name_matches(name, short_names):
            anchor = short_name_fragment
    if anchor is None:
        return {}
    basics = {}
    for key in ("regDate", "address"):
        if len(rows[key]) != 1:
            continue
        value, fragment = next(iter(rows[key].items()))
        if len(value) <= 400 and (key != "regDate" or re.search(r"\b\d{4}\b", value)):
            basics[key] = (value, list(dict.fromkeys((fragment.fragment_id, anchor.fragment_id, full_name_fragment.fragment_id))))
    kind = re.search(r"\b(?:образовательное учреждение|образовательная организация)\s+высшего образования\b",
                     full_name, re.I)
    if kind:
        basics["type"] = (kind[0], list(dict.fromkeys((full_name_fragment.fragment_id, anchor.fragment_id))))
    return basics


def official_basic_candidates(documents, institution, existing):
    for document in documents:
        fragments = {f.fragment_id: f for f in document.fragments}
        table_basics = disclosure_table_basics(document, institution.name)
        for key, field in BASIC_FIELDS.items():
            fragment = fragments.get(document.metadata.get(f"basic_{key}_fragment"))
            value = document.metadata.get(f"basic_{key}_value")
            anchor = fragments.get(fragment.institution_anchor_id) if fragment else None
            if (fragment and value and literal_value_in_text(value, document.text[fragment.start:fragment.end])
                    and anchor and disclosure_name_matches(institution.name, document.text[anchor.start:anchor.end])):
                proofs = [fragment] if fragment == anchor else [fragment, anchor]
            elif key in table_basics:
                value, proof_ids = table_basics[key]
                proofs = [fragments[fragment_id] for fragment_id in proof_ids]
            else:
                continue
            if any(f.field == field and f.validation_status == "passed" and not f.issues
                   and literal_value_in_text(value, f.value) for f in existing):
                continue
            yield institutional_candidate(document, institution, field, value, proofs)


def official_profile_candidates(documents, institution, existing):
    """Retain an explicit, substantive mission/profile statement on a verified reference source."""
    for document in documents:
        if not (document.metadata.get("report_page_groups") or document.metadata.get("dossier_topic") == "profile"):
            continue
        by_id = {f.fragment_id: f for f in document.fragments}
        for fragment in document.fragments:
            quote = document.text[fragment.start:fragment.end]
            flat = " ".join(quote.split())
            statement = re.match(r"^(?:миссия|профиль)\s+(?P<owner>[^:–—]{1,100}?)\s*[–—:]\s*(?P<body>.{50,})$", flat, re.I)
            anchor = by_id.get(fragment.institution_anchor_id)
            if not statement or not anchor or not disclosure_name_matches(institution.name, document.text[anchor.start:anchor.end]):
                continue
            owner = statement["owner"].strip()
            proofs = [fragment, anchor] if fragment != anchor else [fragment]
            if owner.casefold() not in {"университета", "вуза", "института", "колледжа", "техникума", "академии", "учреждения"} and not disclosure_name_matches(institution.name, owner):
                # Abbreviations must be explicitly published as this institution's short name.
                abbreviation = next((f for f in document.fragments if f.institution_anchor_id == anchor.fragment_id
                                     and re.search(r"сокращ[её]нн\w*\s+наименовани\w*|аббревиатур\w*", document.text[f.start:f.end], re.I)
                                     and literal_value_in_text(owner, document.text[f.start:f.end])), None)
                if abbreviation is None:
                    continue
                if abbreviation not in proofs:
                    proofs.append(abbreviation)
            if any(f.field == FactField.PROFILE and f.validation_status == "passed" and not f.issues
                   and literal_value_in_text(quote, f.value) for f in existing):
                continue
            yield institutional_candidate(document, institution, FactField.PROFILE, quote, proofs)
            break


def official_catalog_candidates(card, institution, existing, fields):
    """Use only parser entries that can be tied to one published row on the official site."""
    website = card.university.url
    if not website or not fields.intersection({FactField.EDUCATION_AREAS, FactField.EDUCATION_LEVELS}):
        return
    entries = {}
    for program in card.specialties:
        if PROGRAM_CODE.fullmatch(program.code) and program.name and is_same_domain(program.source_url, website):
            entries.setdefault(canonical_url(program.source_url), {}).setdefault(program.code, []).append(program)
    selected = []
    codes = set()
    levels = {f.value.casefold() for f in existing if f.field == FactField.EDUCATION_LEVELS
              and f.validation_status == "passed" and not f.issues}
    for document in card.documents:
        catalog = entries.get(canonical_url(document.url))
        if not catalog or (document.section != "programs" and not urlsplit(document.url).path.startswith("/sveden/education")):
            continue
        for fragment in document.fragments:
            if fragment.end - fragment.start > 600:
                continue
            quote = document.text[fragment.start:fragment.end]
            row_codes = set(PROGRAM_CODE.findall(quote))
            if len(row_codes) != 1:
                continue
            code = next(iter(row_codes))
            for program in catalog.get(code, ()):
                if not literal_value_in_text(program.name, quote):
                    continue
                value = f"{code} {program.name}"
                if code not in codes:
                    selected.append((value, document, fragment))
                    codes.add(code)
                level = program.level.strip()
                if FactField.EDUCATION_LEVELS in fields and level and level.casefold() not in levels and literal_value_in_text(level, quote):
                    levels.add(level.casefold())
                    yield institutional_candidate(document, institution, FactField.EDUCATION_LEVELS, level, [fragment])
                break
    if FactField.EDUCATION_AREAS not in fields:
        return
    group_counts = {}
    for value, document, fragment in sorted(selected, key=lambda item: item[0]):
        group = value.partition(".")[0]
        group_counts.setdefault(group, []).append((value, document, fragment))
    # Cover different fields of study first so a large catalog does not dominate review.
    ordered = sorted((pair for group in group_counts.values() for pair in enumerate(group)), key=lambda pair: pair[0])
    for _, (value, document, fragment) in ordered[:PROGRAM_LIMIT]:
        if not any(f.field == FactField.EDUCATION_AREAS and f.validation_status == "passed" and not f.issues
                   and literal_value_in_text(value, f.value) for f in existing):
            yield institutional_candidate(document, institution, FactField.EDUCATION_AREAS, value, [fragment])


def disclosure_program_lines(soup, institution_name):
    code = soup.select_one('[itemprop~="eduCode"]')
    program_name = soup.select_one('[itemprop~="eduName"]')
    if code is None or program_name is None:
        return []
    code_text = code.get_text(" ", strip=True)
    name_text = program_name.get_text(" ", strip=True)
    for node in soup.select("h1, h2, h3, h4, h5, h6"):
        heading = node.get_text(" ", strip=True)
        program = PROGRAM_TITLE.fullmatch(heading)
        if not program or program["code"] != code_text or not literal_value_in_text(name_text, program["name"]):
            continue
        for footer in soup.select("footer p, [role=contentinfo] p, p.text-center"):
            line = footer.get_text(" ", strip=True)
            if line.startswith("©") and literal_value_in_text(institution_name, line):
                publisher = re.sub(r"^©\s*(?:\d{4}\s*[,–-]?\s*)?", "", line)
                return [publisher, heading]
        break
    return []


def official_program_candidates(documents, institution, existing):
    for document in documents:
        selected = document.metadata.get("program_title_fragment")
        if not selected:
            continue
        fragments = {fragment.fragment_id: fragment for fragment in document.fragments}
        fragment = fragments.get(selected)
        anchor = fragments.get(fragment.institution_anchor_id) if fragment else None
        if anchor is None:
            continue
        quote = document.text[fragment.start:fragment.end]
        program = PROGRAM_TITLE.fullmatch(quote.partition("|")[0].strip())
        if not program or not literal_value_in_text(institution.name, document.text[anchor.start:anchor.end]):
            continue
        if any(fact.field == FactField.EDUCATION_AREAS and fact.validation_status == "passed" and not fact.issues
               and any(proof.url == document.url for proof in fact.evidence)
               and literal_value_in_text(program["name"], fact.value) for fact in existing):
            continue
        yield institutional_candidate(document, institution, FactField.EDUCATION_AREAS, program[0],
                                      [fragment] if fragment == anchor else [fragment, anchor])
