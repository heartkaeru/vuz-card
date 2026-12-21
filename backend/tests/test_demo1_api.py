import io
import json
from datetime import timedelta
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from gigachat.models import Choices, Messages
from pptx import Presentation

from app.api.v1.ai import get_collector, get_pipeline, get_repository
from app.auth.security import create_access_token
from app.main import app
from app.services.llm.models import ContactOwner, EntitySubject, FactField
from app.services.llm.pipeline import AssistantPipeline
from database.demo1_store import DemoRepository
from database.llm_store import stamp
from examples.llm.workflow_demo import example_card
from parser.models import UniversityData


class DemoProvider:
    name = "fixture"
    model = "offline-api-test"

    async def complete(self, system, payload, schema):
        if "proposed_action" in payload:
            return '{"decision":"execute"}'
        if "fragments" in payload:
            return json.dumps({"facts": [{"subject": {"person_name": "Иванов Иван Иванович"},
                "field": "appointment.position", "value": "Ректор",
                "fragment_ids": [payload["fragments"][0]["fragment_id"]]}], "gaps": []})
        statement = {"text": "; ".join(f["value"] for f in payload["facts"]),
                     "fact_ids": [f["fact_id"] for f in payload["facts"]]}
        return json.dumps({"brief_sections": [{"title": "Руководство", "statements": [statement]}],
            "slides": [{"title": "Руководство и контакты", "theses": [statement]}], "questions": []})


def scripted_tools(*calls):
    """Controlled tool choices, independent of production language understanding."""
    replies = iter(calls)

    class ScriptedProvider(DemoProvider):
        async def chat(self, messages, **options):
            name, arguments = next(replies)
            assert options["function_call"] == "auto"
            return Choices(index=0, finish_reason="function_call", message=Messages(
                role="assistant", function_call={"name": name, "arguments": arguments},
            ))

    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(ScriptedProvider())


@pytest.fixture
def api_client(tmp_path):
    repository = DemoRepository(tmp_path / "registry.sqlite3")
    calls = []
    def collect(website, name, leadership_url=None, **source_options):
        calls.append(website)
        return example_card()
    app.dependency_overrides[get_repository] = lambda: repository
    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(DemoProvider())
    app.dependency_overrides[get_collector] = lambda: collect
    with TestClient(app) as client:
        yield client, repository, calls
    app.dependency_overrides.clear()


def collected(client):
    response = client.post("/api/v1/ai/cards", json={"name": "Учебный пример", "city": "Город N",
                                                     "website": "https://university.example/"})
    assert response.status_code == 201, response.text
    card = response.json()
    response = client.post(f"/api/v1/ai/cards/{card['id']}/refresh", json={"version": 1, "request_key": "collect-one"})
    assert response.status_code == 202, response.text
    job = client.get(f"/api/v1/ai/jobs/{response.json()['job_id']}").json()
    assert job["status"] == "completed", job
    run = client.get(f"/api/v1/ai/runs/{job['result']['run_id']}").json()
    return card, run


def test_sources_preview_preserves_pages_dates_and_filters_links(api_client, monkeypatch):
    client, repository, _ = api_client
    _, run = collected(client)
    path = "/api/v1/ai/runs/" + run["run_id"] + "/sources"
    assert client.get(path).status_code == 200
    snapshot = {"documents": [{"url": "https://university.example/report.pdf", "file_sha256": "digest",
                "text": "First\n\nSecond page", "metadata": {"pdf_ocr_pages": "5", "pdf_selected_pages": "1,5"},
                "fragments": [{"page_number": 1, "start": 0, "end": 5}, {"page_number": 5, "start": 7, "end": 13},
                              {"page_number": 5, "start": 14, "end": 18}]}],
                "news_mentions": [{"title": "News", "date": "2026-07-07", "collected_at": "2026-12-20",
                                   "url": "https://university.example/news/"}, {"url": "javascript:void(0)"}]}
    monkeypatch.setattr(repository, "source_card", lambda run_id: snapshot)
    data = client.get(path).json()
    assert data["pdf"][0]["pages"] == [{"number": 1, "text": "First", "ocr": False},
                                       {"number": 5, "text": "Second page", "ocr": True}]
    assert data["news"] == snapshot["news_mentions"][:1]


def test_separate_project_catalogues(api_client, monkeypatch):
    from parser.models import Project
    from parser.main import UniversityParser
    client, repository, _ = api_client
    card, run = collected(client)
    path = "/api/v1/ai/cards/" + card["id"] + "/projects"
    old = Project(title="Archived", url="https://old.example/course", source_url="https://old.example/")
    repository.save_project_catalog(None, [old], [])

    def catalog(self, website, name, *, sber):
        if sber:
            return [Project(title="Course", url="https://new.example/")], ["timeout (https://old.example/)"]
        assert not self.settings.use_sber_projects
        return [Project(title="Lab", period="2023", source_url=website)], []

    monkeypatch.setattr(UniversityParser, "project_catalog", catalog)
    for source in ("sber", "university"):
        result = client.post(path + "/" + source)
        assert result.status_code == 202 and source in result.json()["updating"]
    data = client.get(path).json()
    assert data["updating"] == []
    assert data["university"]["items"][0]["period"] == "2023"
    assert [p["title"] for p in data["sber"]["items"]] == ["Course", "Archived"]
    assert data["sber"]["items"][1]["stale"]
    assert repository.get(run["run_id"]).revision == run["revision"]
    assert client.get("/api/v1/ai/cards/unknown/projects").status_code == 404
    repository.save_project_catalog(card["id"], [], ["unavailable"])
    assert client.get(path).json()["university"]["items"][0]["stale"]


def review_payload(run, decision="accept"):
    return {"expected_revision": run["revision"], "reviewer": "test-reviewer",
            "decisions": [{"fact_id": f["fact_id"], "decision": decision, "source_checked": True,
                           "reason": "Synthetic fixture source checked"} for f in run["facts"]]}


def test_ai_collection_crawls_the_official_site(monkeypatch):
    monkeypatch.setenv("PARSER_SECTIONS", "about")
    snapshot = example_card()

    class Parser:
        def __init__(self, settings, client):
            # Сборщик для LLM обходит официальный сайт и не тратит время на
            # агрегаторы и поиск новостей.
            assert not settings.use_aggregators and not settings.use_news_search
            self.client = client

        def parse(self, *, url, name, profile, allowed_sections):
            assert url == "https://university.example" and "leadership" in allowed_sections
            return snapshot

        def collect_institution_documents(self, urls):
            return []

        def collect_pdf_documents(self, sources):
            return [], []

        def source_timed_out(self, url):
            return False

        def close(self):
            pass

    monkeypatch.setattr("app.api.v1.ai.UniversityParser", Parser)
    monkeypatch.setattr("app.api.v1.ai.official_leadership_document", lambda *args, **kwargs: None)
    result = get_collector()("https://university.example", "Учебный пример")
    assert result.documents == snapshot.documents


def test_collection_replaces_existing_document_with_an_explicit_official_reference(monkeypatch):
    snapshot = example_card()
    old = snapshot.documents[0]
    reference = old.model_copy(update={"title": "Уточнённый официальный источник"})

    class Parser:
        def __init__(self, settings, client):
            self.client = client

        def parse(self, **kwargs):
            return snapshot

        def collect_pdf_documents(self, sources):
            return [], []

        def source_timed_out(self, url):
            return False

        def close(self):
            pass

    monkeypatch.setattr("app.api.v1.ai.UniversityParser", Parser)
    monkeypatch.setattr("app.api.v1.ai.official_leadership_document", lambda *args, **kwargs: None)
    monkeypatch.setattr("app.api.v1.ai.official_reference_document",
                        lambda client, url, *args, **kwargs: reference if url == old.url else None)
    monkeypatch.setattr("app.api.v1.ai.official_self_study_url", lambda *args: None)
    result = get_collector()("https://university.example", "Учебный пример",
                             institution_urls=(old.url,), include_institution=True)

    matches = [document for document in result.documents if document.url == old.url]
    assert matches == [reference]


def test_collection_reports_failure_when_every_record_is_rejected(api_client):
    client, repository, _ = api_client
    card = repository.create_card("Учебный университет", "", "https://university.example")

    class RejectedProvider(DemoProvider):
        async def complete(self, system, payload, schema):
            return json.dumps({"facts": [{
                "subject": {"person_name": "Иванов Иван Иванович"},
                "field": "appointment.position", "value": "Несуществующая должность",
                "fragment_ids": [payload["fragments"][0]["fragment_id"]],
            }], "gaps": []})

    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(RejectedProvider())
    response = client.post(f"/api/v1/ai/cards/{card['id']}/refresh", json={
        "version": card["version"], "request_key": "rejected-results",
    })
    assert response.status_code == 202, response.text
    job = repository.job(response.json()["job_id"])
    assert job["status"] == "failed" and "Все найденные записи отклонены" in job["message"]
    observed = repository.get(job["result"]["run_id"])
    assert observed.facts and all(fact.verification_status == "rejected" for fact in observed.facts)


def test_collection_keeps_missing_document_diagnostic(api_client):
    client, repository, _ = api_client
    card = repository.create_card("Учебный университет", "", "https://university.example")
    parsed = example_card().model_copy(update={"documents": [], "errors": ["Страница недоступна"]})
    app.dependency_overrides[get_collector] = lambda: lambda *args, **kwargs: parsed

    response = client.post(f"/api/v1/ai/cards/{card['id']}/refresh", json={
        "version": card["version"], "request_key": "missing-documents",
    })

    assert response.status_code == 202, response.text
    job = repository.job(response.json()["job_id"])
    assert job["status"] == "failed" and job["result"]["code"] == "no_source_documents"
    assert "Страница недоступна" in job["message"]


def test_export_uses_accepted_facts_after_draft_has_unsupported_number(api_client):
    client, repository, _ = api_client
    _, run = collected(client)
    reviewed = client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=review_payload(run))
    assert reviewed.status_code == 200
    run = reviewed.json()
    calls = []

    class UnsupportedNumberProvider(DemoProvider):
        async def complete(self, system, payload, schema):
            calls.append(payload)
            output = json.loads(await super().complete(system, payload, schema))
            output["slides"][0]["theses"][0]["text"] += " Бюджет 987654321 рублей."
            return json.dumps(output)

    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(UnsupportedNumberProvider())
    response = client.post(f"/api/v1/ai/runs/{run['run_id']}/materials", json={
        "expected_revision": run["revision"], "request_key": "unsupported-number-fallback",
        "presentation_variant": "compact",
    })
    assert response.status_code == 202, response.text
    job = repository.job(response.json()["job_id"])
    assert job["status"] == "completed", job
    draft, _ = repository.material(job["result"]["material_id"])
    assert len(calls) == 1
    assert draft.run.provider == "accepted-facts" and not draft.questions
    assert set(draft.sources) == {fact["fact_id"] for fact in run["facts"]}
    brief = client.get(job["result"]["brief_url"]).text
    assert "Иванов Иван Иванович" in brief and "987654321" not in brief
    download = client.get(job["result"]["download_url"])
    assert download.status_code == 200
    presentation = Presentation(io.BytesIO(download.content))
    text = "\n".join(shape.text for slide in presentation.slides for shape in slide.shapes if shape.has_text_frame)
    assert "Иванов Иван Иванович" in text and "987654321" not in text


