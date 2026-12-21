"""Extract project fields within a single card, table row or detail page."""

import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, Tag

from .models import Project
from .utils import canonical_url, is_same_domain, normalize_whitespace, parse_date, truncate_text

# Classifications are marked as inferred. A project type (e.g. federal) is
# independent of the subject area.
DIRECTIONS = (
    ("Искусственный интеллект", r"\bии\b|искусственн\w* интеллект|машинн\w* обучен|нейросет"),
    ("Психология", r"психолог|психоэмоционал|психическ\w+ состоян"),
    ("Социология", r"действия населения|социологич"),
    ("Здоровье", r"биологическ\w+ показател|дислекси"),
    ("Медицина и нейротехнологии", r"нейро\w+|медицин\w*|мозг\w*|когнитивн"),
    ("Информационная безопасность", r"кибербезопасн|информационн\w+ безопасност|персональных данных"),
    ("Информационные технологии", r"цифров\w+ (?:технолог|платформ|продукт)|программирован|информационно-аналитическ"),
    ("Экономика и социальная политика", r"социальн\w+ политик|экономическ\w* (?:рост|прогнозир)|благополучия"),
    ("Страхование", r"\bкаско\b|\bосаго\b|страховани"),
    ("Финансы", r"финансов|инвестици|бюджет|банковск|налогов|деньгами"),
    ("Культура", r"музей|музея|культурн\w+ наследи"),
    ("Арктические исследования", r"арктическ"),
    ("Образование", r"образовани|образовательн|обучени|магистратур|просвещен"),
)
DATE = r"(?:20\d{2}-\d\d-\d\d|\d{1,2}[./]\d{1,2}[./]20\d\d|\d{1,2}\s+[а-яё]+\s+20\d\d|20\d\d)"
RANGE = rf"(?<!\d)(?:с\s+)?({DATE})\s*(?:г(?:ода)?\.?\s*)?(?:[–—-]|по|до)\s*({DATE})(?!\d)"
PERIOD = re.compile(rf"(?:период|сроки?|годы)\s*(?:реализации|выполнения|проекта)?\s*[:•–—-]?\s*({RANGE}|20\d\d\s+год\b)", re.I)
STATUS = re.compile(
    r"(?:статус(?: проекта)?\s*[:–—-]?\s*|проект\s+)"
    r"(реализуется|в процессе реализации|в работе|в реализации|активный|активен|действующий|"
    r"заверш[её]н(?:ный)?|приостановлен|запланирован|планируется|запущен|ид[её]т набор|набор закрыт)\b", re.I)
DIRECTION = re.compile(
    r"(?:направление(?: проекта)?|тематика)\s*[:–—-]\s*(.{2,100}?)(?=[.;\n]| (?:статус|период|срок|описание|руководитель)\b|$)", re.I)


def project_fields(item: dict[str, str]) -> dict:
    text = item.get("details", item["description"])
    direction = item.get("direction")
    if not direction and (match := DIRECTION.search(text)):
        direction = match[1].strip()
    inferred = False
    if not direction:
        for sample in (item["title"], item.get("parent_project", ""), item["description"]):
            direction = next((name for name, pattern in DIRECTIONS if re.search(pattern, sample, re.I)), None)
            if direction:
                inferred = True
                break
    status = item.get("status")
    if not status and (match := STATUS.search(text)):
        status = match[1]
    period = item.get("period")
    if not period and (match := PERIOD.search(text)):
        period = match[1]
    start, end = item.get("start_date"), item.get("end_date")
    if period and (match := re.search(RANGE, period, re.I)):
        # Preserve year-only ranges without inventing January 1.
        start, end = (parse_date(d) if len(d) > 4 else None for d in match.groups())
    if not period and (start or end):
        period = " — ".join((start or "…", end or "…"))
    return dict(direction=direction or None, direction_inferred=inferred, status=status or None,
                period=period or None, start_date=start or None, end_date=end or None)


def text_of(node: Tag | None) -> str:
    return normalize_whitespace(node.get_text(" ", strip=True)) if node else ""


