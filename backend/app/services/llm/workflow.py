"""Parser -> durable candidates -> explicit review -> draft from stored facts."""

import asyncio
import json
import logging
import re
from datetime import timedelta
from os.path import commonprefix
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import ValidationError

from database.llm_store import LLMRepository, stamp
from parser.llm_adapter import to_llm_request
from parser.models import UniversityData
from parser.utils import looks_like_person_name

from .client import LLMError
from .contacts import CONTACT_ROW_OWNER, refine_contact_hints
from .evidence import literal_value_in_text
from .fragment_models import FragmentDocument, FragmentExtractionRequest, parse_extraction_request
from .models import INSTITUTION_METRICS, FactField, GenerationRequest, Institution, MeetingContext
from .official_sources import official_basic_candidates, official_catalog_candidates, official_profile_candidates, official_program_candidates
from .report_sources import official_student_totals
from .pipeline import REVIEW_WINDOW_DAYS, AssistantPipeline, DraftValidationError
from .render import render_accepted_facts_draft
from .workflow_models import ResearchRun, ReviewBatch, WorkflowError
from .changes import compare_run, effective_facts, head_key, person_aliases, person_identity, reconfirmation_matches


LOGGER = logging.getLogger(__name__)
DRAFT_RESPONSE_ERRORS = {"invalid_draft_json", "empty_material", "brief_too_long", "internal_fact_id_in_text",
                         "unknown_fact_reference", "unsupported_number", "context_statement_requires_single_entity"}
DIRECTORY_SCOPE = re.compile(r"(?:/sveden/(?:struct|employees|pedagog)|/(?:structure|directory|staff|employees))(?:/|$)")
REFERENCE_FIELDS = {
    "common": ["institution.type", "institution.location", "institution.founded"],
    "education": ["institution.education_areas", "institution.education_levels", "institution.students",
                  "institution.budget_students", "institution.teaching_staff"],
    "objects": ["institution.dormitory_capacity", "institution.dormitory_occupancy"],
}
ACTING_HEAD_PREFIX = r"(?:и\.\s*о\.|врио|(?:временно\s+)?исполняющ(?:ий|ая)\s+обязанности)\s*"
RECTORATE_ROW = re.compile(r"(?:\d+\s*\|\s*)?ректорат\s*\|\s*(?P<name>[^|]+)\|\s*(?P<position>[^|]+)(?:\|.*)?", re.I | re.S)
DEPUTY_POSITION = re.compile(rf"(?:{ACTING_HEAD_PREFIX})?проректор(?:\s+по\b.+)?", re.I)
RECTOR_POSITION = re.compile(rf"ректор|{ACTING_HEAD_PREFIX}ректор[а]?", re.I)
MEETING_DIRECTORY_ROLE = re.compile(
    rf"\b(?:{ACTING_HEAD_PREFIX}(?:ректор[а]?|директор[а]?)|ректор|проректор|"
    r"при[её]мная\s+(?:ректора|директора)|при[её]мная комиссия|"
    r"контакт[- ]центр|справочная(?: служба)?|канцелярия)\b", re.I,
)
NAVIGATION_LABELS = re.compile(
    r"\b(?:абитуриентам|поступающим|студентам|сотрудникам|преподавателям|"
    r"расписание|личный кабинет)\b"
)
COOKIE_NOTICE = re.compile(r"\b(?:cookie|куки|веб-аналитик\w*|персональн\w* данн\w*)\b", re.I)


def documents_for(card, mode):
    result = []
    for document in card.documents:
        labels = {document.category, document.section}
        leadership = bool(labels & {"leadership", "contacts", "biography", "bio"})
        context = bool(labels & {"organization", "about", "homepage", "programs", "research", "projects",
                                "grants", "project_news", "partnerships", "achievements", "events", "news"})
        unknown = not leadership and not context
        hints = any(f.contact_hints or f.biography_subject or f.leadership_position for f in document.fragments)
        if (mode == "0.2" and (leadership or hints or unknown)
                or mode == "0.3" and (context or unknown)):
            result.append(document)
    if mode == "0.2":
        result.sort(key=lambda d: 0 if d.section == "leadership" else
                    1 if d.section in {"bio", "biography"} or d.category == "leadership" else 2 if d.category == "contacts" else 3)
    else:
        # Reserve the extraction budget for reports and profile pages before homepage text.
        result.sort(key=lambda d: 0 if d.file_sha256 else
                    1 if d.section in {"about", "organization"} else 3 if d.section == "homepage" else 2)
    return result