@pytest.mark.parametrize("mode", ["repair", "invalid", "timeout"])
def test_invalid_model_draft_is_repaired_or_rendered_from_accepted_facts(api_client, mode):
    from app.services.llm.client import LLMError

    client, repository, _ = api_client
    _, run = collected(client)
    run = client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=review_payload(run)).json()
    calls = []

    class MalformedDraftProvider(DemoProvider):
        async def complete(self, system, payload, schema):
            calls.append(payload)
            if mode == "timeout":
                raise LLMError("gigachat_timeout")
            if mode == "repair" and len(calls) == 2:
                assert "Предыдущий ответ" in system
                return await super().complete(system, payload, schema)
            return '{"invalid": "неподтверждённое утверждение 987654321"}'

    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(MalformedDraftProvider())
    response = client.post(f"/api/v1/ai/runs/{run['run_id']}/materials", json={
        "expected_revision": run["revision"], "request_key": "invalid-draft",
    })
    job = repository.job(response.json()["job_id"])
    assert job["status"] == "completed", job
    assert len(calls) == (1 if mode == "timeout" else 2)
    if len(calls) == 2:
        assert calls[0] == calls[1]
    result = job["result"]
    draft, _ = repository.material(result["material_id"])
    assert result["draft_provider"] == draft.run.provider == ("fixture" if mode == "repair" else "accepted-facts")
    assert set(draft.sources) == {fact["fact_id"] for fact in run["facts"]}
    assert "987654321" not in draft.model_dump_json()
    if mode != "repair":
        assert "по шаблону" in job["message"]
        expected = "не соответствовал схеме" if mode == "invalid" else "не получен"
        assert any(expected in warning for warning in draft.warnings)
    for url in (result["download_url"], result["docx_download_url"]):
        assert client.get(url).status_code == 200


def test_ui_api_full_path_and_pptx_download(api_client):
    client, repository, calls = api_client
    card, run = collected(client)
    assert len(run["facts"]) == 2
    assert all(f["verification_status"] == "pending" for f in run["facts"])
    assert client.post(f"/api/v1/ai/runs/{run['run_id']}/materials", json={
        "expected_revision": run["revision"], "request_key": "before-review"}).status_code == 409
    response = client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=review_payload(run))
    assert response.status_code == 200, response.text
    run = response.json()
    response = client.post(f"/api/v1/ai/runs/{run['run_id']}/materials", json={
        "expected_revision": run["revision"], "request_key": "material-one"})
    assert response.status_code == 202, response.text
    job = client.get(f"/api/v1/ai/jobs/{response.json()['job_id']}").json()
    assert job["status"] == "completed", job
    download = client.get(job["result"]["download_url"])
    assert download.status_code == 200, download.text if download.status_code != 200 else ""
    assert "presentationml" in download.headers["content-type"]
    presentation = Presentation(io.BytesIO(download.content))
    texts = "\n".join(shape.text for slide in presentation.slides for shape in slide.shapes if shape.has_text_frame)
    assert "Иванов Иван Иванович" in texts
    assert "Учебный пример" in texts and "Черновик" in texts
    assert "Гордин" not in texts and "Смирнова" not in texts
    assert any("university.example" in slide.notes_slide.notes_text_frame.text for slide in presentation.slides)
    for slide in presentation.slides:
        for shape in slide.shapes:
            assert shape.left >= 0 and shape.top >= 0
            assert shape.left + shape.width <= presentation.slide_width
            assert shape.top + shape.height <= presentation.slide_height
    assert "Иванов" in client.get(job["result"]["brief_url"]).text
    restored = DemoRepository(repository.path)
    assert restored.card(card["id"])["latest_run"] == run["run_id"]
    assert len(restored.reviews(run["run_id"])) == 2
    assert len(restored.material_facts(job["result"]["material_id"])) == 2
    from database.schema import connect
    with connect(repository.path) as db:
        import sqlite3
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.execute("DELETE FROM llm_material_fact")
    reports = client.get("/api/v1/ai/materials").json()
    assert len(reports) == 1 and reports[0]["material_id"] == job["result"]["material_id"]
    assert reports[0]["format"] == "PPTX" and reports[0]["stale"] is False
    saved = client.put(f"/api/v1/ai/materials/{job['result']['material_id']}/report")
    assert saved.status_code == 200
    assert saved.json() == {
        "saved": True,
        "report_id": f"{job['result']['material_id']}:PPTX",
        "removed": 0,
    }
    reports = client.get("/api/v1/ai/materials").json()
    assert len(reports) == 1 and reports[0]["stale"] is False


def test_material_job_builds_and_downloads_both_formats(api_client):
    client, repository, _ = api_client
    card, run = collected(client)
    run = client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=review_payload(run)).json()
    response = client.post(f"/api/v1/ai/runs/{run['run_id']}/materials", json={
        "expected_revision": run["revision"], "request_key": "both-formats",
    })
    assert response.status_code == 202, response.text
    job = repository.job(response.json()["job_id"])
    assert job["status"] == "completed", job
    result = job["result"]
    folder = repository.path.parent / "presentations"
    pptx = folder / f"{result['material_id']}.pptx"
    docx = folder / f"{result['material_id']}.docx"
    assert pptx.is_file() and docx.is_file()
    detail = client.get(f"/api/v1/ai/cards/{card['id']}").json()
    assert detail["job"]["result"] == result
    for path, url, media in (
        (pptx, result["download_url"], "presentationml"),
        (docx, result["docx_download_url"], "wordprocessingml"),
    ):
        download = client.get(url)
        assert download.status_code == 200 and media in download.headers["content-type"]
        assert download.content == path.read_bytes()
    assert len(Presentation(str(pptx)).slides) > 0
    with ZipFile(docx) as archive:
        assert archive.testzip() is None
        root = ET.fromstring(archive.read("word/document.xml"))
        text = " ".join(root.itertext())
    assert "Учебный пример" in text and "Иванов Иван Иванович" in text
    assert all(fact["fact_id"] in text for fact in run["facts"])
    assert "university.example" in text

    # PDF form feeds and other control characters must not produce invalid XML.
    from app.services.llm import docx_export
    draft, _ = repository.material(result["material_id"])
    draft.warnings.append("Страница\x0cотчёта\x0bпрочитана")
    control_word = repository.path.parent / "control.docx"
    docx_export.build_word_document(draft, control_word)
    docx_export.validate_word_document(control_word)
    with ZipFile(control_word) as archive:
        assert "Страница отчёта прочитана" in " ".join(ET.fromstring(archive.read("word/document.xml")).itertext())

    # A legacy item with a previously generated PPTX remains downloadable.
    docx.unlink()
    legacy = client.get(result["download_url"] + "?format=docx")
    assert legacy.status_code == 200 and docx.is_file()
    with ZipFile(io.BytesIO(legacy.content)) as archive:
        assert archive.testzip() is None


@pytest.mark.parametrize("raise_error", [True, False])
def test_failed_word_assembly_fails_job_without_partial_report_and_can_retry(api_client, monkeypatch, raise_error):
    from app.services.llm import docx_export

    client, repository, _ = api_client
    _, run = collected(client)
    run = client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=review_payload(run)).json()
    original = docx_export.build_word_document

    def broken_word(draft, path):
        path.write_bytes(b"incomplete")
        if raise_error:
            raise OSError("Word assembly failed")
        return path

    monkeypatch.setattr(docx_export, "build_word_document", broken_word)
    url = f"/api/v1/ai/runs/{run['run_id']}/materials"
    payload = {"expected_revision": run["revision"], "request_key": "broken-word"}
    response = client.post(url, json=payload)
    assert response.status_code == 202, response.text
    job = repository.job(response.json()["job_id"])
    assert job["status"] == "failed" and "material_id" not in job["result"]
    assert client.get("/api/v1/ai/materials").json() == []
    assert not list((repository.path.parent / "presentations").glob("*.pptx"))
    assert not list((repository.path.parent / "presentations").glob("*.docx"))
    monkeypatch.setattr(docx_export, "build_word_document", original)
    retry = client.post(url, json={**payload, "request_key": "retry-word"}).json()
    result = repository.job(retry["job_id"])
    assert result["status"] == "completed", result
    assert client.get(result["result"]["download_url"]).status_code == 200
    assert client.get(result["result"]["docx_download_url"]).status_code == 200


def test_review_during_word_assembly_invalidates_both_material_files(api_client, monkeypatch):
    from app.services.llm import docx_export

    client, repository, _ = api_client
    _, run = collected(client)
    run = client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=review_payload(run)).json()
    original = docx_export.build_word_document

    def word_with_new_revision(draft, path):
        output = original(draft, path)
        repository.mutate(run["run_id"], run["revision"], lambda current, db: None)
        return output

    monkeypatch.setattr(docx_export, "build_word_document", word_with_new_revision)
    response = client.post(f"/api/v1/ai/runs/{run['run_id']}/materials", json={
        "expected_revision": run["revision"], "request_key": "review-during-word",
    })
    job = repository.job(response.json()["job_id"])
    assert job["status"] == "failed" and job["result"]["code"] == "facts_changed_during_generation"
    assert client.get("/api/v1/ai/materials").json() == []
    assert not list((repository.path.parent / "presentations").glob("*.pptx"))
    assert not list((repository.path.parent / "presentations").glob("*.docx"))


def test_pptx_recheck_renews_inherited_facts_after_explicit_source_confirmation(api_client):
    client, repository, _ = api_client
    card, run = collected(client)
    reviewed = client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=review_payload(run))
    assert reviewed.status_code == 200, reviewed.text

    def age_facts(current, _):
        for fact in current.facts:
            fact.last_checked_at = stamp() - timedelta(days=8)

    repository.mutate(run["run_id"], reviewed.json()["revision"], age_facts)
    snapshot = UniversityData.model_validate(repository.source_card(run["run_id"]))
    app.dependency_overrides[get_collector] = lambda: lambda *args, **kwargs: snapshot
    refreshed = client.post(f"/api/v1/ai/cards/{card['id']}/refresh", json={
        "version": card["version"], "request_key": "recheck-collection",
    })
    assert refreshed.status_code == 202, refreshed.text
    job = repository.job(refreshed.json()["job_id"])
    current = repository.get(job["result"]["run_id"])
    path = f"/api/v1/ai/runs/{current.run_id}"
    ids = [fact.fact_id for fact in current.baseline_facts]
    assert len(ids) == 2 and all(fact.verification_status == "pending" for fact in current.facts)
    assert current.reconfirmed_facts == {}
    assert client.get(f"{path}/changes").json()["recheck_fact_ids"] == ids
    payload = {"expected_revision": current.revision, "request_key": "recheck-material"}
    blocked = client.post(f"{path}/materials", json=payload)
    assert blocked.status_code == 409 and blocked.json()["detail"] == "facts_require_freshness_check"
    assert repository.card_job(card["id"])["job_id"] == job["job_id"]

    recheck = {"expected_revision": current.revision, "fact_ids": ids, "reviewer": "test-reviewer"}
    assert client.post(f"{path}/recheck", json={**recheck, "source_checked": False}).status_code == 422
    pending = client.post(f"{path}/recheck", json={
        **recheck, "fact_ids": [current.facts[0].fact_id], "source_checked": True,
    })
    assert pending.status_code == 409
    renewed = client.post(f"{path}/recheck", json={**recheck, "source_checked": True})
    assert renewed.status_code == 200, renewed.text
    assert client.post(f"{path}/recheck", json={**recheck, "source_checked": True}).status_code == 409
    assert client.get(f"{path}/changes").json()["recheck_fact_ids"] == []
    for entry, old in zip(repository.reviews(current.run_id), current.baseline_facts, strict=True):
        assert entry["decision"] == "recheck" and entry["actor"] == "test-reviewer"
        assert json.loads(entry["before_json"])["value"] == json.loads(entry["after_json"])["value"] == old.value

    payload["expected_revision"] = renewed.json()["revision"]
    response = client.post(f"{path}/materials", json=payload)
    assert response.status_code == 202, response.text
    result = repository.job(response.json()["job_id"])
    assert result["status"] == "completed", result
    assert client.get(result["result"]["download_url"]).status_code == 200


def test_repeat_collection_refreshes_outdated_facts_and_exports_without_new_human_review(api_client):
    client, repository, _ = api_client
    card, run = collected(client)
    response = client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=review_payload(run))
    assert response.status_code == 200, response.text

    def age_facts(current, _):
        for fact in current.facts:
            fact.last_checked_at -= timedelta(days=8)

    previous = repository.mutate(run["run_id"], response.json()["revision"], age_facts)
    refresh = client.post(f"/api/v1/ai/cards/{card['id']}/refresh", json={
        "version": card["version"], "request_key": "refresh-confirmed-facts",
    })
    job = repository.job(refresh.json()["job_id"])
    current = repository.get(job["result"]["run_id"])
    path = f"/api/v1/ai/runs/{current.run_id}"
    changes = client.get(f"{path}/changes").json()
    assert changes["recheck_fact_ids"] == []
    assert set(changes["reconfirmed_facts"]) == {f.fact_id for f in previous.facts}
    assert all(f["reviewed_by"] == "test-reviewer" for f in changes["approved_facts"])
    duplicate = client.post(f"{path}/reviews", json=review_payload(current.model_dump(mode="json")))
    assert duplicate.status_code == 409 and duplicate.json()["detail"] == "fact_already_reconfirmed"

    response = client.post(f"{path}/materials", json={"expected_revision": current.revision, "request_key": "export-refreshed"})
    assert response.status_code == 202, response.text
    material = repository.job(response.json()["job_id"])
    assert material["status"] == "completed", material
    assert client.get(material["result"]["download_url"]).status_code == 200


