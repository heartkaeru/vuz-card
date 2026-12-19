import asyncio
import hashlib
import json

import pytest

from app.services.llm.fragment_models import FragmentExtractionRequest
from app.services.llm.pipeline import AssistantPipeline


NAME = "Иванов Иван Иванович"
PHONE = "+7 (495) 123-45-67"
EMAIL = "rector@example.org"


def request(extra=""):
    text = f"1 {NAME} Ректор Тел.: {PHONE} Email: {EMAIL}{extra}"
    return FragmentExtractionRequest.model_validate({
        "institution": {"id": "example", "name": "Учебный университет", "card_version": 1},
        "project_structured_contacts": True,
        "documents": [{"source_id": "source", "url": "https://university.example/leadership",
                       "text": text, "retrieved_at": "2026-12-05T12:00:00Z", "fragments": [{
                           "fragment_id": "row", "start": 0, "end": len(text),
                           "leadership_position": {"person_name": NAME, "position": "Ректор"},
                           "contact_hints": [
                               {"field": field, "value": value, "owner": {"kind": "person", "label": NAME}}
                               for field, value in (("contact.phone", PHONE), ("contact.email", EMAIL))],
                       }]}],
    })


class Recorder:
    name = "fixture"
    model = "routing-test"

    def __init__(self, facts=()):
        self.payloads, self.facts = [], facts

    async def complete(self, system, payload, schema):
        self.payloads.append(payload)
        return json.dumps({"facts": self.facts, "gaps": []})


def extract(req, *, fast=True, provider=None, **options):
    provider = provider or Recorder()
    result = asyncio.run(AssistantPipeline(provider, structured_fast_path=fast, **options).extract_facts(req))
    return result, provider.payloads


def test_closed_row_avoids_model_but_keeps_exact_evidence_and_human_review():
    req = request()
    result, calls = extract(req)
    assert calls == [] and result.errors == [] and result.complete
    assert {fact.field.value for fact in result.facts} == {
        "person.name", "appointment.position", "contact.phone", "contact.email",
    }
    assert all(fact.validation_status == "passed" and fact.verification_status == "pending" for fact in result.facts)
    for fact in result.facts:
        for proof in fact.evidence:
            assert proof.quote == req.documents[0].text[proof.start_offset:proof.end_offset]
            assert proof.content_sha256 == hashlib.sha256(req.documents[0].text.encode()).hexdigest()
            assert proof.url == str(req.documents[0].url)
    assert result.run.prompt_version == "extract-fragments-v8-structured"


def test_fast_path_preserves_existing_structured_values_and_owners():
    req = request()
    baseline, old_calls = extract(req, fast=False)
    hybrid, new_calls = extract(req)

    def values(result):
        return {(fact.field, fact.value, fact.subject.person_name,
                 fact.contact_owner.kind if fact.contact_owner else None,
                 fact.contact_owner.label if fact.contact_owner else None) for fact in result.facts}

    assert len(old_calls) == 1 and not new_calls
    assert values(hybrid) == values(baseline)


@pytest.mark.parametrize("extra", [
    " Образование: окончил технический университет.",
    " Родился в 1980 году.",
    " Доктор технических наук.",
    " Рабочий телефон: +7 (495) 222-33-44.",
    " Дополнительная почта: office@example.org.",
    " Численность отдела: 30 человек.",
])
def test_extra_information_keeps_the_whole_row_in_model_context(extra):
    req = request(extra)
    _, calls = extract(req)
    assert len(calls) == 1
    assert calls[0]["fragments"][0]["text"] == req.documents[0].text


@pytest.mark.parametrize("position", [
    "Ректор, доктор технических наук", "Ректор, PhD", "Ректор д.т.н.", "Ректор с 01.09.23",
])
def test_extra_qualifiers_inside_a_typed_position_still_reach_the_model(position):
    req = request()
    document = req.documents[0]
    document.text = document.text.replace("Ректор", position)
    document.fragments[0].end = len(document.text)
    document.fragments[0].leadership_position.position = position
    _, calls = extract(req)
    assert len(calls) == 1