def prepare_leadership_documents(documents, *, meeting_profile, contact_only_sources=(), diagnostics=None):
    selected = []
    for document in documents:
        fragments = document["fragments"]
        path = urlsplit(document["url"]).path.rstrip("/")
        ignored_hints = 0
        for fragment in fragments:
            quote = document["text"][fragment["start"]:fragment["end"]]
            # A malformed parser hint cannot invalidate other grounded rows.
            # Keep only hints whose actual values occur in the referenced fragment.
            before = len(fragment.get("contact_hints", []))
            fragment["contact_hints"] = [
                hint for hint in fragment.get("contact_hints", []) if literal_value_in_text(
                    hint["value"], quote, email=hint["field"] == "contact.email")
            ]
            ignored_hints += before - len(fragment["contact_hints"])
            refine_contact_hints(fragment, quote)
            if path == "/sveden/struct" and not fragment.get("leadership_position") and not fragment.get("subject_department"):
                row = RECTORATE_ROW.fullmatch(quote.strip())
                if row:
                    name, position = row["name"].strip(), row["position"].strip()
                    if looks_like_person_name(name) and (RECTOR_POSITION.fullmatch(position)
                                                         or DEPUTY_POSITION.fullmatch(position)):
                        fragment["leadership_position"] = {"person_name": name, "position": position}
        if ignored_hints:
            LOGGER.warning("Контактные подсказки без подтверждения исключены: источник=%s, число=%d",
                           document["source_id"], ignored_hints)
            if diagnostics is not None and "0.2:invalid_parser_llm_contract" not in diagnostics:
                diagnostics.append("0.2:invalid_parser_llm_contract")
        if (meeting_profile and document["source_id"] in contact_only_sources
                and path == "/sveden/objects"):
            # Facility inventories contain equipment dimensions and serial numbers,
            # not leadership or meeting contacts. Profile extraction still sees them.
            continue
        # A profile/catalog page can enter 0.2 because of a few contact hints.
        # Its unrelated tables and prose belong to 0.3, not repeated leadership calls.
        if meeting_profile and document["source_id"] in contact_only_sources and not DIRECTORY_SCOPE.search(path):
            relevant = [f for f in fragments if f.get("contact_hints") or f.get("leadership_position")
                        or f.get("biography_subject")]
            if not relevant:
                continue
            ids = {f["fragment_id"] for f in relevant}
            ids.update(fid for f in relevant for hint in f.get("contact_hints", ())
                       for fid in hint.get("context_fragment_ids", ()))
            ids.update(f["biography_subject"]["anchor_fragment_id"] for f in relevant
                       if f.get("biography_subject"))
            fragments = [f for f in fragments if f["fragment_id"] in ids]
            document["fragments"] = fragments
        if meeting_profile and DIRECTORY_SCOPE.search(path):
            relevant = [
                fragment for fragment in fragments
                if not fragment.get("subject_department") and (fragment.get("leadership_position")
                    or MEETING_DIRECTORY_ROLE.search(document["text"][fragment["start"]:fragment["end"]]))
            ]
            referenced = {fid for fragment in relevant for hint in fragment["contact_hints"]
                          for fid in hint["context_fragment_ids"]}
            referenced.update(fragment["biography_subject"]["anchor_fragment_id"] for fragment in relevant
                              if fragment.get("biography_subject"))
            ids = referenced | {fragment["fragment_id"] for fragment in relevant}
            if not ids:
                continue
            document["fragments"] = [fragment for fragment in fragments if fragment["fragment_id"] in ids]
            for fragment in document["fragments"]:
                fragment["contact_hints"] = [hint for hint in fragment["contact_hints"]
                                             if set(hint["context_fragment_ids"]) <= ids]
                biography = fragment.get("biography_subject")
                if biography and biography["anchor_fragment_id"] not in ids:
                    del fragment["biography_subject"]
        selected.append(document)
    return selected