def test_educational_match_uses_reviewed_profile_and_reaches_pptx(api_client):
    client, repository, _ = api_client
    _, run = collected(client)
    first_revision = run["revision"]

    def add_profile(research, _):
        fact = research.facts[0].model_copy(update={
            "fact_id": "education-fact",
            "field": FactField.EDUCATION_AREAS,
            "subject": EntitySubject(entity_kind="institution", entity_id=research.institution.id,
                                     entity_name=research.institution.name),
            "value": "Прикладной анализ данных",
        })
        fact.evidence = [fact.evidence[0].model_copy(update={"quote": fact.value})]
        research.facts.append(fact)

    updated = repository.mutate(run["run_id"], first_revision, add_profile)
    run = updated.model_dump(mode="json")
    base = f"/api/v1/ai/runs/{run['run_id']}"
    calls = []
    proposal = {
        "catalog_id": "netology-data-viz", "basis_fact_ids": ["education-fact"],
        "proposal": "Обсудить вводный курс по визуализации для преподавателей.",
        "rationale": "Вуз ведёт подготовку по прикладному анализу данных.",
        "discussion_question": "Какие инструменты визуализации используются на занятиях?",
    }

    class MatchProvider(DemoProvider):
        async def complete(self, system, payload, schema):
            if "catalog" not in payload:
                statement = {"text": "Прикладной анализ данных.", "fact_ids": ["education-fact"]}
                return json.dumps({
                    "brief_sections": [{"title": "Направления", "statements": [statement]}],
                    "slides": [{"title": "Направления", "theses": [statement]}],
                    "questions": [],
                })
            calls.append(payload)
            return json.dumps({"matches": [proposal]})

    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(MatchProvider())
    params = {"expected_revision": run["revision"], "meeting": {"goal": "Обучение преподавателей"}}
    assert client.post(f"{base}/partnership-matches", json=params).json() == []
    assert calls == []

    run = client.post(f"{base}/reviews", json=review_payload(run)).json()
    assert client.post(f"{base}/partnership-matches", json=params).status_code == 409
    params["expected_revision"] = run["revision"]
    response = client.post(f"{base}/partnership-matches", json=params)
    assert response.status_code == 200, response.text
    matches = response.json()
    assert [fact["fact_id"] for fact in calls[-1]["facts"]] == ["fact_1"]
    assert calls[-1]["meeting"]["goal"] == "Обучение преподавателей"
    assert {"edutoria", "sber-payroll", "sber-campus-card", "sber-health-corporate"}.isdisjoint(
        item["id"] for item in calls[-1]["catalog"]
    )
    assert matches[0]["kind"] == "external_course"
    assert matches[0]["catalog_url"] == "https://netology.ru/programs/data-viz"

    result = client.post(f"{base}/materials", json={
        **params, "request_key": "with-educational-proposal", "partnership_matches": matches,
    })
    assert result.status_code == 202, result.text
    job = client.get(f"/api/v1/ai/jobs/{result.json()['job_id']}").json()
    assert job["status"] == "completed", job["result"]
    presentation = Presentation(io.BytesIO(client.get(job["result"]["download_url"]).content))
    assert any("Вариант обучения · внешний курс" in shape.text
               for slide in presentation.slides for shape in slide.shapes if shape.has_text_frame)
    assert any("netology.ru/programs/data-viz" in slide.notes_slide.notes_text_frame.text
               for slide in presentation.slides)

    for invalid in (
        {"catalog_id": "invented-course"},
        {"catalog_id": "edutoria"},
        {"catalog_id": "sber-payroll"},
        {"basis_fact_ids": ["unknown-fact"]},
        {"basis_fact_ids": [run["facts"][0]["fact_id"]]},
    ):
        original = proposal.copy()
        proposal.update(invalid)
        response = client.post(f"{base}/partnership-matches", json=params)
        assert response.status_code == 502
        assert response.json()["detail"] == "invalid_partnership_response"
        proposal.update(original)

    def add_project(research, _):
        profile = next(fact for fact in research.facts if fact.fact_id == "education-fact")
        value = "Вуз внедряет электронные реестры для расчётов с сотрудниками."
        research.facts.append(profile.model_copy(update={
            "fact_id": "payroll-fact", "field": FactField.PROJECT_DESCRIPTION,
            "subject": EntitySubject(entity_kind="project", entity_id="payments", entity_name="Расчёты"),
            "value": value, "evidence": [profile.evidence[0].model_copy(update={"quote": value})],
        }))

    updated = repository.mutate(run["run_id"], run["revision"], add_project)
    params["expected_revision"] = updated.revision
    proposal.update(catalog_id="sber-payroll", basis_fact_ids=["payroll-fact"],
                    rationale="Вуз внедряет электронные реестры выплат.",
                    proposal="Обсудить интеграцию зарплатного проекта с реестрами вуза.",
                    discussion_question="Как бухгалтерия передаёт реестры выплат сейчас?")
    response = client.post(f"{base}/partnership-matches", json=params)
    assert response.status_code == 200, response.text
    assert response.json()[0]["product_name"] == "Зарплатный проект Сбера"
    proposal["basis_fact_ids"] = ["education-fact"]
    assert client.post(f"{base}/partnership-matches", json=params).status_code == 502


def test_card_chat_reads_current_accepted_facts_and_isolates_history(api_client, monkeypatch):
    client, repository, _ = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('employee-1')[0]}"}
    other_user = {"Authorization": f"Bearer {create_access_token('employee-2')[0]}"}
    card, run = collected(client)
    other_card = repository.create_card("Другой вуз", "", "https://other.example")
    path = f"/api/v1/ai/cards/{card['id']}/chat"
    calls = []
    invalid_reply = False

    class ChatProvider(DemoProvider):
        async def chat(self, messages, **options):
            calls.append(messages.copy())
            question = next(message["content"] for message in reversed(messages) if message["role"] == "user")
            follow_up = question == "А как с ним связаться?"
            if messages[-1]["role"] == "user":
                if follow_up:
                    assert "Иванов" in messages[-2]["content"]
                message = Messages(role="assistant", functions_state_id="state-id", function_call={
                    "name": "read_card",
                    "arguments": {"section": "contacts", "person": "Иванов"},
                })
                return Choices(index=0, finish_reason="function_call", message=message)

            assert messages[-2]["functions_state_id"] == "state-id"
            assert options["function_call"] == "none"
            facts = json.loads(messages[-1]["content"])["facts"]
            position = next(fact for fact in facts if fact["field"] == "appointment.position")
            text = "В карточке нет подтверждённого контакта ректора." if follow_up else "Ректор — Иванов Иван Иванович."
            if follow_up:
                assert not any(fact["field"].startswith("contact.") for fact in facts)
            return Choices(index=0, finish_reason="stop", message=Messages(role="assistant", content=json.dumps({
                "text": text, "fact_ids": ["invented"] if invalid_reply else [position["id"]],
            })))

    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(ChatProvider())
    assert client.get(path).status_code == 401
    assert client.post(path, json={"message": "Кто руководит вузом?"}).status_code == 401
    response = client.post(path, headers=headers, json={"message": "Кто руководит вузом?"})
    assert response.status_code == 200, response.text
    assert not response.json()["answer"]["sources"]
    assert "нет принятой записи о руководителе" in response.json()["answer"]["text"]
    assert not calls

    reviewed = client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=review_payload(run))
    assert reviewed.status_code == 200, reviewed.text
    response = client.post(path, headers=headers, json={"message": "Кто руководит вузом"})
    assert response.status_code == 200, response.text
    assert "Иванов Иван Иванович — Ректор" in response.json()["answer"]["text"]
    assert response.json()["answer"]["sources"][0]["url"].startswith("https://")
    assert not calls
    response = client.post(path, headers=headers, json={"message": "А как с ним связаться?"})
    assert response.status_code == 200, response.text
    assert response.json()["answer"]["sources"][0]["url"].startswith("https://")
    assert len(calls) == 2
    assert len(client.get(path, headers=headers).json()) == 3
    assert client.get(path, headers=other_user).json() == []
    assert client.get(f"/api/v1/ai/cards/{other_card['id']}/chat", headers=headers).json() == []
    assert len(DemoRepository(repository.path).chat_snapshot(card["id"], "employee-1", 20)[2]) == 3
    invalid_reply = True
    response = client.post(path, headers=headers, json={"message": "Какие рабочие контакты есть?"})
    assert response.status_code == 502
    assert response.json()["detail"] == "invalid_chat_reply"
    assert len(client.get(path, headers=headers).json()) == 3


def test_biography_follow_up_recovers_from_wrong_section_and_plain_text(api_client, monkeypatch):
    client, repository, _ = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    card, run = collected(client)
    path = f"/api/v1/ai/cards/{card['id']}/chat"

    def add_biography(research, _):
        base = research.facts[0]
        for fid, field, value in [("education-one", FactField.EDUCATION, "Учебный техникум"),
                                  ("education-two", FactField.EDUCATION, "Технический институт"),
                                  ("pending-career", FactField.CAREER, "Непринятая должность")]:
            research.facts.append(base.model_copy(update={"fact_id": fid, "field": field, "value": value,
                "evidence": [base.evidence[0].model_copy(update={"quote": value})]}))

    run = repository.mutate(run["run_id"], run["revision"], add_biography).model_dump(mode="json")
    review = review_payload(run)
    review["decisions"] = [d for d in review["decisions"] if d["fact_id"] != "pending-career"]
    assert client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=review).status_code == 200
    calls = []
    after_revision = False

    class BiographyProvider(DemoProvider):
        async def chat(self, messages, **options):
            calls.append(options["function_call"])
            if options["function_call"] == "auto":
                arguments = ({"section": "biography", "fields": ["person.education"]} if after_revision
                             else {"section": "profile", "person": "Иванов Иван Иванович"})
                return Choices(index=0, finish_reason="function_call", message=Messages(role="assistant", function_call={
                    "name": "read_card", "arguments": arguments}))
            facts = json.loads(messages[-1]["content"])["facts"]
            assert {f["value"] for f in facts} >= {"Учебный техникум", "Технический институт"}
            assert all(f["field"].startswith("person.") for f in facts)
            return Choices(index=0, finish_reason="stop", message=Messages(role="assistant", content="Нет информации."))

    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(BiographyProvider())
    assert client.post(path, headers=headers, json={"message": "Кто руководит вузом?"}).status_code == 200
    response = client.post(path, headers=headers, json={"message": "Где он учился?"})
    assert response.status_code == 200, response.text
    answer = response.json()["answer"]
    assert "Учебный техникум" in answer["text"] and "Технический институт" in answer["text"]
    assert "Непринятая должность" not in answer["text"]
    assert {s["fact_id"] for s in answer["sources"]} >= {"education-one", "education-two"}
    assert calls == ["auto", "none", "none"]
    after_revision = True
    current = repository.get(run["run_id"])
    repository.mutate(current.run_id, current.revision, lambda current, db: None)
    renewed = client.post(path, headers=headers, json={"message": "Где он учился?"})
    assert renewed.status_code == 200
    assert {s["fact_id"] for s in renewed.json()["answer"]["sources"]} == {"education-one", "education-two"}
    assert calls[-1] == "auto" and len(calls) == 4


