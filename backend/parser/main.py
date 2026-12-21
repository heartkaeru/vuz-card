"""Главный модуль парсера «Карточка ВУЗа».

Запуск из корня проекта::

    python -m backend.parser.main --profile spbu --with-bios
    python -m backend.parser.main --url https://example.ru --name "Пример"

Модуль собирает сведения о руководстве, контактах, проектах и мероприятиях,
очищает HTML, формирует JSON-карточку и документы с фрагментами для LLM.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from urllib.parse import urlencode, urljoin
from pathlib import Path
from typing import Iterable, Sequence

from bs4 import BeautifulSoup
from bs4.element import Tag

if __package__ in (None, ""):  # запуск как `python backend/parser/main.py`
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import parser  # noqa: F401  - пакет нужен для относительных импортов

    __package__ = "parser"

from . import utils
from .aggregators import AggregatorService, merge_passports
from .cleaner import HTMLCleaner
from .config import (
    ALL_SECTIONS,
    DEFAULT_BATCH_PROFILES,
    DEFAULT_CONTENT_SELECTORS,
    DEFAULT_ITEM_SELECTORS,
    EVENT_TYPE_KEYWORDS,
    PROJECT_TYPE_KEYWORDS,
    SECTION_LINK_PATTERNS,
    SVEDEN_SECTIONS,
    UNIVERSITY_PROFILES,
    SectionSpec,
    Settings,
    UniversityProfile,
)
from .models import focus_document
from .models import (
    Achievement,
    AggregatorPassport,
    ChangeReport,
    Contact,
    ContactOwner,
    Event,
    Grant,
    Leadership,
    NewsMention,
    Partnership,
    Project,
    ResearchItem,
    SourceDocument,
    Specialty,
    Unit,
    UniversityData,
    UniversityInfo,
    utc_now,
)
from .news_search import COOPERATION_RE, SBER_RE, NewsSearch
from .projects import project_cards, project_coverage, project_fields, subprojects
from .sber_projects import collect_sber_projects
from .official_site import OfficialSiteDiscovery, resolve_official_site
from .specialties import cooperation_directions, dedupe_specialties, parse_specialties
from .stealth import StealthFetcher, looks_like_spa_shell
from .store import CrawlCache, DocumentStore
from .utils import (
    BlockedError,
    FetchResult,
    HttpClient,
    canonical_url,
    clean_email,
    clean_phone,
    dedupe_preserve,
    extract_emails,
    extract_phones,
    find_person_names,
    first_non_empty,
    is_probably_content_link,
    is_same_domain,
    looks_like_person_name,
    normalize_whitespace,
    parse_date,
    pick_title,
    safe_filename,
    setup_logging,
    sha256_text,
    slugify,
    strip_name,
    truncate_text,
)

LOGGER = logging.getLogger("parser")

GENERIC_LINK_TITLES = {
    "о проекте",
    "узнать подробнее",
    "узнать больше",
    "перейти на сайт",
    "сайт проекта",
    "подробнее о проекте",
    "подробнее",
    "читать далее",
    "все новости",
    "все мероприятия",
    "смотреть",
    "перейти",
    "ссылка",
    "назад",
    "вперед",
    "вперёд",
    "далее",
    "ещё",
    "еще",
    "на главную",
    "конференция",
    "семинар",
    "лекция",
    "выставка",
    "встреча",
    "экскурсия",
    "форум",
    "олимпиада",
    "тренинг",
}

POSITION_RANK = {
    "первый проректор": 2,
    "проректор": 3,
    "научный руководитель": 4,
    "ректор": 0,
    "президент": 1,
    "директор": 5,
    "декан": 6,
    "руководитель": 7,
    "начальник": 8,
    "заведующий": 9,
    "председатель": 10,
    "советник": 20,
    "помощник": 21,
    "заместитель": 22,
}

OWNER_RANK = {
    "person": 5,
    "office": 4,
    "department": 3,
    "organization": 2,
    "unknown": 1,
}

# Приоритет сбора: руководство и контакты → проекты/партнёры → новости →
# научные центры и достижения → общие сведения.
SECTION_ORDER = {
    "leadership": 0,
    "contacts": 1,
    "programs": 1,
    "projects": 2,
    "grants": 3,
    "partnerships": 4,
    "news": 5,
    "project_news": 5,
    "research": 6,
    "achievements": 7,
    "events": 8,
    "about": 9,
    "homepage": 10,
}

# Разделы официального сайта, которые собираются всегда, когда сайт известен:
# руководство и контакты есть только там, и они должны быть актуальными.
OFFICIAL_CORE_SECTIONS: tuple[str, ...] = ("about", "leadership", "contacts", "programs")

# Страницы руководства длиннее этого порога сокращаются до фрагментов об
# основном руководстве перед отправкой в нейросеть.
LEADERSHIP_FOCUS_MIN_CHARS = 6000
KEY_LEADERSHIP_TEXT_RE = re.compile(
    r"(?<![а-я])(?:ректор|проректор|президент|ректорат|учен[а-я]*\s+совет|"
    r"при[её]мн(?![а-я]*\s+комисс))",
)

# Основное руководство: ректор (0), президент (1), первый проректор (2),
# проректоры (3), научный руководитель (4).
KEY_LEADERSHIP_MAX_RANK = 4

# Латинские фрагменты адресов разделов: ссылки из sitemap.xml не имеют
# текста, и русские ключевые слова к ним не применимы.
SECTION_URL_PATTERNS: dict[str, tuple[str, ...]] = {
    "about": ("sveden/common", "about", "ob-universitete", "o-universitete", "ob-akademii", "obshchie-svedeniya"),
    "leadership": ("sveden/struct", "rukovodstvo", "rectorat", "rektorat", "administration", "management", "leadership"),
    "contacts": ("contacts", "kontakty", "contact"),
    "programs": ("sveden/education", "napravleniya-podgotovki", "specialnosti", "obrazovatelnye-programmy", "education/programs"),
    "projects": ("projects", "proekty", "priority2030", "prioritet-2030", "pish"),
    "research": ("science", "nauka", "research", "laboratories", "laboratorii", "issledovaniya"),
    "grants": ("grants", "granty", "konkursy", "competitions"),
    "partnerships": ("partners", "partnery", "partnership", "cooperation", "sotrudnichestvo"),
    "achievements": ("achievements", "dostizheniya", "nagrady", "awards"),
    "news": ("news", "novosti", "press"),
    "events": ("events", "anons", "announcements", "meropriyatiya", "afisha"),
}

# Атрибуты с адресом, откуда скрипт сайта догружает список карточек.
AJAX_URL_ATTRS = ("data-url", "data-ajax-url", "data-load-url", "data-ajax", "data-src-url", "data-endpoint")
AJAX_PAGE_SIZE_KEYS = {"rows", "limit", "count", "perpage", "pagesize", "size", "per_page"}
AJAX_MIN_PAGE_SIZE = 6

# Ссылки, которые ведут не на проекты вуза, а на услуги/мероприятия для партнёров.
PROJECTS_PENALTY_RE = re.compile(r"партн[её]р|услуг|реклам|мероприят|partner|uslugi|events?\b", re.IGNORECASE)
PROJECTS_BONUS_RE = re.compile(
    r"приоритет[- ]?2030|priority|национальн[а-я]*\s+проект|нацпроект|научн[а-я]*\s+проект|"
    r"стратегическ[а-я]*\s+проект|проекты\s+университета|исследовательск[а-я]*\s+проект|"
    r"передов[а-я]*\s+инженерн|мегагрант|мегапроект|прорывн[а-я]*\s+(?:научн[а-я]*\s+)?проект|"
    r"research[-_]projects|science/projects|breakthrough|np-projects",
    re.IGNORECASE,
)


def _projects_link_bonus(text: str, url: str) -> int:
    haystack = f"{text} {url}"
    bonus = 0
    if PROJECTS_BONUS_RE.search(haystack):
        bonus += 15
    if PROJECTS_PENALTY_RE.search(haystack):
        bonus -= 12
    return bonus


def _is_detail_url(url: str, page_url: str) -> bool:
    """Ссылка ведёт на отдельную публикацию, а не на другой раздел сайта.

    Да: подстраница раздела (``/ru/events/16852/`` со страницы ``/ru/events/``),
    адрес с числовым id или датой (``/news/1221851338.html``, ``/2026/11/…``).
    Нет: ``/ru/students/``, ``/org/persons/``, ``strategy.hse.ru/``.
    """

    path = utils.urlparse(url or "").path.rstrip("/")
    page_path = utils.urlparse(page_url or "").path.rstrip("/")
    if not path or path == page_path:
        return False
    if page_path and path.startswith(page_path + "/"):
        return True
    segments = [segment for segment in path.split("/") if segment]
    return len(segments) >= 2 and bool(
        re.search(r"(?:^|/)\d{3,}(?:[./_-]|$)|/20\d{2}/\d{1,2}/|\d{4,}\.html?$", path)
    )


PROJECT_TITLE_RE = re.compile(
    r"(?<![а-яё])(?:проект|грант|мегагрант|нир(?![а-яё])|ниокр|лаборатори|приоритет[- ]2030|передов[а-яё]+\s+инженерн|пиш(?![а-яё])|центр\s+компетенц|консорциум|стартап|научн[а-яё]+\s+центр|соглашени)",
    re.IGNORECASE,
)

# Ссылки «Форумы ректоров», «Совет ректоров» ведут не к ректорату.
LEADERSHIP_NOISE_RE = re.compile(
    r"ректор(?:ов|ам|ами|ах|ы)\b|проректор|rector'?s\b", re.IGNORECASE
)

POSITION_START_RE = re.compile(
    r"^\s*(?:и\.?\s*о\.?\s*)?(?:"
    r"первый|ректор|президент|проректор|директор|декан|заведующ|руководител|"
    r"начальник|председател|заместител|научный\s+руководител|главный|"
    r"управляющ|советник|министр|генеральный"
    r")",
    re.IGNORECASE,
)

AMOUNT_RE = re.compile(
    r"(\d[\d\s]*(?:[.,]\d+)?\s*(?:млн|млрд|тыс\.?)?\s*"
    r"(?:руб(?:лей|\.)?|₽|rub))",
    re.IGNORECASE,
)
ORGANIZER_RE = re.compile(
    r"организатор[а-яё]*\s*[:\-–—]?\s*([^.;\n]{3,140})",
    re.IGNORECASE,
)
WINNERS_RE = re.compile(
    r"победител[а-яё]*\s*[:\-–—]?\s*([^.;\n]{3,180})",
    re.IGNORECASE,
)
PARTNERS_RE = re.compile(
    r"\b(?:партн[её]ры?(?:\s+проекта)?\s*[:\-–—]\s*|в\s+партн[её]рстве\s+с\s+)([^.;)\n]{3,220})",
    re.IGNORECASE,
)
HEAD_RE = re.compile(
    r"(?:руководитель|заведующий|head)\s*[:\-–—]?\s*"
    r"([А-ЯЁA-Z][^.;\n]{3,90})",
    re.IGNORECASE,
)


def _make_soup(html: str) -> BeautifulSoup:
    try:
        return BeautifulSoup(html, "lxml")
    except Exception:  # noqa: BLE001
        return BeautifulSoup(html, "html.parser")


def _cell_text(cell: Tag) -> str:
    return normalize_whitespace(cell.get_text(" ", strip=True))


def _cell_link(cell: Tag, base_url: str) -> str:
    anchor = cell.find("a", href=True)
    if anchor:
        href = normalize_whitespace(anchor["href"])
        if href and not href.lower().startswith(("javascript:", "mailto:", "tel:")):
            return canonical_url(href, base_url)
    text = _cell_text(cell)
    if text.startswith(("http://", "https://", "www.")):
        return canonical_url(text, base_url)
    return ""


def _cell_image(cell: Tag, base_url: str) -> str:
    """Прямая ссылка на фото из ячейки таблицы/карточки."""

    for image in cell.find_all("img"):
        src = normalize_whitespace(
            image.get("data-src")
            or image.get("data-original")
            or image.get("src")
            or ""
        )
        if not src or src.lower().startswith("data:"):
            continue
        lowered = src.lower()
        if any(
            marker in lowered
            for marker in ("logo", "icon", "sprite", "placeholder", "blank", "spacer")
        ):
            continue
        if lowered.endswith((".svg", ".gif")):
            continue
        return canonical_url(src, base_url)
    return ""


def _looks_like_table_name(value: str) -> bool:
    """ФИО в таблице: 2–4 слова с заглавной буквы, без организаций."""

    text = strip_name(value)
    if not text or len(text) > 90:
        return False
    lowered = text.lower()
    exact_bad = {
        "неприменимо",
        "вакансия",
        "вакантно",
        "отсутствует",
        "нет данных",
        "не указан",
        "нет",
        "нет данных",
    }
    if lowered in exact_bad:
        return False
    org_words = (
        "университет",
        "институт",
        "факультет",
        "кафедра",
        "департамент",
        "управление",
        "центр",
        "отдел",
        "совет",
        "комиссия",
        "лаборатория",
        "программа",
        "проект",
        "филиал",
        "представительство",
    )
    has_patronymic = any(utils.PATRONYMIC_RE.search(word) for word in text.split())
    if not has_patronymic and any(word in lowered for word in org_words):
        return False
    if utils.PERSON_INITIALS_RE.fullmatch(text) or utils.PERSON_INITIALS_RE.fullmatch(text + "."):
        return looks_like_person_name(text)
    tokens = re.findall(r"[А-ЯЁA-Z][а-яёa-z\-]+", text)
    if not 2 <= len(tokens) <= 4:
        return False
    if not re.match(r"[А-ЯЁA-Z]", text):
        return False
    if any(token.lower() in utils.NAME_BLACKLIST for token in tokens):
        return False
    return True


def _is_rector_position(position: str) -> bool:
    """Должность ректора, в том числе с уточнением: «Ректор НГУ, ...»."""

    lowered = normalize_whitespace(position or "").lower()
    # «Председатель учёного совета, ректор» — тоже ректор; проверяем каждую
    # часть должности, но не «проректор».
    for part in re.split(r"[,;/]|\s+и\s+", lowered):
        part = part.strip()
        if part.startswith("проректор"):
            continue
        if re.match(
            r"(?:и\.?\s*о\.?\s*|врио\s+|временно\s+исполняющ[а-яё]*\s+обязанност[а-яё]*\s+|"
            r"исполняющ[а-яё]*\s+обязанност[а-яё]*\s+)?ректор(?:а|у|ом|е)?(?![а-яё])",
            part,
        ):
            return True
    return False


def _position_rank(position: str) -> int:
    lowered = (position or "").lower()
    # Явные проверки с границами слов: «ректор» не должен совпадать
    # внутри «проректор», а «председатель, ректор» — получать ранг
    # председателя.
    if re.search(r"\bи\.?\s*о\.?\s+ректор", lowered) or re.search(
        r"\bректор\b", lowered
    ):
        return 0
    if re.search(r"\bпрезидент\b", lowered):
        return 1
    if re.search(r"\bпервый\s+проректор", lowered):
        return 2
    if re.search(r"\bпроректор\b", lowered):
        return 3
    if re.search(r"\bнаучный\s+руководитель\b", lowered):
        return 4
    # Проверяем длинные названия раньше коротких: иначе «директор»
    # совпадёт внутри «директор по развитию» и т. п.
    for keyword, rank in sorted(
        POSITION_RANK.items(), key=lambda item: len(item[0]), reverse=True
    ):
        if keyword in lowered:
            return rank
    return 50


def _keyword_hit(text: str, keyword: str) -> bool:
    """Ключевое слово как начало слова: «нир» не находится в «планирование»,
    «курс» — в «конкурсе»."""

    return re.search(rf"(?<![а-яёa-z]){re.escape(keyword)}", text) is not None


def _has_keyword(text: str, mapping: dict[str, tuple[str, ...]]) -> bool:
    lowered = (text or "").lower()
    return any(_keyword_hit(lowered, keyword) for keywords in mapping.values() for keyword in keywords)


def _classify(text: str, mapping: dict[str, tuple[str, ...]], default: str) -> str:
    lowered = (text or "").lower()
    for label, keywords in mapping.items():
        if any(_keyword_hit(lowered, keyword) for keyword in keywords):
            return label
    return default


GENERIC_MAILBOXES = {
    "info",
    "office",
    "rector",
    "rectorat",
    "priem",
    "priemnaya",
    "press",
    "contact",
    "contacts",
    "mail",
    "admin",
    "spbu",
    "hse",
    "rsuh",
    "university",
}


def _mailbox(email: str) -> str:
    """Локальная часть email в нижнем регистре без служебных символов."""

    local = (email or "").split("@", 1)[0].lower()
    return re.sub(r"[^a-z0-9]", "", local)


def _email_matches_name(email: str, full_name: str) -> bool:
    """Похож ли email на личный адрес человека (по транслитерации ФИО)."""

    local = _mailbox(email)
    if not local:
        return False
    for token in re.findall(r"[А-ЯЁа-яёA-Za-z\-]{4,}", full_name or ""):
        translit = re.sub(r"[^a-z0-9]", "", slugify(token))
        if len(translit) >= 4 and translit in local:
            return True
    return False


# Служебные email-префиксы: такие адреса принадлежат подразделению,
# приёмной или вузу в целом и не должны попадать в личную карточку.
GENERIC_EMAIL_PREFIXES = (
    "office",
    "info",
    "rector",
    "priem",
    "press",
    "contact",
    "mail",
    "admin",
    "support",
    "webmaster",
    "post",
    "kanc",
    "general",
)


def _is_generic_email(email: str) -> bool:
    """Служебный (не персональный) email: office@, info@, rector@ и т. п."""

    local = _mailbox(email)
    if not local:
        return True
    mailbox = (email or "").split("@", 1)[0].lower()
    tokens = [token for token in re.split(r"[^a-z0-9]+", mailbox) if token]
    generic_tokens = GENERIC_MAILBOXES | set(GENERIC_EMAIL_PREFIXES) | {
        "protocol",
        "secretary",
        "sekretar",
        "reception",
        "dept",
        "department",
        "division",
        "upr",
        "otdel",
        "kaf",
        "kafedra",
        "laboratory",
        "help",
        "helpdesk",
        "event",
        "events",
        "study",
        "student",
        "students",
    }
    if any(token in generic_tokens for token in tokens):
        return True
    return local in generic_tokens


# Подписи контактных строк на страницах биографий.
PHONE_LABEL_PATTERN = r"(?:телефон|тел\.?|phone|tel\.?)"
FAX_LABEL_PATTERN = r"(?:факс|fax)"
PHONE_VALUE_RE = re.compile(
    rf"{PHONE_LABEL_PATTERN}\s*[:№]?\s*([+\d][\d\s()\-]{{7,}})",
    re.IGNORECASE,
)
FAX_VALUE_RE = re.compile(
    rf"{FAX_LABEL_PATTERN}\s*[:№]?\s*([+\d][\d\s()\-]{{7,}})",
    re.IGNORECASE,
)
# «каб. А308», «каб. A308», «кабинет 12», «office 5», «к. А308».
# Номер кабинета обязательно содержит цифру: «к.т.н.» и «кабинет
# руководителя» — не кабинеты. Подпись регистронезависима, номер — нет.
OFFICE_RE = re.compile(
    r"(?<![А-ЯЁа-яёA-Za-z])(?i:каб(?:инет)?\.?|офис|office|room|ауд(?:итория)?\.?|к\.(?=\s*[А-ЯЁA-Z]?-?\d))"
    r"\s*[:№]?\s*"
    r"((?:[А-ЯЁA-Z]{1,2}-?)?\d[\dА-ЯЁA-Zа-яё\-/]*)"
)
CONTACT_LABEL_RE = re.compile(
    r"(?:^|\s)(?:"
    r"телефон|тел\.|факс|fax|phone|tel\.|"
    r"e-?mail|эл\.?\s*почта|почта|"
    r"адрес|address|каб\.|кабинет|офис|office|room"
    r")\s*[:№]",
    re.IGNORECASE,
)


def _normalize_office_number(value: str) -> str:
    """Приводит номер кабинета к виду ``каб. А308``."""

    match = OFFICE_RE.search(normalize_whitespace(value or ""))
    if not match:
        return ""
    number = normalize_whitespace(match.group(1)).upper()
    if not number:
        return ""
    return f"каб. {number}"


def _contacts_from_contact_text(text: str) -> dict[str, str]:
    """Извлекает телефон, факс, кабинет и личный email из контактной строки."""

    values: dict[str, str] = {}
    normalized = normalize_whitespace((text or "").replace("\xa0", " "))
    if not normalized:
        return values

    # Факс проверяем раньше телефона: «Тел: … Факс: …» содержит обе подписи.
    fax_match = FAX_VALUE_RE.search(normalized)
    if fax_match:
        fax = clean_phone(fax_match.group(1))
        if fax:
            values["fax"] = fax

    phone_match = PHONE_VALUE_RE.search(normalized)
    if phone_match:
        phone = clean_phone(phone_match.group(1))
        if phone:
            values["office_phone"] = phone
    if "office_phone" not in values:
        # Кириллическая подпись «Тел.» без двоеточия встречается в карточках
        # сотрудников: «Тел. +7 (495) …».
        phone = clean_phone(normalized)
        if phone and re.search(PHONE_LABEL_PATTERN, normalized, re.IGNORECASE):
            values["office_phone"] = phone

    office_number = _normalize_office_number(normalized)
    if office_number:
        values["office_number"] = office_number

    for email in extract_emails(normalized):
        if _is_generic_email(email):
            continue
        values["email"] = email
        break

    return values


def _contact_chunks(doc: SourceDocument) -> list[str]:
    """Короткие текстовые блоки, похожие на контактную информацию."""

    raw: list[str] = [block.text for block in doc.blocks if block.text]
    raw.extend(re.split(r"[\r\n]+", doc.text or ""))

    chunks: list[str] = []
    seen: set[str] = set()
    for text in raw:
        value = normalize_whitespace(text)
        if not value or len(value) > 300:
            continue
        lowered = value.lower()
        if lowered in seen:
            continue
        label_hit = bool(CONTACT_LABEL_RE.search(value))
        office_hit = bool(OFFICE_RE.search(value))
        phone_hit = bool(re.search(r"\+7\s*\(\d{3}\)", value)) or bool(
            extract_phones(value)
        )
        if not (label_hit or office_hit or phone_hit):
            continue
        # Длинный абзац, где слово «телефон» просто упомянуто, — не контакты.
        if len(value) > 160 and not label_hit and not office_hit:
            continue
        seen.add(lowered)
        chunks.append(value)
    return chunks


def _owner_from_row(row: dict[str, str], email_count: int) -> tuple[str, str]:
    """Владелец контакта из строки таблицы.

    Если одинаковый email повторяется в нескольких строках, это общий
    контакт подразделения, а не личный контакт руководителя. Личным
    контактом считаем только адрес, похожий на транслит ФИО.
    """

    unit = normalize_whitespace(row.get("unit", ""))
    position = normalize_whitespace(row.get("position", ""))
    name = normalize_whitespace(row.get("name", ""))
    email = row.get("email", "")
    if email_count <= 1 and name and _looks_like_table_name(name):
        if _email_matches_name(email, name):
            return name, "person"
        if _position_rank(position) <= 1 and _mailbox(email) in GENERIC_MAILBOXES:
            return position or name, "office"
    if unit:
        return unit, "department"
    if position and any(
        word in position.lower()
        for word in ("приёмная", "приемная", "ректорат", "управление", "отдел", "департамент")
    ):
        return position, "office"
    return "ВУЗ", "organization"


def _same_person(left: str, right: str) -> bool:
    """«Илья Обабков» и «Обабков Илья Николаевич» — один человек."""

    def tokens(value: str) -> set[str]:
        return {
            token.lower().replace("ё", "е")
            for token in re.findall(r"[А-ЯЁа-яёA-Za-z\-]{2,}", strip_name(value))
        }

    a, b = tokens(left), tokens(right)
    if not a or not b:
        return False
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    return len(shorter) >= 2 and shorter <= longer


def _name_key(value: str) -> str:
    return re.sub(r"\s+", " ", strip_name(value).lower())


def _title_key(value: str) -> str:
    return re.sub(r"\s+", " ", normalize_whitespace(value).lower())[:200]


BIO_URL_RE = re.compile(
    r"(staff|person|people|rector|prorector|pro-rector|biograf|rukovod|"
    r"leadership|sotrudnik|employee|team|prepod|professor)",
    re.IGNORECASE,
)

BIO_TEXT_KEYWORDS = (
    "родил",
    "окончил",
    "образование",
    "доктор наук",
    "кандидат наук",
    "профессор",
    "доцент",
    "академик",
    "награжд",
    "научные интересы",
    "трудовая деятельность",
    "биография",
    "стаж работы",
)

NAV_LIKE_KEYWORDS = (
    "приемная комиссия",
    "образовательные программы",
    "виртуальная приемная",
    "подразделения и руководство",
    "олимпиада школьников",
    "документы",
    "контакты",
    "поступающим",
    "студентам",
    "выпускникам",
    "работодателям",
)


def _is_bio_like_url(url: str) -> bool:
    """Похож ли URL на личную страницу/биографию, а не на раздел целиком."""

    return bool(BIO_URL_RE.search(url or ""))


def _is_navigation_like(text: str) -> bool:
    """Плотный список пунктов меню, попавший в текстовый блок."""

    lowered = (text or "").lower()
    hits = sum(1 for keyword in NAV_LIKE_KEYWORDS if keyword in lowered)
    return hits >= 4 and len(text) < 600


def _first_sentence(text: str, limit: int = 160) -> str:
    """Берёт первое предложение (или аккуратно обрезает по слову)."""

    cleaned = normalize_whitespace(text)
    match = re.search(r"[.!?](?:\s|$)", cleaned[: limit + 40])
    if match and match.start() >= 15:
        return cleaned[: match.start() + 1].strip()
    return truncate_text(cleaned, limit)


DATE_PREFIX_RE = re.compile(
    r"^\s*(?:"
    r"\d{1,2}[./]\d{1,2}[./]\d{2,4}"
    r"|\d{1,2}\s+(?:январ|феврал|март|апрел|ма[йя]|июн|июл|август|"
    r"сентябр|октябр|ноябр|декабр)[а-яё]*\s*\d{4}\s*(?:г\.?)?"
    r")\s*[:—–-]?\s*",
    re.IGNORECASE,
)


def _strip_leading_date(value: str) -> str:
    """Убирает дату из начала заголовка карточки мероприятия."""

    return DATE_PREFIX_RE.sub("", normalize_whitespace(value)).strip(" :—–-")


def _split_block_person(text: str) -> tuple[str, str]:
    """Из блока «должность | ФИО [| контакты]» выделяет ФИО и должность."""

    text = normalize_whitespace(text)
    if "|" not in text:
        names = find_person_names(text)
        if not names:
            return "", ""
        position = text.replace(names[0], " ", 1).strip(" ,;:—–-")
        return names[0], _clean_position(position)

    name = ""
    position = ""
    for part in (chunk.strip() for chunk in text.split("|")):
        if not part:
            continue
        if not name:
            names = find_person_names(part)
            if names:
                name = names[0]
                continue
        if not position and not re.search(r"[+@]|https?://|\d{3}", part):
            position = part
    if not name:
        names = find_person_names(text)
        name = names[0] if names else ""
    return name, _clean_position(position or text)


def _clean_position(position: str) -> str:
    """Убирает из должности хвосты абзаца и пояснения в скобках."""

    value = normalize_whitespace(position).split("|")[0].strip()
    # Должность — короткая фраза; всё после точки с запятой или длинного
    # пояснения относится к тексту страницы, а не к названию должности.
    value = re.split(r";|\.\s", value)[0].strip()
    if len(value) > 90:
        value = re.split(r",\s", value)[0].strip() or value[:90].strip()
    return value.strip(" ,;:—–-")


# ----------------------------------------------------------------------
# Разбор стандартных таблиц /sveden/struct/
# ----------------------------------------------------------------------
class SvedenTableParser:
    """Разбирает таблицы «Структура и органы управления».

    Формат регламентирован Приказом Минобрнауки № 785 и совпадает у многих
    вузов, поэтому парсер не зависит от CSS-классов конкретного сайта.
    """

    def __init__(self, page_url: str) -> None:
        self.page_url = page_url

    def parse(self, soup: BeautifulSoup) -> list[dict[str, str]]:
        rows: list[dict[str, str]] = []
        for table in soup.find_all("table"):
            rows.extend(self._parse_table(table))
        return rows

    def _parse_table(self, table: Tag) -> list[dict[str, str]]:
        # Строки вложенных таблиц разбираются отдельно (find_all вернёт и их).
        table_rows = [row for row in table.find_all("tr") if row.find_parent("table") is table]
        if not table_rows:
            return []

        header_row = None
        header_cells: list[str] = []
        for tr in table_rows[:3]:
            cells = tr.find_all(["th", "td"], recursive=False)
            if not cells:
                continue
            texts = [_cell_text(cell) for cell in cells]
            has_name = any(
                ("фио" in text.lower()) or ("руководитель" in text.lower())
                for text in texts
            )
            has_position = any(
                ("должност" in text.lower())
                or ("орган" in text.lower() and "управлен" in text.lower())
                or ("подраздел" in text.lower())
                for text in texts
            )
            if has_name and has_position:
                header_row = tr
                header_cells = texts
                break

        if header_row is None or not header_cells:
            return []

        header_blob = " ".join(header_cells).lower()
        if any(word in header_blob for word in ("филиал", "представительство", "партнер")):
            # Филиалы и представительства не являются ректоратом.
            return []

        columns = self._map_columns(header_cells)
        if "name" not in columns:
            return []

        parsed: list[dict[str, str]] = []
        seen_after_header = False
        # Ячейки с rowspan/colspan раскладываются по сетке, чтобы колонки
        # не сдвигались («Руководитель» под «Должностью» и т. п.).
        pending: dict[int, tuple[Tag, int]] = {}
        for tr in table_rows:
            if tr is header_row:
                seen_after_header = True
                continue
            if not seen_after_header:
                continue
            own_cells = tr.find_all(["td", "th"], recursive=False)
            cells, pending = self._grid_row(own_cells, pending)
            if len({id(cell) for cell in cells}) < 2:
                # Подзаголовок-разделитель на всю ширину таблицы.
                continue
            data = self._row_to_dict(cells, columns)
            if data.get("name") or data.get("position"):
                parsed.append(data)
        return parsed

    @staticmethod
    def _grid_row(
        own_cells: Sequence[Tag], pending: dict[int, tuple[Tag, int]]
    ) -> tuple[list[Tag], dict[int, tuple[Tag, int]]]:
        """Строка таблицы с учётом rowspan/colspan предыдущих строк."""

        def span(cell: Tag, name: str, limit: int) -> int:
            try:
                return max(1, min(int(cell.get(name, "1") or 1), limit))
            except (TypeError, ValueError):
                return 1

        cells: list[Tag] = []
        next_pending: dict[int, tuple[Tag, int]] = {}
        own = list(own_cells)
        index = 0
        while own or index in pending:
            if index in pending:
                cell, remaining = pending[index]
                cells.append(cell)
                if remaining > 1:
                    next_pending[index] = (cell, remaining - 1)
                index += 1
                continue
            cell = own.pop(0)
            rows, cols = span(cell, "rowspan", 200), span(cell, "colspan", 20)
            for offset in range(cols):
                cells.append(cell)
                if rows > 1:
                    next_pending[index + offset] = (cell, rows - 1)
            index += cols
        return cells, next_pending

    @staticmethod
    def _map_columns(headers: Sequence[str]) -> dict[str, int]:
        columns: dict[str, int] = {}
        for index, header in enumerate(headers):
            text = header.lower()
            if "фио" in text or "руководитель" in text:
                columns.setdefault("name", index)
            elif "должност" in text:
                columns.setdefault("position", index)
            elif "контакт" in text:
                columns.setdefault("contacts", index)
            elif "наименование" in text or "курируем" in text or (
                "орган" in text and "управлен" in text
            ):
                columns.setdefault("unit", index)
            elif "почт" in text or "email" in text or "e-mail" in text:
                columns.setdefault("email", index)
            elif "телефон" in text:
                columns.setdefault("phone", index)
            elif "сайт" in text or ("адрес" in text and "сети" in text):
                columns.setdefault("site", index)
            elif "местонахожд" in text or (
                "адрес" in text and "сайт" not in text
            ):
                columns.setdefault("address", index)
        if "unit" not in columns and len(headers) > 0:
            # Первая свободная колонка — подразделение, но не колонка ФИО.
            used = set(columns.values())
            for index in range(len(headers)):
                if index not in used:
                    columns["unit"] = index
                    break
        return columns

    def _row_to_dict(
        self, cells: Sequence[Tag], columns: dict[str, int]
    ) -> dict[str, str]:
        def value(field: str) -> str:
            index = columns.get(field)
            if index is None or index >= len(cells):
                return ""
            return _cell_text(cells[index])

        raw_name = value("name")
        name = strip_name(raw_name)
        position = value("position")
        if not position and "," in raw_name:
            parts = [part.strip() for part in raw_name.split(",") if part.strip()]
            if parts:
                name = strip_name(parts[0])
                position = ", ".join(parts[1:])
        unit = value("unit")
        address = value("address")
        contacts = value("contacts")
        emails = extract_emails(
            " ".join(value(field) for field in ("email", "address", "contacts"))
        )
        phones = extract_phones(
            " ".join(value(field) for field in ("phone", "address", "contacts"))
        )
        site = ""
        site_index = columns.get("site")
        if site_index is not None and site_index < len(cells):
            site = _cell_link(cells[site_index], self.page_url)
        name_link = ""
        name_index = columns.get("name")
        photo_url = ""
        if name_index is not None and name_index < len(cells):
            name_link = _cell_link(cells[name_index], self.page_url)
            photo_url = _cell_image(cells[name_index], self.page_url)
        if not photo_url:
            for cell in cells:
                photo_url = _cell_image(cell, self.page_url)
                if photo_url:
                    break

        return {
            "name": name,
            "position": position,
            "unit": unit,
            "address": address,
            "email": emails[0] if emails else "",
            "phone": phones[0] if phones else "",
            "site": site or name_link,
            "name_link": name_link,
            "photo_url": photo_url,
        }


# ----------------------------------------------------------------------
# Основной парсер
# ----------------------------------------------------------------------
class UniversityParser:
    """Собирает карточку ВУЗа по профилю или по указанному URL."""

    def __init__(
        self,
        settings: Settings | None = None,
        client: HttpClient | None = None,
    ) -> None:
        self.settings = settings or Settings.from_env()
        self.client = client or HttpClient(self.settings)
        self.logger = logging.getLogger("parser")
        self.profile: UniversityProfile | None = None
        self._page_cache: dict[tuple[str, str], tuple[SourceDocument, BeautifulSoup]] = {}
        self._failed_urls: set[str] = set()
        self._timed_out_urls: set[str] = set()
        self._broken_hosts: set[str] = set()
        self._documents: dict[tuple[str, str], SourceDocument] = {}
        self._leadership: list[Leadership] = []
        self._rector_profile_url: str = ""
        self._contacts: list[Contact] = []
        self._contact_index: dict[tuple[str, str], Contact] = {}
        self._projects: list[Project] = []
        self._sections = self.settings.sections
        self._sber_projects: list[Project] = []
        self._grants: list[Grant] = []
        self._research: list[ResearchItem] = []
        self._partnerships: list[Partnership] = []
        self._achievements: list[Achievement] = []
        self._events: list[Event] = []
        self._passports: list[AggregatorPassport] = []
        self._passport: AggregatorPassport | None = None
        self._news_mentions: list[NewsMention] = []
        self._warnings: list[str] = []
        self._errors: list[str] = []
        self._detail_urls: dict[str, str] = {}
        self._about: str = ""
        self._about_doc: SourceDocument | None = None
        self._base_url: str = ""
        self._university_name: str = ""
        self._official_domain: str = ""
        self._cache: CrawlCache | None = None
        self._store: DocumentStore | None = None
        self._short_name: str = ""
        self._contact_owners: dict[tuple[str, str], set[str]] = {}
        self._raw_pages: dict[str, tuple[str, str, str, dict | None, bool]] = {}
        self._fetcher: StealthFetcher | None = None
        self._discovered_site: str = ""
        self._specialties: list[Specialty] = []
        self._rector_page_url: str = ""

    def _cancelled(self) -> bool:
        event = getattr(self.client, "cancel_event", None)
        return event is not None and event.is_set()

    def source_timed_out(self, url: str) -> bool:
        """Whether this collection already failed to load a source due to a timeout."""
        return canonical_url(url) in self._timed_out_urls

    # ------------------------------------------------------------------
    # Публичный API
    # ------------------------------------------------------------------
    def parse(
        self,
        url: str | None = None,
        name: str | None = None,
        profile: UniversityProfile | str | None = None,
        allowed_sections: Sequence[str] | None = None,
        short_name: str | None = None,
    ) -> UniversityData:
        """Собирает данные и возвращает валидированную карточку.

        Достаточно названия вуза: официальный сайт найдётся автоматически.
        Руководство и контакты берутся с официального сайта (раздел
        «Сведения об образовательной организации»), паспорт — из
        агрегаторов, сотрудничество со Сбером — из новостей.
        """

        self._reset()
        profile_obj = self._resolve_profile(url, profile)
        self.profile = profile_obj
        name = normalize_whitespace(name or "") or None
        self._short_name = normalize_whitespace(
            short_name
            or (profile_obj.aliases[0] if profile_obj and profile_obj.aliases else "")
        )
        base_url = (url or (profile_obj.url if profile_obj else "")).strip()
        if not base_url and (name or self._short_name):
            LOGGER.info("Ищу официальный сайт по названию: %s", name or self._short_name)
            base_url = resolve_official_site(
                name or self._short_name,
                short_name=self._short_name,
                timeout=min(self.settings.timeout, 25.0),
                enable_playwright=self.settings.enable_playwright,
            )
            if base_url:
                LOGGER.info("Официальный сайт найден: %s", base_url)
        if not base_url:
            self._warnings.append(
                "Официальный сайт вуза не найден: руководство и контакты "
                "собраны только из агрегаторов и поиска"
            )

        self._base_url = base_url
        self._university_name = (
            name
            or (profile_obj.name if profile_obj else "")
            or (self._name_from_site(base_url) if base_url else "")
        )
        if not self._university_name:
            self._warnings.append(
                "Название вуза не задано и не найдено на сайте: агрегаторы и "
                "поиск новостей пропущены"
            )
        self._official_domain = (
            utils.urlparse(base_url).netloc.lower().split(":")[0]
            if base_url
            else ""
        )
        if self._official_domain.startswith("www."):
            self._official_domain = self._official_domain[4:]

        if self.settings.use_cache:
            self._cache = CrawlCache(
                self.settings.cache_dir / "pages.json",
                self.settings.cache_ttl_hours,
            )
        if self.settings.use_sqlite:
            self._store = DocumentStore(self.settings.db_path)

        LOGGER.info(
            "=== Начало сбора: %s (%s) ===",
            self._university_name,
            base_url,
        )

        if allowed_sections is None:
            # Агрегаторы и официальный сайт используются вместе всегда:
            # руководство, контакты и специальности — с сайта, паспорт — из
            # агрегаторов. Набор разделов сайта задаётся настройкой.
            allowed_sections = tuple(self.settings.sections)
        self._sections = tuple(allowed_sections)
        if not base_url:
            if self._cancelled():
                self._warnings.append("Сбор остановлен пользователем.")
                return self._build_card(base_url, name, profile_obj, None)
            LOGGER.info("Официальный сайт не найден: только агрегаторы и поиск")
            self._enrich_aggregators(base_url)
            self._enrich_rector_from_web()
            self._enrich_news_mentions()
            self._collect_catalog(allowed_sections)
            card = self._build_card(base_url, name, profile_obj, None)
            if self._cache is not None:
                self._cache.prune()
                self._cache.flush()
            LOGGER.info("Сбор завершён: %s", card.summary())
            return card

        homepage_doc, homepage_soup = self._get_page(base_url, section="homepage")
        if homepage_doc is None:
            self._errors.append(
                f"Не удалось загрузить главную страницу: {base_url}"
            )

        sections = list(profile_obj.sections) if profile_obj else []
        # Дополняем профиль и автопоиск разделами, которых нет в профиле:
        # гранты, партнёры, достижения, научная деятельность и т. д.
        configured = {section.name for section in sections}
        discovered = (self._discover_sections(base_url, homepage_soup)
                      if set(allowed_sections) - configured else [])
        by_name = {section.name: section for section in sections}
        for section in discovered:
            by_name.setdefault(section.name, section)
        # Если отдельного раздела науки нет, используем страницу проектов:
        # её карточки (лаборатории, центры, исследования) полезны и как
        # научные направления.
        if "research" not in by_name and "projects" in by_name:
            project_section = by_name["projects"]
            by_name["research"] = SectionSpec(
                name="research",
                url=project_section.url,
                item_selectors=project_section.item_selectors,
                content_selectors=project_section.content_selectors,
            )
        sections = list(by_name.values())
        if allowed_sections is not None:
            sections = [section for section in sections if section.name in allowed_sections]
        sections.sort(key=lambda section: SECTION_ORDER.get(section.name, 99))

        if not sections:
            self._warnings.append(
                "Не найдены целевые разделы. Проверьте URL или добавьте профиль в config.py."
            )

        for section in sections:
            if self._cancelled():
                break
            try:
                self._parse_section(section)
            except Exception as exc:  # noqa: BLE001 - один раздел не должен ронять запуск
                message = f"Ошибка разбора раздела {section.name} ({section.url}): {exc}"
                LOGGER.exception(message)
                self._errors.append(message)

        if self._cancelled():
            self._warnings.append("Сбор остановлен пользователем.")
        else:
            if "leadership" in allowed_sections:
                self._enrich_rector_from_web()
                self._enrich_rectorate()
                self._enrich_bios()
            self._enrich_aggregators(base_url)
            self._enrich_news_mentions()
            self._collect_catalog(allowed_sections)
        card = self._build_card(base_url, name, profile_obj, homepage_doc)
        if self._cache is not None:
            self._cache.prune()
            self._cache.flush()
        LOGGER.info("Сбор завершён: %s", card.summary())
        return card

    def close(self) -> None:
        if self._cache is not None:
            self._cache.flush()
        if self._store is not None:
            self._store.close()
            self._store = None
        if self._fetcher is not None:
            self._fetcher.close()
            self._fetcher = None
        self.client.close()

    # ------------------------------------------------------------------
    # Профили и разделы
    # ------------------------------------------------------------------
    def _reset(self) -> None:
        if self._cache is not None:
            self._cache.flush()
            self._cache = None
        if self._store is not None:
            self._store.close()
            self._store = None
        self._page_cache.clear()
        self._failed_urls.clear()
        self._timed_out_urls.clear()
        self._broken_hosts.clear()
        self._documents.clear()
        self._leadership.clear()
        self._contacts.clear()
        self._contact_index.clear()
        self._projects.clear()
        self._sber_projects.clear()
        self._grants.clear()
        self._research.clear()
        self._partnerships.clear()
        self._achievements.clear()
        self._events.clear()
        self._passports.clear()
        self._passport = None
        self._news_mentions.clear()
        self._warnings.clear()
        self._errors.clear()
        self._detail_urls.clear()
        self._about = ""
        self._about_doc = None
        # Состояние предыдущего вуза не должно влиять на следующий.
        self._base_url = ""
        self._university_name = ""
        self._official_domain = ""
        self._short_name = ""
        self._rector_profile_url = ""
        self._contact_owners.clear()
        self._raw_pages.clear()
        self._discovered_site = ""
        self._specialties = []
        self._rector_page_url = ""

    def _name_from_site(self, base_url: str) -> str:
        """Название вуза с главной страницы (og:site_name или <title>)."""

        result = self.client.get(base_url) if base_url else None
        if result is None or not getattr(result, "text", ""):
            return ""
        soup = _make_soup(result.text)
        meta = soup.find("meta", attrs={"property": "og:site_name"})
        candidates = [str(meta.get("content") or "") if meta else ""]
        if soup.title and soup.title.string:
            title = normalize_whitespace(soup.title.string)
            candidates.extend(reversed(re.split(r"\s+[|—–-]\s+", title)))
        for value in candidates:
            value = normalize_whitespace(value)
            if re.search(r"университет|институт|академи|университета|колледж|школа|консерватори", value, re.I):
                return value
        return ""

    @staticmethod
    def _resolve_profile(
        url: str | None, profile: UniversityProfile | str | None
    ) -> UniversityProfile | None:
        if isinstance(profile, UniversityProfile):
            return profile
        if isinstance(profile, str):
            key = profile.strip().lower()
            if key in UNIVERSITY_PROFILES:
                return UNIVERSITY_PROFILES[key]
            raise ValueError(
                f"Неизвестный профиль '{profile}'. Доступны: "
                + ", ".join(sorted(UNIVERSITY_PROFILES))
            )
        if not url:
            return None
        host = utils.urlparse(url).netloc.lower().split(":")[0]
        host = host[4:] if host.startswith("www.") else host
        for candidate in UNIVERSITY_PROFILES.values():
            profile_host = utils.urlparse(candidate.url).netloc.lower().split(":")[0]
            profile_host = (
                profile_host[4:] if profile_host.startswith("www.") else profile_host
            )
            if host == profile_host or host.endswith("." + profile_host):
                return candidate
            if any(alias in host for alias in candidate.aliases if "." in alias):
                return candidate
        return None

    def _discover_sections(
        self, base_url: str, homepage_soup: BeautifulSoup | None
    ) -> list[SectionSpec]:
        """Ищет разделы по ссылкам главной страницы и sitemap.xml."""

        if homepage_soup is None:
            homepage_doc, fetched_soup = self._get_page(base_url, section="homepage")
            # A site can block its root page while exposing the standard
            # education-organization pages. Keep discovering from an empty
            # homepage and still add the /sveden/ fallback URLs below.
            homepage_soup = fetched_soup if homepage_doc is not None else None

        soup = homepage_soup or _make_soup("")
        links: list[tuple[str, str, str]] = []
        seen_urls: set[str] = set()
        for anchor in soup.select("a[href]"):
            href = normalize_whitespace(anchor.get("href", ""))
            text = normalize_whitespace(anchor.get_text(" ", strip=True))
            if not href or not text or len(text) > 120:
                continue
            absolute = canonical_url(href, base_url)
            if absolute in seen_urls:
                continue
            if not is_same_domain(absolute, base_url):
                continue
            if not is_probably_content_link(absolute):
                continue
            # Раздел ищем на основном домене и его официальных поддоменах,
            # но не в статье/карточке.
            anchor_path = utils.urlparse(absolute).path
            anchor_segments = [part for part in anchor_path.split("/") if part]
            if (
                anchor_path.lower().endswith((".html", ".htm", ".php"))
                or len(anchor_segments) > 4
                or re.search(r"\d{5,}", anchor_path)
            ):
                continue
            seen_urls.add(absolute)
            links.append((absolute, text, (text + " " + href).lower()))

        # Карта сайта даёт ссылки на разделы, до которых не добраться с
        # главной страницы. Глубина обхода при этом не превышает лимит.
        for loc in self._sitemap_links(base_url):
            absolute = canonical_url(loc, base_url)
            if absolute in seen_urls:
                continue
            if not is_same_domain(absolute, base_url):
                continue
            if not is_probably_content_link(absolute):
                continue
            seen_urls.add(absolute)
            links.append((absolute, "", absolute.lower()))

        sections: list[SectionSpec] = []
        used_urls: set[str] = set()
        for section_name, patterns in SECTION_LINK_PATTERNS.items():
            candidates: list[tuple[int, str]] = []
            for absolute, text, haystack in links:
                score = 0
                if section_name == "leadership":
                    if LEADERSHIP_NOISE_RE.search(haystack):
                        # «Форумы ректоров» и «проректоры» — не раздел ректората.
                        continue
                    path = utils.urlparse(absolute).path.lower()
                    if (
                        "rector" in path or "rektor" in path
                    ) and "struct" not in path and "sveden" not in path:
                        # Одиночная страница ректора не заменяет список руководства:
                        # ниже подставится стандартная /sveden/struct/.
                        continue
                for pattern in patterns:
                    if pattern in haystack:
                        score += len(pattern)
                path = utils.urlparse(absolute).path.lower().strip("/")
                for pattern in SECTION_URL_PATTERNS.get(section_name, ()):
                    if re.search(rf"(?:^|/){re.escape(pattern)}(?:/|$|-|_)", path):
                        # Совпадение по сегменту пути: «/news/», «/sveden/struct/».
                        score += len(pattern) + (4 if path.count("/") <= 1 else 0)
                if not score:
                    continue
                # Поощряем короткие «раздельные» URL и штрафуем новости.
                if section_name not in {"news", "project_news"} and "/news" in absolute:
                    score -= 5
                if section_name == "projects":
                    score += _projects_link_bonus(text, absolute)
                    if score <= 0:
                        continue
                candidates.append((score, absolute))
            if not candidates:
                continue
            candidates.sort(key=lambda item: (-item[0], len(item[1])))
            # Лучший кандидат уже занят другим разделом — берём следующий.
            free = list(dict.fromkeys(candidate for _, candidate in candidates if candidate not in used_urls))
            url = free[0] if free else ""
            if not url:
                continue
            used_urls.add(url)
            sections.append(
                SectionSpec(
                    name=section_name,
                    url=url,
                    alternatives=tuple(free[1:3]) if section_name == "projects" else (),
                    item_selectors=DEFAULT_ITEM_SELECTORS
                    if section_name
                    in {
                        "projects",
                        "research",
                        "grants",
                        "partnerships",
                        "achievements",
                        "news",
                        "project_news",
                        "events",
                    }
                    else (),
                )
            )

        # Стандартные страницы «Сведения об образовательной организации».
        if not any(section.name == "leadership" for section in sections):
            parsed = utils.urlparse(base_url)
            standard = f"{parsed.scheme}://{parsed.netloc}{SVEDEN_SECTIONS['leadership']}"
            sections.append(SectionSpec(name="leadership", url=standard))
        if not any(section.name == "programs" for section in sections):
            parsed = utils.urlparse(base_url)
            standard = f"{parsed.scheme}://{parsed.netloc}{SVEDEN_SECTIONS['programs']}"
            sections.append(SectionSpec(name="programs", url=standard))
        if not any(section.name == "contacts" for section in sections):
            parsed = utils.urlparse(base_url)
            standard = f"{parsed.scheme}://{parsed.netloc}{SVEDEN_SECTIONS['contacts']}"
            sections.append(SectionSpec(name="contacts", url=standard))

        sections.sort(key=lambda section: SECTION_ORDER.get(section.name, 99))
        return sections

    def _sitemap_links(self, base_url: str) -> list[str]:
        """Читает /sitemap.xml и вложенные карты сайта (не более 5)."""

        parsed = utils.urlparse(base_url)
        root = f"{parsed.scheme}://{parsed.netloc}"
        queue = [f"{root}/sitemap.xml"]
        visited: set[str] = set()
        urls: list[str] = []
        while queue and len(visited) < 5:
            sitemap_url = queue.pop(0)
            if sitemap_url in visited:
                continue
            visited.add(sitemap_url)
            result = self._download_html(sitemap_url, "sitemap")
            if result is None:
                continue
            locations = re.findall(
                r"<loc>\s*([^<\s]+)\s*</loc>", result.text, re.IGNORECASE
            )
            for location in locations[:5000]:
                location = location.strip()
                if not location:
                    continue
                if location.lower().endswith(".xml"):
                    if len(queue) < 5:
                        queue.append(location)
                    continue
                if not is_same_domain(location, base_url):
                    continue
                # Для поиска разделов берём только «раздельные» URL:
                # статьи, карточки и глубокие страницы не должны
                # становиться разделом.
                path = utils.urlparse(location).path
                segments = [segment for segment in path.split("/") if segment]
                if (
                    path.lower().endswith((".html", ".htm", ".php"))
                    or len(segments) > 4
                    or re.search(r"\d{5,}", path)
                ):
                    continue
                urls.append(location)
        return dedupe_preserve(urls)[:5000]

    LIST_SECTIONS = {
        "projects",
        "research",
        "grants",
        "partnerships",
        "achievements",
        "news",
        "project_news",
        "events",
    }

    def _parse_section(self, section: SectionSpec) -> None:
        before = self._section_count(section.name)
        for page_url in self._section_page_urls(section):
            if self._cancelled():
                return
            doc, soup = self._get_page(
                page_url,
                section=section.name,
                content_selectors=section.content_selectors,
            )
            if doc is None or soup is None:
                continue
            if section.name in self.LIST_SECTIONS:
                doc, soup = self._expand_ajax_lists(page_url, doc, soup, section)
            self._dispatch_section(section, doc, soup)
        if section.name == "projects" and len(self._projects) == before and section.alternatives:
            alternative = replace(section, url=section.alternatives[0], alternatives=section.alternatives[1:])
            LOGGER.info("Проекты: нет данных с %s, пробую %s", section.url, alternative.url)
            self._parse_section(alternative)

    def _section_count(self, name: str) -> int:
        return {
            "projects": len(self._projects),
            "events": len(self._events),
            "news": len(self._news_mentions) + len(self._events) + len(self._projects),
        }.get(name, 0)

    def _expand_ajax_lists(
        self, page_url: str, doc: SourceDocument, soup: BeautifulSoup, section: SectionSpec
    ) -> tuple[SourceDocument, BeautifulSoup]:
        """Догружает списки, которые сайт заполняет скриптом.

        Пример — мероприятия УрФУ: в HTML только пустой
        ``<div class="events-container" data-url="/get-events/ru/events/" data-rows="3" …>``,
        а сами карточки браузер запрашивает с этого адреса, передавая
        остальные ``data-*`` атрибуты как параметры. Делаем тот же запрос
        обычным HTTP-клиентом (с robots.txt и лимитами) — без Chromium.
        """

        expanded = False
        for node in soup.find_all(True):
            if expanded and len(node.find_all(True)) > 0 and node.get("data-ajax-expanded"):
                continue
            if node.name in {"img", "script", "a", "iframe", "link", "source", "video", "audio", "form", "input"}:
                continue
            raw = next((node.get(attr) for attr in AJAX_URL_ATTRS if node.get(attr)), "")
            if not isinstance(raw, str) or not raw.strip() or node.get("data-ajax-expanded"):
                continue
            if len(node.get_text(" ", strip=True)) > 40:
                continue  # контейнер уже заполнен
            url = urljoin(doc.url or page_url, raw.strip())
            if not is_same_domain(url, page_url) or not is_probably_content_link(url):
                continue
            if re.search(r"/(?:fb|feedback|form|forms|search|login|auth|cart)(?:/|$)", utils.urlparse(url).path.lower()):
                continue
            params: dict[str, str] = {}
            for attr, value in node.attrs.items():
                if not attr.startswith("data-") or attr in AJAX_URL_ATTRS or not isinstance(value, str):
                    continue
                if len(value) > 300:
                    continue
                key = re.sub(r"-([a-z])", lambda m: m.group(1).upper(), attr[5:])
                if key.lower() in AJAX_PAGE_SIZE_KEYS and value.isdigit():
                    value = str(max(int(value), AJAX_MIN_PAGE_SIZE))
                params[key] = value
            full_url = url + (("&" if "?" in url else "?") + urlencode(params) if params else "")
            result = self.client.get(full_url)
            node["data-ajax-expanded"] = "1"
            if result is None or not (result.text or "").strip():
                continue
            fragment_html = result.text
            if "json" in (result.content_type or "").lower():
                try:
                    payload = json.loads(fragment_html)
                except ValueError:
                    continue
                fragment_html = next(
                    (str(payload.get(key)) for key in ("html", "content", "data", "items")
                     if isinstance(payload, dict) and isinstance(payload.get(key), str)),
                    "",
                )
            fragment = _make_soup(fragment_html)
            body = fragment.body or fragment
            children = [child for child in list(body.children)]
            # Берём только списки публикаций: в ответе должно быть хотя бы две
            # ссылки на отдельные страницы (форма обратной связи и прочие
            # виджеты с data-url сюда не проходят).
            detail_links = {
                canonical_url(anchor.get("href", ""), url)
                for anchor in body.find_all("a", href=True)
                if _is_detail_url(canonical_url(anchor.get("href", ""), url), page_url)
            }
            if not children or len(detail_links) < 2:
                continue
            for child in children:
                node.append(child.extract())
            expanded = True
            LOGGER.info("%s: догружен список со страницы %s (%s)", section.name, url, len(fragment_html))
            if sum(1 for marker in soup.find_all(attrs={"data-ajax-expanded": "1"})) >= 3:
                break
        if not expanded:
            return doc, soup

        cleaner_obj = HTMLCleaner(
            content_selectors=section.content_selectors
            or (self.profile.content_selectors if self.profile else ())
            or DEFAULT_CONTENT_SELECTORS,
            max_chars=self.settings.max_document_chars,
        )
        new_doc = cleaner_obj.to_document(
            str(soup), url=doc.url, section=section.name, content_type=doc.content_type
        )
        new_doc.retrieved_at = doc.retrieved_at
        new_doc.metadata.update({key: value for key, value in doc.metadata.items() if key == "cache_status"})
        new_doc.metadata["ajax_expanded"] = "true"
        key = (canonical_url(page_url), section.name)
        self._page_cache[key] = (new_doc, soup)
        if key in self._documents:
            self._documents[key] = new_doc
        return new_doc, soup

    def _section_page_urls(self, section: SectionSpec) -> list[str]:
        urls = [section.url]
        if (
            section.name not in self.LIST_SECTIONS
            or self.settings.max_pages_per_section <= 1
        ):
            return urls
        for page in range(2, self.settings.max_pages_per_section + 1):
            separator = "&" if "?" in section.url else "?"
            urls.append(f"{section.url}{separator}page={page}")
        return urls

    def _dispatch_section(
        self, section: SectionSpec, doc: SourceDocument, soup: BeautifulSoup
    ) -> None:
        if section.name == "about":
            self._parse_about(doc, soup)
        elif section.name == "leadership":
            self._parse_leadership(doc, soup)
        elif section.name == "contacts":
            self._parse_contacts(doc, soup)
        elif section.name == "programs":
            self._parse_programs(doc, soup)
        elif section.name == "projects":
            self._parse_projects(doc, soup, section)
        elif section.name in {"research", "grants", "partnerships", "achievements"}:
            self._parse_categorized(doc, soup, section)
        elif section.name == "news":
            self._parse_news(doc, soup, section)
        elif section.name == "events":
            self._parse_events(doc, soup, section)

    # ------------------------------------------------------------------
    # Загрузка и очистка
    # ------------------------------------------------------------------
    def _public_only(self) -> bool:
        """Клиент работает только с публичной сетью (запрос из API)."""

        session = getattr(self.client, "session", None)
        return getattr(session, "public_only", False) is True

    def _stealth(self) -> StealthFetcher:
        """Общий браузерный загрузчик: один браузер на весь запуск."""

        if self._fetcher is None:
            self._fetcher = StealthFetcher(
                timeout=min(self.settings.timeout, 30.0),
                enable_playwright=True,
                min_delay=max(1.0, self.settings.request_delay),
                public_only=self._public_only(),
                max_bytes=self.settings.max_response_bytes,
            )
        return self._fetcher

    def _spend_request(self) -> bool:
        """Резервная загрузка тратит общий лимит запросов на обход."""

        made = getattr(self.client, "_requests_made", 0)
        if not isinstance(made, int):
            return True
        if made >= self.settings.max_total_requests:
            return False
        self.client._requests_made = made + 1
        return True

    def _download_html(self, url: str, section: str) -> FetchResult | None:
        host = utils.urlparse(url).netloc.lower()
        if host in self._broken_hosts:
            # Only TLS failures select another transport. Never propagate the
            # last failure of an unrelated host into this decision.
            self.client.last_error = self.client.last_error_code = ""
        else:
            result = self.client.get(url)
            if result is not None or not self.settings.enable_playwright:
                return result
            if "SSL" in (self.client.last_error or ""):
                self._broken_hosts.add(host)
        return self._fallback_fetch(url, section)

    def _fallback_fetch(self, url: str, section: str) -> FetchResult | None:
        """Fallback на curl_cffi/Playwright, если requests не смог загрузить.

        Включается флагом ``--playwright`` (CLI) или в CRM-коллекторе:
        без браузерного транспорта сайты вроде msu.ru отдают 0 документов.
        Ответы 4xx/5xx и заглушки антибота не считаются страницей.
        """

        if self._cancelled() or not self.settings.enable_playwright:
            return None
        error_code = getattr(self.client, "last_error_code", "")
        last_error = str(getattr(self.client, "last_error", "") or "")
        # 404, запрет robots.txt, лимит запросов, таймаут и DNS браузер не
        # исправит. Резервный загрузчик сначала пробует curl_cffi, а Chromium
        # запускает только при JS-проверке, SPA или отказе TLS.
        if error_code in {"response_too_large", "cancelled", "access_denied", "captcha",
                          "host_cooldown", "http_retry_exhausted", "http_error"} or re.search(
            r"HTTP [45]\d\d|капч|Доступ запрещён|robots\.txt|лимит запросов|Public website required|"
            r"Timeout|timed out|NameResolution|Failed to resolve|ConnectionRefused",
            last_error,
        ):
            return None
        if self.settings.respect_robots:
            allowed, _ = self.client.robots.can_fetch(url)
            if not allowed:
                return None
        if not self._spend_request():
            self.client.last_error = "Достигнут лимит запросов на обход"
            return None
        response = self._stealth().get(url)
        if not response.ok or StealthFetcher.looks_blocked(response.status_code, response.text):
            if response.status_code:
                self.client.last_error = f"HTTP {response.status_code}: {url}"
                if StealthFetcher.looks_blocked(response.status_code, response.text):
                    self.client.last_error_code = "captcha"
                    self.client.last_error = f"Ограничение доступа или капча (HTTP {response.status_code}): {url}"
            return None
        LOGGER.info(
            "%s: requests недоступен, загружено через %s (%s)",
            section,
            response.engine,
            url,
        )
        return FetchResult(
            url=url,
            final_url=response.final_url or url,
            status_code=response.status_code,
            text=response.text,
            content_type=response.content_type,
        )

    def _fetch_raw(self, canonical: str, section: str) -> tuple[str, str, str, dict | None, bool] | None:
        """HTML страницы из кэша или сети: (html, final_url, content_type, запись кэша, свежая ли)."""

        if self._cancelled():
            return None
        if self._cache is not None:
            failure = self._cache.get_failure(canonical)
            if failure is not None and (not self.settings.enable_playwright or re.search(
                    r"капч|HTTP 429|Доступ запрещён|robots\.txt", str(failure.get("error", "")), re.I)):
                self._warnings.append(
                    f"{section}: пропущено после недавней ошибки "
                    f"({failure.get('error')}): {canonical}"
                )
                stale = self._cache.get_page(canonical, allow_stale=True)
                if stale and not utils.looks_like_block_page(str(stale["html"]), 200):
                    return (str(stale["html"]), str(stale.get("final_url") or canonical),
                            str(stale.get("content_type") or "text/html"), stale, False)
                return None
            if failure is not None:
                # После ошибки соединения можно повторить загрузку.
                LOGGER.info(
                    "%s: игнорирую прошлую ошибку (%s), пробую заново: %s",
                    section,
                    failure.get("error"),
                    canonical,
                )

        cached = self._cache.get_page(canonical) if self._cache else None
        if cached is not None and not utils.looks_like_block_page(str(cached.get("html") or ""), 200):
            LOGGER.info("CACHE %s", canonical)
            return (
                str(cached.get("html") or ""),
                str(cached.get("final_url") or canonical),
                str(cached.get("content_type") or "text/html"),
                cached,
                True,
            )

        result = self._download_html(canonical, section)
        if result is None:
            message = (
                f"{section}: {self.client.last_error or 'не удалось загрузить'} "
                f"({canonical})"
            )
            if re.search(r"Timeout|timed out|curl: \(28\)", self.client.last_error or "", re.I):
                self._timed_out_urls.add(canonical)
            if self._cache is not None:
                self._cache.set_failure(canonical, None, self.client.last_error)
            if self._store is not None:
                self._store.record_status(canonical, None, self.client.last_error)
            stale = (
                self._cache.get_page(canonical, allow_stale=True)
                if self._cache is not None
                else None
            )
            if stale is None or utils.looks_like_block_page(str(stale.get("html") or ""), 200):
                self._warnings.append(message)
                return None
            self._warnings.append(message + " — использую устаревшую копию из кэша")
            return (
                str(stale.get("html") or ""),
                str(stale.get("final_url") or canonical),
                str(stale.get("content_type") or "text/html"),
                stale,
                False,
            )

        if result.final_url and not is_same_domain(result.final_url, canonical):
            self._warnings.append(
                f"{section}: редирект на сторонний домен "
                f"{result.final_url} ({canonical}) — пропущено"
            )
            return None
        if result.content_type and not any(
            marker in result.content_type.lower()
            for marker in ("html", "xml", "text")
        ):
            self._warnings.append(
                f"{section}: пропущен не-HTML документ "
                f"{result.content_type}: {canonical}"
            )
            if self._store is not None:
                self._store.record_status(
                    canonical,
                    result.status_code,
                    f"пропущен не-HTML документ: {result.content_type}",
                )
            return None

        final_url = result.final_url or canonical
        content_type = result.content_type or "text/html"
        if self._cache is not None:
            self._cache.set_page(
                canonical, result.text, final_url, content_type, result.status_code
            )
        if self._store is not None:
            self._store.record_status(canonical, result.status_code, "")
        return result.text, final_url, content_type, None, False

    def _get_page(
        self,
        url: str,
        section: str,
        content_selectors: Sequence[str] = (),
    ) -> tuple[SourceDocument | None, BeautifulSoup | None]:
        if self._cancelled():
            return None, None
        canonical = canonical_url(url)
        key = (canonical, section)
        if key in self._page_cache:
            return self._page_cache[key]
        if canonical in self._failed_urls:
            return None, None
        if not utils.urlparse(canonical).netloc:
            self._failed_urls.add(canonical)
            return None, None

        # Одна страница может служить двум разделам (руководство и контакты
        # на /sveden/struct/): скачиваем один раз, а размечаем для каждого
        # раздела отдельно.
        raw = self._raw_pages.get(canonical)
        if raw is None:
            raw = self._fetch_raw(canonical, section)
            if raw is None:
                self._failed_urls.add(canonical)
                return None, None
        html, final_url, content_type, cache_entry, fresh_cache = raw

        if not html:
            self._warnings.append(f"{section}: пустой ответ ({canonical})")
            self._failed_urls.add(canonical)
            return None, None

        soup = _make_soup(html)
        cleaner_obj = HTMLCleaner(
            content_selectors=content_selectors
            or (self.profile.content_selectors if self.profile else ())
            or DEFAULT_CONTENT_SELECTORS,
            max_chars=self.settings.max_document_chars,
        )
        doc = cleaner_obj.to_document(
            html,
            url=final_url,
            section=section,
            content_type=content_type,
        )

        # Если HTML — пустая оболочка SPA (контент рисует JavaScript), пробуем
        # браузер. Короткая обычная страница браузера не требует.
        if (
            len(doc.text) < 200
            and self.settings.enable_playwright
            and canonical not in self._raw_pages
            and looks_like_spa_shell(html, content_type)
        ):
            rendered = self._render_with_playwright(canonical)
            if rendered and rendered != html:
                cache_entry = None
                html = rendered
                soup = _make_soup(html)
                doc = cleaner_obj.to_document(
                    html,
                    url=final_url,
                    section=section,
                    content_type=content_type,
                )
                if self._cache is not None:
                    self._cache.set_page(
                        canonical, html, final_url, content_type, 200
                    )
        self._raw_pages[canonical] = (html, final_url, content_type, cache_entry, fresh_cache)

        if cache_entry is not None:
            # Reprocessing a saved page is not a successful check of the website.
            try:
                retrieved_at = datetime.fromisoformat(
                    str(cache_entry.get("retrieved_at", "")).replace("Z", "+00:00")
                )
                if retrieved_at.tzinfo is None:
                    raise ValueError("Cache retrieval date has no timezone")
            except ValueError:
                self._warnings.append(f"{section}: кэш без достоверной даты получения ({canonical})")
                self._failed_urls.add(canonical)
                return None, None
            doc.retrieved_at = retrieved_at
            doc.metadata["cache_status"] = "cached" if fresh_cache else "stale"

        if not doc.text:
            self._warnings.append(
                f"{section}: после очистки не осталось текста ({canonical}). "
                "Возможно, контент рендерится JavaScript."
            )
        previous_hash = self._cache.get_text_hash(canonical) if self._cache else ""
        if self._cache is not None:
            self._cache.set_text_hash(canonical, doc.text_hash)
        if self._store is not None:
            if not previous_hash or previous_hash != doc.text_hash:
                self._store.save_document(
                    doc, self._university_name, self._official_domain
                )
        self._page_cache[key] = (doc, soup)
        self._documents[key] = doc
        return doc, soup

    def _render_with_playwright(self, url: str) -> str:
        """Опциональный рендеринг JS-страницы через общий браузер.

        Рендеринг идёт через тот же загрузчик, что и резервная загрузка:
        один браузер на запуск, учёт лимита запросов и (в API) запрет
        обращений к внутренней сети.
        """

        try:
            import playwright.sync_api  # type: ignore  # noqa: F401
        except ImportError:
            LOGGER.info("Playwright не установлен, рендеринг пропущен: %s", url)
            return ""
        if not self._spend_request():
            return ""
        response = self._stealth()._playwright_get(url, max(self.settings.timeout, 45.0))
        if not response.ok or StealthFetcher.looks_blocked(response.status_code, response.text):
            return ""
        if response.final_url and not is_same_domain(response.final_url, url):
            return ""
        LOGGER.info("Playwright отрендерил %s (%s символов)", url, len(response.text))
        return response.text

    # ------------------------------------------------------------------
    # Руководство
    # ------------------------------------------------------------------
    def _leadership_candidate_count(
        self, doc: SourceDocument, soup: BeautifulSoup
    ) -> int:
        """Сколько персон можно извлечь со страницы руководства."""

        rows = SvedenTableParser(doc.url).parse(soup)
        count = sum(
            1
            for row in rows
            if _looks_like_table_name(strip_name(row.get("name", "")))
        )
        if count < 2:
            count += len(self._leadership_from_text(doc))
        return count

    @staticmethod
    def _base_domain_url(url: str) -> str:
        """Стандартная страница структуры на основном домене вуза."""

        parsed = utils.urlparse(url)
        host = parsed.netloc.lower().split(":")[0]
        root = utils.registrable_domain(host)
        if host.startswith("www.") and host[4:] == root:
            root = host
        return f"{parsed.scheme or 'https'}://{root}/sveden/struct/"

    def _better_leadership_source(
        self, doc: SourceDocument, soup: BeautifulSoup
    ) -> tuple[SourceDocument, BeautifulSoup]:
        """Если раздел оказался оглавлением, идём на страницу структуры.

        На части сайтов ссылка «Руководство» ведёт на список органов
        управления, а ФИО лежат на официальной странице «Структура и органы
        управления». Признак — слишком мало извлечённых персон.
        """

        best_count = self._leadership_candidate_count(doc, soup)
        if best_count >= 5:
            return doc, soup

        candidates: list[tuple[int, str]] = []
        for anchor in soup.select("a[href]"):
            href = anchor.get("href") or ""
            text = normalize_whitespace(anchor.get_text(" ", strip=True)).lower()
            lowered = href.lower()
            if "структура и органы управления" in text:
                priority = 0
            elif "sveden/struct" in lowered:
                priority = 1
            elif re.search(r"/(?:official/)?struct(?:ure)?/?$", lowered):
                priority = 2
            else:
                continue
            url = canonical_url(href, doc.url)
            if not url or url == doc.url or not is_same_domain(url, doc.url):
                continue
            candidates.append((priority, url))

        # Ссылка «Руководство» может вести на поддомен (rector.kpfu.ru),
        # где есть только ректор. Официальный список — на /sveden/struct/
        # основного домена.
        candidates.append((3, self._base_domain_url(doc.url)))

        best_doc, best_soup = doc, soup
        seen: set[str] = set()
        for _, url in sorted(candidates)[:4]:
            if url in seen:
                continue
            seen.add(url)
            alt_doc, alt_soup = self._get_page(url, section="leadership")
            if alt_soup is None:
                continue
            count = self._leadership_candidate_count(alt_doc, alt_soup)
            if count > best_count:
                best_count = count
                best_doc, best_soup = alt_doc, alt_soup
                LOGGER.info("Руководство: использую страницу структуры %s", url)
                if count >= 5:
                    break
        return best_doc, best_soup

    def _remember_rector_link(
        self, soup: BeautifulSoup, page_url: str
    ) -> None:
        """Запоминает ссылку «Ректор» — из неё можно взять фото."""

        if self._rector_profile_url:
            return
        for anchor in soup.select("a[href]"):
            text = normalize_whitespace(anchor.get_text(" ", strip=True))
            if not re.fullmatch(
                r"\s*(?:и\.?\s*о\.?\s*)?ректор\s*", text, re.IGNORECASE
            ):
                continue
            url = canonical_url(anchor.get("href", ""), page_url)
            if url and is_same_domain(url, page_url):
                self._rector_profile_url = url
                return

    def _parse_leadership(self, doc: SourceDocument, soup: BeautifulSoup) -> None:
        self._remember_rector_link(soup, doc.url)
        doc, soup = self._better_leadership_source(doc, soup)
        self._remember_rector_link(soup, doc.url)
        table_parser = SvedenTableParser(doc.url)
        rows = table_parser.parse(soup)
        leaders: list[Leadership] = []

        email_counts: dict[str, int] = {}
        phone_counts: dict[str, int] = {}
        for row in rows:
            if row.get("email"):
                email_counts[row["email"]] = email_counts.get(row["email"], 0) + 1
            if row.get("phone"):
                phone_counts[row["phone"]] = phone_counts.get(row["phone"], 0) + 1

        for row in rows:
            name = strip_name(row.get("name", ""))
            position = _clean_position(row.get("position", ""))
            if not _looks_like_table_name(name):
                continue
            if not position and not row.get("email") and not row.get("phone"):
                continue

            email = row.get("email", "")
            phone = row.get("phone", "")
            position_rank = _position_rank(position)
            personal_email = bool(email) and _email_matches_name(email, name)
            generic_top_email = (
                bool(email)
                and position_rank <= 1
                and _mailbox(email) in GENERIC_MAILBOXES
            )
            is_acting = bool(
                re.search(r"\bи\.?\s*о\.?\b|исполняющ|врио|временно", position, re.IGNORECASE)
            )
            leader = Leadership(
                full_name=name,
                position=position,
                email=(
                    email
                    if email_counts.get(email, 0) == 1
                    and (personal_email or generic_top_email)
                    else None
                ),
                phone=phone if phone_counts.get(phone, 0) == 1 else None,
                address=row.get("address") or None,
                unit=row.get("unit") or None,
                source_url=doc.url,
                photo_url=row.get("photo_url") or None,
                status=(
                    ("и.о." if is_acting else "ректор")
                    if position_rank <= 0
                    else None
                ),
                reception_phone=(
                    phone if position_rank <= 0 and phone_counts.get(phone, 0) == 1 else None
                ),
                reception_email=(
                    email
                    if position_rank <= 0 and email_counts.get(email, 0) == 1
                    else None
                ),
                is_acting=is_acting,
            )
            leaders.append(leader)

            detail_url = row.get("site") or row.get("name_link")
            if (
                detail_url
                and detail_url.startswith("http")
                and _is_bio_like_url(detail_url)
            ):
                self._detail_urls.setdefault(name, detail_url)

            owner, owner_kind = _owner_from_row(row, email_counts.get(email, 99))
            if email:
                self._add_contact(
                    Contact(
                        type="email",
                        value=email,
                        owner=owner,
                        owner_kind=owner_kind,  # type: ignore[arg-type]
                        source_url=doc.url,
                        context=row.get("unit", ""),
                    )
                )
            if phone:
                self._add_contact(
                    Contact(
                        type="phone",
                        value=phone,
                        owner=owner,
                        owner_kind=owner_kind,  # type: ignore[arg-type]
                        source_url=doc.url,
                        context=row.get("unit", ""),
                    )
                )

        if len(leaders) < 2:
            leaders.extend(self._leadership_from_text(doc))

        # Один человек может встречаться в нескольких органах управления.
        # Оставляем самую «старшую» должность.
        merged: dict[str, Leadership] = {}
        for leader in leaders:
            key = _name_key(leader.full_name)
            if not key:
                continue
            existing = merged.get(key)
            if existing is None:
                merged[key] = leader
                continue
            if _position_rank(leader.position) < _position_rank(existing.position):
                # Сохраняем контакты и биографию более полной записи.
                leader.email = leader.email or existing.email
                leader.phone = leader.phone or existing.phone
                leader.office_phone = leader.office_phone or existing.office_phone
                leader.fax = leader.fax or existing.fax
                leader.office_number = leader.office_number or existing.office_number
                leader.office = leader.office or existing.office
                leader.bio = leader.bio or existing.bio
                leader.photo_url = leader.photo_url or existing.photo_url
                leader.status = leader.status or existing.status
                leader.reception_phone = (
                    leader.reception_phone or existing.reception_phone
                )
                leader.reception_email = (
                    leader.reception_email or existing.reception_email
                )
                if not leader.unit and existing.unit:
                    leader.unit = existing.unit
                merged[key] = leader
            else:
                existing.email = existing.email or leader.email
                existing.phone = existing.phone or leader.phone
                existing.office_phone = existing.office_phone or leader.office_phone
                existing.fax = existing.fax or leader.fax
                existing.office_number = (
                    existing.office_number or leader.office_number
                )
                existing.office = existing.office or leader.office
                existing.photo_url = existing.photo_url or leader.photo_url
                existing.status = existing.status or leader.status
                existing.reception_phone = (
                    existing.reception_phone or leader.reception_phone
                )
                existing.reception_email = (
                    existing.reception_email or leader.reception_email
                )
                existing.unit = existing.unit or leader.unit
                if not existing.source_url:
                    existing.source_url = leader.source_url

        self._leadership = sorted(
            merged.values(),
            key=lambda item: (_position_rank(item.position), item.full_name),
        )
        LOGGER.info(
            "Руководство: найдено %s записей (таблиц: %s)",
            len(self._leadership),
            len(rows),
        )

    def _enrich_rectorate(self) -> None:
        """Проректоры со страницы «Ректорат»/«Руководство».

        На многих сайтах (например, УрФУ) в «Структуре и органах управления»
        перечислены только руководители подразделений, а проректоры — на
        отдельной странице ректората. Ищем её по ссылкам главной страницы,
        страницы ректора и раздела руководства.
        """

        if not self._base_url:
            return
        if any(1 <= _position_rank(leader.position) <= 3 for leader in self._leadership):
            return
        pages = [self._base_url, self._rector_page_url, self._rector_profile_url]
        pages += [url for (url, section) in list(self._page_cache) if section == "leadership"]
        candidates: list[tuple[int, str]] = []
        for page in dict.fromkeys(url for url in pages if url):
            _, soup = self._get_page(page, section="leadership" if page != self._base_url else "homepage")
            if soup is None:
                continue
            for anchor in soup.select("a[href]"):
                text = normalize_whitespace(anchor.get_text(" ", strip=True)).lower()
                href = (anchor.get("href") or "").lower()
                if re.fullmatch(r"ректорат|руководство(?:\s+университета|\s+вуза)?|ректор и проректоры|проректоры|администрация", text):
                    priority = 0
                elif re.search(r"/(?:rectorate|rektorat|rectorat|administration|rukovodstvo|prorectors?)/?$", href):
                    priority = 1
                else:
                    continue
                url = canonical_url(anchor["href"], page)
                if is_same_domain(url, self._base_url):
                    candidates.append((priority, url))
        seen: set[str] = set()
        for _, url in sorted(candidates):
            if url in seen or len(seen) >= 3:
                continue
            seen.add(url)
            doc, _ = self._get_page(url, section="leadership")
            if doc is None:
                continue
            found = [
                leader
                for leader in self._leadership_from_cards(doc)
                if _position_rank(leader.position) <= KEY_LEADERSHIP_MAX_RANK
            ]
            if not any(1 <= _position_rank(leader.position) <= 3 for leader in found):
                continue
            known = {_name_key(leader.full_name): leader for leader in self._leadership}
            for leader in found:
                existing = known.get(_name_key(leader.full_name))
                if existing is not None:
                    existing.email = existing.email or leader.email
                    existing.phone = existing.phone or leader.phone
                    existing.office_phone = existing.office_phone or leader.office_phone
                    existing.office_number = existing.office_number or leader.office_number
                    continue
                self._leadership.append(leader)
                for contact_type, value in (("email", leader.email), ("phone", leader.office_phone)):
                    if value:
                        self._add_contact(Contact(type=contact_type, value=value, owner=leader.full_name,
                                                  owner_kind="person", source_url=doc.url, context=leader.position))
            LOGGER.info("Ректорат: %s записей со страницы %s", len(found), url)
            return

    def _leadership_from_cards(self, doc: SourceDocument) -> list[Leadership]:
        """Карточки «ФИО → должность → контакты» (страницы ректората)."""

        leaders: list[Leadership] = []
        current: Leadership | None = None
        for block in doc.blocks:
            text = normalize_whitespace(block.text)
            if not text:
                continue
            if len(text) <= 60 and looks_like_person_name(text):
                current = Leadership(full_name=strip_name(text), source_url=doc.url)
                leaders.append(current)
                continue
            if current is None:
                continue
            if not current.position and len(text) <= 160 and POSITION_START_RE.match(text):
                current.position = _clean_position(text)
                current.is_acting = bool(re.search(r"\bи\.?\s*о\.?\b|исполняющ|врио", text, re.IGNORECASE))
                continue
            values = _contacts_from_contact_text(text)
            if values.get("office_phone") and not current.office_phone:
                current.office_phone = values["office_phone"]
                current.phone = current.phone or values["office_phone"]
            if values.get("office_number") and not current.office_number:
                current.office_number = values["office_number"]
            emails = extract_emails(text)
            if emails and not current.email and (
                _email_matches_name(emails[0], current.full_name) or not _is_generic_email(emails[0])
            ):
                current.email = emails[0]
        return [leader for leader in leaders if leader.position]

    def _leadership_from_text(self, doc: SourceDocument) -> list[Leadership]:
        """Fallback для сайтов без стандартной таблицы."""

        leaders: list[Leadership] = []
        blocks = doc.blocks
        for index, block in enumerate(blocks):
            text = normalize_whitespace(block.text)
            if not text or not POSITION_START_RE.match(text):
                # Абзацы устава и новостей не должны становиться «ректоратом».
                continue
            name, position = _split_block_person(text)
            if name:
                leaders.append(
                    Leadership(
                        full_name=name,
                        position=truncate_text(position or text, 160),
                        source_url=doc.url,
                    )
                )
                continue
            # Должность в одной строке, ФИО — в соседней.
            neighbours = []
            if index > 0:
                neighbours.append(blocks[index - 1].text)
            if index + 1 < len(blocks):
                neighbours.append(blocks[index + 1].text)
            for neighbour in neighbours:
                neighbour_text = normalize_whitespace(neighbour)
                if POSITION_START_RE.match(neighbour_text):
                    # Соседняя строка — уже другой руководитель, не склеиваем.
                    continue
                names = find_person_names(neighbour)
                if names:
                    leaders.append(
                        Leadership(
                            full_name=names[0],
                            position=truncate_text(text, 160),
                            source_url=doc.url,
                        )
                    )
                    break
        return leaders

    # ------------------------------------------------------------------
    # Контакты
    # ------------------------------------------------------------------
    def _parse_programs(self, doc: SourceDocument, soup: BeautifulSoup) -> None:
        """Специальности из раздела «Образование» (/sveden/education/)."""

        found = parse_specialties(soup, doc.url)
        if not found:
            # Часто сам раздел — оглавление, а таблица программ на подстранице.
            for anchor in soup.select("a[href]"):
                href = (anchor.get("href") or "").lower()
                text = normalize_whitespace(anchor.get_text(" ", strip=True)).lower()
                if not (
                    re.search(r"eduop|education/(?:op|programs|napr)|obrazovatelnye-programmy", href)
                    or "реализуемых образовательных программ" in text
                    or text.startswith("образовательные программы")
                ):
                    continue
                url = canonical_url(anchor["href"], doc.url)
                if not is_same_domain(url, doc.url) or url == doc.url:
                    continue
                sub_doc, sub_soup = self._get_page(url, section="programs")
                if sub_soup is not None:
                    found = parse_specialties(sub_soup, sub_doc.url)
                if found:
                    break
        self._specialties = dedupe_specialties([*self._specialties, *found])
        LOGGER.info("Специальности: %s", len(self._specialties))

    def _parse_contacts(self, doc: SourceDocument, soup: BeautifulSoup) -> None:
        # Структурированные контакты из фрагментов (email/phone + владелец).
        for fragment in doc.fragments:
            for hint in fragment.contact_hints:
                self._add_contact(
                    Contact(
                        type="email" if hint.field == "contact.email" else "phone",
                        value=hint.value,
                        owner=hint.owner.label or "ВУЗ",
                        owner_kind=hint.owner.kind,
                        source_url=doc.url,
                        context=fragment.heading,
                    )
                )

        # Контакты из таблиц (если страница контактов — таблица).
        for row in SvedenTableParser(doc.url).parse(soup):
            name = strip_name(row.get("name", ""))
            owner = name if _looks_like_table_name(name) else row.get("unit") or "ВУЗ"
            kind = "person" if _looks_like_table_name(name) else "department"
            if row.get("email"):
                self._add_contact(
                    Contact(
                        type="email",
                        value=row["email"],
                        owner=owner,
                        owner_kind=kind,  # type: ignore[arg-type]
                        source_url=doc.url,
                        context=row.get("position", ""),
                    )
                )
            if row.get("phone"):
                self._add_contact(
                    Contact(
                        type="phone",
                        value=row["phone"],
                        owner=owner,
                        owner_kind=kind,  # type: ignore[arg-type]
                        source_url=doc.url,
                        context=row.get("position", ""),
                    )
                )

        # Адреса: строки, начинающиеся с «Адрес» или содержащие город и улицу.
        for block in doc.blocks:
            text = block.text
            if len(text) < 20 or len(text) > 300:
                continue
            lowered = text.lower()
            if lowered.startswith(("адрес", "почтовый адрес", "место нахождения")) or (
                re.search(r"\b(?:г\.|город)\s+[А-ЯЁ]", text)
                and re.search(
                    r"(?:ул\.|улица|пр\.|проспект|наб\.|площадь|пер\.)(?=\s|,|$)",
                    lowered,
                )
            ):
                address = re.sub(
                    r"^(?:почтовый\s+)?адрес(?:\s+места\s+нахождения)?\s*[:\-–—]?\s*",
                    "",
                    text,
                    flags=re.IGNORECASE,
                )
                address = re.sub(
                    r"\+?7?\s*\(?\d{3}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}",
                    "",
                    address,
                ).strip(" ,;")
                address = re.sub(
                    r"^[^:]{3,90}:\s*(?=\d{6})", "", address
                ).strip(" ,;")
                if 8 <= len(address) <= 250:
                    self._add_contact(
                        Contact(
                            type="address",
                            value=address,
                            owner="ВУЗ",
                            owner_kind="organization",
                            source_url=doc.url,
                        )
                    )

    @staticmethod
    def _contact_key(contact_type: str, value: str) -> tuple[str, str]:
        if contact_type == "phone":
            digits = utils.phone_key(value)
            if len(digits) >= 10:
                # «8 (495) …» из текста и «+7 (495) …» из таблицы — один номер.
                return contact_type, digits
        return contact_type, normalize_whitespace(value).lower()

    def _add_contact(self, contact: Contact) -> None:
        if contact.type == "phone":
            normalized = clean_phone(contact.value)
            if normalized and len(re.sub(r"\D", "", contact.value)) <= 11:
                contact.value = normalized
        key = self._contact_key(contact.type, contact.value)
        self._contact_owners.setdefault(key, set()).add(contact.owner or "ВУЗ")
        existing = self._contact_index.get(key)
        if existing is None:
            self._contact_index[key] = contact
            self._contacts.append(contact)
            return
        if OWNER_RANK.get(contact.owner_kind, 0) > OWNER_RANK.get(
            existing.owner_kind, 0
        ):
            existing.owner = contact.owner
            existing.owner_kind = contact.owner_kind
            existing.context = contact.context or existing.context
            existing.source_url = contact.source_url or existing.source_url

    # ------------------------------------------------------------------
    # Проекты, новости, мероприятия
    # ------------------------------------------------------------------
    def project_catalog(self, website: str, name: str, *, sber: bool):
        """Collect one independent catalogue without ingesting it into the fact workflow."""
        self._reset()
        if sber:
            self._collect_catalog(["projects"])
            return self._sber_projects, self._warnings + self._errors
        self.profile = self._resolve_profile(website, None)
        sections = [s for s in self.profile.sections if s.name == "projects"] if self.profile else []
        if not sections:
            card = self.parse(url=website, name=name, allowed_sections=("projects",))
            return card.projects, card.warnings + card.errors
        self._base_url = self.profile.url
        self._official_domain = utils.urlparse(self._base_url).hostname or ""
        self._university_name = name
        for section in sections:
            self._parse_section(section)
        return self._projects, self._warnings + self._errors

    def _collect_catalog(self, sections: Sequence[str]) -> None:
        if self.settings.use_sber_projects and "projects" in sections and not self._cancelled():
            self._sber_projects = collect_sber_projects(
                self._fetch_raw, self._warnings, max_items=self.settings.max_items_per_section,
                max_details=self.settings.max_item_documents if self.settings.fetch_item_pages else 0,
                cancelled=self._cancelled,
            )

    def _parse_projects(
        self, doc: SourceDocument, soup: BeautifulSoup, section: SectionSpec
    ) -> None:
        if not doc.text and not soup.select_one(".project-card, .pk-slide, table, details"):
            return
        if section.attribution_pattern and not re.search(section.attribution_pattern, doc.text, re.I):
            self._warnings.append(f"Участие вуза в перечисленных программах не подтверждено ({doc.url})")
            return
        cards = list(project_cards(soup, doc.url))
        items = cards or self._extract_items(doc, soup, section)
        if section.require_keywords:
            items = [
                item
                for item in items
                if _has_keyword(f"{item['title']} {item['description']}", PROJECT_TYPE_KEYWORDS)
            ]
        if not cards and len(items) < 2 and not section.require_keywords:
            # Страница-перечень: «заголовок проекта → руководитель, описание,
            # ссылка „О проекте“» (у УрФУ — «Прорывные научные проекты»).
            headed = self._items_from_headings(doc)
            if len(headed) > len(items):
                items = headed
        if section.attribution_pattern:
            items = [item for item in items if re.search(
                section.attribution_pattern, item["title"] + " " + item["description"], re.I)]
        items = self._enrich_items_with_pages(items[:self.settings.max_items_per_section], "projects", doc.url)
        for item in items:
            self._projects.append(self._project_from_item(item, doc))
        children = []
        for item in items:
            detail, page = self._page_cache.get((canonical_url(item["url"]), "projects"), (None, None))
            if detail and page and item.get("detail_url"):
                children.extend(self._project_from_item(child, detail)
                                for child in subprojects(page, item["title"], detail.url))
        # When space is limited, keep the parent projects and the most documented children.
        children.sort(key=lambda project: (bool(project.period), bool(project.status)), reverse=True)
        self._projects.extend(children[:max(0, self.settings.max_items_per_section - len(items))])
        if not items and not section.attribution_pattern:
            for item in self._items_from_blocks(doc, PROJECT_TYPE_KEYWORDS):
                self._projects.append(
                    self._project_from_item(item, doc, default_type="НИР")
                )
        self._projects = self._dedupe_projects(self._projects)
        LOGGER.info("Проекты: всего %s, найдено подпроектов %s", len(self._projects), len(children))

    def _parse_news(
        self, doc: SourceDocument, soup: BeautifulSoup, section: SectionSpec
    ) -> None:
        items = self._extract_items(doc, soup, section)
        # Пункт 8: новости старше 24 месяцев не нужны, если это не
        # информация о действующих проектах/партнёрствах.
        items = [item for item in items if not self._is_old_news(item["date"])]
        items = self._enrich_items_with_pages(items, "project_news", doc.url)
        items = [item for item in items if not self._is_old_news(item["date"])]
        for item in items:
            haystack = f"{item['title']} {item['description']}".lower()
            # Новость становится проектом, только если о проекте говорит её
            # заголовок: иначе любая новость с «исследованием» — «проект».
            if PROJECT_TITLE_RE.search(item["title"]):
                self._projects.append(self._project_from_item(item, doc))
            if SBER_RE.search(haystack) and COOPERATION_RE.search(haystack):
                # Сотрудничество со Сбером из новостей официального сайта.
                self._news_mentions.append(
                    NewsMention(
                        title=item["title"],
                        url=item.get("detail_url") or item["url"] or doc.url,
                        snippet=truncate_text(item["description"], 300),
                        date=item["date"] or None,
                        collected_at=item.get("collected_at") or doc.retrieved_at,
                        source="official_site",
                        query="",
                    )
                )
            if _has_keyword(item["title"], EVENT_TYPE_KEYWORDS):
                # Дата может быть опубликована только на странице события.
                # Не теряем само событие, если список пока не дал дату.
                self._events.append(
                    Event(
                        title=item["title"],
                        type=_classify(haystack, EVENT_TYPE_KEYWORDS, "не определено"),
                        date=item["date"] or None,
                        description=item["description"],
                        url=item["url"],
                        source_url=doc.url,
                    )
                )
        self._projects = self._dedupe_projects(self._projects)
        self._events = self._dedupe_events(self._events)
        LOGGER.info(
            "Новости: обработано %s, проектов %s, событий %s",
            len(items),
            len(self._projects),
            len(self._events),
        )

    def _parse_events(
        self, doc: SourceDocument, soup: BeautifulSoup, section: SectionSpec
    ) -> None:
        items = self._extract_items(doc, soup, section)
        items = self._enrich_items_with_pages(items, "events", doc.url)
        # Some calendars expose event cards as links without an extractable date,
        # while the date and title are still present together in the document text.
        # Always consult this fallback; an undated link must not suppress dated
        # paragraph/list-item candidates from the same page.
        # Абзацы без собственной ссылки принимаются только с датой: иначе
        # это пункты меню и описания разделов («Курсы подготовки к ОГЭ»).
        items.extend(
            item
            for item in self._items_from_blocks(doc, EVENT_TYPE_KEYWORDS, prefer_future=True)
            if item["date"]
        )
        for item in items:
            if not item["date"] and not _is_detail_url(item["url"], doc.url):
                # Дату события без даты можно узнать только на странице события.
                # Ссылка не на страницу события — это навигация, а не мероприятие.
                continue
            text = f"{item['title']} {item['description']}"
            self._events.append(
                Event(
                    title=item["title"],
                    type=_classify(text, EVENT_TYPE_KEYWORDS, "не определено"),
                    date=item["date"] or None,
                    description=item["description"],
                    url=item["url"],
                    source_url=doc.url,
                )
            )
        self._events = self._dedupe_events(self._events)
        LOGGER.info("Мероприятия: +%s (всего %s)", len(items), len(self._events))

    def _parse_categorized(
        self, doc: SourceDocument, soup: BeautifulSoup, section: SectionSpec
    ) -> None:
        """Разбор научной деятельности, грантов, партнёров и достижений."""

        items = self._extract_items(doc, soup, section)
        items = self._enrich_items_with_pages(items, section.name)
        if section.name == "research":
            for item in items:
                text = f"{item['title']} {item['description']}"
                head_match = HEAD_RE.search(text)
                self._research.append(
                    ResearchItem(
                        name=item["title"],
                        description=item["description"],
                        head=(
                            normalize_whitespace(head_match.group(1)).strip(" ,;")
                            if head_match
                            else None
                        ),
                        source_quote=truncate_text(
                            item["description"] or item["title"], 300
                        ),
                        url=item["url"],
                        source_urls=dedupe_preserve(
                            [item["url"], doc.url]
                        ),
                    )
                )
            self._research = self._dedupe_named(self._research)
        elif section.name == "grants":
            for item in items:
                self._grants.append(self._grant_from_item(item, doc))
            self._grants = self._dedupe_named(self._grants)
        elif section.name == "partnerships":
            for item in items:
                self._partnerships.append(self._partnership_from_item(item, doc))
            self._partnerships = self._dedupe_named(self._partnerships, "organization")
        elif section.name == "achievements":
            for item in items:
                self._achievements.append(
                    Achievement(
                        title=item["title"],
                        result=truncate_text(item["description"], 500),
                        source_quote=truncate_text(
                            item["description"] or item["title"], 300
                        ),
                        date=item["date"] or None,
                        url=item["url"],
                        source_urls=dedupe_preserve([item["url"], doc.url]),
                    )
                )
            self._achievements = self._dedupe_named(self._achievements, "title")
        LOGGER.info(
            "%s: +%s (всего %s)",
            section.name,
            len(items),
            len(
                {
                    "research": self._research,
                    "grants": self._grants,
                    "partnerships": self._partnerships,
                    "achievements": self._achievements,
                }[section.name]
            ),
        )

    def _project_from_item(
        self,
        item: dict[str, str],
        doc: SourceDocument,
        default_type: str = "не определён",
    ) -> Project:
        text = f"{item['title']} {item['description']}"
        partners = []
        partner_match = PARTNERS_RE.search(item["description"])
        if partner_match:
            partners = [
                part.strip(" ,;")
                for part in re.split(r"[,;]\s*", partner_match.group(1))
                if part.strip(" ,;")
            ]
        return Project(
            title=item["title"],
            parent_project=item.get("parent_project"),
            type=item.get("type") or _classify(text, PROJECT_TYPE_KEYWORDS, default_type),
            description=item["description"],
            partners=partners,
            source_quote=truncate_text(
                item["description"] or item["title"], 300
            ),
            **project_fields(item),
            collected_at=item.get("collected_at") or doc.retrieved_at,
            date=item["date"] or None,
            url=item["url"],
            source_url=item.get("detail_url") or doc.url,
            source_urls=dedupe_preserve([item.get("detail_url", ""), item["url"], doc.url]),
        )

    def _grant_from_item(
        self, item: dict[str, str], doc: SourceDocument
    ) -> Grant:
        text = f"{item['title']} {item['description']}"
        amount_match = AMOUNT_RE.search(text)
        organizer_match = ORGANIZER_RE.search(text)
        winners_match = WINNERS_RE.search(text)
        dates = [
            value
            for value in (
                parse_date(match.group(0))
                for match in re.finditer(
                    r"\b\d{1,2}[./]\d{1,2}[./]\d{2,4}\b|"
                    r"\b\d{1,2}\s+[а-яё]+\s+\d{4}\s*(?:г\.?)?",
                    text,
                    flags=re.IGNORECASE,
                )
            )
            if value
        ]
        winners: list[str] = []
        if winners_match:
            winners = [
                part.strip(" ,;")
                for part in re.split(r"[,;]\s*", winners_match.group(1))
                if part.strip(" ,;")
            ]
        return Grant(
            name=item["title"],
            organizer=(
                normalize_whitespace(organizer_match.group(1)).strip(" ,;")
                if organizer_match
                else None
            ),
            amount=(
                normalize_whitespace(amount_match.group(1)) if amount_match else None
            ),
            start_date=dates[0] if dates else item["date"] or None,
            end_date=dates[1] if len(dates) > 1 else None,
            winners=winners,
            description=item["description"],
            source_quote=truncate_text(item["description"] or item["title"], 300),
            url=item["url"],
            source_urls=dedupe_preserve([item["url"], doc.url]),
        )

    @staticmethod
    def _partnership_from_item(
        item: dict[str, str], doc: SourceDocument
    ) -> Partnership:
        text = f"{item['title']} {item['description']}"
        organization = item["title"]
        subject = item["description"]
        # «Партнёр: ...» / «Соглашение с ...» — уточняем организацию.
        match = re.search(
            r"(?:партн[её]р|соглашение с)\s*[:\-–—]?\s*([^.;\n]{3,160})",
            text,
            re.IGNORECASE,
        )
        if match:
            organization = normalize_whitespace(match.group(1)).strip(" ,;")
        return Partnership(
            organization=organization,
            subject=truncate_text(subject, 500),
            source_quote=truncate_text(subject or organization, 300),
            date=item["date"] or None,
            url=item["url"],
            source_urls=dedupe_preserve([item["url"], doc.url]),
        )

    def _enrich_items_with_pages(
        self, items: list[dict[str, str]], section_name: str, page_url: str = ""
    ) -> list[dict[str, str]]:
        """Догружает страницы публикаций: дата, текст и документ для LLM."""

        is_event_section = section_name == "events"
        if (
            not (self.settings.fetch_event_pages if is_event_section else self.settings.fetch_item_pages)
            or not self._base_url
        ):
            return items
        max_documents = (
            self.settings.max_event_documents
            if is_event_section
            else self.settings.max_item_documents
        )
        if max_documents <= 0:
            return items
        enriched: list[dict[str, str]] = []
        fetched = 0
        for item in items:
            if fetched >= max_documents:
                enriched.append(item)
                continue
            item_url = item.get("url", "")
            if not item_url or not is_same_domain(item_url, self._base_url or item_url):
                enriched.append(item)
                continue
            if item_url.rstrip("/") in {(self._base_url or "").rstrip("/"), page_url.rstrip("/")}:
                enriched.append(item)
                continue
            if is_event_section and page_url and not _is_detail_url(item_url, page_url):
                # Не скачиваем разделы сайта («Студентам», список сотрудников)
                # под видом страниц мероприятий: это не события и лишний текст для LLM.
                enriched.append(item)
                continue
            doc, detail_soup = self._get_page(item_url, section=section_name)
            fetched += 1
            if doc is None:
                enriched.append(item)
                continue
            item["detail_url"] = doc.url
            item["collected_at"] = doc.retrieved_at.isoformat()
            if section_name == "projects":
                item["details"] = item.get("details") or item["description"]
                if detail_soup and not detail_soup.find(id=re.compile(r"^(?:sub)?project\d+$")):
                    item["details"] += "\n" + doc.text[:2500]
            if section_name == "events" and not item.get("date"):
                # Event dates are distinct from article publication dates.
                # Read the event's startDate from its structured markup.
                event_date = self._event_start_date(detail_soup) if detail_soup else None
                if event_date:
                    item["date"] = event_date
            elif section_name != "events" and doc.published_at:
                item["date"] = doc.published_at.date().isoformat()
            if section_name != "events" and not doc.published_at and item.get("date"):
                try:
                    doc.published_at = datetime.fromisoformat(item["date"]).replace(
                        tzinfo=timezone.utc
                    )
                    if self._store is not None:
                        self._store.save_document(
                            doc, self._university_name, self._official_domain
                        )
                except ValueError:
                    pass
            if section_name == "projects" and len(item["description"]) < 40 and len(doc.text) > 40:
                item["description"] = truncate_text(" ".join(doc.text.split()), 600)
            elif section_name != "projects" and len(item.get("description", "")) < 200 and len(doc.text) > 200:
                item["description"] = truncate_text(doc.text, 700)
            enriched.append(item)
        return enriched

    @staticmethod
    def _event_start_date(soup: BeautifulSoup | Tag) -> str | None:
        """Extract the event date, never the date the page/article was published."""

        for node in soup.select('[itemprop~="startDate"], [data-start-date]'):
            value = (
                node.get("content")
                or node.get("data-start-date")
                or node.get("datetime")
                or node.get_text(" ", strip=True)
            )
            parsed = parse_date(str(value or ""))
            if parsed:
                return parsed

        def find_start_date(value: object) -> str | None:
            if isinstance(value, list):
                for child in value:
                    parsed = find_start_date(child)
                    if parsed:
                        return parsed
            elif isinstance(value, dict):
                types = value.get("@type", [])
                if isinstance(types, str):
                    types = [types]
                if any(str(item).lower().endswith("event") for item in types):
                    parsed = parse_date(str(value.get("startDate") or ""))
                    if parsed:
                        return parsed
                for child in value.values():
                    if isinstance(child, (dict, list)):
                        parsed = find_start_date(child)
                        if parsed:
                            return parsed
            return None

        for script in soup.select('script[type="application/ld+json"]'):
            try:
                payload = json.loads(script.string or script.get_text(" ", strip=True))
            except (TypeError, ValueError):
                continue
            parsed = find_start_date(payload)
            if parsed:
                return parsed

        for node in soup.select('time[datetime], [data-date]'):
            value = node.get("datetime") or node.get("data-date") or node.get_text(" ", strip=True)
            parsed = parse_date(str(value or ""))
            if parsed:
                return parsed
        return None

    def _is_old_news(self, value: str) -> bool:
        if not value or self.settings.news_window_months <= 0:
            return False
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return False
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        cutoff = utc_now() - timedelta(days=30 * self.settings.news_window_months)
        return parsed < cutoff

    @staticmethod
    def _dedupe_named(items: Iterable[object], attribute: str = "name") -> list[object]:
        result: list[object] = []
        seen: set[str] = set()
        for item in items:
            value = getattr(item, attribute, "")
            key = _title_key(str(value))
            if not key or key in seen:
                continue
            seen.add(key)
            result.append(item)
        return result

    def _extract_items(
        self,
        doc: SourceDocument,
        soup: BeautifulSoup,
        section: SectionSpec,
    ) -> list[dict[str, str]]:
        """Извлекает карточки/ссылки со страницы списка."""

        content_soup = _make_soup(doc.main_html) if doc.main_html else soup
        selectors = section.item_selectors or (
            DEFAULT_ITEM_SELECTORS
            if section.name in {"projects", "news", "events"}
            else ()
        )
        items: list[dict[str, str]] = []

        containers: list[Tag] = []
        for selector in selectors:
            try:
                containers.extend(content_soup.select(selector))
            except Exception:  # noqa: BLE001
                continue

        prefer_future = section.name == "events"
        if containers:
            for container in containers:
                item = self._item_from_container(container, doc.url, prefer_future=prefer_future)
                if item:
                    items.append(item)

        # Если карточки не дали результата (или их слишком мало), пробуем
        # ссылки напрямую — это устойчивее к незнакомой вёрстке. Но ссылка
        # должна вести на публикацию (подстраница раздела, id в адресе) или
        # иметь дату/описание: иначе это пункт меню («Студентам», «Стипендии»).
        if len(items) < 3:
            for anchor in content_soup.select("a[href]"):
                item = self._item_from_anchor(anchor, doc.url, prefer_future=prefer_future)
                if item and (
                    _is_detail_url(item["url"], doc.url)
                    or item["date"]
                    or len(item["description"]) >= 40
                ):
                    items.append(item)

        # Дедупликация и ограничение.
        deduped: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in items:
            key = _title_key(item["title"])
            url_key = item.get("url", "").split("#")[0]
            if not key or key in seen:
                continue
            if url_key and url_key in seen and url_key != doc.url:
                continue
            seen.add(key)
            if url_key:
                seen.add(url_key)
            deduped.append(item)

        # Убираем элементы навигации: слишком короткие/длинные заголовки.
        result = []
        for item in deduped:
            title = item["title"]
            if len(title) < 8 or len(title) > 300:
                continue
            if title.lower() in GENERIC_LINK_TITLES:
                continue
            if _is_navigation_like(title):
                continue
            if re.fullmatch(r"[\W\d_]+", title):
                continue
            result.append(item)
        return result[: self.settings.max_items_per_section]

    def _item_from_container(
        self, container: Tag, page_url: str, *, prefer_future: bool = False
    ) -> dict[str, str] | None:
        heading = container.find(["h1", "h2", "h3", "h4", "h5"])
        anchors = [
            anchor
            for anchor in container.find_all("a", href=True)
            if is_probably_content_link(anchor.get("href", ""))
            and len(normalize_whitespace(anchor.get_text(" ", strip=True))) >= 8
        ]
        if not anchors:
            return None
        # Предпочитаем ссылку внутри заголовка.
        anchor = None
        if heading:
            anchor = heading.find("a", href=True)
        if anchor is None:
            anchor = max(
                anchors,
                key=lambda node: len(
                    normalize_whitespace(node.get_text(" ", strip=True))
                ),
            )
        title = normalize_whitespace(
            (heading.get_text(" ", strip=True) if heading else "")
            or anchor.get_text(" ", strip=True)
        )
        url = canonical_url(anchor.get("href", ""), page_url)
        if not is_same_domain(url, page_url):
            return None
        return self._build_item(title, container, url, prefer_future=prefer_future)

    def _item_from_anchor(
        self, anchor: Tag, page_url: str, *, prefer_future: bool = False
    ) -> dict[str, str] | None:
        href = normalize_whitespace(anchor.get("href", ""))
        if not href or not is_probably_content_link(href):
            return None
        url = canonical_url(href, page_url)
        if not is_same_domain(url, page_url):
            return None
        title = normalize_whitespace(anchor.get_text(" ", strip=True))
        # Ссылка — часть заголовка («Доклад <a>Ксении Голубович …</a>»):
        # название мероприятия — весь заголовок, а не только текст ссылки.
        heading = anchor.find_parent(["h1", "h2", "h3", "h4", "h5"])
        if heading is not None:
            heading_text = normalize_whitespace(heading.get_text(" ", strip=True))
            if len(title) <= len(heading_text) <= 300:
                title = heading_text
        if len(title) < 8:
            return None
        container = self._closest_container(anchor)
        return self._build_item(title, container or anchor, url, prefer_future=prefer_future)

    def _build_item(
        self, title: str, container: Tag, url: str, *, prefer_future: bool = False
    ) -> dict[str, str] | None:
        title = _strip_leading_date(normalize_whitespace(title)).strip(" |•·—–-")
        if not title or title.lower() in GENERIC_LINK_TITLES:
            return None

        container_text = normalize_whitespace(container.get_text(" ", strip=True))
        description = container_text
        if title in description:
            description = description.replace(title, " ", 1)
        # Убираем дату из описания, если она уже выделена.
        if prefer_future:
            date_value = self._event_start_date(container) or parse_date(container_text, prefer_future=True)
        else:
            published = HTMLCleaner._published_at(container)
            dated = re.search(r"(?:^|опубликовано\s*:?\s*)(\d{1,2}\s+[а-яё]+\s+20\d\d|"
                              r"\d{1,2}[./]\d{1,2}[./]20\d\d|20\d\d-\d\d-\d\d)", container_text, re.I)
            date_value = published.date().isoformat() if published else None
            if not date_value and dated:
                date_value = parse_date(dated[1])
        if not date_value and prefer_future:
            date_value = self._group_heading_date(container)
        if date_value and prefer_future:
            description = re.sub(
                r"\b\d{1,2}[./]\d{1,2}[./]\d{2,4}\b", " ", description
            )
            description = re.sub(
                r"\b\d{1,2}\s+[а-яё]+\s+\d{4}\s*(?:г\.?)?", " ", description, flags=re.IGNORECASE
            )
        description = normalize_whitespace(description)
        description = truncate_text(description, 600)
        if description.lower() == title.lower():
            description = ""

        return {
            "title": title,
            "description": description,
            "date": date_value or "",
            "url": url,
        }

    @staticmethod
    def _closest_container(anchor: Tag) -> Tag | None:
        """Наименьший родитель, в котором есть текст помимо заголовка ссылки."""

        title_len = len(normalize_whitespace(anchor.get_text(" ", strip=True)))
        own_href = (anchor.get("href") or "").split("#")[0]
        current = anchor.parent
        best = None
        while isinstance(current, Tag) and current.name not in {"body", "html"}:
            text = normalize_whitespace(current.get_text(" ", strip=True))
            if len(text) > max(1200, title_len + 500):
                break
            # Родитель, в котором есть ссылки на другие публикации, — уже
            # список, а не карточка: дата и описание будут чужими.
            other_items = {
                (link.get("href") or "").split("#")[0]
                for link in current.find_all("a", href=True)
                if len(normalize_whitespace(link.get_text(" ", strip=True))) >= 8
            } - {own_href}
            if other_items:
                break
            best = current
            current = current.parent
        return best

    @staticmethod
    def _group_heading_date(container: Tag) -> str | None:
        """Дата из заголовка группы: «Сегодня, 27 ноября» над карточками анонсов.

        В календарях (ВШЭ) дата указана один раз над группой мероприятий
        одного дня, а в самих карточках её нет.
        """

        branch = container
        for ancestor in list(container.parents)[:5]:
            if not isinstance(ancestor, Tag):
                break
            for child in ancestor.find_all(["h2", "h3", "h4"], recursive=False):
                if child is branch or branch in child.parents:
                    break
                if branch.sourceline is not None and child.sourceline is not None and child.sourceline > branch.sourceline:
                    break
                parsed = parse_date(normalize_whitespace(child.get_text(" ", strip=True)), prefer_future=True)
                if parsed:
                    return parsed
            branch = ancestor
        return None

    @staticmethod
    def _items_from_headings(doc: SourceDocument) -> list[dict[str, str]]:
        """Пункты «заголовок + текст под ним» со страницы-перечня проектов."""

        blocks = [block for block in doc.blocks if block.text]
        headings = [index for index, block in enumerate(blocks) if block.kind == "heading"]
        items: list[dict[str, str]] = []
        for position, index in enumerate(headings):
            if position == 0 and index == 0:
                continue  # заголовок самой страницы
            title = normalize_whitespace(blocks[index].text)
            if not 15 <= len(title) <= 300 or title.lower() in GENERIC_LINK_TITLES:
                continue
            end = headings[position + 1] if position + 1 < len(headings) else len(blocks)
            body = [
                blocks[i].text
                for i in range(index + 1, end)
                if blocks[i].text.lower() not in GENERIC_LINK_TITLES
            ]
            description = normalize_whitespace(" ".join(body))
            # Под заголовком проекта — руководитель или описание; «Контакты
            # служб» и прочие подвалы без текста отбрасываются.
            if len(description) < 30 or _is_navigation_like(description):
                continue
            items.append(
                {
                    "title": title,
                    "description": truncate_text(description, 600),
                    "date": "",
                    "url": doc.url,
                }
            )
        return items[:30]

    @staticmethod
    def _items_from_blocks(
        doc: SourceDocument, keywords: dict[str, tuple[str, ...]], *, prefer_future: bool = False
    ) -> list[dict[str, str]]:
        """Fallback: абзацы с ключевыми словами проекта/мероприятия."""

        items: list[dict[str, str]] = []
        seen: set[str] = set()
        for block in doc.blocks:
            text = block.text
            if len(text) < 30 or len(text) > 800:
                continue
            if not _has_keyword(text, keywords):
                continue
            if _is_navigation_like(text):
                continue
            title = _first_sentence(text, 160)
            key = _title_key(title)
            if key in seen:
                continue
            seen.add(key)
            items.append(
                {
                    "title": title,
                    "description": truncate_text(text, 600),
                    "date": parse_date(text, prefer_future=prefer_future) or "",
                    "url": doc.url,
                }
            )
        return items[:30]

    @staticmethod
    def _similar_title(left: str, right: str) -> bool:
        if not left or not right:
            return False
        if left == right:
            return True
        return SequenceMatcher(None, left, right).ratio() >= 0.92

    @classmethod
    def _dedupe_projects(cls, projects: Iterable[Project]) -> list[Project]:
        result: list[Project] = []
        for project in projects:
            key = _title_key(project.title)
            if not key:
                continue
            duplicate = next(
                (
                    existing
                    for existing in result
                    if existing.parent_project == project.parent_project
                    and cls._similar_title(key, _title_key(existing.title))
                ),
                None,
            )
            if duplicate is None:
                result.append(project)
                continue
            best, other = sorted((duplicate, project), key=lambda p: len(p.description), reverse=True)
            best.partners = dedupe_preserve([*best.partners, *other.partners])
            best.source_urls = dedupe_preserve([*best.source_urls, *other.source_urls])
            if not best.direction or (best.direction_inferred and other.direction and not other.direction_inferred):
                best.direction, best.direction_inferred = other.direction, other.direction_inferred
            if not best.period:
                best.period, best.start_date, best.end_date = other.period, other.start_date, other.end_date
            best.status = best.status or other.status
            best.date = best.date or other.date
            result[result.index(duplicate)] = best
        result.sort(key=lambda item: (item.date or "", item.title), reverse=True)
        return result

    @classmethod
    def _dedupe_events(cls, events: Iterable[Event]) -> list[Event]:
        result: list[Event] = []
        for event in events:
            key = _title_key(event.title)
            if not key:
                continue
            duplicate = next(
                (
                    existing
                    for existing in result
                    if cls._similar_title(key, _title_key(existing.title))
                ),
                None,
            )
            if duplicate is None:
                result.append(event)
                continue
            if len(event.description) > len(duplicate.description):
                result[result.index(duplicate)] = event
        result.sort(key=lambda item: (item.date or "", item.title), reverse=True)
        return result[:40]

    # ------------------------------------------------------------------
    # «О ВУЗе» и биографии
    # ------------------------------------------------------------------
    def _parse_about(self, doc: SourceDocument, soup: BeautifulSoup | None = None) -> None:
        if self._about_doc is not None:
            return
        self._about_doc = doc

        # На страницах «Сведения об образовательной организации» основная
        # карточка организации — это блок с полным наименованием, ИНН/ОГРН
        # и адресом. Берём самый компактный такой блок: он информативнее
        # таблиц адресов филиалов.
        if soup is not None:
            candidates: list[tuple[int, Tag]] = []
            for node in soup.select("article, section, div, table"):
                text = normalize_whitespace(node.get_text(" ", strip=True))
                if not 200 <= len(text) <= 8000:
                    continue
                lowered = text.lower()
                # «инн» как отдельное слово: не «инновационный».
                markers = sum(
                    1
                    for marker in (
                        r"полное\s+наименование",
                        r"(?<![а-яё])инн(?![а-яё])",
                        r"(?<![а-яё])огрн(?![а-яё])",
                        r"(?<![а-яё])адрес(?![а-яё])",
                    )
                    if re.search(marker, lowered)
                )
                if markers >= 2:
                    candidates.append((len(text), node))
            if candidates:
                _, best = min(candidates, key=lambda item: item[0])
                about_text = normalize_whitespace(best.get_text(" ", strip=True))
                if len(about_text) >= 100:
                    self._about = truncate_text(about_text, 1500)
                    self._add_org_contacts(doc, self._about)
                    return

        paragraphs = [
            block.text
            for block in doc.blocks
            if block.kind in {"paragraph", "text"}
            and len(block.text) >= 100
            and not extract_emails(block.text)
            and "@" not in block.text
            and not _is_navigation_like(block.text)
        ]
        if not paragraphs:
            paragraphs = [
                block.text
                for block in doc.blocks
                if len(block.text) >= 100 and not _is_navigation_like(block.text)
            ]
        self._about = truncate_text(" ".join(paragraphs[:5]), 1500)
        self._add_org_contacts(doc, self._about)

    def _add_org_contacts(self, doc: SourceDocument, text: str) -> None:
        """Добавляет общие контакты вуза со страницы «О вузе»."""

        for email in extract_emails(text)[:5]:
            self._add_contact(
                Contact(
                    type="email",
                    value=email,
                    owner="ВУЗ",
                    owner_kind="organization",
                    source_url=doc.url,
                )
            )
        for phone in extract_phones(text)[:10]:
            self._add_contact(
                Contact(
                    type="phone",
                    value=phone,
                    owner="ВУЗ",
                    owner_kind="organization",
                    source_url=doc.url,
                )
            )

    def _enrich_bios(self) -> None:
        if not self.settings.fetch_bios or self.settings.max_bios <= 0:
            return

        candidates = sorted(
            enumerate(self._leadership),
            key=lambda pair: (_position_rank(pair[1].position), pair[0]),
        )
        attempted = 0
        for _, leader in candidates:
            if attempted >= self.settings.max_bios:
                break
            if leader.bio and leader.photo_url:
                continue
            attempted += 1

            bio = ""
            detail_url = self._detail_urls.get(leader.full_name)
            if detail_url:
                bio = self._bio_from_url(detail_url, leader)

            # Общие страницы биографий (например, /rector/biografiya)
            # относятся только к первому лицу вуза. Проректорам их
            # приписывать нельзя. Они также дают фото ректора.
            if self.profile and _position_rank(leader.position) <= 1:
                if not bio or not leader.photo_url:
                    for bio_url in self.profile.bio_urls:
                        candidate = self._bio_from_url(bio_url, leader)
                        bio = bio or candidate
                        if bio and leader.photo_url:
                            break

            if bio:
                leader.bio = leader.bio or bio
                leader.source_quote = leader.source_quote or truncate_text(bio, 300)

    def _enrich_aggregators(self, base_url: str) -> None:
        if not self.settings.use_aggregators:
            return
        sources = [
            source.strip().lower()
            for source in self.settings.aggregator_sources.split(",")
            if source.strip()
        ]
        if not sources and not self.settings.aggregator_url:
            return

        fetcher = StealthFetcher(
            timeout=min(self.settings.timeout, 20.0),
            enable_playwright=self.settings.enable_playwright,
        )
        if not self._university_name and not self._short_name:
            return
        short_name = self._short_name
        city = self.profile.city if self.profile else ""
        passports: list[AggregatorPassport] = []
        try:
            if self.settings.aggregator_url:
                service = AggregatorService(
                    fetcher, direct_url=self.settings.aggregator_url
                )
                passports.extend(
                    service.collect(
                        self._university_name, city=city, short_name=short_name
                    )
                )
            else:
                for source in sources:
                    profile_url = (
                        getattr(self.profile, f"{source}_url", "")
                        if self.profile
                        else ""
                    )
                    service = AggregatorService(
                        fetcher,
                        sources=(source,),
                        direct_url=profile_url,
                    )
                    passports.extend(
                        service.collect(
                            self._university_name,
                            city=city,
                            short_name=short_name,
                        )
                    )
        except Exception as exc:  # noqa: BLE001 - агрегатор не должен ронять сбор
            LOGGER.warning("Агрегаторы недоступны: %s", exc)
            self._warnings.append(f"Агрегаторы: {exc}")
        finally:
            fetcher.close()

        self._passports = passports
        self._passport = merge_passports(passports)
        if not passports:
            self._warnings.append(
                "Не удалось получить паспорт вуза из Вузопедии/Поступи.Онлайн"
            )
        else:
            LOGGER.info(
                "Паспорт вуза: %s",
                self._passport.model_dump(exclude_none=True)
                if self._passport
                else {},
            )

    def _enrich_rector_photo(self, rector: Leadership) -> None:
        """Достаёт фото ректора со страницы профиля, найденной на сайте."""

        fetcher = StealthFetcher(
            timeout=min(self.settings.timeout, 25.0),
            enable_playwright=self.settings.enable_playwright,
            public_only=self._public_only(),
        )
        try:
            profile = OfficialSiteDiscovery(fetcher).extract_rector(
                self._rector_profile_url
            )
        except Exception as exc:  # noqa: BLE001 - фото не критично
            LOGGER.warning("Не удалось прочитать профиль ректора: %s", exc)
            profile = None
        finally:
            fetcher.close()
        if profile is None:
            return
        if not _same_person(profile.full_name, rector.full_name):
            LOGGER.info(
                "Профиль %s не совпал с ректором %s",
                profile.full_name,
                rector.full_name,
            )
            return
        rector.photo_url = rector.photo_url or profile.photo_url
        rector.bio = rector.bio or profile.bio
        rector.reception_phone = rector.reception_phone or profile.reception_phone
        rector.reception_email = rector.reception_email or profile.reception_email
        if rector.photo_url:
            LOGGER.info("Фото ректора найдено в профиле: %s", rector.full_name)

    def _enrich_rector_from_web(self) -> None:
        """Находит сайт/страницу ректора автоматически и добавляет запись."""

        if not self.settings.rector_lookup:
            return
        degraded_site = self.source_timed_out(self._base_url) and sum(
            is_same_domain(url, self._base_url) for url in self._timed_out_urls
        ) >= 2
        if degraded_site and not any(_is_rector_position(item.position or "") for item in self._leadership):
            # The root and another official page timed out. Try the standard
            # disclosure page before spending time guessing rector URLs.
            managers = urljoin(self._base_url, "/sveden/managers/")
            self._parse_section(SectionSpec(name="leadership", url=managers))
            if self._cancelled():
                return
        parsed_rector = next(
            (
                item
                for item in self._leadership
                if _is_rector_position(item.position or "")
            ),
            None,
        )
        if parsed_rector is not None:
            if parsed_rector.photo_url:
                # Ректор уже найден на официальном сайте — не перекрываем его
                # результатом поиска, который может попасть на новость.
                LOGGER.info(
                    "Ректор уже найден на сайте: %s", parsed_rector.full_name
                )
                return
            if self._rector_profile_url:
                self._enrich_rector_photo(parsed_rector)
                if parsed_rector.photo_url:
                    return
        if not self._base_url and not self._university_name and not self._short_name:
            return
        fetcher = StealthFetcher(
            timeout=min(self.settings.timeout, 8.0 if degraded_site else 25.0),
            enable_playwright=self.settings.enable_playwright,
            public_only=self._public_only(),
        )
        try:
            # Известный официальный сайт не ищем заново: поиск может вернуть
            # чужой сайт и подменить им домен вуза.
            discovery = OfficialSiteDiscovery(fetcher)
            if degraded_site:
                known_pages = dict.fromkeys(self._failed_urls)
                known_pages.update({url: soup for (url, section), (_, soup) in self._page_cache.items()
                                    if section in {"homepage", "leadership", "contacts"}})
                self._warnings.append("Основной сайт отвечает с таймаутами: поиск страницы ректора ограничен ссылками и веб-поиском.")
                leader, site_url, rector_url = discovery.discover(
                    self._university_name, short_name=self._short_name, site_url=self._base_url,
                    known_pages=known_pages, skip_probes=True,
                )
            else:
                leader, site_url, rector_url = discovery.discover(
                    self._university_name, short_name=self._short_name, site_url=self._base_url,
                )
        except Exception as exc:  # noqa: BLE001 - поиск не должен ронять сбор
            LOGGER.warning("Автопоиск ректора не удался: %s", exc)
            return
        finally:
            fetcher.close()

        if rector_url:
            self._rector_page_url = rector_url
        if site_url and not self._base_url:
            self._discovered_site = site_url
        if not leader:
            self._warnings.append(
                "Не удалось автоматически найти страницу ректора и фото"
            )
            return
        if parsed_rector is not None and _same_person(parsed_rector.full_name, leader.full_name):
            # Тот же человек: ФИО и должность — из официальной структуры,
            # фото, биография и контакты — со страницы ректора.
            leader.full_name = parsed_rector.full_name
            leader.position = parsed_rector.position or leader.position
            leader.is_acting = parsed_rector.is_acting or leader.is_acting
        elif parsed_rector is not None:
            # Официальная таблица руководства надёжнее найденной страницы:
            # расхождение фиксируем, но ректора не подменяем.
            self._warnings.append(
                f"Ректор на странице {rector_url} ({leader.full_name}) не совпал с "
                f"«Структурой и органами управления» ({parsed_rector.full_name}); "
                "оставлен ректор из официальной структуры"
            )
            return

        # Не теряем уже собранное руководство: ставим проверенного ректора
        # первым, а остальные записи сохраняем.
        key = _name_key(leader.full_name)
        previous = {_name_key(item.full_name): item for item in self._leadership}
        existing = previous.get(key)
        if existing is not None:
            leader.bio = leader.bio or existing.bio
            leader.photo_url = leader.photo_url or existing.photo_url
            leader.unit = leader.unit or existing.unit
            leader.email = leader.email or existing.email
            leader.phone = leader.phone or existing.phone
            leader.office_phone = leader.office_phone or existing.office_phone
            leader.reception_email = (
                leader.reception_email or existing.reception_email
            )
            leader.reception_phone = (
                leader.reception_phone or existing.reception_phone
            )
        others = [
            item for item in self._leadership if _name_key(item.full_name) != key
        ]
        self._leadership = [leader, *others]
        if site_url and not self._official_domain:
            host = utils.urlparse(site_url).netloc.lower().split(":")[0]
            if host.startswith("www."):
                host = host[4:]
            self._official_domain = host
        for contact_type, value in (
            ("phone", leader.reception_phone or leader.phone),
            ("email", leader.reception_email or leader.email),
        ):
            if value:
                self._add_contact(
                    Contact(
                        type=contact_type,
                        value=value,
                        owner=leader.full_name,
                        owner_kind="person",
                        source_url=rector_url,
                        context="ректорат",
                    )
                )
        LOGGER.info(
            "Ректор найден автоматически: %s, фото: %s",
            leader.full_name,
            leader.photo_url or "нет",
        )

    def _enrich_news_mentions(self) -> None:
        if not self._university_name and not self._short_name:
            # Без названия фильтр релевантности пропустил бы любые новости о Сбере.
            return
        # Hand-picked publication URLs work even if search engines are unavailable.
        for url in self.settings.news_urls:
            if self._cancelled():
                return
            raw = self._fetch_raw(url, "project_news")
            if raw is None:
                continue
            html, final, content_type, cached, _ = raw
            doc = HTMLCleaner(max_chars=self.settings.max_document_chars).to_document(
                html, url=final, section="project_news", content_type=content_type)
            if cached:
                doc.retrieved_at = datetime.fromisoformat(cached["retrieved_at"].replace("Z", "+00:00"))
            mention = NewsSearch.from_document(doc, self._university_name, self._short_name)
            if mention and not self._is_old_news(mention.date):
                self._news_mentions.append(mention)
            else:
                self._warnings.append(f"Не подтверждена актуальная новость о сотрудничестве со Сбером ({url})")
        self._merge_news([])
        if not self.settings.use_news_search:
            return
        fetcher = StealthFetcher(
            timeout=self.settings.timeout,
            enable_playwright=self.settings.enable_playwright,
        )
        try:
            search = NewsSearch(
                fetcher,
                engine=self.settings.search_engine,
                timeout=self.settings.timeout,
                max_age_months=self.settings.news_window_months,
            )
            found = search.search(
                self._university_name or self._short_name,
                short_name=self._short_name,
                max_results=self.settings.max_news,
            )
            self._merge_news(found)
            if not self._news_mentions and search.outdated:
                latest = search.outdated[0]
                self._warnings.append(
                    f"Новостей о сотрудничестве со Сбером за последние "
                    f"{self.settings.news_window_months} мес. не найдено; последняя "
                    f"публикация: {latest.date} «{latest.title}» ({latest.url})"
                )
        except Exception as exc:  # noqa: BLE001 - поиск не должен ронять сбор
            LOGGER.warning("Поиск новостей о Сбере не удался: %s", exc)
            self._warnings.append(f"Поиск новостей о Сбере: {exc}")
        finally:
            fetcher.close()
        LOGGER.info("Новости о Сбере: %s", len(self._news_mentions))

    def _merge_news(self, found: list[NewsMention]) -> None:
        merged: dict[str, NewsMention] = {}
        for item in [*self._news_mentions, *found]:
            key = item.url.split("#")[0].rstrip("/")
            previous = merged.setdefault(key, item)
            if not previous.date and item.date:
                previous.date = item.date
        ordered = sorted(merged.values(), key=lambda item: item.date or "", reverse=True)
        self._news_mentions = ordered[:max(self.settings.max_news, len(self._news_mentions))]

    def collect_institution_documents(self, urls):
        """Explicit official reference sources, sharing normal crawl limits and TLS."""
        result = []
        for url in urls:
            doc, _ = self._get_page(url, section="about")
            if doc is not None:
                result.append(doc)
        return result

    def collect_pdf_documents(self, sources):
        """Explicit official PDF sources. Keep page selection and failures reviewable."""
        from .pdf_source import PDFSourceError, pdf_document
        result, errors = [], []
        for source in sources:
            url = str(source["url"])
            if not is_same_domain(url, self._base_url):
                errors.append("pdf_source_must_belong_to_official_domain")
                continue
            response = self.client.get(url)
            if response is None:
                errors.append("pdf_file_too_large" if self.client.last_error_code == "response_too_large" else "pdf_download_failed")
                continue
            if not is_same_domain(response.final_url or url, self._base_url):
                errors.append("pdf_redirect_must_belong_to_official_domain")
                continue
            try:
                result.append(pdf_document(response.content, url=response.final_url or url,
                    pages=source.get("pages"), max_chars=self.settings.max_document_chars,
                    max_bytes=self.settings.max_response_bytes))
            except PDFSourceError as exc:
                errors.append(str(exc))
        return result, errors

    def _bio_from_url(self, url: str, leader: Leadership) -> str:
        doc, soup = self._get_page(url, section="bio")
        if doc is None:
            return ""
        from .biography import mark_biography_subject
        mark_biography_subject(doc, leader.full_name)
        if soup is not None:
            photo = self._find_photo(soup, doc.url, leader.full_name)
            if photo and not leader.photo_url:
                leader.photo_url = photo
        return self._extract_bio_text(doc, leader.full_name, leader)

    @staticmethod
    def _find_photo(
        soup: BeautifulSoup, base_url: str, full_name: str
    ) -> str:
        """Ищет качественное фото человека в HTML страницы."""

        return utils.find_photo(soup, base_url, full_name)

    @staticmethod
    def _extract_bio_text(
        doc: SourceDocument,
        full_name: str,
        leader: Leadership | None = None,
    ) -> str:
        name_tokens = [
            token.lower()
            for token in re.findall(r"[А-ЯЁа-яёA-Za-z\-]{2,}", full_name)
            if len(token) >= 3
        ]
        blocks = [
            block.text
            for block in doc.blocks
            if block.kind in {"paragraph", "text", "quote"}
            and 80 <= len(block.text) <= 1200
            and not extract_emails(block.text)
            and "cookie" not in block.text.lower()
            and not _is_navigation_like(block.text)
        ]

        # Страница должна действительно относиться к этому человеку.
        # Иначе общая страница биографии ректора будет приписана проректору.
        doc_lowered = doc.text.lower()
        matched_tokens = sum(
            1 for token in set(name_tokens) if token in doc_lowered
        )
        if matched_tokens < min(2, len(set(name_tokens))):
            return ""

        # Контакты ищем на той же странице, но сохраняем их в поля
        # руководителя, а не в текст биографии.
        if leader is not None:
            UniversityParser._apply_bio_contacts(doc, leader)

        if not blocks:
            return ""

        # Биография должна либо упоминать человека, либо содержать
        # характерные для биографии маркеры. Иначе это текст раздела,
        # меню или новость — приписывать его руководителю нельзя.
        named = [
            block
            for block in blocks
            if any(token in block.lower() for token in name_tokens)
        ]
        topical = [
            block
            for block in blocks
            if any(keyword in block.lower() for keyword in BIO_TEXT_KEYWORDS)
        ]

        # Начинаем с абзаца «Родился/Родилась», чтобы биография не
        # обрезалась с середины (например, с записи об увольнении).
        start_index = next(
            (
                index
                for index, block in enumerate(blocks)
                if "родил" in block.lower()
            ),
            None,
        )
        if start_index is not None:
            selected = blocks[start_index : start_index + 3]
        else:
            relevant = [
                block
                for block in blocks
                if block in named or block in topical
            ]
            selected = relevant[:3]
        if not selected:
            return ""
        bio = truncate_text(" ".join(selected), 900)
        return bio if len(bio) >= 80 else ""

    @staticmethod
    def _apply_bio_contacts(doc: SourceDocument, leader: Leadership) -> None:
        """Переносит контакты со страницы биографии в поля руководителя."""

        merged: dict[str, str] = {}
        for chunk in _contact_chunks(doc):
            for key, value in _contacts_from_contact_text(chunk).items():
                merged.setdefault(key, value)

        # Резервный источник — структурированные подсказки очистителя.
        if not merged.get("office_phone"):
            for fragment in doc.fragments:
                for hint in fragment.contact_hints:
                    if hint.field != "contact.phone" or not hint.value:
                        continue
                    phone = clean_phone(hint.value)
                    if phone:
                        merged["office_phone"] = phone
                        break
                if merged.get("office_phone"):
                    break

        phone = merged.get("office_phone")
        if phone:
            leader.office_phone = phone
            leader.phone = leader.phone or phone

        fax = merged.get("fax")
        if fax:
            leader.fax = fax

        office_number = merged.get("office_number")
        if office_number:
            leader.office_number = office_number
            leader.office = leader.office or office_number

        email = merged.get("email")
        if (
            email
            and not _is_generic_email(email)
            and _email_matches_name(email, leader.full_name)
        ):
            leader.email = email
        elif leader.email and _is_generic_email(leader.email):
            # Служебный адрес (office@, info@) не должен выдаваться за личный.
            leader.email = None

        # Приёмная — только если телефон подписан как приёмная/секретарь;
        # личный рабочий телефон приёмной не является.
        for chunk in _contact_chunks(doc):
            if re.search(r"при[её]мн(?!ая\s+комисс|ой\s+комисс)|секретар|канцеляр", chunk, re.IGNORECASE):
                reception = clean_phone(chunk)
                if reception:
                    leader.reception_phone = leader.reception_phone or reception
                emails = [e for e in extract_emails(chunk)]
                if emails:
                    leader.reception_email = leader.reception_email or emails[0]
                break

        LOGGER.debug(
            "Контакты из биографии %s: телефон=%s, факс=%s, кабинет=%s, email=%s",
            leader.full_name,
            leader.office_phone,
            leader.fax,
            leader.office_number,
            leader.email,
        )

    # ------------------------------------------------------------------
    # Сборка карточки
    # ------------------------------------------------------------------
    def _build_card(
        self,
        base_url: str,
        name: str | None,
        profile: UniversityProfile | None,
        homepage_doc: SourceDocument | None,
    ) -> UniversityData:
        about_doc = self._about_doc
        if not self._about and homepage_doc is not None:
            paragraphs = [
                block.text
                for block in homepage_doc.blocks
                if block.kind in {"paragraph", "text"}
                and len(block.text) >= 100
                and not _is_navigation_like(block.text)
            ]
            self._about = truncate_text(" ".join(paragraphs[:4]), 1200)

        if not self._about and about_doc is not None:
            self._about = truncate_text(about_doc.text, 1200)

        if not base_url and self._discovered_site:
            base_url = self._discovered_site
        card_name = first_non_empty(
            [
                name,
                profile.name if profile else "",
                self._university_name,
                homepage_doc.title if homepage_doc else "",
                self._title_from_url(base_url),
            ]
        )
        address = self._extract_field(
            r"(?<![а-яё])адрес(?!\s+(?:электронн|эл\.|e-?mail|сайт|официальн|в\s+сети|страниц))"
            r"(?:\s+места\s+нахождения)?(?:\s+образовательной\s+организации)?\s*[:\-–—]?\s*([^\n]{10,250})"
        )
        address = re.split(
            r"\s+(?:режим|график работы|телефон|факс|e-?mail|электронная почта)\b",
            address,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].strip(" ,;")
        if not address:
            address = next(
                (
                    contact.value
                    for contact in self._contacts
                    if contact.type == "address"
                ),
                "",
            )
        address = re.sub(
            r"^(?:мест[оа]?\s*нахождения(?:\s+образовательной\s+организации)?"
            r"|образовательной\s+организации)\s*[:\-–—]?\s*",
            "",
            address,
            flags=re.IGNORECASE,
        ).strip(" ,;")
        inn = self._extract_field(r"\bИНН\s*[:\-№]?\s*(\d{10,12})")
        ogrn = self._extract_field(r"\bОГРН\s*[:\-№]?\s*(\d{13,15})")
        org_email = self._org_contact("email")
        org_phone = self._org_contact("phone")

        university = UniversityInfo(
            name=card_name,
            url=base_url,
            official_domain=self._official_domain,
            scraped_at=utc_now(),
            inn=inn or None,
            ogrn=ogrn or None,
            address=address or None,
            region=self._extract_region(address) or None,
            city=(
                (self._passport.city if self._passport else None)
                or (profile.city if profile and profile.city else None)
            ),
            status=(self._passport.status if self._passport else None),
            dormitory=(self._passport.dormitory if self._passport else None),
            military_department=(
                self._passport.military_department if self._passport else None
            ),
            faculties=(self._passport.faculties if self._passport else []),
            aggregator_url=(self._passport.url if self._passport else None),
            activity_areas=self._extract_activity_areas(self._about),
            email=org_email or None,
            phone=org_phone or None,
        )

        if not self._leadership and base_url and "leadership" in self._sections:
            self._warnings.append(
                "Руководство не найдено. Проверьте /sveden/struct/ или селекторы "
                "в config.py; возможно, контент рендерится JavaScript."
            )
        if not self._documents and base_url:
            self._errors.append("Не удалось получить ни одного документа источника")

        leadership = self._key_leadership()
        contacts = self._key_contacts(leadership)
        specialties = self._specialties or (self._passport.specialties if self._passport else [])
        if not specialties and "programs" in self._sections:
            self._warnings.append(
                "Специальности не найдены ни в разделе «Образование» сайта, ни в агрегаторах"
            )
        directions = cooperation_directions(
            specialties,
            [item.name for item in self._research],
            self._news_mentions,
        )
        return UniversityData(
            university=university,
            about=self._about,
            leadership=leadership,
            contacts=contacts,
            specialties=specialties,
            cooperation_directions=directions,
            projects=self._projects,
            sber_projects=self._sber_projects,
            grants=sorted(
                self._grants,
                key=lambda item: (item.start_date or "", item.name),
                reverse=True,
            )[:40],
            research=self._research[:40],
            units=self._build_units(leadership),
            partnerships=self._partnerships[:40],
            achievements=self._achievements[:40],
            events=self._events,
            passport=self._passport,
            passports=self._passports,
            news_mentions=self._news_mentions,
            documents=self._documents_for_llm(leadership),
            conflicts=self._collect_conflicts(),
            warnings=dedupe_preserve(self._warnings),
            errors=dedupe_preserve(self._errors),
            last_updated=utc_now(),
        )

    def _collect_conflicts(self) -> list[str]:
        """Фиксирует контакты, приписанные нескольким владельцам."""

        # _contacts хранит один владелец на контакт, поэтому все заявленные
        # владельцы копятся отдельно в _contact_owners.
        conflicts: list[str] = []
        values = {self._contact_key(c.type, c.value): c.value for c in self._contacts}
        for key, labels in self._contact_owners.items():
            contact_type = key[0]
            value = values.get(key, key[1])
            if len(labels) <= 1:
                continue
            conflicts.append(
                f"{contact_type} {value} приписан нескольким владельцам: "
                + ", ".join(sorted(labels)[:5])
            )
        return conflicts[:50]

    def _documents_for_llm(self, leadership: list[Leadership]) -> list[SourceDocument]:
        """Документы для нейросети без лишнего текста.

        Каждый фрагмент — отдельный запрос к GigaChat, а запросы идут
        последовательно. Страница «Структура и органы управления» крупного
        вуза — это сотни руководителей подразделений (у УрФУ ~93 тыс.
        символов, около половины всех запросов), хотя в карточку попадает
        только основное руководство. Поэтому из больших страниц руководства
        оставляем фрагменты о ректоре, проректорах и приёмной, а главную
        страницу (меню и лента новостей) не отправляем, если есть страница
        «Основные сведения».
        """

        documents = list(self._documents.values())
        has_about = any(doc.section == "about" and doc.text for doc in documents)
        surnames = {
            leader.full_name.split()[0].lower().replace("ё", "е")[:-1]
            for leader in leadership
            if leader.full_name and len(leader.full_name.split()[0]) > 3
        }

        def relevant(text: str) -> bool:
            folded = text.lower().replace("ё", "е")
            return bool(KEY_LEADERSHIP_TEXT_RE.search(folded)) or any(
                surname and surname in folded for surname in surnames
            )

        result: list[SourceDocument] = []
        for doc in documents:
            if doc.section == "homepage" and has_about:
                continue
            if doc.section == "leadership" and len(doc.text) > LEADERSHIP_FOCUS_MIN_CHARS:
                focused = focus_document(doc, relevant)
                if focused is not None:
                    LOGGER.info(
                        "Для нейросети: %s — %s из %s символов (только основное руководство)",
                        doc.url, len(focused.text), len(doc.text),
                    )
                    doc = focused
            result.append(doc)
        return result

    def _key_leadership(self) -> list[Leadership]:
        """Основное руководство для связи: ректор, президент, проректоры.

        Все найденные данные проверяются вручную перед презентацией, поэтому
        директоров центров, деканов и заведующих в карточку не включаем.
        """

        key = [
            leader
            for leader in self._leadership
            if _position_rank(leader.position) <= KEY_LEADERSHIP_MAX_RANK
            or _is_rector_position(leader.position or "")
        ]
        key.sort(key=lambda item: (_position_rank(item.position), item.full_name))
        if len(self._leadership) > len(key):
            LOGGER.info(
                "Руководство: оставлено %s основных из %s", len(key), len(self._leadership)
            )
        return key[: self.settings.max_leadership]

    def _key_contacts(self, leadership: list[Leadership]) -> list[Contact]:
        """Контакты вуза, приёмной и основного руководства (без подразделений)."""

        names = {_name_key(leader.full_name) for leader in leadership}
        positions = {normalize_whitespace(leader.position).lower() for leader in leadership if leader.position}
        result = []
        for contact in self._contacts:
            if contact.owner_kind == "organization" or contact.type == "address":
                result.append(contact)
            elif contact.owner_kind == "person" and _name_key(contact.owner) in names:
                result.append(contact)
            elif contact.owner_kind == "office" and (
                re.search(r"ректор|при[её]мн(?![а-яё]*\s+комисс)|канцеляр|общ[ийая]+\s+отдел", contact.owner, re.IGNORECASE)
                or normalize_whitespace(contact.owner).lower() in positions
            ):
                result.append(contact)
        result.sort(key=lambda contact: OWNER_RANK.get(contact.owner_kind, 0), reverse=True)
        return result[:40]

    def _build_units(self, leadership: list[Leadership] | None = None) -> list[Unit]:
        """Собирает подразделения из записей руководства."""

        groups: dict[str, list[Leadership]] = {}
        for leader in leadership if leadership is not None else self._leadership:
            name = normalize_whitespace(leader.unit or "")
            if len(name) < 3:
                continue
            groups.setdefault(name, []).append(leader)
        units: list[Unit] = []
        for name, leaders in groups.items():
            head = min(leaders, key=lambda item: _position_rank(item.position))
            contacts = dedupe_preserve(
                [
                    value
                    for value in (head.email, head.phone, head.office_phone)
                    if value
                ]
                + [
                    contact.value
                    for contact in self._contacts
                    if contact.owner == name
                    or (contact.context and name.lower() in contact.context.lower())
                ]
            )
            units.append(
                Unit(
                    name=name,
                    profile=head.position,
                    head=head.full_name,
                    contacts=contacts,
                    source_urls=dedupe_preserve([head.source_url]),
                )
            )
        units.sort(key=lambda item: item.name)
        return units[:200]

    def _org_contact(self, contact_type: str) -> str:
        candidates = [
            contact for contact in self._contacts if contact.type == contact_type
        ]
        for kind in ("organization", "office", "department"):
            for contact in candidates:
                if contact.owner_kind == kind:
                    return contact.value
        return candidates[0].value if candidates else ""

    def _extract_field(self, pattern: str) -> str:
        # Сначала краткое описание, затем полный текст страницы «Основные
        # сведения»: реквизиты часто стоят дальше первых 1500 символов.
        haystack = "\n".join(
            part for part in (self._about, self._about_doc.text if self._about_doc else "") if part
        )
        match = re.search(pattern, haystack, re.IGNORECASE)
        if match:
            return normalize_whitespace(match.group(1))
        return ""

    @staticmethod
    def _extract_region(address: str) -> str:
        value = normalize_whitespace(address)
        if not value:
            return ""
        lowered = value.lower()
        if "москв" in lowered:
            return "Москва"
        if "санкт-петербург" in lowered or "петербург" in lowered:
            return "Санкт-Петербург"
        match = re.search(
            r"(?:республик[а-яё]*|область|обл\.|край|регион)\s*[:\-–—]?\s*"
            r"([А-ЯЁ][А-ЯЁа-яё\- ]{2,60})",
            value,
        )
        if match:
            return normalize_whitespace(match.group(1)).strip(" ,;")
        match = re.search(
            r"([А-ЯЁ][А-ЯЁа-яё\-]{3,40})\s+область",
            value,
        )
        if match:
            return normalize_whitespace(match.group(1)).strip(" ,;")
        match = re.search(
            r"(?:\d{6}\s*,?\s*)?(?:г\.\s*)?([А-ЯЁ][А-ЯЁа-яё\-]{3,40})(?=\s*,|\s*$)",
            value,
        )
        return match.group(1) if match else ""

    @staticmethod
    def _extract_activity_areas(about: str) -> list[str]:
        text = normalize_whitespace(about)
        if not text:
            return []
        match = re.search(
            r"направлени[а-яё]*\s+деятельности[^.]{0,400}[.:]\s*([^.]{10,500})",
            text,
            re.IGNORECASE,
        )
        if not match:
            return []
        parts = [
            part.strip(" ,;")
            for part in re.split(r"[;,]\s*", match.group(1))
            if len(part.strip(" ,;")) >= 4
        ]
        return dedupe_preserve(parts)[:10]

    @staticmethod
    def _title_from_url(url: str) -> str:
        parsed = utils.urlparse(url)
        host = parsed.netloc.replace("www.", "")
        return host or url


# ----------------------------------------------------------------------
# Сохранение, сравнение версий, CLI
# ----------------------------------------------------------------------
def diff_cards(previous: dict | None, current: UniversityData) -> ChangeReport | None:
    """Сравнивает текущую карточку с предыдущим JSON-снимком."""

    if not previous:
        return None
    previous_university = previous.get("university") or {}
    previous_scraped = previous_university.get("scraped_at")
    previous_dt = None
    if previous_scraped:
        try:
            previous_dt = datetime.fromisoformat(str(previous_scraped).replace("Z", "+00:00"))
        except ValueError:
            previous_dt = None

    previous_leaders = {
        _name_key(item.get("full_name", "")): item.get("position", "")
        for item in previous.get("leadership", [])
        if item.get("full_name")
    }
    current_leaders = {
        _name_key(item.full_name): item.position for item in current.leadership
    }
    previous_projects = {
        _title_key(item.get("title", "")) for item in previous.get("projects", [])
    }
    previous_grants = {
        _title_key(item.get("name", "")) for item in previous.get("grants", [])
    }
    previous_events = {
        _title_key(item.get("title", "")) for item in previous.get("events", [])
    }

    report = ChangeReport(
        previous_scraped_at=previous_dt,
        new_leadership=[
            item.full_name
            for item in current.leadership
            if _name_key(item.full_name) not in previous_leaders
        ],
        removed_leadership=[
            item.get("full_name", "")
            for item in previous.get("leadership", [])
            if _name_key(item.get("full_name", "")) not in current_leaders
        ],
        changed_positions=[
            item.full_name
            for item in current.leadership
            if _name_key(item.full_name) in previous_leaders
            and previous_leaders[_name_key(item.full_name)] != item.position
        ],
        new_projects=[
            item.title
            for item in current.projects
            if _title_key(item.title) not in previous_projects
        ],
        new_grants=[
            item.name
            for item in current.grants
            if _title_key(item.name) not in previous_grants
        ],
        new_events=[
            item.title
            for item in current.events
            if _title_key(item.title) not in previous_events
        ],
    )
    return report


def save_results(
    card: UniversityData,
    output_dir: Path,
    slug: str | None = None,
) -> dict[str, Path]:
    """Сохраняет карточку, предыдущую версию и отчёт об изменениях."""

    slug = slugify(slug or card.university.name)
    directory = Path(output_dir) / slug
    directory.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    latest_path = directory / f"{slug}_card.json"
    previous = utils.load_json(latest_path)
    change_report = diff_cards(previous, card)

    card_path = directory / f"{slug}_card_{timestamp}.json"
    documents_path = directory / f"{slug}_documents_{timestamp}.json"
    llm_card_path = directory / f"{slug}_llm_card_{timestamp}.json"
    changes_path = directory / f"{slug}_changes_{timestamp}.json"

    utils.atomic_write_json(card_path, card.to_json_dict())
    # Lossless input for the workflow: keep IDs, timestamps, scopes and contact hints.
    utils.atomic_write_json(llm_card_path, card.model_dump(mode="json"))
    university_name = card.university.name
    official_domain = card.university.official_domain
    document_records = [
        document.to_llm_record(university_name, official_domain)
        for document in card.documents
    ]
    utils.atomic_write_json(
        documents_path,
        {
            "schema_version": "0.3",
            "institution": {
                "id": slug,
                "name": university_name,
                "official_domain": official_domain,
                "url": card.university.url,
            },
            "task": (
                "Извлеки из документов подтверждённые сведения для «Карточки ВУЗа»: "
                "руководство, контакты, проекты, гранты, научные направления, "
                "партнёрства, достижения и новости. Каждое утверждение должно "
                "сопровождаться ссылкой на источник; при отсутствии данных верни null."
            ),
            "output_schema": {
                "university_name": "string",
                "leadership": ["full_name", "position", "source_url"],
                "contacts": ["type", "value", "owner", "source_url"],
                "projects": [
                    "name",
                    "description",
                    "direction",
                    "status",
                    "period",
                    "duration",
                    "collected_at",
                    "partners",
                    "start_date",
                    "end_date",
                    "source_urls",
                ],
                "grants": [
                    "name",
                    "organizer",
                    "amount",
                    "start_date",
                    "end_date",
                    "winners",
                    "source_urls",
                ],
                "last_updated": "ISO-8601",
            },
            "documents": document_records,
        },
    )
    failed_run = bool(card.errors) and not card.leadership and not card.documents and not card.passports
    if failed_run and previous:
        # Неудачный запуск (сеть, блокировка) не должен затирать последний
        # хороший снимок: иначе следующее сравнение покажет ложные изменения.
        LOGGER.warning("Запуск без данных: %s не перезаписан", latest_path)
        change_report = None
    else:
        utils.atomic_write_json(latest_path, card.to_json_dict())

    paths = {
        "card": card_path,
        "latest": latest_path,
        "documents": documents_path,
        "llm_card": llm_card_path,
    }
    paths["projects"] = directory / f"{slug}_projects_{timestamp}.json"
    utils.atomic_write_json(paths["projects"], {
        "university": university_name, "collected_at": card.last_updated.isoformat(),
        "coverage": {"projects": project_coverage(card.projects),
                     "sber_projects": project_coverage(card.sber_projects)},
        **card.model_dump(mode="json", include={"projects", "sber_projects", "news_mentions", "warnings", "errors"}),
    })
    if change_report is not None:
        utils.atomic_write_json(changes_path, change_report.model_dump(mode="json"))
        paths["changes"] = changes_path
        if change_report.has_changes:
            LOGGER.info(
                "Изменения: новые руководители=%s, ушли=%s, новые проекты=%s, "
                "новые гранты=%s, новые события=%s",
                len(change_report.new_leadership),
                len(change_report.removed_leadership),
                len(change_report.new_projects),
                len(change_report.new_grants),
                len(change_report.new_events),
            )
        else:
            LOGGER.info("Изменений относительно предыдущего снимка нет")
    return paths


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Парсер сайтов вузов для AI-агента «Карточка ВУЗа».",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Примеры:\n"
            "  python -m backend.parser.main --list-profiles\n"
            "  python -m backend.parser.main --profile spbu --with-bios\n"
            "  python -m backend.parser.main --url https://example.ru --name \"Пример\"\n"
            "  python -m backend.parser.main --all\n"
        ),
    )
    target = parser.add_mutually_exclusive_group()
    target.add_argument(
        "--profile",
        action="append",
        choices=sorted(UNIVERSITY_PROFILES),
        help="Профиль вуза из config.py (можно повторять).",
    )
    target.add_argument("--all", action="store_true", help="Все профили из DEFAULT_BATCH_PROFILES.")
    target.add_argument("--url", help="URL сайта вуза без профиля.")
    target.add_argument(
        "--input-file",
        type=Path,
        default=None,
        help="Файл со списком вузов: URL, «Название, URL», CSV или JSON.",
    )
    parser.add_argument("--name", help="Название вуза (для --url).")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Каталог результатов (по умолчанию data/output).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=None,
        help="Пауза между запросами, секунды (минимум 2–3 рекомендуется).",
    )
    parser.add_argument(
        "--no-robots",
        action="store_true",
        help="Не проверять robots.txt (не рекомендуется).",
    )
    parser.add_argument(
        "--with-bios",
        action="store_true",
        help="Загружать биографии руководителей (по умолчанию включено).",
    )
    parser.add_argument(
        "--no-bios",
        action="store_true",
        help="Не загружать биографии (быстрее и меньше запросов).",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help="Максимум страниц на раздел (пагинация).",
    )
    parser.add_argument(
        "--max-item-docs",
        type=int,
        default=None,
        help="Сколько страниц публикаций догружать на раздел.",
    )
    parser.add_argument(
        "--news-months",
        type=int,
        default=None,
        help="Глубина новостей в месяцах (по умолчанию 24).",
    )
    parser.add_argument(
        "--no-cache", action="store_true", help="Отключить кэш страниц между запусками."
    )
    parser.add_argument(
        "--no-sqlite", action="store_true", help="Не сохранять документы в SQLite."
    )
    parser.add_argument(
        "--no-item-pages",
        action="store_true",
        help="Не догружать страницы отдельных публикаций.",
    )
    parser.add_argument(
        "--aggregator",
        choices=("auto", "vuzopedia", "postupi"),
        default=None,
        help="Агрегатор для паспорта вуза (по умолчанию оба).",
    )
    parser.add_argument(
        "--aggregator-url",
        default=None,
        help="Прямая ссылка на карточку вуза в агрегаторе.",
    )
    parser.add_argument(
        "--no-aggregators",
        action="store_true",
        help="Не запрашивать паспорт из Вузопедии/Поступи.Онлайн.",
    )
    parser.add_argument(
        "--sections",
        default=None,
        help="Разделы сайта через запятую (по умолчанию: " + ",".join(Settings().sections) + ").",
    )
    parser.add_argument(
        "--full-site",
        action="store_true",
        help="Обойти все найденные разделы сайта (гранты, мероприятия, достижения и т. д.).",
    )
    parser.add_argument(
        "--news-url", action="append", default=[], type=_news_url,
        help="Прямая ссылка на публикацию о сотрудничестве. Можно повторять.",
    )
    parser.add_argument(
        "--no-sber-projects", action="store_true", help="Не загружать отдельный каталог проектов Сбера.",
    )
    parser.add_argument(
        "--no-news-search",
        action="store_true",
        help="Не искать новости о сотрудничестве со Сбером.",
    )
    parser.add_argument(
        "--no-rector-lookup",
        action="store_true",
        help="Не искать автоматически страницу ректора и фото.",
    )
    parser.add_argument(
        "--no-playwright",
        action="store_true",
        help="Не рендерить страницы в браузере при блокировке или SPA-сайте.",
    )
    parser.add_argument(
        "--search-engine",
        choices=(
            "auto",
            "yandex",
            "google",
            "bing_news",
            "yahoo",
            "duckduckgo",
            "bing",
        ),
        default=None,
        help="Поисковый движок для новостей (по умолчанию auto).",
    )
    parser.add_argument(
        "--max-news",
        type=int,
        default=None,
        help="Сколько публикаций о Сбере сохранять (по умолчанию 5).",
    )
    parser.add_argument(
        "--playwright",
        action="store_true",
        help="Разрешить браузерный рендеринг JS-страниц (если установлен Playwright).",
    )
    parser.add_argument(
        "--log-level",
        default="WARNING",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Уровень журналирования (по умолчанию только предупреждения и ошибки).",
    )
    parser.add_argument("--log-file", type=Path, default=None, help="Файл журнала.")
    parser.add_argument(
        "--list-profiles",
        action="store_true",
        help="Показать доступные профили и выйти.",
    )
    return parser


def _news_url(value: str) -> str:
    parsed = utils.urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
        raise argparse.ArgumentTypeError("Ожидается URL публикации с http или https")
    return canonical_url(value)


def _settings_from_args(args: argparse.Namespace) -> Settings:
    settings = Settings.from_env()
    if args.output_dir:
        settings.output_dir = args.output_dir
    if args.delay is not None:
        settings.request_delay = max(1.0, args.delay)
    if args.no_robots:
        settings.respect_robots = False
    if args.with_bios:
        settings.fetch_bios = True
    if args.no_bios:
        settings.fetch_bios = False
    if args.max_pages is not None:
        settings.max_pages_per_section = max(1, args.max_pages)
    if args.max_item_docs is not None:
        settings.max_item_documents = max(0, args.max_item_docs)
    if args.news_months is not None:
        settings.news_window_months = max(0, args.news_months)
    if args.no_cache:
        settings.use_cache = False
    if args.no_sqlite:
        settings.use_sqlite = False
    if args.no_item_pages:
        settings.fetch_item_pages = False
    if args.aggregator and args.aggregator != "auto":
        settings.aggregator_sources = args.aggregator
    if args.aggregator_url:
        settings.aggregator_url = args.aggregator_url
    if args.no_aggregators:
        settings.use_aggregators = False
    if args.no_playwright:
        settings.enable_playwright = False
    if args.sections:
        settings.sections = tuple(part.strip() for part in args.sections.split(",") if part.strip())
    if args.full_site:
        settings.sections = ALL_SECTIONS
    if args.no_news_search:
        settings.use_news_search = False
    settings.news_urls = tuple(dict.fromkeys(args.news_url))
    if args.no_sber_projects:
        settings.use_sber_projects = False
    if args.no_rector_lookup:
        settings.rector_lookup = False
    if args.search_engine:
        settings.search_engine = args.search_engine
    if args.max_news is not None:
        settings.max_news = max(1, args.max_news)
    if args.playwright:
        settings.enable_playwright = True
    return settings


def load_university_list(path: Path) -> list[tuple[str | None, str | None, str | None]]:
    """Читает входной список вузов из JSON, CSV или текстового файла.

    Поддерживаются форматы:
    - ``https://university.ru`` — только URL;
    - ``Название, https://university.ru`` (CSV/TSV, разделитель ``|`` тоже);
    - JSON: список строк или объектов ``{"name": ..., "url": ...}``.
    """

    raw = path.read_text(encoding="utf-8-sig")
    targets: list[tuple[str | None, str | None, str | None]] = []
    if path.suffix.lower() == ".json":
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"Некорректный JSON в {path}: {exc}") from exc
        if isinstance(payload, dict):
            payload = payload.get("universities", [])
        for item in payload or []:
            if isinstance(item, str):
                targets.append((item.strip(), None, None))
            elif isinstance(item, dict):
                url = str(item.get("url") or item.get("site") or "").strip()
                name = str(item.get("name") or "").strip() or None
                if url:
                    targets.append((url, name, None))
        return [target for target in targets if target[0]]

    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in re.split(r"\s*[|;\t]\s*|\s*,\s*", line) if part.strip()]
        if len(parts) >= 2 and parts[-1].startswith(("http://", "https://")):
            targets.append((parts[-1], ", ".join(parts[:-1]) or None, None))
        elif parts and parts[0].startswith(("http://", "https://")):
            targets.append((parts[0], None, None))
    return targets


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.list_profiles:
        print("Доступные профили:")
        for key, profile in sorted(UNIVERSITY_PROFILES.items()):
            print(f"  {key:8s} {profile.name} — {profile.url}")
        return 0

    settings = _settings_from_args(args)
    log_file = args.log_file or (settings.log_dir / "parser.log")
    setup_logging(args.log_level, log_file)
    LOGGER.info("Журнал: %s", log_file)

    targets: list[tuple[str | None, str | None, str | None]] = []
    if args.all:
        for key in DEFAULT_BATCH_PROFILES:
            targets.append((None, None, key))
    elif args.input_file:
        targets.extend(load_university_list(args.input_file))
    elif args.profile:
        for key in args.profile:
            targets.append((args.url, args.name, key))
    elif args.url:
        targets.append((args.url, args.name, None))
    elif args.name:
        # Ссылка не нужна: официальный сайт найдётся автоматически.
        targets.append((None, args.name, None))
    else:
        parser.print_help()
        print(
            "\nУкажите --profile, --all, --url, --name или --input-file. "
            "Список профилей: --list-profiles"
        )
        return 2

    failures = 0
    for url, name, profile_key in targets:
        university_parser = UniversityParser(settings)
        try:
            card = university_parser.parse(url=url, name=name, profile=profile_key)
            slug = profile_key or slugify(card.university.name)
            paths = save_results(card, settings.output_dir, slug=slug)
            summary = card.summary()
            if card.warnings:
                for warning in card.warnings:
                    LOGGER.warning("%s: %s", summary["university"], warning)
            if card.errors:
                failures += 1
                for error in card.errors:
                    LOGGER.error("%s: %s", summary["university"], error)
                LOGGER.error("Сбор завершён с ошибками: вуз=%s, ошибок=%s, предупреждений=%s",
                             summary["university"], len(card.errors), len(card.warnings))
            elif card.warnings:
                LOGGER.warning("Сбор завершён с предупреждениями: вуз=%s, предупреждений=%s",
                               summary["university"], len(card.warnings))
            else:
                print(
                    "Всё успешно: вуз=%s, руководство=%s, контакты=%s, проекты=%s, мероприятия=%s, документов=%s"
                    % (summary["university"], summary["leadership"], summary["contacts"],
                       summary["projects"], summary["events"], summary["documents"]),
                    flush=True,
                )
        except KeyboardInterrupt:
            LOGGER.warning("Остановлено пользователем")
            return 130
        except Exception as exc:  # noqa: BLE001
            failures += 1
            LOGGER.exception("Не удалось обработать вуз %s: %s", profile_key or url, exc)
        finally:
            university_parser.close()

    return 1 if failures == len(targets) else 0


if __name__ == "__main__":
    raise SystemExit(main())
