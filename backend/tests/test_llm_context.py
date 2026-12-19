import asyncio
import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.services.llm import AssistantPipeline
from app.services.llm.client import FixtureProvider
from app.services.llm.context_models import ContextExtractionRequest, ContextField
from app.services.llm.context_extraction import distribute_context_budget, select_disclosure_fragments
from app.services.llm.fragment_models import parse_extraction_request
from app.services.llm.models import EntitySubject, ExtractionRequest, FactField, GenerationRequest
from app.services.llm.pipeline import DraftValidationError
from app.services.llm.workflow import skip_shared_navigation
from examples.llm.context_demo import example_request

EXAMPLES = Path(__file__).parents[1] / "examples" / "llm"


def responses():
    return json.loads((EXAMPLES / "extract_context_responses.json").read_text(encoding="utf-8"))


def extract(items=None, request=None, **kwargs):
    output = responses()[0] if items is None else {"facts": items, "gaps": []}
    return asyncio.run(AssistantPipeline(FixtureProvider([output]), **kwargs).extract_facts(
        request or example_request()))


def proposal(field="project.status", value="подготовка заявки", anchor="f2", refs=None):
    return {"subject": {"entity_kind": "project", "entity_name": "Лаборатория робототехники",
                        "entity_fragment_id": anchor},
            "field": field, "value": value, "fragment_ids": refs or [anchor]}


def reviewed_request():
    result = extract()
    now = datetime.now(timezone.utc)
    for fact in result.facts:
        fact.verification_status = "verified"
        fact.reviewed_by = "test-reviewer"
        fact.reviewed_at = fact.last_checked_at = now
        fact.freshness_status = "within_window"
    return GenerationRequest(schema_version="0.3", institution=result.institution, facts=result.facts)


def test_context_keeps_candidate_status_and_exact_source_slices():
    request = example_request()
    result = extract(request=request)
    assert result.complete and result.schema_version == "0.3"
    assert len(result.facts) == 9
    assert all(f.verification_status == "pending" for f in result.facts)
    assert all(isinstance(f.subject, EntitySubject) and f.subject.person_name is None for f in result.facts)
    assert {f.field.value for f in result.facts} >= {"institution.profile", "project.role", "event.date"}
    assert next(f for f in result.facts if f.field.value == "project.role").value == "планирует подать заявку"
    for fact in result.facts:
        for evidence in fact.evidence:
            assert evidence.quote == request.documents[0].text[evidence.start_offset:evidence.end_offset]
            assert evidence.url == str(request.documents[0].url)
            assert len(evidence.content_sha256) == 64


def test_context_accepts_bare_array_without_disabling_scope_validation():
    response = [proposal(), proposal(value="выдуманное значение")]
    result = asyncio.run(AssistantPipeline(FixtureProvider([response])).extract_facts(example_request()))
    assert any(f.validation_status == "passed" for f in result.facts)
    assert any(f.validation_status == "failed" for f in result.facts)


def test_flat_context_response_uses_same_scope_checks():
    item = proposal()
    subject = item.pop("subject")
    flat = {**subject, **item}
    bad = {**flat, "fragment_ids": ["unknown"]}
    result = asyncio.run(AssistantPipeline(FixtureProvider([
        {"facts": [flat, bad], "gaps": []}
    ])).extract_facts(example_request()))
    assert any(f.validation_status == "passed" for f in result.facts)
    assert any("unknown_fragment_id" in f.issues for f in result.facts)


def test_flat_context_response_with_missing_proofs_keeps_supported_items():
    item = proposal()
    subject = item.pop("subject")
    flat = {**subject, **item}
    unsupported = {**flat, "field": "project.name", "fragment_ids": []}
    result = asyncio.run(AssistantPipeline(FixtureProvider([
        {"facts": [flat, unsupported], "gaps": []}
    ])).extract_facts(example_request()))
    assert len(result.facts) == 1 and result.facts[0].validation_status == "passed"
    assert not result.complete and result.errors[0].code == "invalid_context_json"


