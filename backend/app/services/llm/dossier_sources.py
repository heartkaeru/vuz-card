"""Bounded enrichment of official sources for a meeting dossier."""

import logging
import re
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from parser.biography import split_biography_sentences
from parser.cleaner import HTMLCleaner
from parser.models import BiographySubject
from parser.news_search import NewsSearch
from parser.public_http import public_url
from parser.stealth import StealthFetcher
from parser.utils import canonical_url, find_person_names, is_same_domain

from .names import biography_name_in_quote
from .official_sources import official_reference_document

LOGGER = logging.getLogger(__name__)
PROFILE_LABEL = re.compile(r"^(?:об?\s+(?:университете|институте|колледже|техникуме|академии|вузе|нас)|"
                           r"университет|колледж|институт|академия|about(?: us)?)$", re.I)
PROFILE_PATH = re.compile(r"(?:^|/)(?:ob-universitete|o-kolledzhe|ob-institute|o-tekhnikume|about(?:-us)?|"
                          r"ob-akademii|o-vuze)(?:/|$)", re.I)
PROJECT_LABEL = re.compile(r"программ\w*\s+и\s+проект\w*|национальн\w*\s+проект|"
                           r"научн\w*\s+проект|исследовательск\w*\s+проект|"
                           r"стратегическ\w*\s+проект|реализаци\w*\s+проект|консорциум|"
                           r"проекты\s+(?:вуза|университета|колледжа)|приоритет[- ]?2030|"
                           r"^проекты$|^проектная деятельность$|^projects$", re.I)
PROJECT_STRONG = re.compile(r"программ\w*\s+и\s+проект\w*|национальн\w*\s+проект|"
                            r"научн\w*\s+проект|реализаци\w*\s+проект|консорциум|"
                            r"стратегическ\w*\s+проект|приоритет[- ]?2030", re.I)
PROJECT_PATH = re.compile(r"programmy-i-proekty|nacionaln\w*-proekt|national-project|"
                          r"(?:konsorcium|consortium)|prioritet[-_]?2030|/projects(?:/|$)", re.I)
BIO_TOPIC = re.compile(r"биограф|родил[а-яё]*|окончил[а-яё]*|выпускник|начал[а-яё]*\s+карьер|"
                       r"работал[а-яё]*|возглавлял[а-яё]*|защитил[а-яё]*\s+(?:диссертаци|кандидатск)|"
                       r"кандидат\s+\w+\s+наук|доктор\s+\w+\s+наук|"
                       r"награжд[её]н[а-яё]*|заслужен[а-яё]*|уч[её]н\w*\s+степен|"
                       r"\bдоцент\b|\bпрофессор\b|\bс\s+(?:19|20)\d{2}\s+года\b", re.I)
HEAD_ROLE = re.compile(r"^(?:(?:и\.\s*о\.|врио|(?:временно\s+)?исполняющ(?:ий|ая) обязанности)\s+)?"
                       r"(?:ректор|директор)[а]?(?:\s+(?:университета|института|колледжа|техникума|академии|вуза))?$", re.I)
DEPUTY_ROLE = re.compile(r"^(?:первый\s+)?проректор\b|^заместитель\s+директора\b", re.I)
NON_CONTENT = re.compile(r"\.(?:pdf|docx?|xlsx?|pptx?|zip|png|jpe?g)$", re.I)
NAVIGATION = re.compile(r"персональн\w* данн|cookie|политик\w* конфиденциальност|"
                        r"согласи\w* на обработку|подробные условия", re.I)