def test_card_chat_guides_user_and_refreshes_the_open_card(api_client, monkeypatch):
    client, repository, calls = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    card = repository.create_card("Учебный вуз", "", "https://university.example")
    path = f"/api/v1/ai/cards/{card['id']}/chat"
    tool, arguments = "guide_workflow", {"topic": "collection"}

    class WorkflowProvider(DemoProvider):
        async def chat(self, messages, **options):
            assert options["function_call"] == "auto"
            assert tool in {item["name"] for item in options["functions"]}
            return Choices(index=0, finish_reason="function_call", message=Messages(
                role="assistant", function_call={"name": tool, "arguments": arguments},
            ))

    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(WorkflowProvider())
    help_response = client.post(path, headers=headers, json={"message": "С чего начать сбор?"})
    assert help_response.status_code == 200, help_response.text
    assert "Обновить данные" in help_response.json()["answer"]["text"]
    assert repository.card_job(card["id"]) is None and calls == []

    tool, arguments = "read_card", {"section": "contacts"}
    empty = client.post(path, headers=headers, json={"message": "Где рабочие телефоны?"}).json()["answer"]
    assert "о контактах" in empty["text"] and "Обновить данные" in empty["text"]
    assert empty["sources"] == []

    tool, arguments = "refresh_card", {"website": "https://other.example"}
    request = {"message": "Сверь данные этого вуза с официальным сайтом", "request_key": "chat-refresh"}
    invalid = client.post(path, headers=headers, json=request)
    assert invalid.status_code == 200 and invalid.json()["answer"]["action_result"]["status"] == "needs_clarification"
    assert repository.card_job(card["id"]) is None

    arguments = {}
    refreshed = client.post(path, headers=headers, json=request)
    assert refreshed.status_code == 200, refreshed.text
    answer = refreshed.json()["answer"]
    assert "поставлено в очередь" in answer["text"]
    job = repository.job(answer["job_id"])
    assert job["status"] == "completed" and job["card_id"] == card["id"]
    assert job["identity"]["include_institution"] and job["identity"]["public_site_only"]
    assert calls == ["https://university.example"] and len(repository.cards()) == 1
    assert client.get(path, headers=headers).json()[-1]["answer"] == answer

    repeated = client.post(path, headers=headers, json=request)
    assert repeated.json()["answer"]["job_id"] == job["job_id"]
    assert "Сбор завершён" in repeated.json()["answer"]["text"]
    assert calls == ["https://university.example"]

    repository.update_job(job["job_id"], status="running")
    busy = client.post(path, headers=headers, json={**request, "request_key": "another-refresh"})
    assert busy.status_code == 409 and busy.json()["detail"] == "card_job_already_running"
    assert repository.card_job(card["id"])["job_id"] == job["job_id"]

    repository.update_job(job["job_id"], status="completed")
    head = client.post(path, headers=headers, json={"message": "Кто руководит вузом?"}).json()["answer"]
    assert "Проверить факты" in head["text"] and head["sources"] == []
    run = client.get(f"/api/v1/ai/runs/{job['result']['run_id']}").json()
    reviewed = client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=review_payload(run))
    assert reviewed.status_code == 200, reviewed.text
    head = client.post(path, headers=headers, json={"message": "Кто руководит вузом?"}).json()["answer"]
    assert "Иванов Иван Иванович" in head["text"]
    assert head["sources"][0]["url"] == "https://university.example/leadership"
    refreshed = client.post(path, headers=headers, json={
        "message": "Проверь, появились ли изменения на сайте", "request_key": "refresh-after-review",
    })
    assert refreshed.status_code == 200, refreshed.text
    job_after_review = repository.job(refreshed.json()["answer"]["job_id"])
    assert job_after_review["status"] == "completed" and job_after_review["job_id"] != job["job_id"]
    assert calls == ["https://university.example", "https://university.example"]
    updated_head = client.post(path, headers=headers, json={"message": "Кто руководит вузом?"}).json()["answer"]
    assert updated_head["text"] == head["text"] and updated_head["sources"] == head["sources"]


@pytest.mark.parametrize("async_registry", [False, True], ids=["sqlite", "async-registry"])
def test_chat_scopes_refresh_and_resolves_registry_abbreviations(api_client, monkeypatch, async_registry):
    client, repository, calls = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    bgu = repository.create_card("Байкальский государственный университет", "Иркутск", "https://bgu.example")
    mephi = repository.create_card("НИЯУ МИФИ", "Москва", "https://mephi.example")
    path = f"/api/v1/ai/cards/{bgu['id']}/chat"
    if async_registry:
        list_cards = repository.cards

        async def cards():
            return list_cards()

        monkeypatch.setattr(repository, "cards", cards)

    class RefreshProvider(DemoProvider):
        async def chat(self, messages, **options):
            question = messages[-1]["content"]
            cases = {
                "Как обновить данные?": ("guide_workflow", {"topic": "collection"}),
                "Подскажи, как запустить сбор": ("guide_workflow", {"topic": "collection"}),
                "Пока не обновляй данные": ("clarify_request", {"reason": "request_unclear"}),
                "Обнови сведения о Северном технологическом институте": ("refresh_card", {"institution_name": "Северный технологический институт"}),
                "Можешь показать принятые сведения?": ("read_card", {"section": "leadership"}),
                "Найди карточку БГУ?": ("find_cards", {"query": "БГУ"}),
            }
            if question == "Обнови сведения о МИФИ":
                tool, arguments = (("refresh_card", {"institution_name": "МИФИ"})
                                   if "refresh_card" in {item["name"] for item in options["functions"]}
                                   else ("find_cards", {"query": "МИФИ"}))
            else:
                tool, arguments = cases.get(question, ("refresh_card", {}))
            return Choices(index=0, finish_reason="function_call", message=Messages(
                role="assistant", function_call={"name": tool, "arguments": arguments},
            ))

    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(RefreshProvider())
    for question in ("Как обновить данные?", "Подскажи, как запустить сбор", "Пока не обновляй данные",
                     "Обнови сведения о Северном технологическом институте", "Можешь показать принятые сведения?"):
        answer = client.post(path, headers=headers, json={"message": question}).json()["answer"]
        assert "job_id" not in answer, question
    answer = client.post(path, headers=headers, json={"message": "Обнови сведения о МИФИ"}).json()["answer"]
    assert [card["id"] for card in answer["cards"]] == [mephi["id"]]
    assert "job_id" not in answer and calls == []
    assert repository.card_job(bgu["id"]) is None and repository.card_job(mephi["id"]) is None

    for scope in (path, "/api/v1/ai/chat/general"):
        found = client.post(scope, headers=headers, json={"message": "Найди карточку БГУ?"}).json()["answer"]
        assert [card["id"] for card in found["cards"]] == [bgu["id"]]
    found = client.post("/api/v1/ai/chat/general", headers=headers,
                        json={"message": "Обнови сведения о МИФИ"}).json()["answer"]
    assert [card["id"] for card in found["cards"]] == [mephi["id"]] and calls == []
    response = client.post(path, headers=headers, json={"message": "Собери сведения с https://bgu.example/about"})
    assert response.status_code == 200, response.text
    job = repository.job(response.json()["answer"]["job_id"])
    assert job["identity"]["institution_urls"] == ["https://bgu.example/about"]
    wrong = client.post(path, headers=headers, json={"message": "Собери сведения с https://other.example/about"}).json()
    assert "job_id" not in wrong["answer"] and len(calls) == 1


def test_chat_resolves_accepted_head_contacts_without_using_other_owners(api_client, monkeypatch):
    client, repository, _ = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    card, run = collected(client)
    path = f"/api/v1/ai/cards/{card['id']}/chat"

    def add_contact(research, _):
        position = next(f for f in research.facts if f.field == FactField.POSITION)
        research.facts.append(position.model_copy(update={
            "fact_id": "head-email", "field": FactField.EMAIL, "value": "rector@example.com",
            "contact_owner": ContactOwner(kind="person", label=position.subject.person_name),
        }))

    run = repository.mutate(run["run_id"], run["revision"], add_contact).model_dump(mode="json")
    pending = client.post(path, headers=headers, json={"message": "Как связаться с ректором?"}).json()["answer"]
    assert pending["sources"] == []
    reviewed = client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=review_payload(run))
    assert reviewed.status_code == 200, reviewed.text
    result = client.post(path, headers=headers, json={"message": "Как связаться с ректором?"}).json()["answer"]
    assert "rector@example.com" in result["text"] and len(result["sources"]) == 1
    assert result["sources"][0]["fact_id"] == "head-email"
    office = client.post(path, headers=headers, json={"message": "Почта приёмной ректора"}).json()["answer"]
    assert office["sources"] == []


@pytest.mark.parametrize("scope", ["general", "card"])
def test_chat_asks_to_confirm_short_name_before_creating_card(api_client, monkeypatch, scope):
    client, repository, calls = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    path = "/api/v1/ai/chat/general"
    if scope == "card":
        bgu = repository.create_card("Байкальский государственный университет", "Иркутск", "https://bgu.example")
        path = f"/api/v1/ai/cards/{bgu['id']}/chat"
    initial_cards = len(repository.cards())
    monkeypatch.setattr("app.api.v1.ai.resolve_site", lambda name: "https://mpei.example/" if name == "МЭИ" else "")

    scripted_tools(("collect_card", {"name": "МЭИ"}),
                   ("resolve_intake", {"action": "confirm", "option": 1}))
    request = client.post(path, headers=headers, json={"message": "Не по этому университету. Создай карточку МЭИ"})
    assert request.status_code == 200, request.text
    assert request.json()["answer"]["intake_options"][0]["name"] == "МЭИ"
    assert "https://mpei.example" in request.json()["answer"]["text"]
    assert len(repository.cards()) == initial_cards and calls == []

    confirmation = client.post(path, headers=headers, json={"message": "Да, именно этот"})
    assert confirmation.status_code == 200, confirmation.text
    assert len(repository.cards()) == initial_cards + 1
    assert len(calls) == 1 and calls[0].rstrip("/") == "https://mpei.example"
    assert "intake_options" not in client.get(path, headers=headers).json()[-1]["answer"]


def test_chat_requires_selection_between_registry_matches(api_client, monkeypatch):
    client, repository, calls = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    path = "/api/v1/ai/chat/general"
    first = repository.create_card("Байкальский государственный университет", "Иркутск", "https://bgu.example")
    second = repository.create_card("Бурятский государственный университет", "Улан-Удэ", "https://bsu.example")

    scripted_tools(("collect_card", {"name": "бгу"}),
                   ("resolve_intake", {"action": "confirm"}),
                   ("resolve_intake", {"action": "select", "option": 1, "choice_quote": "1"}))
    reply = client.post(path, headers=headers, json={"message": "Создай карточку бгу"}).json()["answer"]
    options = reply["intake_options"]
    assert {item["city"] for item in options} == {"Иркутск", "Улан-Удэ"}
    assert calls == []
    reply = client.post(path, headers=headers, json={"message": "Да"}).json()["answer"]
    assert reply["intake_options"] == options and calls == []

    choice = 1
    selected_card = next(card for card in (first, second) if card["name"] == options[0]["name"])
    unselected_card = second if selected_card == first else first
    confirmed = client.post(path, headers=headers, json={"message": str(choice)}).json()["answer"]
    assert confirmed["cards"][0]["id"] == selected_card["id"]
    assert repository.card_job(selected_card["id"]) and repository.card_job(unselected_card["id"]) is None


def test_chat_requests_name_or_site_for_unknown_short_name(api_client, monkeypatch):
    client, repository, calls = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    path = "/api/v1/ai/chat/general"
    monkeypatch.setattr("app.api.v1.ai.resolve_site", lambda name: "")

    scripted_tools(("collect_card", {"name": "ФВВ"}))
    response = client.post(path, headers=headers, json={"message": "Создай карточку ФВВ"})

    assert response.status_code == 200, response.text
    answer = response.json()["answer"]
    assert "полное название" in answer["text"]
    assert "intake_options" not in answer and repository.cards() == [] and calls == []


