import pytest

from parser.official_site import OfficialSiteDiscovery
from parser.stealth import StealthResponse


NAME = "Северный технический университет"


class Fetcher:
    def __init__(self, pages):
        self.pages = pages

    def get(self, url, **options):
        html = self.pages.get(url, "")
        return StealthResponse(url, 200 if html else 404, html, final_url=url)


@pytest.mark.parametrize("html", [
    f"<title>Новости города</title><h1>Городской портал</h1><article>{NAME} открыл лабораторию</article>",
    f"<title>Новости города</title><article><h1>{NAME}</h1> объявил о конференции.</article>",
    f'<title>Новости города</title><div class="news-item"><h1>{NAME}</h1></div>',
    f'<title>Новости города</title><div itemtype="https://schema.org/NewsArticle"><h1>{NAME}</h1></div>',
    f"<title>Каталог организаций</title><h1>Организации города</h1><p>{NAME}</p>",
    f"<title>Другой колледж</title><h1>Другой колледж</h1><p>Наш партнёр — {NAME}</p>",
])
def test_a_news_or_directory_mention_does_not_establish_website_identity(html):
    discovery = OfficialSiteDiscovery(Fetcher({"https://portal.example/": html}))
    assert discovery._verify_site("https://portal.example/", NAME) == ""


@pytest.mark.parametrize("html", [
    f"<title>{NAME} — официальный сайт</title><h1>Главная</h1>",
    f"<title>Главная</title><header><h1>{NAME}</h1></header>",
    f'<title>Главная</title><meta property="og:site_name" content="{NAME}">',
])
def test_institution_identity_in_page_branding_is_accepted(html):
    discovery = OfficialSiteDiscovery(Fetcher({"https://university.example/": html}))
    assert discovery._verify_site("https://university.example/", NAME) == "https://university.example/"


def test_search_skips_a_portal_and_keeps_looking_for_the_actual_institution(monkeypatch):
    pages = {
        "https://portal.example/": f"<title>Новости города</title><article>{NAME}</article>",
        "https://university.example/": f"<title>{NAME}</title>",
    }
    discovery = OfficialSiteDiscovery(Fetcher(pages))
    monkeypatch.setattr(discovery, "_wikipedia_site", lambda *args: "")
    monkeypatch.setattr(discovery, "_search", lambda query: [
        ("https://portal.example/news/institution", NAME), ("https://university.example/", NAME),
    ])
    assert discovery.find_site(NAME) == "https://university.example/"


def test_admissions_subdomain_does_not_replace_unavailable_main_site(monkeypatch):
    discovery = OfficialSiteDiscovery(Fetcher({
        "https://admissions.university.example/": f"<title>Приёмная комиссия — {NAME}</title>",
    }))
    monkeypatch.setattr(discovery, "_wikipedia_site", lambda *args: "")
    monkeypatch.setattr(discovery, "_search", lambda query: [
        ("https://admissions.university.example/", NAME),
    ])
    assert discovery.find_site(NAME) == ""
    discovery.fetcher.pages["https://www.university.example/"] = f"<title>{NAME}</title>"
    assert discovery.find_site(NAME) == "https://www.university.example/"


def test_search_can_use_subdomain_with_its_own_institution_disclosure(monkeypatch):
    site = "https://college.university.example/"
    discovery = OfficialSiteDiscovery(Fetcher({
        site: f"<title>{NAME}</title>",
        site + "sveden/common/": f'<p itemprop="fullName">{NAME}</p>',
    }))
    monkeypatch.setattr(discovery, "_wikipedia_site", lambda *args: "")
    monkeypatch.setattr(discovery, "_search", lambda query: [(site, NAME)])
    assert discovery.find_site(NAME) == site
