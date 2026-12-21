import json
from datetime import datetime, timezone
from unittest.mock import Mock

from bs4 import BeautifulSoup
import pytest

from parser.cleaner import HTMLCleaner
from parser.config import SectionSpec, Settings
from parser.main import UniversityParser, save_results
from parser.news_search import NewsSearch
from parser.models import Project, UniversityData, UniversityInfo
from parser.sber_projects import ACADEMY, AGENT, DEGREES, EDUTORIA, SCHOOL, collect_sber_projects

URL = "https://example.ru/projects/"
STAMP = datetime(2026, 8, 12, tzinfo=timezone.utc)


@pytest.fixture
def parser():
    service = UniversityParser(Settings(use_cache=False, use_sqlite=False, use_aggregators=False,
        use_news_search=False, news_window_months=0, fetch_item_pages=False))
    service._base_url = "https://example.ru/"
    yield service
    service.close()


def parse(parser, html, section="projects"):
    doc = HTMLCleaner().to_document(html, url=URL, section=section)
    doc.retrieved_at = STAMP
    parser._dispatch_section(SectionSpec(name=section, url=URL), doc, BeautifulSoup(html, "lxml"))


def test_table_without_links_preserves_rows_and_explicit_fields(parser):
    parse(parser, """<main><table>
        <tr><th>Название проекта</th><th>Направление</th><th>Статус</th><th>Срок реализации</th><th>Описание</th></tr>
        <tr><td>Арктика</td><td>Экология</td><td>В работе</td><td>2025–2027</td><td>Мониторинг льда</td></tr>
        <tr><td>Спутники</td><td>Связь</td><td>Завершён</td><td>01.02.2024 — 31.12.2025</td><td>Радиосвязь</td></tr>
        </table></main>""")
    a, b = sorted(parser._projects, key=lambda x: x.title)
    assert (a.title, a.direction, a.status, a.period) == ("Арктика", "Экология", "В работе", "2025–2027")
    assert a.start_date is None and a.date is None and not a.direction_inferred
    assert (b.start_date, b.end_date) == ("2024-02-01", "2025-12-31")
    assert a.source_urls == b.source_urls == [URL]
    assert b.collected_at == STAMP


def test_no_cross_project_status_or_period(parser):
    parse(parser, """<main>
        <article class="project-card"><h3>Лаборатория ИИ</h3><span>Статус: реализуется</span>
        <p>Срок выполнения: 2025–2028</p></article>
        <article class="project-card"><h3>Развитие кампуса</h3><p>Заявки принимаются 12.02.2026.</p></article>
        </main>""")
    a, b = sorted(parser._projects, key=lambda x: x.title)
    assert a.direction_inferred and a.period == "2025–2028" and a.status == "реализуется"
    assert b.period is None and b.status is None and b.start_date is None


def test_partnership_requires_an_actual_name(parser):
    parse(parser, """<main>
        <article class="project-card"><h3>Арктический музей</h3><p>СПбГУ в партнерстве с МАГУ.</p></article>
        <article class="project-card"><h3>Экспертный анализ</h3><p>Изучение консорциумов и партнерств.</p></article>
        </main>""")
    projects = {p.title: p for p in parser._projects}
    assert projects["Арктический музей"].partners == ["МАГУ"]
    assert projects["Экспертный анализ"].partners == []


def test_slider_subprojects_inherit_source_but_keep_their_own_period(parser, monkeypatch):
    parser.settings.fetch_item_pages = True
    pages = {
        URL: """<header><a class="pk-slide" href="/brain"><p class="pk-slide__category">Стратегический проект</p>
          <h2 class="pk-slide__header">Нейротехнологии</h2></a></header><main>Новости</main>""",
        "https://example.ru/brain": """<main><div id="subproject1"><h3>Исследование мозга</h3>
            <h3>Цель</h3><p>Исследовать память</p><h3>Срок выполнения</h3><p>• 2024–2026 годы</p></div>
            <div id="subproject2"><h3>Другой подпроект</h3><h3>Цель</h3><p>Разработать модель</p></div></main>""",
    }
    monkeypatch.setattr(parser, "_fetch_raw", lambda url, section: (pages[url], url, "text/html", None, False))
    parser._parse_section(SectionSpec(name="projects", url=URL))
    projects = {p.title: p for p in parser._projects}
    assert len(projects) == 3
    child = projects["Исследование мозга"]
    assert child.parent_project == "Нейротехнологии" and child.period == "2024–2026 годы"
    assert child.url == "https://example.ru/brain#subproject1"
    assert projects["Нейротехнологии"].period is projects["Другой подпроект"].period is None


def test_alternate_section_after_failed_download(parser, monkeypatch):
    def fetch(url, section):
        if url == URL:
            return None
        return '<article class="project-card"><h2>Квантовый проект</h2></article>', url, "text/html", None, False
    monkeypatch.setattr(parser, "_fetch_raw", fetch)
    parser._parse_section(SectionSpec(name="projects", url=URL, alternatives=(URL + "list",)))
    assert parser._projects[0].source_url == URL + "list"


