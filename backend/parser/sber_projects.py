"""Public Sber catalog. Its records do not imply a university partnership."""

from datetime import datetime
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from .models import Project, utc_now
from .projects import project_fields, text_of
from .utils import canonical_url, dedupe_preserve, normalize_whitespace, truncate_text

AGENT = "https://aistudyagent.ru/#/landing"
SCHOOL = "https://21-school.ru/"
DEGREES = "https://21-school.ru/higher-education"
ACADEMY = "https://sbersova.ru/academy"
EDUTORIA = "https://developers.sber.ru/portal/cases/edutoria"


def _meta(soup):
    node = soup.select_one('meta[name="description"], meta[property="og:description"]')
    return normalize_whitespace(node.get("content", "")) if node else ""


def _official(url, domain):
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    return parsed.scheme == "https" and (host == domain or host.endswith("." + domain))


def _cards(soup, source):
    if source == AGENT:
        # Discovery only. Other platforms listed by Study AI Agent also sell
        # third-party courses. Never attribute all of them to Sber.
        for node in soup.select("article, .course-card"):
            anchor = node.select_one("a[href]")
            url = anchor["href"] if anchor else ""
            if any(_official(url, host) for host in ("21-school.ru", "sberuniversity.ru", "sbersova.ru")):
                yield dict(title=text_of(node.select_one("h2, h3, .title")),
                           description=text_of(node.select_one("p, .description")), url=url, type="курс")
    elif source == SCHOOL:
        description = _meta(soup)
        if "Школа 21" in text_of(soup.title) and "Сбер" in text_of(soup.title) and description:
            yield dict(title="Школа 21", description=description, url=source, type="школа",
                       direction="Цифровые технологии и ИИ" if "цифровым технологиям и ИИ" in text_of(soup.title) else "")
    elif source == EDUTORIA:
        match = re.search(r"Академия Edutoria [—–-] .{10,300}?от Сбера\.", " ".join(text_of(soup).split()))
        if match:
            yield dict(title="Академия Edutoria", description=match[0], type="платформа", url=source)
    elif source == DEGREES:
        for node in soup.select("article"):
            title = text_of(node.select_one('[class*="_cardTitle"], h2, h3'))
            direction = text_of(node.select_one('[class*="_cardCategory"]'))
            tags = [text_of(tag) for tag in node.select("li")]
            anchor = node.select_one("a[href]")
            url = canonical_url(anchor["href"], source) if anchor else ""
            if not title or not _official(url, "21-school.ru") or "Магистратура" not in tags:
                continue
            duration = next((t for t in tags if re.fullmatch(r"\d+ (?:года?|лет|месяц\w*)", t)), "")
            yield dict(title=title, direction=direction, type="магистратура", url=url, duration=duration,
                       description=" · ".join(tags))
    elif source == ACADEMY:
        for link in soup.select('a[href*="/academy/courses/"]'):
            url = canonical_url(link["href"], source)
            title = text_of(link.select_one("h3"))
            if title and _official(url, "sbersova.ru"):
                card = link.find_parent(attrs={"data-testid": "course-card"}) or link
                duration = text_of(card.select_one('[data-testid="duration-info"]')).split("•")[0].strip()
                yield dict(title=title, type="онлайн-курс", url=url, duration=duration,
                           description=text_of(link.select_one("p:not([data-testid])")))


def collect_sber_projects(fetch, warnings, *, max_items, max_details, cancelled):
    """Use the parser's transport, robots, cache, cancellation and request budget."""
    results = {}
    for source in (AGENT, SCHOOL, DEGREES, EDUTORIA, ACADEMY):
        if cancelled() or len(results) >= max_items:
            break
        try:
            raw = fetch(source, "sber_projects")
            if not raw:
                continue
            html, final, _, cached, _ = raw
            listed_at = (datetime.fromisoformat(cached["retrieved_at"].replace("Z", "+00:00"))
                         if cached else utc_now())
            soup = BeautifulSoup(html, "lxml")
            cards = list(_cards(soup, source))
            if not cards:
                warnings.append(f"Сбер: нет публичных карточек в HTML ({source})")
            for item in cards:
                if cancelled() or len(results) >= max_items:
                    break
                url = item["url"]
                if not item["title"]:
                    continue
                sources = dedupe_preserve([source, final])
                retrieved = listed_at
                if item["type"] == "магистратура" and max_details > 0:
                    max_details -= 1
                    detail = fetch(url, "sber_projects")
                    if detail:
                        page = BeautifulSoup(detail[0], "lxml")
                        item["description"] = _meta(page) or item["description"]
                        details = " ".join(text_of(page).split())
                        start = re.search(r"Старт обучения\s+([А-Яа-яё]+\s+20\d\d)\b", details)
                        if start:
                            item["period"] = " · ".join(filter(None, [start[1], item["duration"]]))
                        intake = re.search(r"Сбор заявок на набор 20\d\d года (?:заверш[её]н|открыт)", details, re.I)
                        if intake:
                            item["status"] = intake[0]
                        sources = dedupe_preserve([detail[1], *sources])
                        retrieved = (datetime.fromisoformat(detail[3]["retrieved_at"].replace("Z", "+00:00"))
                                     if detail[3] else utc_now())
                project = Project(title=item["title"], type=item["type"], url=url,
                                  duration=item.get("duration") or None,
                                  description=truncate_text(item["description"], 700),
                                  source_url=sources[0], source_urls=sources,
                                  source_quote=truncate_text(item["description"] or item["title"], 300),
                                  collected_at=retrieved, **project_fields(item))
                if url in results:
                    project.source_urls = dedupe_preserve([*sources, *results[url].source_urls])
                results[url] = project
        except (ValueError, KeyError, TypeError) as exc:
            warnings.append(f"Сбер: не удалось разобрать {source} ({type(exc).__name__})")
    return list(results.values())