def test_large_disclosure_table_keeps_only_relevant_rows_and_anchor():
    document = example_request().documents[0]
    blocks = ["Учебный университет", "Помещение | " + "оборудование " * 150,
              "Количество мест в общежитии — 120 мест"]
    text = "\n".join(blocks)
    fragments = [{"fragment_id": str(i), "start": text.index(block), "end": text.index(block) + len(block),
                  "institution_anchor_id": "0"} for i, block in enumerate(blocks)]
    source = type(document).model_validate({**document.model_dump(), "url": "https://university.example/sveden/objects/",
                                            "text": text, "fragments": fragments})
    selected = select_disclosure_fragments(source, [ContextField.DORMITORY_CAPACITY])
    assert [fragment.fragment_id for fragment in selected.fragments] == ["0", "2"]
    assert selected.text == text


def test_small_group_returns_unused_context_budget_to_larger_group():
    request = example_request()
    document = request.documents[0]
    small = request.model_copy(update={"documents": [document.model_copy(update={"fragments": [document.fragments[0]]})]})
    assert distribute_context_budget([small, request], 200, 4) == [1, 3]


def test_context_parser_is_explicit_and_legacy_fields_stay_separate():
    request = example_request()
    assert isinstance(parse_extraction_request(request.model_dump_json()), ContextExtractionRequest)
    raw = json.loads((EXAMPLES / "extract_request.json").read_text(encoding="utf-8"))
    raw["fields"] = ["project.name"]
    with pytest.raises(ValidationError):
        ExtractionRequest.model_validate(raw)


@pytest.mark.parametrize("field,value,issue", [
    ("project.status", "победитель конкурса", "value_not_in_fragment"),
    ("project.name", "робототехники", "context_name_mismatch"),
    ("event.status", "подготовка заявки", "context_entity_field_mismatch"),
    ("project.role", "готовка", "value_not_in_fragment"),
])
def test_unsupported_value_or_kind_rejected(field, value, issue):
    result = extract([proposal(field, value)])
    assert not result.complete
    assert issue in result.facts[0].issues
    assert result.facts[0].verification_status == "rejected"


@pytest.mark.parametrize("changes,issue", [
    ({"fragment_ids": ["f3"]}, "value_not_in_fragment"),
    ({"fragment_ids": ["invented"]}, "unknown_fragment_id"),
    ({"subject": {"entity_kind": "project", "entity_name": "Выдуманный проект",
                  "entity_fragment_id": "f2"}}, "context_entity_not_in_anchor"),
])
def test_name_and_value_require_source_support(changes, issue):
    item = proposal() | changes
    result = extract([item])
    assert issue in result.facts[0].issues


def test_field_scope_does_not_accept_a_neighbouring_events_date():
    item = proposal("project.period", "12 ноября 2026 года", refs=["f3"])
    result = extract([item])
    assert "context_entity_value_scope_mismatch" in result.facts[0].issues


def test_title_and_body_can_share_parser_scope():
    raw = example_request().model_dump(mode="json")
    document = raw["documents"][0]
    project = document["fragments"][1]
    split = document["text"].index(" Университет Северный планирует")
    body = dict(project, fragment_id="project-body", start=split + 1)
    project["end"] = split
    document["fragments"].append(body)
    request = ContextExtractionRequest.model_validate(raw)
    result = extract([proposal(refs=["project-body"])], request)
    assert result.complete
    assert len(result.facts[0].evidence) == 2
    body["entity_scope_id"] = "another-project"
    result = extract([proposal(refs=["project-body"])], ContextExtractionRequest.model_validate(raw))
    assert "context_entity_value_scope_mismatch" in result.facts[0].issues