def test_general_chat_keeps_missing_card_and_goal_through_confirmation(api_client, monkeypatch):
    client, repository, calls = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    question = "Собери материал для презентации об УрФУ в Екатеринбурге"
    monkeypatch.setattr("app.api.v1.ai.resolve_site", lambda name: "https://urfu.example" if name == "УрФУ Екатеринбург" else "")

    scripted_tools(("find_cards", {"query": "УрФУ Екатеринбург"}),
                   ("resolve_intake", {"action": "create_missing"}),
                   ("resolve_intake", {"action": "confirm", "option": 1}))
    path = "/api/v1/ai/chat/general"
    assert client.post(path, headers=headers, json={"message": question}).json()["answer"]["intake_goal"] == question
    option, = client.post(path, headers=headers, json={"message": "Создай её"}).json()["answer"]["intake_options"]
    assert option["website"] == "https://urfu.example"
    assert repository.cards() == [] and calls == []
    answer = client.post(path, headers=headers, json={"message": "Да"}).json()["answer"]
    assert answer["intake_goal"] == question and len(calls) == 1


def test_card_chat_matches_partnership_after_review_and_goal_clarification(api_client, monkeypatch):
    client, repository, _ = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    card, run = collected(client)
    path = f"/api/v1/ai/cards/{card['id']}/chat"
    question = "Что предложить на встрече?"
    specific_question = "Что Сбер может предложить этому университету для сотрудничества в области подготовки кадров и научных исследований?"
    broad_question = "Подойдут любые подходящие варианты"
    value = "Вуз готовит бакалавров по программной инженерии"
    seen_goals = []
    matches = [{
        "catalog_id": "sber-student-internships",
        "basis_fact_ids": ["program-fact"],
        "proposal": "Обсудить возможность стажировок для студентов.",
        "rationale": "Подготовка по программной инженерии связана с практикой в разработке.",
        "discussion_question": "Какие команды интересуют студентов на практике?",
    }]

    def add_program(research, _):
        base = research.facts[0]
        subject = EntitySubject(entity_kind="institution", entity_id=card["id"], entity_name=card["name"])
        for fact_id, field, text in [
            ("program-fact", FactField.EDUCATION_AREAS, value),
            ("city-fact", FactField.LOCATION, "Город Иркутск"),
        ]:
            research.facts.append(base.model_copy(update={
                "fact_id": fact_id, "field": field, "subject": subject, "value": text,
                "evidence": [base.evidence[0].model_copy(update={"quote": text})],
            }))

    class MatchProvider(DemoProvider):
        async def chat(self, messages, **options):
            assert any(tool["name"] == "recommend_partnership" for tool in options["functions"])
            if messages[-1]["content"] == question:
                goal = "Обучение сотрудников"
            elif messages[-1]["content"] == specific_question:
                goal = "сотрудничество в области подготовки кадров и научных исследований"
            elif messages[-1]["content"] == broad_question:
                goal = ""
            else:
                goal = "стажировки для студентов"
                assert "Какая цель встречи" in messages[-2]["content"]
            return Choices(index=0, finish_reason="function_call", message=Messages(
                role="assistant", function_call={"name": "recommend_partnership", "arguments": {"goal": goal}},
            ))

        async def complete(self, system, payload, schema):
            assert {fact["fact_id"] for fact in payload["facts"]} == {"fact_1", "fact_2"}
            seen_goals.append(payload["meeting"]["goal"])
            return json.dumps({"matches": matches})

    run = repository.mutate(run["run_id"], run["revision"], add_program).model_dump(mode="json")
    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(MatchProvider())
    pending = client.post(path, headers=headers, json={"message": question}).json()["answer"]
    assert "Проверить факты" in pending["text"] and pending["sources"] == []
    assert seen_goals == []
    review_url = f"/api/v1/ai/runs/{run['run_id']}/reviews"
    decision = review_payload(run)
    decision["decisions"] = [item for item in decision["decisions"] if item["fact_id"] == "city-fact"]
    run = client.post(review_url, json=decision).json()
    generic = client.post(path, headers=headers, json={"message": question}).json()["answer"]
    assert "только общие данные" in generic["text"] and generic["sources"] == []
    assert seen_goals == []
    decision = review_payload(run)
    decision["decisions"] = [item for item in decision["decisions"] if item["fact_id"] == "program-fact"]
    reviewed = client.post(review_url, json=decision)
    assert reviewed.status_code == 200, reviewed.text
    clarification = client.post(path, headers=headers, json={"message": question}).json()["answer"]
    assert "Какая цель встречи" in clarification["text"] and seen_goals == []
    response = client.post(path, headers=headers, json={"message": "Хотим обсудить стажировки для студентов."})
    assert response.status_code == 200, response.text
    answer = response.json()["answer"]
    assert seen_goals == ["стажировки для студентов"]
    assert all(part in answer["text"] for part in ("СберСтудент", "Что предложить", "Почему", "Что спросить", "[1]"))
    assert len(answer["sources"]) == 1
    assert answer["sources"][0]["fact_id"] == "program-fact"
    assert answer["sources"][0]["quote"] == value
    assert client.get(path, headers=headers).json()[-1]["answer"] == answer

    matches.clear()
    client.post(path, headers=headers, json={"message": question})
    empty = client.post(path, headers=headers, json={"message": "Хотим обсудить стажировки для студентов."}).json()["answer"]
    assert "пока нет предложений" in empty["text"] and empty["sources"] == []
    specific = client.post(path, headers=headers, json={"message": specific_question}).json()["answer"]
    assert "пока нет предложений" in specific["text"]
    assert seen_goals[-1] == "сотрудничество в области подготовки кадров и научных исследований"
    ask = client.post(path, headers=headers, json={"message": question}).json()["answer"]
    assert "Какая цель встречи" in ask["text"]
    broad = client.post(path, headers=headers, json={"message": broad_question}).json()["answer"]
    assert "пока нет предложений" in broad["text"] and seen_goals[-1] == broad_question
    follow_up = client.post(path, headers=headers, json={"message": broad_question}).json()["answer"]
    assert "пока нет предложений" in follow_up["text"] and seen_goals[-1] == broad_question


def test_refresh_is_idempotent_and_sources_are_not_recollected(api_client):
    client, repository, calls = api_client
    card, run = collected(client)
    previous_count = len(calls)
    again = client.post(f"/api/v1/ai/cards/{card['id']}/refresh", json={"version": 1, "request_key": "collect-one"})
    assert again.status_code == 202
    assert again.json()["result"]["run_id"] == run["run_id"]
    assert len(calls) == previous_count


def test_chat_edit_requires_owner_confirmation_and_current_revision(api_client, monkeypatch):
    client, repository, _ = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('editor')[0]}"}
    other = {"Authorization": f"Bearer {create_access_token('other')[0]}"}
    card, run = collected(client)
    review = client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=review_payload(run))
    assert review.status_code == 200, review.text
    run = review.json()

    class EditProvider(DemoProvider):
        async def chat(self, messages, **options):
            return Choices(index=0, finish_reason="function_call", message=Messages(
                role="assistant", function_call={
                    "name": "propose_card_edit",
                    "arguments": {"field": "appointment.position", "owner": "Иванов",
                                  "new_value": "Исполняющий обязанности ректора"},
                }))

    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(EditProvider())
    path = f"/api/v1/ai/cards/{card['id']}/chat"
    question = {"message": "Замени должность Иванова на Исполняющий обязанности ректора"}
    invalid = client.post(path, headers=headers, json={"message": "Исправь должность Иванова"})
    assert invalid.json()["detail"] == "chat_edit_value_required"
    first = client.post(path, headers=headers, json=question)
    assert first.status_code == 200, first.text
    edit = first.json()["answer"]["edit"]
    assert edit["before"] == "Ректор" and edit["status"] == "pending"
    assert repository.get(run["run_id"]).revision == run["revision"]
    second = client.post(path, headers=headers, json=question).json()
    confirm = f"{path}/{first.json()['id']}/confirm"
    assert client.post(confirm, headers=other).status_code == 404
    assert client.post(confirm).status_code == 401
    assert client.post(confirm, headers=headers).status_code == 200
    assert client.post(f"{path}/{second['id']}/confirm", headers=headers).status_code == 409
    assert client.post(confirm, headers=headers).status_code == 409

    detail = client.get(f"/api/v1/ai/cards/{card['id']}").json()
    positions = [fact for fact in detail["approved_facts"] if fact["field"] == "appointment.position"]
    assert [fact["value"] for fact in positions] == [edit["after"]]
    assert positions[0]["origin"] == "manual_edit" and positions[0]["evidence"] == []
    audit = repository.reviews(run["run_id"])[-1]
    assert audit["decision"] == "manual_edit" and audit["actor"] == "editor"
    assert json.loads(audit["before_json"])["value"] == edit["before"]
    assert json.loads(audit["after_json"])["value"] == edit["after"]
    assert client.get(path, headers=headers).json()[0]["answer"]["edit"]["status"] == "applied"


def test_chat_timeout_cancels_stalled_model_before_any_action(api_client, monkeypatch):
    import asyncio

    client, repository, calls = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    monkeypatch.setattr("app.api.v1.ai.CHAT_MODEL_TIMEOUT", 0.05)
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    cancelled = []

    class StalledProvider(DemoProvider):
        async def chat(self, messages, **options):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(True)

    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(StalledProvider())
    response = client.post("/api/v1/ai/chat/general", headers=headers, json={"message": "Что ты умеешь?"})
    assert response.status_code == 502 and response.json()["detail"] == "gigachat_timeout"
    assert cancelled == [True] and not calls and not repository.cards()
    assert not repository.general_chat_history("employee", 20)


def test_stalled_site_discovery_returns_controlled_error_before_card_creation(api_client, monkeypatch):
    from threading import Event

    client, repository, calls = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    monkeypatch.setattr("app.api.v1.ai.SITE_DISCOVERY_TIMEOUT", 0.1)
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    started, release, finished = Event(), Event(), Event()

    class IntakeProvider(DemoProvider):
        async def chat(self, messages, **options):
            return Choices(index=0, finish_reason="function_call", message=Messages(
                role="assistant", function_call={"name": "collect_card", "arguments": {
                    "name": "Учебный университет",
                }},
            ))

    def resolve_site(name):
        started.set()
        try:
            release.wait(5)
            return "https://university.example"
        finally:
            finished.set()

    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(IntakeProvider())
    monkeypatch.setattr("app.api.v1.ai.resolve_site", resolve_site)
    try:
        response = client.post("/api/v1/ai/chat/general", headers=headers,
                               json={"message": "Собери информацию о Учебном университете"})
        assert started.is_set() and not finished.is_set()
        assert response.status_code == 502 and response.json()["detail"] == "official_site_discovery_failed"
        assert not repository.cards() and not calls
        assert not repository.general_chat_history("employee", 20)
    finally:
        release.set()
        assert finished.wait(2)
    assert not repository.cards() and not calls


def test_chat_reuses_known_institution_website_without_discovery(api_client, monkeypatch):
    client, repository, calls = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    card = repository.create_card("Северный технический университет", "Город N", "https://university.example")
    scripted_tools(("collect_card", {"name": "Северного технического университета"}))

    def unexpected_search(name):
        pytest.fail(f"Unnecessary site discovery: {name}")

    monkeypatch.setattr("app.api.v1.ai.resolve_site", unexpected_search)
    response = client.post("/api/v1/ai/chat/general", headers=headers,
                           json={"message": "Собери информацию о Северном техническом университете"})
    assert response.status_code == 200, response.text
    answer = response.json()["answer"]
    assert answer["action_result"]["card_id"] == card["id"]
    assert calls == [card["website"]] and len(repository.cards()) == 1


def test_chat_does_not_choose_between_same_named_institutions(api_client, monkeypatch):
    client, repository, calls = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    name = "Гуманитарный колледж"
    for city, website in [("Томск", "https://first.example"), ("Омск", "https://second.example")]:
        repository.create_card(name, city, website)
    scripted_tools(("collect_card", {"name": name}))
    response = client.post("/api/v1/ai/chat/general", headers=headers,
                           json={"message": f"Собери информацию о {name}"})
    assert response.status_code == 200, response.text
    answer = response.json()["answer"]
    assert {item["city"] for item in answer["intake_options"]} == {"Томск", "Омск"}
    assert not calls and len(repository.cards()) == 2


