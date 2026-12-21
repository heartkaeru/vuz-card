from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import Mock, call

import pytest
import requests

from parser.config import Settings
from parser.main import UniversityParser
from parser.stealth import StealthFetcher, needs_js_challenge
from parser.store import CrawlCache
from parser.utils import HttpClient, _parse_retry_after, looks_like_block_page

URL = "https://example.ru/news"


def response(status, body="ok", retry=None):
    item = Mock(status_code=status, url=URL, encoding="utf-8", headers={"Content-Type": "text/html"})
    if retry is not None:
        item.headers["Retry-After"] = retry
    item.iter_content.return_value = [body.encode()]
    return item


def client_for(*responses):
    session = Mock()
    session.get.side_effect = responses
    settings = Settings(respect_robots=False, max_retries=3, request_delay=0, delay_jitter=0,
                        use_cache=False, use_sqlite=False, enable_playwright=True)
    return HttpClient(settings, session=session)


def test_transient_errors_close_response_and_retry(monkeypatch):
    first, last = response(429, retry="4"), response(200)
    client = client_for(first, requests.Timeout(), last)
    sleep = Mock()
    monkeypatch.setattr("parser.utils.time.sleep", sleep)
    assert client.get(URL).text == "ok"
    assert client.last_error_code == client.last_error == ""
    assert sleep.call_args_list == [call(4), call(6)]
    first.close.assert_called_once()
    last.close.assert_called_once()


def test_retry_after_date_and_long_cooldown():
    future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=120), usegmt=True)
    assert 115 < _parse_retry_after(future) <= 120
    assert _parse_retry_after("NaN") is None
    client = client_for(response(503, retry=future), response(200))
    assert client.get(URL) is None
    assert client.get(URL + "/2") is None
    assert client.last_error_code == "host_cooldown"
    assert client.get("https://other.ru/").text == "ok"
    assert client.session.get.call_count == 2


def test_retries_obey_cancellation_and_budget():
    client = client_for(response(429, retry="20"))
    client.cancel_event = Mock()
    client.cancel_event.is_set.return_value = False
    client.cancel_event.wait.return_value = True
    assert client.get(URL) is None
    assert client.last_error_code == "cancelled"
    client.cancel_event.wait.assert_called_once_with(20)
    client = client_for(response(502, retry="0"))
    client.settings.max_total_requests = 1
    assert client.get(URL) is None and client.session.get.call_count == 1


@pytest.mark.parametrize("status,html", [
    (200, "Подтвердите, что вы не робот"),
    (403, "Доступ заблокирован"),
    (200, '<script>' + 'a' * 210000 + '</script><form action="/showcaptcha"></form>'),
    (503, "Verify you are human"),
], ids=["robot-check", "forbidden", "large-script", "human-check"])
def test_challenge_not_cached_or_sent_to_browser(status, html, tmp_path):
    client = client_for(response(status, html))
    parser = UniversityParser(client.settings, client=client)
    parser._cache = CrawlCache(tmp_path / "cache.json", 24)
    parser._stealth = Mock(side_effect=AssertionError("unexpected fallback"))
    assert parser._get_page(URL, "news") == (None, None)
    assert not parser._documents and not parser._cache.get_page(URL)
    assert client.session.get.call_count == 1 and parser._warnings
    assert StealthFetcher.looks_blocked(status, html)
    if status == 200:
        assert client.get(URL + "/next") is None
        assert client.last_error_code == "host_cooldown"
    parser.close()


def test_no_false_positive_on_feedback_form():
    html = '<main>Кафедра технологий</main><script src="/recaptcha.js"></script>'
    assert not looks_like_block_page(html, 200)
    assert not needs_js_challenge(403, "captcha checking your browser", {"server": "cloudflare"})