def test_repeated_event_title_from_other_article_does_not_merge_occurrences():
    request = example_request()
    raw = request.model_dump(mode="json")
    document = raw["documents"][0]
    block = "Карьерный форум «Старт». Дата: 12 ноября 2025 года."
    start = len(document["text"]) + 2
    document["text"] += "\n\n" + block
    document["fragments"].append({"fragment_id": "old-event", "start": start,
                                  "end": len(document["text"]), "entity_scope_id": "old-article"})
    old = {"subject": {"entity_kind": "event", "entity_name": "Карьерный форум «Старт»",
                       "entity_fragment_id": "old-event"},
           "field": "event.date", "value": "12 ноября 2025 года", "fragment_ids": ["old-event"]}
    new = responses()[0]["facts"][7]
    result = extract([new, old], ContextExtractionRequest.model_validate(raw))
    assert result.complete
    assert result.facts[0].subject.entity_id != result.facts[1].subject.entity_id
    old["subject"]["entity_fragment_id"] = "f3"
    result = extract([old], ContextExtractionRequest.model_validate(raw))
    assert "context_entity_value_scope_mismatch" in result.facts[0].issues


def test_publication_date_is_not_accepted_as_event_date_without_text_evidence():
    item = copy.deepcopy(responses()[0]["facts"][7])
    item["value"] = "2026-10-30"
    result = extract([item])
    assert "value_not_in_fragment" in result.facts[0].issues


def test_occurrence_id_does_not_merge_changed_snapshots_of_same_url():
    original = extract([proposal()])
    request = example_request()
    # Equal length change keeps offsets valid; this is another immutable snapshot.
    request.documents[0].text = request.documents[0].text.replace("2026", "2027")
    changed = extract([proposal()], request)
    assert original.facts[0].subject.entity_id != changed.facts[0].subject.entity_id


def test_unknown_or_model_supplied_quote_rejects_whole_model_response():
    item = proposal() | {"quote": "Иная цитата"}
    result = extract([item])
    assert not result.facts and result.errors[0].code == "invalid_context_json"


def test_context_field_filter_and_duplicate_outputs():
    request = example_request()
    request.fields = [ContextField.PROJECT_NAME]
    request = ContextExtractionRequest.model_validate_json(request.model_dump_json())
    result = extract([proposal("project.name", "Лаборатория робототехники")] * 2, request)
    assert len(result.facts) == 1
    result = extract([proposal()], request)
    assert "field_not_requested" in result.facts[0].issues


def test_unrelated_reference_page_does_not_consume_project_extraction_budget():
    request = example_request()
    source = request.documents[0]
    reference = source.model_copy(update={"source_id": "reference-page", "fields": [ContextField.PROFILE]})
    request.documents = [reference, source]
    request.fields = [ContextField.PROJECT_STATUS]
    result = extract([proposal()], request, max_chunks=1)
    fact, = result.facts
    assert fact.validation_status == "passed"
    assert fact.evidence[0].source_id == source.source_id
    assert not result.errors


def test_linked_event_and_project_fields_reach_dedicated_sources_within_budget():
    request = example_request()
    source = request.documents[0]

    def document(source_id, section, count):
        paragraphs = [f"{source_id} {i} " + "Источник " * 10 for i in range(count)]
        fragments, offset = [], 0
        for i, paragraph in enumerate(paragraphs):
            fragments.append({"fragment_id": str(i), "start": offset, "end": offset + len(paragraph)})
            offset += len(paragraph) + 1
        return type(source).model_validate({
            **source.model_dump(), "source_id": source_id, "section": section,
            "text": "\n".join(paragraphs), "fragments": fragments,
        })

    request.documents = [
        document("profile", "about", 12), document("project-index", "projects", 12),
        document("project-page", "projects", 2), document("news-index", "news", 12),
        document("event-page", "events", 2),
    ]
    request.fields = [
        ContextField.PROFILE, ContextField.TYPE, ContextField.PROJECT_NAME, ContextField.PROJECT_ROLE,
        ContextField.PROJECT_DESCRIPTION, ContextField.EVENT_NAME, ContextField.PROJECT_STATUS,
        ContextField.EVENT_STATUS, ContextField.EVENT_DATE,
    ]
    calls = []

    class Recorder(FixtureProvider):
        async def complete(self, system, payload, schema):
            calls.append((payload["source_id"], payload["fields"]))
            return '{"facts":[],"gaps":[]}'

    asyncio.run(AssistantPipeline(Recorder([]), chunk_size=125, overlap=10, max_chunks=8).extract_facts(request))

    assert len(calls) == 8
    assert [source_id for source_id, fields in calls if "project.name" in fields] == ["project-index", "project-page"]
    assert all("project.role" in fields and "project.status" in fields for _, fields in calls if "project.name" in fields)
    assert [source_id for source_id, fields in calls if "event.name" in fields] == ["event-page", "event-page"]
    assert all("event.date" in fields and "event.status" in fields for _, fields in calls if "event.name" in fields)