def test_general_chat_keeps_its_own_context_and_starts_collection(api_client, monkeypatch):
    client, repository, calls = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    other = {"Authorization": f"Bearer {create_access_token('other')[0]}"}
    card = repository.create_card("Первый вуз", "Иркутск", "https://first.example")
    question = "Какие вузы есть в Иркутске?"

    class GeneralProvider(DemoProvider):
        async def chat(self, messages, **options):
            assert {"find_cards", "collect_card", "guide_workflow", "clarify_request"} <= {tool["name"] for tool in options["functions"]}
            current = messages[-1]["content"]
            if current == question:
                call = {"name": "find_cards", "arguments": {"query": "Иркутск"}}
            elif current.startswith("Создай"):
                assert messages[1]["content"] == question
                call = {"name": "collect_card", "arguments": {
                    "name": "Второй вуз", "website": "https://second.example",
                }}
            else:
                assert messages[1]["content"] == question
                assert "Первый вуз" in messages[0]["content"]
                call = {"name": "guide_workflow", "arguments": {"topic": "card"}}
            return Choices(index=0, finish_reason="function_call",
                           message=Messages(role="assistant", function_call=call))

    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(GeneralProvider())
    path = "/api/v1/ai/chat/general"
    assert client.get(path).status_code == 401
    assert client.post(path, json={"message": question}).status_code == 401
    response = client.post(path, headers=headers, json={"message": question})
    assert response.status_code == 200, response.text
    assert [item["id"] for item in response.json()["answer"]["cards"]] == [card["id"]]
    follow_up = client.post(path, headers=headers, json={"message": "А кто им руководит?"})
    assert follow_up.json()["answer"]["text"] == "Откройте карточку нужного вуза."
    response = client.post(path, headers=headers, json={"message": "Создай Второй вуз https://second.example"})
    assert response.status_code == 200, response.text
    new_card, = response.json()["answer"]["cards"]
    assert repository.card_job(new_card["id"])["status"] == "completed"
    assert calls == ["https://second.example"]
    assert len(client.get(path, headers=headers).json()) == 3
    assert client.get(path, headers=other).json() == []
    assert client.get(f"/api/v1/ai/cards/{card['id']}/chat", headers=headers).json() == []


def test_chat_collects_new_card_and_reuses_it_on_retry(api_client, monkeypatch):
    client, repository, calls = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    arguments = {"name": "Учебный университет", "website": "https://university.example"}

    class IntakeProvider(DemoProvider):
        async def chat(self, messages, **options):
            tool = next(tool for tool in options["functions"] if tool["name"] == "collect_card")
            assert tool["parameters"]["properties"]["website"]["type"] == "string"
            assert "website" not in tool["parameters"]["required"]
            return Choices(index=0, finish_reason="function_call", message=Messages(
                role="assistant", function_call={"name": "collect_card", "arguments": arguments},
            ))

    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(IntakeProvider())
    path = "/api/v1/ai/chat/intake"
    payload = {"message": "Собери карточку Учебный университет: https://university.example", "request_key": "one"}
    by_name = {"message": "Собери Учебный университет", "request_key": "one"}
    assert client.post(path, json=payload).status_code == 401
    monkeypatch.setattr("app.api.v1.ai.resolve_site", lambda name: None)
    missing = client.post(path, json=by_name, headers=headers)
    assert missing.status_code == 422 and missing.json()["detail"] == "official_site_not_found"
    assert repository.cards() == []

    def resolve_site(name):
        assert name == "Учебный университет"
        return "https://university.example"

    monkeypatch.setattr("app.api.v1.ai.resolve_site", resolve_site)
    response = client.post(path, json=by_name, headers=headers)
    assert response.status_code == 200, response.text
    collection = response.json()["collection"]
    assert collection["card"]["website"] == "https://university.example"
    card_id, job_id = collection["card"]["id"], collection["job"]["job_id"]
    job = client.get(f"/api/v1/ai/jobs/{job_id}").json()
    assert job["status"] == "completed" and job["identity"]["public_site_only"]
    detail = client.get(f"/api/v1/ai/cards/{card_id}").json()
    assert detail["run"]["facts"] and not detail["approved_facts"]
    retry = client.post(f"/api/v1/ai/cards/{card_id}/chat", json=payload, headers=headers)
    assert retry.status_code == 200, retry.text
    assert retry.json()["collection"]["job"]["job_id"] == job_id
    assert len(repository.cards()) == 1 and len(calls) == 1

    repository.update_job(job_id, status="running")
    active = client.post(path, json={**payload, "request_key": "while-running"}, headers=headers)
    assert active.json()["collection"]["job"]["job_id"] == job_id
    assert len(calls) == 1
    repository.update_job(job_id, status="completed")

    arguments["website"] = "https://invented.example"
    invalid = client.post(path, json=payload, headers=headers)
    assert invalid.status_code == 422 and invalid.json()["detail"] == "chat_collection_url_required"
    arguments["website"] = "http://127.0.0.1"
    invalid = client.post(path, headers=headers, json={"message": "Собери Учебный университет http://127.0.0.1"})
    assert invalid.status_code == 422 and invalid.json()["detail"] == "public_website_required"
    assert len(repository.cards()) == 1 and len(calls) == 1


@pytest.mark.parametrize("scope", ["general", "card", "intake"])
@pytest.mark.parametrize("recovers", [True, False])
def test_creation_requires_a_tool_call_even_when_model_claims_success(api_client, monkeypatch, scope, recovers):
    client, repository, calls = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    path = f"/api/v1/ai/chat/{scope}"
    if scope == "card":
        opened = repository.create_card("Открытый университет", "", "https://opened.example")
        path = f"/api/v1/ai/cards/{opened['id']}/chat"
    initial_ids = {card["id"] for card in repository.cards()}
    model_calls = []
    false_success = "Готово! Карточка создана, сведения уже собраны."

    class ClaimingProvider(DemoProvider):
        async def chat(self, messages, **options):
            model_calls.append(options)
            if len(model_calls) == 2:
                assert options["function_call"] == "auto"
                if recovers:
                    return Choices(index=0, finish_reason="function_call", message=Messages(
                        role="assistant", function_call={"name": "collect_card", "arguments": {
                            "name": "Северный технический университет", "website": "https://north.example",
                        }},
                    ))
            return Choices(index=0, finish_reason="stop", message=Messages(
                role="assistant", content=false_success,
            ))

    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(ClaimingProvider())
    response = client.post(path, headers=headers, json={
        "message": "Создай карточку Северный технический университет https://north.example", "request_key": "create-once",
    })
    assert response.status_code == 200, response.text
    assert len(model_calls) == 2
    assert false_success not in response.text
    if recovers:
        card = (response.json()["answer"]["cards"][0] if scope == "general"
                else response.json()["collection"]["card"])
        assert card["id"] not in initial_ids
        assert repository.card(card["id"])["name"] == "Северный технический университет"
        assert repository.card_job(card["id"])["status"] == "completed"
        assert calls == ["https://north.example"]
    else:
        text = response.json()["message"] if scope == "intake" else response.json()["answer"]["text"]
        assert ("Карточка не создана" if scope == "intake" else "Действие не выполнено") in text
        assert {card["id"] for card in repository.cards()} == initial_ids
        assert calls == []


@pytest.mark.parametrize("scope", ["general", "card"])
def test_failed_creation_confirmation_never_saves_a_success_message(api_client, monkeypatch, scope):
    from app.services.llm.workflow_models import WorkflowError

    client, repository, calls = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    opened = repository.create_card("Открытый университет", "", "https://opened.example")
    pending = {"text": "Подтвердите выбранное учреждение.", "sources": [], "intake_options": [{
        "name": "Северный технический университет", "city": "", "website": "https://north.example",
    }]}
    if scope == "general":
        path = "/api/v1/ai/chat/general"
        repository.save_general_chat_turn("employee", None, "Создай карточку", pending)
        history = lambda: repository.general_chat_history("employee", 20)
    else:
        path = f"/api/v1/ai/cards/{opened['id']}/chat"
        repository.save_chat_turn(opened["id"], "employee", None, None, None, "Создай карточку", pending)
        history = lambda: repository.chat_snapshot(opened["id"], "employee", 20)[2]

    def failed_save(*args, **kwargs):
        raise WorkflowError("card_save_failed")

    monkeypatch.setattr(repository, "start_card_intake", failed_save)
    scripted_tools(("resolve_intake", {"action": "confirm", "option": 1}))
    response = client.post(path, headers=headers, json={"message": "Да"})
    assert response.status_code == 409, response.text
    assert "Запускаю сбор" not in json.dumps(history(), ensure_ascii=False)
    assert len(repository.cards()) == 1 and calls == []


@pytest.mark.parametrize("scope", ["general", "card"])
@pytest.mark.parametrize("message", [
    "Как создать карточку Северный технический университет?",
    "Не создавай карточку Северный технический университет",
    "Покажи пример. Создай карточку МЭИ",
])
def test_semantic_explanation_choices_never_execute_a_collection(api_client, monkeypatch, scope, message):
    client, repository, calls = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    path = "/api/v1/ai/chat/general"
    if scope == "card":
        opened = repository.create_card("Открытый университет", "", "https://opened.example")
        path = f"/api/v1/ai/cards/{opened['id']}/chat"
    before = repository.cards()
    scripted_tools(("guide_workflow", {"topic": "collection"}))
    response = client.post(path, headers=headers, json={"message": message})
    assert response.status_code == 200, response.text
    assert response.json()["answer"]["sources"] == []
    assert repository.cards() == before and calls == []


@pytest.mark.parametrize("bad_reply", ["wrong_tool", "invalid_args", "missing_name", "ungrounded_name", "model_failure"])
@pytest.mark.parametrize("scope", ["general", "card"])
def test_invalid_creation_call_cannot_refresh_an_open_card_or_create_a_fake_one(api_client, monkeypatch, bad_reply, scope):
    client, repository, calls = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    opened = repository.create_card("Открытый университет", "", "https://opened.example")
    path = "/api/v1/ai/chat/general" if scope == "general" else f"/api/v1/ai/cards/{opened['id']}/chat"

    class InvalidProvider(DemoProvider):
        async def chat(self, messages, **options):
            assert options["function_call"] == "auto"
            if bad_reply == "model_failure":
                from app.services.llm.client import LLMError
                raise LLMError("gigachat_timeout")
            call = {
                "wrong_tool": {"name": "delete_everything", "arguments": {}},
                "invalid_args": {"name": "collect_card", "arguments": {"unexpected": True}},
                "missing_name": {"name": "collect_card", "arguments": {"name": "карточку"}},
                "ungrounded_name": {"name": "collect_card", "arguments": {"name": "Выдуманный институт"}},
            }[bad_reply]
            return Choices(index=0, finish_reason="function_call", message=Messages(
                role="assistant", function_call=call, content="Карточка создана.",
            ))

    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(InvalidProvider())
    response = client.post(path, headers=headers, json={"message": "Создай карточку Северный технический университет"})
    if bad_reply == "model_failure":
        assert response.status_code == 502 and response.json()["detail"] == "gigachat_timeout"
    else:
        assert response.status_code == 200, response.text
        assert "Действие не выполнено" in response.json()["answer"]["text"]
    assert len(repository.cards()) == 1 and repository.card_job(opened["id"]) is None and calls == []


@pytest.mark.parametrize("scope", ["general", "card"])
def test_creation_recovered_by_semantic_retry_keeps_request_idempotent(api_client, monkeypatch, scope):
    client, repository, calls = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    path = "/api/v1/ai/chat/general"
    if scope == "card":
        opened = repository.create_card("Открытый университет", "", "https://opened.example")
        path = f"/api/v1/ai/cards/{opened['id']}/chat"
    initial_count = len(repository.cards())

    class RecoveringProvider(DemoProvider):
        calls = 0

        async def chat(self, messages, **options):
            self.calls += 1
            assert options["function_call"] == "auto"
            if self.calls == 1:
                return Choices(index=0, finish_reason="stop", message=Messages(role="assistant", content="Готово!"))
            return Choices(index=0, finish_reason="function_call", message=Messages(
                role="assistant", function_call={"name": "collect_card", "arguments": {
                    "name": "Северный технический университет", "website": "https://north.example",
                }},
            ))

    provider = RecoveringProvider()
    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(provider)
    payload = {"message": "Заведи карточку Северный технический университет https://north.example", "request_key": "same"}
    for _ in range(2):
        response = client.post(path, headers=headers, json=payload)
        assert response.status_code == 200, response.text
    assert len(repository.cards()) == initial_count + 1 and calls == ["https://north.example"]