def _link(node, base):
    anchor = node if node.name == "a" else node.select_one("a[href]")
    url = canonical_url(anchor["href"], base) if anchor and anchor.has_attr("href") else ""
    return url if urlsplit(url).scheme in {"http", "https"} and is_same_domain(url, base) else base


COLUMNS = {
    "title": r"(?:наименование|название)(?: проекта| нир)?|проект|тема",
    "direction": r"направление(?: проекта)?|тематика",
    "status": r"статус(?: проекта)?|состояние",
    "period": r"период|сроки?|годы",
    "description": r"(?:краткое )?описание|аннотация|цель",
}


def project_cards(soup: BeautifulSoup, base: str):
    """High-precision layouts. Read raw HTML because cleaning can strip sliders."""
    for table in soup.select("table"):
        rows = table.select("tr")
        if not rows:
            continue
        headers = [text_of(cell).lower() for cell in rows[0].select("th, td")]
        columns = {key: i for i, label in enumerate(headers) for key, pattern in COLUMNS.items()
                   if re.match(rf"(?:{pattern})\b", label)}
        if "title" not in columns or len(columns) < 2:
            continue
        for row in rows[1:]:
            cells = row.find_all(["td", "th"], recursive=False)
            if len(cells) != len(headers):
                continue
            item = {key: text_of(cells[i]) for key, i in columns.items()}
            if item["title"]:
                yield {"description": "", "date": "", "url": _link(cells[columns["title"]], base), **item}

    for slide in soup.select("a.pk-slide[href]"):
        if text_of(slide.select_one(".pk-slide__category")).lower() == "стратегический проект":
            title = text_of(slide.select_one(".pk-slide__header"))
            if title:
                yield dict(title=title, description=text_of(slide.select_one(".pk-slide__description")),
                           date="", url=_link(slide, base), type="стратегический")

    for node in soup.select(".project-card, [itemtype$='/Project'], [itemtype$='/ResearchProject'], "
                            "details, section .card__crop-content, article.project"):
        if node.name == "details" or "card__crop-content" in node.get("class", []):
            section = node.find_parent("section")
            if not section or not re.search(r"\bпроекты\b", text_of(section.find(["h1", "h2", "h3"])), re.I):
                continue
        title = text_of(node.select_one('[itemprop="name"], summary, h2, h3, h4, h5, .project-title'))
        if not title:
            continue
        description = text_of(node.select_one('[itemprop="description"], .card__desc, .description'))
        details = node.get_text("\n", strip=True).replace(title, "", 1).strip()
        item = dict(title=title, description=truncate_text(description or normalize_whitespace(details), 700),
                    details=details, date="", url=_link(node, base))
        for key, prop in (("start_date", "startDate"), ("end_date", "endDate"),
                          ("direction", "about"), ("status", "creativeWorkStatus")):
            field = node.select_one(f'[itemprop="{prop}"], .project-{key}')
            if field:
                value = field.get("content") or field.get("datetime") or text_of(field)
                item[key] = parse_date(value) if key.endswith("_date") else value
        yield item


def project_coverage(projects: list[Project]) -> dict:
    fields = ("title", "description", "direction", "status", "period", "duration", "source_urls")
    return {"total": len(projects),
            "filled": {key: sum(bool(getattr(p, key)) for p in projects) for key in fields},
            "direction_inferred": sum(p.direction_inferred for p in projects)}


def subprojects(soup, parent, url):
    """Keep the deadline inside its popup, separate from the parent and siblings."""
    for node in soup.find_all(id=re.compile(r"^(?:sub)?project\d+$")):
        headings = node.find_all("h3")
        if len(headings) < 2:
            continue
        fields = {}
        for heading in headings[1:]:
            value = heading.find_next_sibling()
            if value and value.name == "p":
                fields[text_of(heading).casefold()] = text_of(value)
        description = fields.get("цель") or fields.get("задачи")
        if not description:
            continue
        period = fields.get("срок выполнения", "").lstrip("• ")
        yield dict(title=text_of(headings[0]), description=truncate_text(description.lstrip("• "), 600),
                   period=period, status=fields.get("статус проекта"), parent_project=parent,
                   date="", url=url + "#" + node["id"], type="подпроект")