def test_shared_menu_is_excluded_but_the_original_text_and_anchors_stay():
    menu = "Поступающим Студентам Расписание Личный кабинет " * 40
    title = "Название учреждения"
    prefix = menu + title + "\n"
    documents = []
    for key, value in (("one", "Первый проект"), ("two", "Второй проект")):
        documents.append({
            "url": f"https://institution.example/{key}", "text": prefix + value,
            "fragments": [
                {"fragment_id": "menu", "start": 0, "end": len(menu)},
                {"fragment_id": "anchor", "start": len(menu), "end": len(prefix) - 1},
                {"fragment_id": "content", "start": len(prefix), "end": len(prefix) + len(value),
                 "institution_anchor_id": "anchor"},
            ],
        })
    skip_shared_navigation(documents)
    for document in documents:
        assert [f["fragment_id"] for f in document["fragments"]] == ["anchor", "content"]
        assert document["text"].startswith(prefix)


def test_shared_menu_keeps_leadership_and_contact_evidence():
    menu = "Поступающим Студентам Расписание Личный кабинет " * 40
    contact_heading = "Приёмная"
    leader = "Иванов Иван Иванович — ректор"
    repeated = menu + contact_heading + "\n" + leader + "\n"
    documents = []
    for key in ("one", "two"):
        content = f"office-{key}@example.test"
        documents.append({
            "url": f"https://institution.example/{key}", "text": repeated + content,
            "fragments": [
                {"fragment_id": "menu", "start": 0, "end": len(menu)},
                {"fragment_id": "heading", "start": len(menu), "end": len(menu + contact_heading)},
                {"fragment_id": "leader", "start": len(menu + contact_heading) + 1, "end": len(repeated) - 1,
                 "leadership_position": {"person_name": "Иванов Иван Иванович", "position": "ректор"}},
                {"fragment_id": "contact", "start": len(repeated), "end": len(repeated + content),
                 "contact_hints": [{"context_fragment_ids": ["heading"]}]},
            ],
        })
    skip_shared_navigation(documents)
    for document in documents:
        assert [f["fragment_id"] for f in document["fragments"]] == ["heading", "leader", "contact"]
        assert document["text"].startswith(repeated)


def test_incompatible_values_flag_conflict_without_auto_selection():
    items = [proposal(), proposal(value="планирует подать заявку")]
    result = extract(items)
    assert all(f.verification_status == "conflict" for f in result.facts)
    assert all("conflicting_context_values" in f.issues for f in result.facts)


def test_batch_limits_and_unavailable_provider_are_not_empty_success():
    result = asyncio.run(AssistantPipeline(FixtureProvider([])).extract_facts(example_request()))
    assert not result.complete and result.errors[0].code == "fixture_exhausted"
    result = extract([], chunk_size=100, overlap=10)
    assert any(e.code == "context_scope_too_large" for e in result.errors)
    result = extract([], chunk_size=250, overlap=10, max_chunks=1)
    assert any(e.code == "context_batch_limit_reached" for e in result.errors)


def test_mutated_fragment_bounds_checked_again_before_llm_call():
    request = example_request()
    request.documents[0].fragments[0].end = 99999
    with pytest.raises(ValidationError):
        extract([], request)