@pytest.mark.parametrize("model_reply", ["inflected_name", "invented_name", "unrepairable_name", "plain_success"])
def test_general_collection_in_natural_language_handles_case_forms_and_invalid_names(api_client, monkeypatch, model_reply):
    client, repository, calls = api_client
    monkeypatch.setenv("JWT_SECRET_KEY", "test-chat-key-used-only-for-this-test")
    headers = {"Authorization": f"Bearer {create_access_token('employee')[0]}"}
    question = "Собери мне информацию об Уральском Лесотехническом университете в Екатеринбурге."
    model_calls, queries = [], []

    class CaseProvider(DemoProvider):
        async def chat(self, messages, **options):
            model_calls.append(options["function_call"])
            if model_reply == "plain_success" and len(model_calls) == 1:
                return Choices(index=0, finish_reason="stop", message=Messages(
                    role="assistant", content="Готово! Карточка создана.",
                ))
            if model_reply == "unrepairable_name":
                name = "Другой университет"
            elif model_reply == "invented_name" and len(model_calls) == 1:
                name = "Уральский государственный Лесотехнический университет"
            else:
                name = "Уральский Лесотехнический университет"
            return Choices(index=0, finish_reason="function_call", message=Messages(
                role="assistant", function_call={"name": "collect_card", "arguments": {
                    "name": name, "city": "Екатеринбург",
                }},
            ))

    def resolve(name):
        queries.append(name)
        return "https://university.example"

    monkeypatch.setattr("app.api.v1.ai.resolve_site", resolve)
    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(CaseProvider())
    response = client.post("/api/v1/ai/chat/general", headers=headers, json={"message": question})
    assert response.status_code == 200, response.text
    if model_reply == "unrepairable_name":
        assert "Действие не выполнено" in response.json()["answer"]["text"]
        assert not repository.cards() and not queries and not calls
    else:
        card, = response.json()["answer"]["cards"]
        assert card["city"] == "Екатеринбург"
        assert card["name"] == "Уральский Лесотехнический университет"
        assert queries == ["Уральский Лесотехнический университет Екатеринбург"]
        assert calls == ["https://university.example"]
    assert model_calls == (["auto"] if model_reply == "inflected_name" else ["auto", "auto"])


def test_actualization_http_preserves_card_requires_replacement_and_keeps_history(api_client):
    from parser.cleaner import HTMLCleaner
    from parser.models import UniversityData, UniversityInfo
    client, repository, _ = api_client
    card, old = collected(client)
    old = client.post(f"/api/v1/ai/runs/{old['run_id']}/reviews", json=review_payload(old)).json()
    replacement = "Исполняющий обязанности ректора"
    def collector(website, name, *args, **kwargs):
        doc = HTMLCleaner().to_document(f"<main><p>Иванов Иван Иванович — {replacement}</p></main>",
            url="https://university.example/managers", section="leadership")
        return UniversityData(university=UniversityInfo(name=name, url=website), documents=[doc])
    class UpdatedProvider(DemoProvider):
        async def complete(self, system, payload, schema):
            if "fragments" not in payload:
                return await super().complete(system, payload, schema)
            return json.dumps({"facts": [{"subject": {"person_name": "Иванов Иван Иванович"},
                "field": "appointment.position", "value": replacement,
                "fragment_ids": [payload["fragments"][0]["fragment_id"]]}], "gaps": []})
    app.dependency_overrides[get_collector] = lambda: collector
    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(UpdatedProvider())
    def refresh(key):
        job = client.post(f"/api/v1/ai/cards/{card['id']}/refresh", json={"version": 1, "request_key": key}).json()
        return client.get(f"/api/v1/ai/jobs/{job['job_id']}").json()
    job = refresh("new-position")
    assert job["status"] == "completed", job
    run = client.get(f"/api/v1/ai/runs/{job['result']['run_id']}").json()
    before = client.get(f"/api/v1/ai/cards/{card['id']}").json()["approved_facts"]
    assert before == old["facts"]
    change_set = client.get(f"/api/v1/ai/runs/{run['run_id']}/changes").json()
    change = next(c for c in change_set["entries"] if c["kind"] == "changed")
    assert change["before"][0]["value"] == "Ректор" and change["after"][0]["value"] == replacement
    payload = review_payload(run)
    assert client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=payload).status_code == 409
    payload["retirements"] = [{"fact_id": fid, "source_checked": True, "reason": "Synthetic replacement checked"}
                              for fid in change["retirement_ids"]]
    result = client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=payload)
    assert result.status_code == 200, result.text
    active = client.get(f"/api/v1/ai/cards/{card['id']}").json()["approved_facts"]
    assert {f["value"] for f in active} == {"Иванов Иван Иванович", replacement}
    assert client.get(f"/api/v1/ai/runs/{old['run_id']}").json() == old
    assert client.get(f"/api/v1/ai/runs/{old['run_id']}/changes").status_code == 200
    def empty(website, name, *args, **kwargs):
        return UniversityData(university=UniversityInfo(name=name, url=website))
    app.dependency_overrides[get_collector] = lambda: empty
    failed = refresh("empty-after-review")
    assert failed["status"] == "failed"
    detail = client.get(f"/api/v1/ai/cards/{card['id']}").json()
    assert detail["run"]["status"] == "failed" and detail["approved_facts"] == active
    history = client.get(f"/api/v1/ai/cards/{card['id']}/history").json()
    assert len(history) == 3 and all(h["approved_count"] == 2 for h in history)
    export = client.post(f"/api/v1/ai/runs/{detail['run']['run_id']}/materials", json={
        "expected_revision": detail["run"]["revision"], "request_key": "export-preserved"}).json()
    export = client.get(f"/api/v1/ai/jobs/{export['job_id']}").json()
    assert export["status"] == "completed", export
    assert "Последний сбор не удался" in client.get(export["result"]["brief_url"]).text


def test_meeting_context_reaches_provider_persistent_material_and_both_exports(api_client):
    client, repository, calls = api_client
    card, run = collected(client)
    run = client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=review_payload(run)).json()
    seen = []

    class MeetingProvider(DemoProvider):
        async def complete(self, system, payload, schema):
            seen.append(payload["meeting"])
            return await super().complete(system, payload, schema)

    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(MeetingProvider())
    meeting = {"goal": "Обсудить стажировки студентов", "date": "2026-11-07"}
    job = client.post(f"/api/v1/ai/runs/{run['run_id']}/materials", json={
        "expected_revision": run["revision"], "request_key": "meeting-context", "meeting": meeting}).json()
    result = client.get(f"/api/v1/ai/jobs/{job['job_id']}").json()["result"]
    assert seen == [meeting]
    restored = DemoRepository(repository.path)
    draft, stale = restored.material(result["material_id"])
    assert not stale and draft.meeting.model_dump() == meeting
    assert restored.card_job(card["id"])["identity"]["meeting"] == meeting
    brief = client.get(result["brief_url"]).text
    presentation = Presentation(io.BytesIO(client.get(result["download_url"]).content))
    text = "\n".join(shape.text for slide in presentation.slides for shape in slide.shapes if shape.has_text_frame)
    assert all(value in brief and value in text for value in meeting.values())


def test_source_check_and_version_are_required(api_client):
    client, repository, calls = api_client
    card, run = collected(client)
    payload = review_payload(run)
    payload["decisions"][0]["source_checked"] = False
    assert client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=payload).status_code == 409
    payload = review_payload(run)
    payload["expected_revision"] -= 1
    assert client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=payload).status_code == 409
    assert repository.reviews(run["run_id"]) == []


def test_new_collection_does_not_allow_reviewing_obsolete_run(api_client):
    client, repository, calls = api_client
    card, old_run = collected(client)
    response = client.post(f"/api/v1/ai/cards/{card['id']}/refresh", json={"version": 1, "request_key": "collect-two"})
    assert response.status_code == 202
    assert client.post(f"/api/v1/ai/runs/{old_run['run_id']}/reviews", json=review_payload(old_run)).status_code == 409
    assert repository.get(old_run["run_id"]).facts


def test_saved_pptx_remains_downloadable_and_marked_stale_after_rejection(api_client):
    client, repository, calls = api_client
    card, run = collected(client)
    run = client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=review_payload(run)).json()
    job = client.post(f"/api/v1/ai/runs/{run['run_id']}/materials", json={
        "expected_revision": run["revision"], "request_key": "export"}).json()
    result = client.get(f"/api/v1/ai/jobs/{job['job_id']}").json()["result"]
    assert client.put(f"/api/v1/ai/materials/{result['material_id']}/report").status_code == 200
    client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=review_payload(run, "reject"))
    # Saved materials are archival snapshots and remain downloadable after a
    # fact review changes; they are marked stale in the report list instead.
    assert client.get(result["download_url"]).status_code == 200
    assert client.get("/api/v1/ai/materials").json()[0]["stale"] is True


def test_missing_credentials_do_not_silently_enable_fixture_mode(api_client, monkeypatch):
    client, repository, calls = api_client
    app.dependency_overrides.pop(get_pipeline)
    for name in ("GIGACHAT_CREDENTIALS", "GIGACHAT_MODEL", "GIGACHAT_SCOPE"):
        monkeypatch.delenv(name, raising=False)
    card = client.post("/api/v1/ai/cards", json={"name": "Test", "website": "https://university.example/"}).json()
    response = client.post(f"/api/v1/ai/cards/{card['id']}/refresh", json={"version": 1, "request_key": "no-key"})
    assert response.status_code == 503
    assert not calls and repository.card_job(card["id"]) is None


def test_explicit_source_stays_on_the_official_domain(api_client):
    client, repository, calls = api_client
    card, run = collected(client)
    response = client.post(f"/api/v1/ai/cards/{card['id']}/refresh", json={"version": 1,
        "request_key": "wrong-domain", "leadership_url": "https://other.example/leadership"})
    assert response.status_code == 422


def test_interrupted_job_can_be_retried_after_server_restart(api_client):
    client, repository, calls = api_client
    card = repository.create_card("Test", "N", "https://university.example")
    job, _ = repository.new_job(card["id"], "interrupted", "collect", {"version": 1})
    repository.update_job(job["job_id"], status="running")
    repository.fail_interrupted_jobs()
    assert repository.job(job["job_id"])["status"] == "failed"
    _, created = repository.new_job(card["id"], "retry-after-restart", "collect", {"version": 1})
    assert created


def test_long_biography_paginates_without_dropping_words(api_client, tmp_path):
    from app.services.meeting_pptx import build_meeting_presentation
    from app.services.llm.models import DraftResult
    from app.services.llm.render import render_markdown
    client, repository, calls = api_client
    card, run = collected(client)
    run = client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=review_payload(run)).json()
    job = client.post(f"/api/v1/ai/runs/{run['run_id']}/materials", json={
        "expected_revision": run["revision"], "request_key": "long-test"}).json()
    result = client.get(f"/api/v1/ai/jobs/{job['job_id']}").json()["result"]
    draft, _ = repository.material(result["material_id"])
    draft.slides[0].theses[0].text = "Начало биографии. " + "Описание этапа карьеры. " * 200 + "Конец биографии."
    path = build_meeting_presentation(draft, tmp_path / "long.pptx")
    presentation = Presentation(path)
    assert len(presentation.slides) > 3
    texts = " ".join(shape.text for slide in presentation.slides for shape in slide.shapes if shape.has_text_frame)
    assert "Начало биографии" in texts and "Конец биографии" in texts
    for word in ("Описание", "этапа", "карьеры."):
        assert texts.split().count(word) == 200
    assert "продолжение" in texts
    for slide in presentation.slides:
        for shape in slide.shapes:
            assert shape.top + shape.height <= presentation.slide_height