def skip_shared_navigation(documents):
    """Omit repeated navigation fragments from prompts while preserving source offsets."""
    def protected_fragments(fragments):
        anchors = {fragment.get(field) for fragment in fragments
                   for field in ("institution_anchor_id", "entity_anchor_id")}
        anchors.update(fragment["biography_subject"]["anchor_fragment_id"] for fragment in fragments
                       if fragment.get("biography_subject"))
        anchors.update(fid for fragment in fragments for hint in fragment.get("contact_hints", ())
                       for fid in hint.get("context_fragment_ids", ()))
        return {fragment["fragment_id"] for fragment in fragments
                if fragment["fragment_id"] in anchors or fragment.get("leadership_position")
                or fragment.get("biography_subject") or fragment.get("contact_hints")}

    by_prefix = {}
    by_suffix = {}
    for document in documents:
        text = document["text"]
        if len(text) >= 1024:
            host = (urlsplit(document["url"]).hostname or "").removeprefix("www.")
            by_prefix.setdefault((host, text[:1024]), []).append(document)
            by_suffix.setdefault((host, text[-512:]), []).append(document)
    for group in by_prefix.values():
        if len({document["url"] for document in group}) < 2:
            continue
        prefix = commonprefix([document["text"] for document in group])
        if len(set(NAVIGATION_LABELS.findall(prefix.casefold()))) < 3:
            continue
        for document in group:
            fragments = document["fragments"]
            if not any(fragment["end"] > len(prefix) for fragment in fragments):
                continue
            protected = protected_fragments(fragments)
            document["fragments"] = [fragment for fragment in fragments
                                     if fragment["end"] > len(prefix) or fragment["fragment_id"] in protected]
    for group in by_suffix.values():
        if len({document["url"] for document in group}) < 2:
            continue
        suffix = commonprefix([document["text"][::-1] for document in group])[::-1]
        notice = COOKIE_NOTICE.search(suffix)
        if not notice:
            continue
        # Remove only a repeated footer containing explicit cookie/privacy text.
        for document in group:
            boundary = len(document["text"]) - len(suffix)
            fragments = document["fragments"]
            protected = protected_fragments(fragments)
            retained = [fragment for fragment in fragments if fragment["start"] < boundary
                        or fragment["fragment_id"] in protected]
            if retained:
                document["fragments"] = retained


def bind_context_headings(document, source, items):
    """Tie adjacent paragraphs to an explicit, parsed event/project heading."""
    fragments = document["fragments"]
    if any(fragment.get("entity_scope_id") for fragment in fragments):
        return
    url = document["url"].rstrip("/")
    titles = {" ".join(item.title.casefold().split()) for item in items if item.title
              and url in {item.url.rstrip("/"), item.source_url.rstrip("/")}}
    if source.metadata.get("dossier_topic") == "projects":
        # A specific quoted project/research title is a local heading, not a
        # scope for the entire project directory or a generic menu.
        titles.update(" ".join(f.heading.casefold().split()) for f in source.fragments
                      if re.search(r"^(?:тема\s+.*научн\w*\s+исследован\w*|проект\s+|научн\w*\s+проект\s+).*[«\"]", f.heading, re.I))
    if not titles:
        return
    original = {f.fragment_id: f for f in source.fragments}
    anchor = None
    for fragment in fragments:
        original_fragment = original[fragment["fragment_id"]]
        heading = " ".join(original_fragment.heading.casefold().split())
        text = document["text"][fragment["start"]:fragment["end"]]
        if heading in titles and " ".join(text.casefold().split()) == heading:
            anchor = (heading, fragment["fragment_id"])
        elif anchor is not None and heading != anchor[0]:
            anchor = None
        if anchor:
            fragment["entity_scope_id"] = f'{document["source_id"]}:{anchor[1]}'
            fragment["entity_anchor_id"] = anchor[1]