def source_url(href, base, website):
    try:
        url = canonical_url(href, base)
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in {"https", "http"} or not is_same_domain(url, website) or NON_CONTENT.search(parts.path):
        return None
    # CMS editing/view switches are not content identifiers. Other query
    # parameters (for instance program IDs) must remain intact.
    query = urlencode([(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
                       if key.casefold() not in {"edit", "edit_off"}])
    scheme = "https" if urlsplit(website).scheme == "https" and parts.hostname == urlsplit(website).hostname else parts.scheme
    url = urlunsplit(parts._replace(scheme=scheme, query=query))
    try:
        public_url(url)
    except ValueError:
        return None
    return url


def dossier_links(website, pages, person_name=""):
    """Classify actual links by their labels and paths, without named-university rules."""
    ranked = {"profile": {}, "projects": {}, "biography": {}}
    for base, html in pages:
        if not html:
            continue
        soup = BeautifulSoup(html, "lxml")
        for link in soup.select("a[href]"):
            url = source_url(link["href"], base, website)
            if not url or url.rstrip("/") == website.rstrip("/"):
                continue
            label = " ".join(" ".join([link.get_text(" ", strip=True), link.get("title", ""),
                                      link.get("aria-label", ""), *[img.get("alt", "") for img in link.select("img")]]).split())
            path = unquote(urlsplit(url).path)
            scores = {}
            if PROFILE_LABEL.fullmatch(label) or PROFILE_PATH.search(path):
                scores["profile"] = 20 + 10 * bool(PROFILE_PATH.search(path))
            if PROJECT_LABEL.search(label) or PROJECT_PATH.search(path):
                scores["projects"] = 25 if PROJECT_STRONG.search(label) or PROJECT_PATH.search(path) else 12
            if person_name and biography_name_in_quote(person_name, label):
                scores["biography"] = 30 + 10 * bool(BIO_TOPIC.search(label))
            for kind, score in scores.items():
                ranked[kind][url] = max(score, ranked[kind].get(url, 0))
    return {kind: sorted(urls, key=lambda url: (-urls[url], len(url), url)) for kind, urls in ranked.items()}


def mark_dossier_biography(document, person_name, *, dedicated=False):
    """Attach biographical statements to a complete named source anchor."""
    if dedicated:
        split_biography_sentences(document)
    useful = []
    anchor = None
    continuing = False
    parts = person_name.split()
    short_name = " ".join(parts[1:]) if len(parts) == 3 else ""
    for fragment in document.fragments:
        text = document.text[fragment.start:fragment.end]
        heading = fragment.heading or ""
        if NAVIGATION.search(text):
            anchor = None
            continuing = False
            continue
        if anchor is not None and heading != anchor.heading:
            anchor = None
            continuing = False
        if any(not biography_name_in_quote(person_name, other) for other in find_person_names(text)):
            continuing = False
            continue
        if biography_name_in_quote(person_name, text):
            if text == heading and dedicated:
                anchor = fragment
                continuing = True
            if BIO_TOPIC.search(text):
                fragment.biography_subject = BiographySubject(
                    person_name=person_name, anchor_fragment_id=fragment.fragment_id)
                useful.append(fragment)
        elif anchor is not None and heading == anchor.heading and BIO_TOPIC.search(text) and (
                continuing or short_name and re.search(r"(?<!\w)" + re.escape(short_name) + r"(?!\w)", text, re.I)):
            # Only a dedicated named heading establishes an ongoing biography.
            # A different heading ends this context. Evidence still goes through
            # the ordinary fragment validation before becoming a candidate.
            fragment.biography_subject = BiographySubject(person_name=person_name, anchor_fragment_id=anchor.fragment_id)
            useful.append(fragment)
            continuing = True
        elif anchor is not None and heading != anchor.heading:
            anchor = None
    return bool(useful)


def load_dossier_page(client, url, website, *, section, max_chars):
    response = client.get(url)
    if response is None or not is_same_domain(response.final_url or url, website):
        return None
    document = HTMLCleaner(max_chars=max_chars).to_document(response.text,
                                                           url=response.final_url or url, section=section)
    if not is_same_domain(document.url, website) or len(document.text) < 150:
        return None
    return document


def head_biography_candidates(website, person_name):
    """A bounded public search for a named head, used only when direct links are absent."""
    fetcher = StealthFetcher(timeout=8, enable_playwright=False, public_only=True)
    try:
        host = urlsplit(website).hostname
        query = f"site:{host} {person_name} биография образование карьера"
        hits = NewsSearch(fetcher, timeout=8).web_search(query, engines=("yandex", "bing", "duckduckgo"))
        urls = []
        for hit in hits:
            candidate = source_url(hit.url, website, website)
            if candidate and candidate not in urls:
                urls.append(candidate)
        return urls[:3]
    except Exception:
        LOGGER.warning("Дополнительный поиск биографии не завершён", exc_info=False)
        return []
    finally:
        fetcher.close()


def collect_dossier_sources(client, website, name, card, *, max_chars, cancel_event=None, skip_homepage=False):
    """Follow a few high-value official links; use explicit source content for evidence."""
    def cancelled():
        return cancel_event is not None and cancel_event.is_set()

    head = next((leader for leader in card.leadership if leader.full_name and HEAD_ROLE.fullmatch(leader.position or "")), None)
    person_name = head.full_name if head else ""
    existing = {canonical_url(doc.url).rstrip("/") for doc in card.documents}
    source_ids = {doc.source_id for doc in card.documents}
    pages = [(doc.url, doc.main_html) for doc in card.documents if doc.main_html]
    if cancelled():
        return []
    home = None if skip_homepage else client.get(website)
    if home is not None and is_same_domain(home.final_url or website, website):
        pages.insert(0, (home.final_url or website, home.text))
    candidates = dossier_links(website, pages, person_name)
    result = []
    for kind, limit, section in (("profile", 1, "about"), ("projects", 3, "projects")):
        count = 0
        for url in candidates[kind][:limit + 1]:
            if cancelled() or count >= limit:
                break
            key = canonical_url(url).rstrip("/")
            if key in existing:
                continue
            count += 1
            document = (official_reference_document(client, url, website, name, max_chars=max_chars, profile_page=True)
                        if kind == "profile" else load_dossier_page(client, url, website, section=section, max_chars=max_chars))
            if document is None or document.source_id in source_ids:
                continue
            if person_name and kind == "profile":
                mark_dossier_biography(document, person_name)
            document.metadata["dossier_topic"] = kind
            result.append(document)
            existing.add(canonical_url(document.url).rstrip("/"))
            source_ids.add(document.source_id)

    def biography_document(urls, leader_name):
        for url in urls[:2]:
            key = canonical_url(url).rstrip("/")
            if cancelled() or key in existing:
                continue
            existing.add(key)
            document = load_dossier_page(client, url, website, section="bio", max_chars=max_chars)
            if (document and document.source_id not in source_ids
                    and mark_dossier_biography(document, leader_name, dedicated=True)):
                return document
        return None

    def has_biography(leader_name):
        return any(f.biography_subject and f.biography_subject.person_name == leader_name
                   for doc in card.documents for f in doc.fragments)

    if person_name and not cancelled() and not has_biography(person_name):
        biography = biography_document(candidates["biography"], person_name)
        if biography is None and not cancelled():
            biography = biography_document(head_biography_candidates(website, person_name), person_name)
        if biography:
            result.append(biography)
            source_ids.add(biography.source_id)
    # Other senior leaders may have direct profile links on the official site.
    # Do not run a separate web search for every employee.
    deputies = [leader for leader in card.leadership if leader.full_name and leader.full_name != person_name
                and DEPUTY_ROLE.search(leader.position or "")][:2]
    for leader in deputies:
        if cancelled() or has_biography(leader.full_name):
            continue
        urls = dossier_links(website, pages, leader.full_name)["biography"]
        biography = biography_document(urls[:1], leader.full_name)
        if biography:
            result.append(biography)
            source_ids.add(biography.source_id)
    return result