def test_customer_card_uses_typed_facts_and_reuses_only_brand_assets(api_client, tmp_path):
    from app.services.meeting_pptx import build_meeting_presentation
    client, repository, calls = api_client
    card, run = collected(client)
    run = client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=review_payload(run)).json()
    job = client.post(f"/api/v1/ai/runs/{run['run_id']}/materials", json={
        "expected_revision": run["revision"], "request_key": "typed-card"}).json()
    result = client.get(f"/api/v1/ai/jobs/{job['job_id']}").json()["result"]
    draft, _ = repository.material(result["material_id"])
    facts = repository.material_facts(result["material_id"])
    fact = facts[0].model_copy(deep=True)
    fact.fact_id = "fact_biography_fixture"
    from app.services.llm.models import FactField
    fact.field = FactField.CAREER
    fact.value = "Начало. " + "Описание этапа карьеры. " * 100 + "Окончание."
    from app.services.llm.models import Fact
    fact = Fact.model_validate_json(fact.model_dump_json())
    draft.sources[fact.fact_id] = fact.evidence
    path = build_meeting_presentation(draft, tmp_path / "customer-card.pptx", [*facts, fact])
    presentation = Presentation(path)
    text = " ".join(shape.text for slide in presentation.slides for shape in slide.shapes if shape.has_text_frame)
    assert "Карточка образовательной организации" in text
    assert "Биография и ответственность" in text
    assert text.split().count("Описание") == 100 and "Окончание." in text
    assert "Корняков" not in text and "Кулинова" not in text and "1308" not in text
    assert all(sum(shape.shape_type == 13 for shape in slide.shapes) == 2 for slide in presentation.slides)
    assert any("customer-card-v1" in slide.notes_slide.notes_text_frame.text for slide in presentation.slides)
    for slide in presentation.slides:
        for shape in slide.shapes:
            assert shape.top + shape.height <= presentation.slide_height


@pytest.mark.parametrize("department,position", [
    ("Филиал в городе N", "Директор филиала"),
    (None, "Заместитель директора"),
    (None, "Советник ректора"),
])
def test_branch_or_support_role_is_not_promoted_to_university_head(api_client, tmp_path, department, position):
    from app.services.meeting_pptx import build_meeting_presentation
    client, repository, calls = api_client
    card, run = collected(client)
    run = client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=review_payload(run)).json()
    job = client.post(f"/api/v1/ai/runs/{run['run_id']}/materials", json={
        "expected_revision": run["revision"], "request_key": "branch-layout"}).json()
    result = client.get(f"/api/v1/ai/jobs/{job['job_id']}").json()["result"]
    draft, _ = repository.material(result["material_id"])
    facts = repository.material_facts(result["material_id"])
    # Rendering fixture: source/review behavior is covered by workflow scope tests.
    for fact in facts:
        fact.subject.department = department
        if fact.field.value == "appointment.position":
            fact.value = position
    path = build_meeting_presentation(draft, tmp_path / "branch.pptx", facts)
    presentation = Presentation(path)
    first = "\n".join(s.text for s in presentation.slides[0].shapes if s.has_text_frame)
    rest = "\n".join(s.text for slide in list(presentation.slides)[1:] for s in slide.shapes if s.has_text_frame)
    assert "Руководитель" not in first and "Иванов Иван Иванович" not in first
    if department:
        assert "Подразделение: Филиал в городе N" in rest
    assert position in rest


@pytest.mark.parametrize("partial", [False, True])
def test_refresh_supports_biography_and_institution_context_without_autoaccept(api_client, partial):
    from parser.cleaner import HTMLCleaner
    client, repository, calls = api_client
    options = []
    def collect(website, name, leadership_url=None, **source_options):
        options.append(source_options)
        card = example_card()
        card.documents = card.documents[:1] + [HTMLCleaner().to_document(
            "<main><p>Университет Северный. В 2025 году студентов очной формы — 1200 человек.</p></main>",
            url="https://university.example/about", section="about")]
        if partial:
            card.documents = card.documents[1:]
            card.errors.append("Не удалось загрузить главную страницу")
        return card
    class DossierProvider(DemoProvider):
        async def complete(self, system, payload, schema):
            if "fields" in payload:
                return json.dumps({"facts": [{"subject": {"entity_kind": "institution", "entity_name": "Университет Северный",
                    "entity_fragment_id": payload["fragments"][0]["fragment_id"]}, "field": "institution.students", "value": "1200",
                    "value_fragment_id": payload["fragments"][0]["fragment_id"],
                    "metric_context": {"period": "2025 году", "scope": "студентов очной формы", "unit": "человек"},
                    "fragment_ids": [payload["fragments"][0]["fragment_id"]]}], "gaps": []})
            return await super().complete(system, payload, schema)
    app.dependency_overrides[get_collector] = lambda: collect
    app.dependency_overrides[get_pipeline] = lambda: AssistantPipeline(DossierProvider())
    card = client.post("/api/v1/ai/cards", json={"name": "Университет Северный", "website": "https://university.example/"}).json()
    payload = {"version": 1, "request_key": "dossier", "biography_url": "https://university.example/rector",
               "institution_urls": ["https://university.example/about"]}
    response = client.post(f"/api/v1/ai/cards/{card['id']}/refresh", json=payload)
    assert response.status_code == 202, response.text
    job = client.get(f"/api/v1/ai/jobs/{response.json()['job_id']}").json()
    assert job["status"] == "completed", job
    run = client.get(f"/api/v1/ai/runs/{job['result']['run_id']}").json()
    assert set(run["results"]) == ({"0.3"} if partial else {"0.2", "0.3"})
    if partial:
        assert run["status"] == "partial"
        assert "Сбор завершён частично" in job["message"] and "Нет документов для извлечения сведений о руководстве" in job["message"]
    assert all(fact["verification_status"] == "pending" for fact in run["facts"])
    assert next(f for f in run["facts"] if f["field"] == "institution.students")["metric_context"]["period"] == "2025 году"
    assert options[0]["include_institution"] is True and options[0]["biography_url"] == payload["biography_url"]
    assert client.post(f"/api/v1/ai/runs/{run['run_id']}/materials", json={
        "expected_revision": run["revision"], "request_key": "unreviewed"}).status_code == 409


@pytest.mark.parametrize("extra", [{"biography_url": "https://foreign.example/rector"},
                                    {"institution_urls": ["https://foreign.example/about"]}])
def test_dossier_sources_must_use_official_domain(api_client, extra):
    client, _, _ = api_client
    card = client.post("/api/v1/ai/cards", json={"name": "Вуз", "website": "https://university.example/"}).json()
    response = client.post(f"/api/v1/ai/cards/{card['id']}/refresh", json={"version": 1, "request_key": "foreign", **extra})
    assert response.status_code == 422


def test_pending_preview_is_marked_and_does_not_accept_facts(api_client):
    client, repository, _ = api_client
    _, run = collected(client)
    response = client.get(f"/api/v1/ai/runs/{run['run_id']}/preview?expected_revision={run['revision']}")
    assert response.status_code == 200
    presentation = Presentation(io.BytesIO(response.content))
    for slide in presentation.slides:
        text = "\n".join(s.text for s in slide.shapes if s.has_text_frame)
        assert "КАНДИДАТЫ НЕ ПРИНЯТЫ" in text
    current = repository.get(run["run_id"])
    assert current.revision == run["revision"] and all(f.verification_status == "pending" for f in current.facts)
    assert client.post(f"/api/v1/ai/runs/{run['run_id']}/materials", json={
        "expected_revision": run["revision"], "request_key": "after-preview"}).status_code == 409
    assert client.get(f"/api/v1/ai/runs/{run['run_id']}/preview?expected_revision=999").status_code == 409


@pytest.mark.parametrize("variant", ["compact", "detailed"])
def test_presentation_variant_is_persisted_and_downloaded_without_changing_facts(api_client, variant):
    client, repository, _ = api_client
    card, run = collected(client)
    run = client.post(f"/api/v1/ai/runs/{run['run_id']}/reviews", json=review_payload(run)).json()
    reviews_before = repository.reviews(run["run_id"])
    job = client.post(f"/api/v1/ai/runs/{run['run_id']}/materials", json={
        "expected_revision": run["revision"], "request_key": "variant-test", "presentation_variant": variant}).json()
    job = client.get(f"/api/v1/ai/jobs/{job['job_id']}").json()
    assert job["status"] == "completed", job
    result = job["result"]
    draft, stale = repository.material(result["material_id"])
    assert draft.presentation_variant == variant and not stale
    assert job["identity"]["presentation_variant"] == result["presentation_variant"] == variant
    word_path = repository.path.parent / "presentations" / f"{result['material_id']}.docx"
    assert word_path.is_file()
    with ZipFile(word_path) as archive:
        assert archive.testzip() is None
        assert "Иванов Иван Иванович" in " ".join(ET.fromstring(archive.read("word/document.xml")).itertext())
    deck = Presentation(io.BytesIO(client.get(result["download_url"]).content))
    if variant == "compact":
        assert len(deck.slides) == 4
        assert "Руководитель учреждения" in deck.slides[0].shapes[2].text
        assert "Справочная информация" in deck.slides[1].shapes[2].text
        assert "Повестка встречи" in deck.slides[2].shapes[2].text
        assert "Предложения и партнерство со Сбером" in deck.slides[3].shapes[2].text
    for slide in deck.slides:
        for shape in slide.shapes:
            assert shape.left >= 0 and shape.top >= 0
            assert shape.left + shape.width <= deck.slide_width
            assert shape.top + shape.height <= deck.slide_height
    notes = "\n".join(s.notes_slide.notes_text_frame.text for s in deck.slides)
    for fact in run["facts"]:
        assert fact["fact_id"] in notes and fact["value"] in notes
        assert fact["evidence"][0]["quote"] in notes
    assert "Полные значения выбранных фактов" in client.get(result["brief_url"]).text
    assert client.put(f"/api/v1/ai/materials/{result['material_id']}/report").status_code == 200
    assert client.get("/api/v1/ai/materials").json()[0]["presentation_variant"] == variant
    assert repository.reviews(run["run_id"]) == reviews_before
    assert client.get(f"/api/v1/ai/runs/{run['run_id']}").json() == run
    mismatch = client.post(f"/api/v1/ai/runs/{run['run_id']}/materials", json={
        "expected_revision": run["revision"], "request_key": "variant-test",
        "presentation_variant": "detailed" if variant == "compact" else "compact"})
    assert mismatch.status_code == 409


def test_compact_preview_stays_unapproved_and_unknown_variant_is_rejected(api_client):
    client, repository, _ = api_client
    card, run = collected(client)
    url = f"/api/v1/ai/runs/{run['run_id']}/preview?expected_revision={run['revision']}"
    response = client.get(url + "&presentation_variant=compact")
    assert response.status_code == 200
    deck = Presentation(io.BytesIO(response.content))
    assert len(deck.slides) == 4
    assert all("КАНДИДАТЫ НЕ ПРИНЯТЫ" in " ".join(s.text for s in slide.shapes if s.has_text_frame) for slide in deck.slides)
    assert client.get(url + "&presentation_variant=unknown").status_code == 422
    assert repository.reviews(run["run_id"]) == []
    assert client.post(f"/api/v1/ai/runs/{run['run_id']}/materials", json={
        "expected_revision": run["revision"], "request_key": "no-review", "presentation_variant": "compact"}).status_code == 409


@pytest.mark.parametrize("source", [
    {"url": "https://foreign.example/report.pdf", "pages": [1]},
    {"url": "https://university.example/report.pdf", "pages": [0]},
    {"url": "https://university.example/report.pdf", "pages": [True]},
    {"url": "https://university.example/report.pdf", "pages": list(range(1, 22))},
])
def test_pdf_api_validates_domain_and_pages(api_client, source):
    client, _, _ = api_client
    card = client.post("/api/v1/ai/cards", json={"name": "Вуз", "website": "https://university.example/"}).json()
    assert client.post(f"/api/v1/ai/cards/{card['id']}/refresh", json={
        "version": 1, "request_key": "pdf-source", "pdf_sources": [source]}).status_code == 422