def test_contact_projection_must_be_enabled_before_skipping_contact_rows():
    req = request()
    req.project_structured_contacts = False
    _, calls = extract(req)
    assert len(calls) == 1


def test_name_only_request_keeps_the_model_route_until_name_projection_is_supported():
    req = request()
    req.fields = ["person.name"]
    _, calls = extract(req)
    assert len(calls) == 1


def test_unknown_contact_owner_is_not_upgraded_by_the_fast_path():
    req = request()
    req.documents[0].fragments[0].contact_hints[0].owner.kind = "unknown"
    result, calls = extract(req)
    assert len(calls) == 1
    assert all(fact.field != "contact.phone" for fact in result.facts)


def test_conflicting_contact_owners_keep_the_model_route():
    req = request(" Приёмная ректора")
    row = req.documents[0].fragments[0]
    row.contact_hints.append(row.contact_hints[0].model_copy(update={
        "owner": row.contact_hints[0].owner.model_copy(update={"kind": "office", "label": "Приёмная ректора"}),
    }))
    _, calls = extract(req)
    assert len(calls) == 1


def test_source_anchor_needed_by_biography_is_not_removed():
    req = request()
    document = req.documents[0]
    anchor_end = len(document.text)
    biography = "Образование: окончил технический университет."
    document.text += "\n" + biography
    data = req.model_dump(mode="json")
    data["documents"][0]["fragments"].append({
        "fragment_id": "bio", "start": anchor_end + 1, "end": len(document.text),
        "biography_subject": {"person_name": NAME, "anchor_fragment_id": "row"},
    })
    req = FragmentExtractionRequest.model_validate(data)
    provider = Recorder([{"subject": {"person_name": NAME}, "field": "person.education",
                          "value": biography, "fragment_ids": ["bio"]}])
    result, calls = extract(req, provider=provider)
    assert {fragment["fragment_id"] for fragment in calls[0]["fragments"]} == {"row", "bio"}
    education, = [fact for fact in result.facts if fact.field == "person.education"]
    assert education.validation_status == "passed"
    assert {proof.fragment_id for proof in education.evidence} == {"row", "bio"}


def test_fast_path_does_not_bypass_fragment_size_validation():
    req = request(" " * 200)
    result, calls = extract(req, max_fragment_size=100)
    assert calls == [] and result.facts == []
    assert [error.code for error in result.errors] == ["fragment_too_large"]


def test_fast_path_preserves_conflicts_between_two_heads():
    req = request()
    other = request()
    raw = other.model_dump(mode="json")["documents"][0]
    raw["source_id"] = "other"
    raw["text"] = raw["text"].replace(NAME, "Петров Пётр Петрович")
    raw["fragments"][0]["end"] = len(raw["text"])
    raw["fragments"][0]["leadership_position"]["person_name"] = "Петров Пётр Петрович"
    for hint in raw["fragments"][0]["contact_hints"]:
        hint["owner"]["label"] = "Петров Пётр Петрович"
    data = req.model_dump(mode="json")
    data["documents"].append(raw)
    req = FragmentExtractionRequest.model_validate(data)
    result, calls = extract(req)
    assert not calls
    heads = [fact for fact in result.facts if fact.field == "appointment.position"]
    assert len(heads) == 2 and all(fact.verification_status == "conflict" for fact in heads)


@pytest.mark.parametrize("setting,expected", [(None, True), ("false", False), ("1", True), ("off", False)])
def test_backend_enables_fast_path_and_can_disable_it_without_code_changes(monkeypatch, setting, expected):
    from app.api.v1 import ai

    monkeypatch.setattr(ai.GigaChatSettings, "from_env", lambda: None)
    monkeypatch.setattr(ai, "GigaChatProvider", lambda settings: Recorder())
    if setting is None:
        monkeypatch.delenv("VUZ_LLM_STRUCTURED_FAST_PATH", raising=False)
    else:
        monkeypatch.setenv("VUZ_LLM_STRUCTURED_FAST_PATH", setting)
    ai.get_pipeline.cache_clear()
    try:
        assert ai.get_pipeline().structured_fast_path is expected
    finally:
        ai.get_pipeline.cache_clear()