def prioritize_review(facts):
    leadership = {
        fact.subject.person_name for fact in facts
        if fact.field == FactField.POSITION and fact.subject.person_name
        and not getattr(fact.subject, "department", None)
        and (head_key(fact) or DEPUTY_POSITION.fullmatch(fact.value))
    }
    priorities = {
        FactField.POSITION: 0, FactField.NAME: 1, FactField.EDUCATION_AREAS: 4,
        **dict.fromkeys(INSTITUTION_METRICS, 4),
        **dict.fromkeys((FactField.PROFILE, FactField.PROJECT_NAME, FactField.EVENT_NAME), 5),
    }
    def rank(fact):
        if fact.subject.person_name in leadership:
            return min(priorities.get(fact.field, 2), 2)
        if fact.contact_owner and CONTACT_ROW_OWNER.search(f"{fact.contact_owner.label}:"):
            return 3
        if fact.field in {FactField.POSITION, FactField.NAME}:
            return 7
        return priorities.get(fact.field, 6)
    facts.sort(key=lambda fact: (fact.verification_status == "rejected", rank(fact)))


class LLMWorkflow:
    def __init__(self, repository: LLMRepository, pipeline: AssistantPipeline | None = None):
        self.repository = repository
        self.pipeline = pipeline

    def create(self, institution: Institution, card: UniversityData, request_key: str,
               modes=("0.2", "0.3")):
        if not modes or not set(modes) <= {"0.2", "0.3"}:
            raise WorkflowError("unsupported_extraction_modes")
        # Parser model instances can be mutated; validate a fresh immutable snapshot.
        card = UniversityData.model_validate_json(card.model_dump_json())
        return self.repository.create(institution, card.model_dump(mode="json"), request_key,
                                      tuple(dict.fromkeys(modes)))

    async def extract(self, run_id: str, *, context_fields=None, meeting_profile=False,
                      progress_callback=None) -> ResearchRun:
        if self.pipeline is None:
            raise WorkflowError("llm_provider_required")
        run = self.repository.get(run_id)
        if run.status != "queued":
            raise WorkflowError("run_already_started_use_new_request_key_for_retry")

        def start(current, db):
            if current.status != "queued":
                raise WorkflowError("run_already_started")
            current.status = "running"

        run = self.repository.mutate(run_id, run.revision, start)
        card = UniversityData.model_validate(self.repository.source_card(run_id))
        results, errors, cancelled = {}, [], False
        processed_chunks = 0
        total_chunks = self.pipeline.max_chunks * len(run.requested_modes)

        def report_progress(mode, chunk_id):
            nonlocal processed_chunks
            processed_chunks += 1
            if progress_callback is not None:
                progress_callback(mode, processed_chunks, total_chunks, chunk_id)

        try:
            for mode in run.requested_modes:
                selected = documents_for(card, mode)
                if meeting_profile and mode == "0.3":
                    selected = [doc for doc in selected if not DIRECTORY_SCOPE.search(urlsplit(doc.url).path)]
                usable = [d for d in selected if d.text.strip() and d.fragments]
                if len(usable) != len(selected):
                    errors.append(f"{mode}:empty_source_documents")
                selected = usable
                if not selected:
                    errors.append(f"{mode}:no_source_documents")
                    continue
                stage_card = card.model_copy(update={"documents": selected})
                payload = to_llm_request(stage_card, institution_id=run.institution.id,
                                         card_version=run.institution.card_version, schema_version=mode)
                payload["institution"] = run.institution.model_dump(mode="json")
                if mode == "0.2":
                    contact_only_sources = {document.source_id for document in selected
                                            if (document.section == "bio" or not {document.section, document.category}
                                            & {"leadership", "contacts", "biography"})
                                            and any(f.contact_hints or f.biography_subject or f.leadership_position
                                                    for f in document.fragments)}
                    payload["documents"] = prepare_leadership_documents(
                        payload["documents"], meeting_profile=meeting_profile,
                        contact_only_sources=contact_only_sources,
                        diagnostics=errors,
                    )
                    if not payload["documents"]:
                        errors.append(f"{mode}:no_source_documents")
                        continue
                    if meeting_profile:
                        skip_shared_navigation(payload["documents"])
                    # Proven parser contacts remain candidates even if the LLM omits one.
                    payload["project_structured_contacts"] = True
                elif context_fields is not None:
                    payload["fields"] = context_fields
                    # Source-specific projections already provide a bounded catalog
                    # and the official basic fields. Other source pages still go to
                    # the model for additional evidence.
                    projected = list(official_basic_candidates(stage_card.documents, run.institution, []))
                    projected.extend(official_catalog_candidates(stage_card, run.institution, [], set(context_fields)))
                    covered = {}
                    for fact in projected:
                        for proof in fact.evidence:
                            covered.setdefault(str(proof.url).rstrip("/"), set()).add(fact.field.value)
                    if meeting_profile:
                        skip_shared_navigation(payload["documents"])
                    by_source = {document.source_id: document for document in stage_card.documents}
                    for document in payload["documents"]:
                        report_groups = by_source[document["source_id"]].metadata.get("report_page_groups")
                        if report_groups:
                            document["report_page_groups"] = json.loads(report_groups)
                        dossier_topic = by_source[document["source_id"]].metadata.get("dossier_topic")
                        if dossier_topic:
                            document["dossier_topic"] = dossier_topic
                        if meeting_profile:
                            section = re.match(r"^/sveden/(common|education|objects)/?$", urlsplit(document["url"]).path)
                            if section:
                                field_scope = REFERENCE_FIELDS[section[1]]
                                missing = [field for field in field_scope
                                           if field not in covered.get(document["url"].rstrip("/"), ())]
                                document["fields"] = missing or field_scope
                                if not missing:
                                    document["_projection_only"] = True
                            elif document.get("section") == "programs":
                                document["fields"] = ["institution.education_areas", "institution.education_levels"]
                        bind_context_headings(document, by_source[document["source_id"]], (*card.projects, *card.events))
                    if meeting_profile:
                        remaining = [document for document in payload["documents"]
                                     if not document.pop("_projection_only", False)]
                        # The common all-projected case still needs a valid request;
                        # preserve a matching document if no other sources exist.
                        if remaining:
                            payload["documents"] = remaining
                try:
                    if mode == "0.2":
                        valid_documents = []
                        for document in payload["documents"]:
                            try:
                                valid_documents.append(FragmentDocument.model_validate(document))
                            except ValidationError:
                                LOGGER.warning("Документ исключён из извлечения руководства: запуск=%s, источник=%s",
                                               run_id, document["source_id"])
                        if (len(valid_documents) != len(payload["documents"])
                                and f"{mode}:invalid_parser_llm_contract" not in errors):
                            errors.append(f"{mode}:invalid_parser_llm_contract")
                        if not valid_documents:
                            continue
                        request = FragmentExtractionRequest.model_validate({**payload, "documents": valid_documents})
                    else:
                        request = parse_extraction_request(json.dumps(payload, ensure_ascii=False))
                    if progress_callback is None:
                        results[mode] = await self.pipeline.extract_facts(request)
                    else:
                        results[mode] = await self.pipeline.extract_facts(
                            request,
                            progress_callback=lambda chunk_id, current_mode=mode: report_progress(current_mode, chunk_id),
                        )
                    if mode == "0.3":
                        facts = results[mode].facts
                        fields = set(context_fields) if context_fields is not None else set(FactField)
                        facts.extend(f for f in official_basic_candidates(stage_card.documents, run.institution, facts)
                                     if f.field in fields)
                        if FactField.PROFILE in fields:
                            facts.extend(official_profile_candidates(stage_card.documents, run.institution, facts))
                        if FactField.EDUCATION_AREAS in fields:
                            facts.extend(official_program_candidates(stage_card.documents, run.institution, facts))
                        facts.extend(official_catalog_candidates(stage_card, run.institution, facts, fields))
                        if FactField.STUDENTS in fields:
                            facts.extend(official_student_totals(stage_card.documents, run.institution, facts))
                except ValidationError:
                    errors.append(f"{mode}:invalid_parser_llm_contract")
                except LLMError as exc:
                    errors.append(f"{mode}:{exc}")
        except asyncio.CancelledError:
            cancelled = True
            errors.append("extraction_cancelled")
        except Exception:
            # Keep the source snapshot and failure; do not expose source/SDK details.
            LOGGER.exception("Непредвиденная ошибка извлечения: задание=%s, схема=%s", run_id, mode)
            errors.append("unexpected_extraction_error")
        def finish(current, db, *, reconfirm=True):
            current.results = results
            current.facts = [f.model_copy(deep=True) for result in results.values() for f in result.facts]
            if meeting_profile:
                prioritize_review(current.facts)
            current.errors = errors
            partial = bool(errors or card.errors or any(not r.complete for r in results.values()))
            if not results or not current.facts:
                current.status = "failed"
            else:
                current.status = "partial" if partial else "needs_review"
            if reconfirm and not cancelled and current.status != "failed":
                now = stamp()
                for fact, candidates, evidence in reconfirmation_matches(
                    current, card, cutoff=now - timedelta(days=REVIEW_WINDOW_DAYS), now=now,
                ):
                    before = fact.model_dump_json()
                    fact.evidence = evidence
                    fact.last_checked_at = max(item.retrieved_at for item in evidence)
                    fact.freshness_status = "within_window"
                    current.reconfirmed_facts[fact.fact_id] = candidates
                    db.execute("INSERT INTO llm_review VALUES (?,?,?,?,?,?,?,?,?,?)", (
                        f"review_{uuid4().hex}", run_id, current.revision + 1, fact.fact_id,
                        "source_recheck", "system", now.isoformat(),
                        "Точное совпадение по повторно полученному официальному источнику",
                        before, fact.model_dump_json(),
                    ))

        try:
            result = self.repository.mutate(run_id, run.revision, finish)
        except WorkflowError as exc:
            errors.append(str(exc))
            # Preserve a superseded extraction as history without refreshing its accepted facts.
            result = self.repository.mutate(run_id, run.revision,
                                            lambda current, db: finish(current, db, reconfirm=False), check_target=False)
        if cancelled:
            raise asyncio.CancelledError
        return result

    def review(self, run_id: str, batch: ReviewBatch, *, actor: str):
        actor = actor.strip()
        if not actor:
            raise WorkflowError("review_actor_required")
        batch = ReviewBatch.model_validate_json(batch.model_dump_json())
        ids = [decision.fact_id for decision in batch.decisions]
        if len(ids) != len(set(ids)):
            raise WorkflowError("duplicate_review_fact_id")

        def apply(run, db):
            revoke_only = all(decision.decision == "revoke" for decision in batch.decisions)
            if run.status not in {"needs_review", "partial"} and not (run.status == "failed" and revoke_only):
                raise WorkflowError("run_not_reviewable")
            by_id = {f.fact_id: f for f in run.facts}
            active = {f.fact_id: f for f in effective_facts(run)}
            revoking_ids = {d.fact_id for d in batch.decisions if d.decision == "revoke"}
            deciding_current_ids = {d.fact_id for d in batch.decisions if d.decision != "revoke"}
            if not deciding_current_ids <= by_id.keys():
                raise WorkflowError("unknown_review_fact_id")
            if not revoking_ids <= active.keys():
                raise WorkflowError("fact_not_accepted")
            if set(ids) & run.reconfirmed_candidate_ids:
                raise WorkflowError("fact_already_reconfirmed")
            retirement_ids = [decision.fact_id for decision in batch.retirements]
            if len(retirement_ids) != len(set(retirement_ids)) or set(retirement_ids) & set(ids):
                raise WorkflowError("invalid_retirement_fact_ids")
            accepted_ids = {d.fact_id for d in batch.decisions if d.decision == "accept"}
            changes = compare_run(run)["entries"]
            aliases = person_aliases([*active.values(), *by_id.values()])
            active_heads = {person_identity(f, aliases) for f in active.values() if head_key(f)}
            for fid in accepted_ids:
                candidate = by_id[fid]
                if (head_key(candidate) and active_heads
                        and person_identity(candidate, aliases) not in active_heads
                        and not any(c["kind"] == "head_change" and fid in c["retirement_trigger_ids"] for c in changes)):
                    raise WorkflowError("ambiguous_head_replacement")
            required = set()
            for change in changes:
                chosen = [f for f in change["after"] if f.fact_id in accepted_ids]
                if chosen and (change["kind"] != "head_change" or any(head_key(f) for f in chosen)):
                    required.update(change["retirement_ids"])
            if set(retirement_ids) != required:
                raise WorkflowError("explicit_replacement_confirmation_required")
            for retirement in batch.retirements:
                if retirement.fact_id not in active or not retirement.source_checked:
                    raise WorkflowError("replacement_source_check_required")
            now = stamp()
            for decision in batch.decisions:
                if decision.decision == "revoke":
                    fact = active[decision.fact_id]
                    before = fact.model_dump_json()
                    if fact.fact_id in by_id:
                        current_fact = by_id[fact.fact_id]
                        current_fact.verification_status = "pending"
                        current_fact.last_checked_at = None
                        current_fact.freshness_status = "unknown"
                        current_fact.reviewed_by, current_fact.reviewed_at = actor, now
                        after = current_fact.model_dump_json()
                    else:
                        run.retired_fact_ids.append(fact.fact_id)
                        after = json.dumps({"fact": fact.model_dump(mode="json"), "active": False,
                                            "revoked": True}, ensure_ascii=False)
                    db.execute("INSERT INTO llm_review VALUES (?,?,?,?,?,?,?,?,?,?)", (
                        f"review_{uuid4().hex}", run_id, run.revision + 1, fact.fact_id,
                        "revoke", actor, now.isoformat(), decision.reason, before, after))
                    continue

                fact = by_id[decision.fact_id]
                if fact.fact_id in run.retired_fact_ids or fact.origin == "manual_edit":
                    raise WorkflowError("chat_edit_requires_new_proposal")
                if decision.decision == "accept":
                    if fact.validation_status != "passed" or fact.issues or fact.verification_status == "conflict":
                        raise WorkflowError("resolve_conflict_or_validation_before_acceptance")
                    if not decision.source_checked or not fact.evidence:
                        raise WorkflowError("source_check_required")
                before = fact.model_dump_json()
                fact.verification_status = "verified" if decision.decision == "accept" else "rejected"
                fact.reviewed_by, fact.reviewed_at = actor, now
                if decision.decision == "accept":
                    fact.last_checked_at, fact.freshness_status = now, "within_window"
                db.execute("INSERT INTO llm_review VALUES (?,?,?,?,?,?,?,?,?,?)", (
                    f"review_{uuid4().hex}", run_id, run.revision + 1, fact.fact_id,
                    decision.decision, actor, now.isoformat(), decision.reason, before, fact.model_dump_json()))
            for retirement in batch.retirements:
                fact = active[retirement.fact_id]
                run.retired_fact_ids.append(fact.fact_id)
                replaced_by = sorted({candidate.fact_id for change in changes
                                      if fact.fact_id in change["retirement_ids"]
                                      for candidate in change["after"] if candidate.fact_id in accepted_ids})
                after = {"fact": fact.model_dump(mode="json"), "active": False,
                         "replaced_by": replaced_by or sorted(accepted_ids)}
                db.execute("INSERT INTO llm_review VALUES (?,?,?,?,?,?,?,?,?,?)", (
                    f"review_{uuid4().hex}", run_id, run.revision + 1, fact.fact_id,
                    "retire", actor, now.isoformat(), retirement.reason, fact.model_dump_json(), json.dumps(after, ensure_ascii=False)))

            # Restore the prior active value when the accepted replacement that retired it is undone.
            if revoking_ids:
                still_active_ids = active.keys() - revoking_ids
                retirements_by_fact = {}
                for retired_id, after_json in db.execute(
                        "SELECT fact_id,after_json FROM llm_review WHERE run_id=? AND decision='retire'", (run_id,)):
                    retirements_by_fact.setdefault(retired_id, []).append(
                        set(json.loads(after_json).get("replaced_by", [])))
                for retired_id, replacements in retirements_by_fact.items():
                    directly_undone = any(ids & revoking_ids for ids in replacements)
                    replacement_still_active = any(ids & still_active_ids for ids in replacements)
                    if directly_undone and not replacement_still_active and retired_id in run.retired_fact_ids:
                        run.retired_fact_ids.remove(retired_id)

        return self.repository.mutate(run_id, batch.expected_revision, apply)

    def recheck(self, run_id, expected_revision, fact_ids, *, actor):
        ids = set(fact_ids)
        if len(ids) != len(fact_ids):
            raise WorkflowError("duplicate_review_fact_id")

        def apply(run, db):
            if run.status not in {"needs_review", "partial", "failed"}:
                raise WorkflowError("run_not_reviewable")
            active = {fact.fact_id: fact for fact in effective_facts(run)}
            if not ids <= active.keys():
                raise WorkflowError("unknown_review_fact_id")
            now = stamp()
            for fid in fact_ids:
                fact = active[fid]
                before = fact.model_dump_json()
                fact.last_checked_at, fact.freshness_status = now, "within_window"
                db.execute("INSERT INTO llm_review VALUES (?,?,?,?,?,?,?,?,?,?)", (
                    f"review_{uuid4().hex}", run_id, run.revision + 1, fid,
                    "recheck", actor, now.isoformat(), "Повторная сверка перед встречей",
                    before, fact.model_dump_json(),
                ))

        return self.repository.mutate(run_id, expected_revision, apply)

    def material_facts(self, run_id, expected_revision, fact_ids=None):
        run = self.repository.check_current(run_id, expected_revision)
        if run.status not in {"needs_review", "partial", "failed"}:
            raise WorkflowError("run_not_ready_for_generation")
        by_id = {f.fact_id: f for f in effective_facts(run)}
        if fact_ids is None:
            selected = list(by_id.values())
        else:
            known = {f.fact_id for f in [*run.baseline_facts, *run.facts]}
            if fact_ids and set(fact_ids) <= known and not set(fact_ids) <= by_id.keys():
                raise DraftValidationError("only_reviewed_active_facts_are_allowed")
            if not fact_ids or len(fact_ids) != len(set(fact_ids)) or not set(fact_ids) <= by_id.keys():
                raise WorkflowError("invalid_selected_fact_ids")
            selected = [by_id[fid] for fid in fact_ids]
        if not selected:
            raise WorkflowError("no_accepted_facts")
        return run, selected

    async def generate(self, run_id: str, expected_revision: int, *, fact_ids=None,
                       meeting: MeetingContext | None = None, presentation_variant="detailed"):
        if presentation_variant not in {"compact", "detailed"}:
            raise WorkflowError("unsupported_presentation_variant")
        if self.pipeline is None:
            raise WorkflowError("llm_provider_required")
        run, selected = self.material_facts(run_id, expected_revision, fact_ids)
        request = GenerationRequest(schema_version="0.3", institution=run.institution,
                                    facts=selected, meeting=meeting or MeetingContext())
        try:
            draft = await self.pipeline.generate_materials(request)
        except (DraftValidationError, LLMError) as exc:
            if isinstance(exc, DraftValidationError) and str(exc) not in DRAFT_RESPONSE_ERRORS:
                raise
            LOGGER.warning("Черновик модели не получен или отклонён; использованы принятые факты: запуск=%s, причина=%s",
                           run_id, str(exc))
            draft = render_accepted_facts_draft(request, reason=str(exc))
        draft.presentation_variant = presentation_variant
        if run.target_kind == "draft":
            draft.warnings.append("Черновое исследование: личность и реквизиты учреждения не подтверждены в реестре CRM.")
        if run.status == "partial":
            draft.warnings.append("Частичный сбор: ошибки и пропуски исходного исследования сохранены; полнота не подтверждена.")
        if run.status == "failed":
            draft.warnings.append("Последний сбор не удался. Использованы ранее принятые сведения с исходными датами проверки; актуальность новым сбором не подтверждена.")
        material_id = self.repository.save_material(run_id, expected_revision, draft)
        return material_id, draft