def test_pending_or_stale_context_facts_cannot_generate_materials():
    request = reviewed_request()
    request.facts[0].verification_status = "pending"
    with pytest.raises(DraftValidationError, match="only_reviewed"):
        asyncio.run(AssistantPipeline(FixtureProvider([])).generate_materials(request))
    request = reviewed_request()
    request.facts[0].last_checked_at -= timedelta(days=8)
    with pytest.raises(DraftValidationError, match="freshness_check"):
        asyncio.run(AssistantPipeline(FixtureProvider([])).generate_materials(request))


def test_context_generation_requires_opt_in_and_matching_entity_kind():
    request = reviewed_request()
    request.schema_version = "0.1"
    with pytest.raises(DraftValidationError, match="require_schema_0_3"):
        asyncio.run(AssistantPipeline(FixtureProvider([])).generate_materials(request))
    request.schema_version = "0.3"
    request.facts[0].subject.entity_kind = "project"
    with pytest.raises(DraftValidationError, match="context_subject_field_mismatch"):
        asyncio.run(AssistantPipeline(FixtureProvider([])).generate_materials(request))


def test_context_generation_sends_entity_values_but_no_unreviewed_quote_details():
    class RecordingProvider(FixtureProvider):
        async def complete(self, system, payload, schema):
            assert "draft-context-v3" in system
            assert payload["facts"][1]["entity"]["name"] == "Лаборатория робототехники"
            assert "quote" not in json.dumps(payload)
            assert "fictional-context" not in json.dumps(payload)
            return await super().complete(system, payload, schema)

    request = reviewed_request()
    draft = asyncio.run(AssistantPipeline(RecordingProvider([responses()[1]])).generate_materials(request))
    assert draft.status == "draft" and draft.run.prompt_version == "draft-context-v3"
    assert draft.schema_version == "0.3"
    assert set(draft.sources) == {f.fact_id for f in request.facts}


def test_context_generation_rejects_invented_numbers_or_references():
    request = reviewed_request()
    output = responses()[1]
    output["slides"][0]["theses"][0]["text"] += " Бюджет 900000 рублей."
    with pytest.raises(DraftValidationError, match="unsupported_number"):
        asyncio.run(AssistantPipeline(FixtureProvider([output])).generate_materials(request))
    output = responses()[1]
    output["slides"][0]["theses"][0]["fact_ids"] = ["unknown-fact"]
    with pytest.raises(DraftValidationError, match="unknown_fact_reference"):
        asyncio.run(AssistantPipeline(FixtureProvider([output])).generate_materials(request))


def test_context_empty_text_result_is_a_gap_not_university_has_no_projects():
    result = extract([])
    assert result.complete and not result.facts
    assert "переданных фрагментах" in result.gaps[0]


def test_context_statements_and_titles_are_built_from_exact_reviewed_values():
    request = reviewed_request()
    output = responses()[1]
    output["brief_sections"][1]["title"] = "Успешно поддержанные проекты"
    output["brief_sections"][1]["statements"][0]["text"] = "Вуз победил в конкурсе и получил поддержку."
    draft = asyncio.run(AssistantPipeline(FixtureProvider([output])).generate_materials(request))
    section = draft.brief_sections[1]
    assert section.title == "Проекты"
    assert "Роль учреждения: планирует подать заявку" in section.statements[0].text
    assert "Статус проекта: подготовка заявки" in section.statements[0].text
    assert "победил" not in section.statements[0].text


def test_one_context_statement_cannot_mix_entities():
    request = reviewed_request()
    output = responses()[1]
    output["slides"][0]["theses"][0] = {"text": "Сводные сведения.", "fact_ids": ["fact_2", "fact_6"]}
    with pytest.raises(DraftValidationError, match="context_statement_requires_single_entity"):
        asyncio.run(AssistantPipeline(FixtureProvider([output])).generate_materials(request))