def test_program_directory_inside_header_requires_institution_link(parser):
    html = """<header><div class="mid1"><article class="project-card"><h2>Федеральный проект</h2>
      <p>Программа открыта для университетов России, заявки на участие принимаются со всей страны.</p>
      </article></div></header>"""
    doc = HTMLCleaner(content_selectors=(".mid1",)).to_document(html, url=URL, section="projects")
    assert "Программа открыта" in doc.text
    parser._parse_projects(doc, BeautifulSoup(html, "lxml"),
                           SectionSpec(name="projects", url=URL, attribution_pattern="РГГУ"))
    assert not parser._projects and any("не подтверждено" in message for message in parser._warnings)


def test_publication_is_not_project_start_and_unrelated_news_is_ignored(parser):
    parse(parser, """<main><article><h2><a href="/news/1">Сбер и вуз запустили проект «Университет»</a></h2>
      <time datetime="2026-03-12"></time><p>Соглашение подписали 18 января 2026.</p></article>
      <article><h2><a href="/news/2">Сбер изменил тарифы в офисе</a></h2></article></main>""", "news")
    news, = parser._news_mentions
    assert (news.url, news.date, news.collected_at) == ("https://example.ru/news/1", "2026-03-12", STAMP)
    project, = parser._projects
    assert project.date == news.date
    assert project.start_date is project.end_date is project.period is None


def test_news_date_from_article_metadata_and_visible_header():
    for html in ('<span class="chrome_a20_metaItem">03 Июн 2026</span>',
                 '<script type="application/ld+json">{"datePublished":"2026-06-03"}</script>'):
        assert HTMLCleaner._published_at(BeautifulSoup(html, "lxml")).date().isoformat() == "2026-06-03"
    assert HTMLCleaner._published_at(BeautifulSoup(
        '<main><time datetime="2026-06-03"></time><time datetime="2025-01-02"></time></main>', "lxml")) is None


def test_direct_news_works_without_search_and_checks_institution(parser, monkeypatch):
    parser.settings.news_urls = (URL, URL)
    parser._university_name = "Уральский федеральный университет"
    parser._short_name = "УрФУ"
    html = """<title>Сбер и УрФУ запустили лабораторию</title>
        <main><span class="news-date">12.03.2026</span><p>УрФУ и Сбер подписали соглашение о сотрудничестве.</p></main>"""
    monkeypatch.setattr(parser, "_fetch_raw", lambda url, section: (
        html, URL, "text/html", {"retrieved_at": STAMP.isoformat()}, True))
    parser._enrich_news_mentions()
    article, = parser._news_mentions
    assert article.date == "2026-03-12" and article.collected_at == STAMP
    assert article.url == URL and article.source == "publication"
    doc = HTMLCleaner().to_document(html, url=URL)
    assert NewsSearch.from_document(doc, "Томский политехнический университет", "ТПУ") is None
    assert not parser._documents


def test_catalog_is_separate_and_has_coverage(tmp_path):
    detail = "https://ms.21-school.ru/"
    pages = {
        AGENT: '<article><h2>Сторонний курс</h2><a href="https://other.ru/course">Курс</a></article>',
        SCHOOL: '<title>Школа 21 от Сбера</title><meta name="description" content="Цифровые технологии">',
        DEGREES: """<article><h3>Управление продуктами</h3><span class="x_cardCategory">Менеджмент</span>
                    <li>2 года</li><li>Магистратура</li><a href="https://ms.21-school.ru/">Подробнее</a></article>""",
        detail: '<meta name="description" content="Программа вуза">Старт обучения Сентябрь 2026. Сбор заявок на набор 2026 года завершён.',
        EDUTORIA: "Академия Edutoria — платформа обучения от Сбера.",
        ACADEMY: """<a href="/academy/courses/budget"><h3>Ведение бюджета</h3><p>Финансы для всех</p>
                  <p data-testid="duration-info">35 мин • 7 уроков</p></a>""",
    }
    fetch = Mock(side_effect=lambda url, section: (pages[url], url, "text/html", {"retrieved_at": STAMP.isoformat()}, True))
    warnings = []
    items = collect_sber_projects(fetch, warnings, max_items=10, max_details=1, cancelled=lambda: False)
    assert len(items) == 4 and len(warnings) == 1 and AGENT in warnings[0]
    assert all(item.collected_at == STAMP for item in items)
    assert items[1].period == "Сентябрь 2026 · 2 года" and items[1].status.endswith("завершён")
    assert items[1].direction == "Менеджмент" and items[1].source_urls == [detail, DEGREES]
    assert items[-1].duration == "35 мин" and items[-1].period is None
    card = UniversityData(university=UniversityInfo(name="Тест", url=URL), sber_projects=items)
    report = json.loads(save_results(card, tmp_path)["projects"].read_text(encoding="utf-8"))
    assert report["projects"] == [] and report["coverage"]["sber_projects"]["filled"]["period"] == 1
    assert report["coverage"]["sber_projects"]["filled"]["source_urls"] == 4


def test_deduplication_preserves_complementary_fields(parser):
    first = Project(title="Аналитика", description="Подробное описание", source_url=URL)
    other = Project(title=first.title, status="В работе", period="2022–2026", source_url=URL+"1")
    project, = parser._dedupe_projects([first, other])
    assert project.period == other.period and project.status == other.status
    assert project.source_urls == [URL, URL+"1"]