def test_one_institution_statement_can_use_facts_from_multiple_sources():
    request = reviewed_request()
    profile = request.facts[0]
    program = profile.model_copy(update={
        "fact_id": "another-official-source",
        "subject": profile.subject.model_copy(update={"entity_id": "another-source-entity"}),
        "field": FactField.EDUCATION_AREAS,
        "value": "Прикладная информатика",
    })
    request.facts.append(program)
    output = responses()[1]
    output["slides"][0]["theses"][0] = {
        "text": "Сведения об учреждении.", "fact_ids": ["fact_1", program.fact_id],
    }

    draft = asyncio.run(AssistantPipeline(FixtureProvider([output])).generate_materials(request))

    statement = draft.slides[0].theses[0]
    assert statement.fact_ids == [profile.fact_id, program.fact_id]
    assert "Прикладная информатика" in statement.text
    assert profile.value.rstrip(". ") in statement.text


def test_brief_limit_also_applies_after_context_template_expansion():
    request = reviewed_request()
    request.facts[0].value = "исследования " * 801
    with pytest.raises(DraftValidationError, match="brief_too_long"):
        asyncio.run(AssistantPipeline(FixtureProvider([responses()[1]])).generate_materials(request))


def test_equivalent_context_theses_are_not_duplicated_after_rendering():
    request = reviewed_request()
    output = responses()[1]
    output["slides"][0] = {"title": "Профиль", "theses": [
        {"text": "Ключевой профиль — инженерное образование.", "fact_ids": ["fact_1"]},
        {"text": "Важное место занимают прикладные исследования.", "fact_ids": ["fact_1"]},
    ]}
    draft = asyncio.run(AssistantPipeline(FixtureProvider([output])).generate_materials(request))
    assert len(draft.slides[0].theses) == 1
    assert "ключевой" not in draft.slides[0].theses[0].text.casefold()


def test_brief_word_limit_counts_deduplicated_context_statements():
    request = reviewed_request()
    request.facts[0].value = "исследования " * 300
    output = responses()[1]
    output["brief_sections"] = [{"title": "Профиль", "statements": [
        {"text": "Профиль учреждения", "fact_ids": ["fact_1"]},
        {"text": "Направление деятельности", "fact_ids": ["fact_1"]},
        {"text": "Научная деятельность", "fact_ids": ["fact_1"]},
    ]}]
    draft = asyncio.run(AssistantPipeline(FixtureProvider([output])).generate_materials(request))
    assert len(draft.brief_sections[0].statements) == 1
    assert len(draft.brief_sections[0].statements[0].text.split()) < 800


def test_mixed_brief_accepts_separate_leadership_and_context_statements():
    request = reviewed_request()
    leadership = parse_extraction_request((EXAMPLES / "extract_request.json").read_text(encoding="utf-8"))
    leadership.institution = request.institution
    saved = json.loads((EXAMPLES / "extract_responses.json").read_text(encoding="utf-8"))
    people = asyncio.run(AssistantPipeline(FixtureProvider(saved)).extract_facts(leadership)).facts
    now = datetime.now(timezone.utc)
    for fact in people:
        fact.verification_status = "verified"
        fact.reviewed_by = "test-reviewer"
        fact.reviewed_at = fact.last_checked_at = now
        fact.freshness_status = "within_window"
    request.facts.extend(people)
    output = responses()[1]
    statement = {"text": "; ".join(f.value for f in people),
                 "fact_ids": [f"fact_{index}" for index in range(10, 10 + len(people))]}
    output["brief_sections"].append({"title": "Руководство", "statements": [statement]})
    output["slides"].append({"title": "Руководство", "theses": [copy.deepcopy(statement)]})
    draft = asyncio.run(AssistantPipeline(FixtureProvider([output])).generate_materials(request))
    assert draft.brief_sections[-1].title == "Руководство"
    assert len(draft.sources) == 9 + len(people)
    assert draft.brief_sections[1].title == "Проекты"
