"""Extraction produces review candidates; drafting accepts only reviewed facts."""

import hashlib
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from .client import JSONProvider, LLMError
from .context_models import ContextExtractionOutput, ContextExtractionRequest, ContextFactProposal, context_response_items
from .fragment_models import FragmentExtractionOutput, FragmentFactProposal
from .context_render import context_statement, context_title
from .names import folded, person_name_in_quote
from .contacts import contact_statement
from .leadership_render import leadership_statement
from .models import (
    DraftOutput, DraftResult, EntitySubject, Evidence, ExtractionOutput, ExtractionRequest,
    INSTITUTION_METRICS, ExtractionResult, Fact, FactField, GenerationRequest, PipelineError, RunInfo,
)

PROMPTS = Path(__file__).with_name("prompts")
LOGGER = logging.getLogger(__name__)
REVIEW_WINDOW_DAYS = 7


class DraftValidationError(ValueError):
    pass


def fact_needs_recheck(fact: Fact, now: datetime, window_days: int = REVIEW_WINDOW_DAYS) -> bool:
    checked = fact.last_checked_at
    return (fact.freshness_status != "within_window" or checked is None
            or checked.utcoffset() is None or checked > now
            or now - checked > timedelta(days=window_days))


def normalize(text: str) -> str:
    """Only whitespace is normalized for evidence matching; wording is preserved."""
    return " ".join(text.split())


def strip_reference_annotations(text: str, allowed_ids: list[str]) -> str:
    """Remove only parenthesized ID annotations already listed in structured refs.

    Unknown IDs and IDs embedded in prose are deliberately left for rejection.
    No factual words, values or source evidence are changed.
    """
    pattern = (r"\((?:fact_ids?:\s*)?(?:\[)?"
               r"(fact_[a-zA-Z0-9_]+(?:\s*[,;]\s*fact_[a-zA-Z0-9_]+)*)"
               r"(?:\])?\)")

    def replace(match):
        refs = re.split(r"\s*[,;]\s*", match.group(1))
        return "" if set(refs) <= set(allowed_ids) else match.group()

    return re.sub(r" +([.,;:])", r"\1", re.sub(pattern, replace, text)).strip()


def chunks(text: str, size: int, overlap: int):
    """Bounded chunks with original offsets; overlap helps preserve nearby context."""
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            boundary = text.rfind("\n", start + size // 2, end)
            if boundary != -1:
                end = boundary + 1
        yield start, end, text[start:end]
        if end == len(text):
            break
        start = end - overlap


REPAIR_PROMPT = (
    "Ты исправляешь повреждённый JSON. Верни ТОЛЬКО исправленный JSON-объект "
    "по той же схеме, без markdown и пояснений. Не добавляй новых фактов: "
    "сохрани все элементы, которые уже есть, и корректно закрой массивы."
)


async def complete_validated(provider, model, prompt, payload, schema, attempts: int = 3, *, on_partial=None):
    """Запрашивает JSON и чинит ответ, если модель сломала формат.

    GigaChat периодически путает скобки и кавычки. Сначала пробуем локальные
    исправления, затем просим модель переписать свой же JSON, затем спасаем
    корректные факты из начала ответа.
    """

    last_exc: Exception | None = None
    validation_exc: Exception | None = None
    previous_raw = ""
    partial_result = None
    cleaned = ""
    for attempt in range(max(1, attempts)):
        try:
            if attempt == 0 or not previous_raw:
                raw = await provider.complete(prompt, payload, schema)
            else:
                repair_data = {"broken_json": previous_raw}
                if validation_exc is not None:
                    repair_data["validation_errors"] = [
                        {"path": list(error["loc"]), "type": error["type"]}
                        for error in validation_exc.errors(include_input=False, include_context=False,
                                                           include_url=False)[:12]
                    ]
                raw = await provider.complete(REPAIR_PROMPT, repair_data, schema)
            previous_raw = raw
            cleaned = _strip_code_fence(raw)
            if model in (ExtractionOutput, FragmentExtractionOutput, ContextExtractionOutput):
                cleaned = normalize_extraction_envelope(cleaned, model=model)
            try:
                return model.model_validate_json(cleaned)
            except ValidationError:
                # Модель иногда вставляет неэкранированные кавычки в значения
                # и путает закрывающие скобки: [ "id" } вместо [ "id" ].
                repaired = _balance_brackets(
                    _fix_unclosed_keys(_escape_inner_quotes(cleaned))
                )
                try:
                    return model.model_validate_json(repaired)
                except ValidationError:
                    salvaged = _salvage_payload(repaired, model)
                    if salvaged is not None:
                        return model.model_validate(salvaged)
                    raise
        except ValidationError as exc:
            validation_exc = validation_exc or exc
            last_exc = exc
            if on_partial is not None:
                candidate = partial_extraction(cleaned, model)
                if candidate is not None and (partial_result is None
                                              or len(candidate.facts) > len(partial_result.facts)):
                    partial_result = candidate
                # Missing evidence cannot be manufactured by a JSON repair call
                # that sees only the previous response, not the original source.
                problems = exc.errors(include_input=False, include_context=False, include_url=False)
                if candidate is not None and problems and all(
                    problem["loc"][-1:] == ("fragment_ids",) and problem["type"] in {"missing", "too_short"}
                    for problem in problems
                ):
                    on_partial()
                    return candidate
        except LLMError as exc:
            last_exc = validation_exc or exc
            # Транспортные и оборванные ответы нельзя исправить повторным
            # запросом на «починку JSON»; SDK уже выполняет сетевые повторы.
            break
    if validation_exc is not None:
        # Record validation paths and codes only, without source or model text.
        LOGGER.warning("Model response validation failed: contract=%s source=%s errors=%s",
                       model.__name__, payload.get("source_id", ""),
                       [(list(error["loc"]), error["type"]) for error in
                        validation_exc.errors(include_input=False, include_context=False, include_url=False)[:8]])
    if partial_result is not None:
        on_partial()
        return partial_result
    assert last_exc is not None
    raise last_exc


def normalize_extraction_envelope(text, *, model=None):
    """Unwrap equivalent JSON produced by the model; validate every proposal afterwards."""
    try:
        data = json.loads(text)
    except ValueError:
        return text
    if isinstance(data, list):
        data = {"facts": data, "gaps": []}
    if not isinstance(data, dict) or not isinstance(data.get("facts"), list):
        return text
    data.setdefault("gaps", [])
    if model is ContextExtractionOutput:
        data["facts"] = context_response_items(data["facts"])
    return json.dumps(data, ensure_ascii=False)


def partial_extraction(text, model):
    """Keep strictly typed proposals from a batch when its other items are malformed."""
    item_model = {FragmentExtractionOutput: FragmentFactProposal,
                  ContextExtractionOutput: ContextFactProposal}.get(model)
    if item_model is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict) or set(data) - {"facts", "gaps"} or not isinstance(data.get("facts"), list):
        return None
    valid = []
    for item in data["facts"]:
        try:
            valid.append(item_model.model_validate(item))
        except ValidationError:
            continue
    if not valid:
        return None
    gaps = data.get("gaps", [])
    return model(facts=valid, gaps=[gap for gap in gaps if isinstance(gap, str)] if isinstance(gaps, list) else [])


def _fix_unclosed_keys(text: str) -> str:
    """Чинит ключ без закрывающей кавычки: "value_fragment_id: null"."""

    return re.sub(
        r'"([A-Za-z_][A-Za-z0-9_]*):\s*(null|true|false|-?\d+(?:\.\d+)?)"',
        r'"\1": \2',
        text,
    )


def _balance_brackets(text: str) -> str:
    """Исправляет перепутанные закрывающие скобки и незакрытые контейнеры."""

    out: list[str] = []
    stack: list[str] = []
    in_string = False
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if in_string:
            out.append(char)
            if char == "\\" and index + 1 < length:
                out.append(text[index + 1])
                index += 2
                continue
            if char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
        elif char in "[{":
            stack.append(char)
            out.append(char)
        elif char in "]}":
            wanted = "{" if char == "}" else "["
            if stack and stack[-1] != wanted:
                out.append("}" if stack[-1] == "{" else "]")
                stack.pop()
            else:
                out.append(char)
                if stack:
                    stack.pop()
        else:
            out.append(char)
        index += 1
    if in_string:
        out.append('"')
    for opener in reversed(stack):
        out.append("]" if opener == "[" else "}")
    return "".join(out)


def _salvage_payload(text: str, model):
    """Собирает валидные факты из ответа, у которого испорчен хвост."""

    facts = _scan_complete_objects(text)
    if not facts:
        return None
    fields = getattr(model, "model_fields", {})
    payload: dict[str, object] = {}
    if "facts" in fields:
        payload["facts"] = facts
    if "gaps" in fields:
        payload["gaps"] = []
    return payload or None


def _scan_complete_objects(text: str) -> list[dict]:
    """Читает объекты массива facts до первого невалидного."""

    match = re.search(r'"facts"\s*:\s*\[', text)
    if not match:
        return []
    index = match.end()
    depth = 0
    start: int | None = None
    collected: list[dict] = []
    length = len(text)
    while index < length:
        char = text[index]
        if char == '"':
            index += 1
            while index < length and text[index] != '"':
                if text[index] == "\\":
                    index += 1
                index += 1
        elif char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0 and start is not None:
                chunk = _escape_inner_quotes(text[start : index + 1])
                chunk = _balance_brackets(chunk)
                try:
                    collected.append(json.loads(chunk))
                except ValueError:
                    return collected
                start = None
        index += 1
    return collected


def _escape_inner_quotes(text: str) -> str:
    """Экранирует кавычки внутри строковых значений JSON."""

    out: list[str] = []
    in_string = False
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if not in_string:
            out.append(char)
            if char == '"':
                in_string = True
            index += 1
            continue
        if char == "\\" and index + 1 < length:
            out.append(char)
            out.append(text[index + 1])
            index += 2
            continue
        if char == '"':
            lookahead = index + 1
            while lookahead < length and text[lookahead] in " \t\r\n":
                lookahead += 1
            if lookahead >= length or text[lookahead] in ",}]:":
                out.append(char)
                in_string = False
            else:
                out.append('\\"')
        else:
            out.append(char)
        index += 1
    return "".join(out)


def _strip_code_fence(raw: str) -> str:
    """Убирает ```json ... ``` и текст вокруг JSON-объекта."""

    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    if text.startswith("["):
        return text
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        text = text[start : end + 1]
    return text


class AssistantPipeline:
    def __init__(self, provider: JSONProvider, *, chunk_size: int = 12000,
                 overlap: int = 1000, max_chunks: int = 50, review_window_days: int = REVIEW_WINDOW_DAYS,
                 max_fragment_size: int = 4000, fragment_chunk_size: int | None = None,
                 structured_fast_path: bool = False):
        if (chunk_size < 100 or not 0 <= overlap < chunk_size // 2
                or max_chunks < 1 or review_window_days < 1
                or max_fragment_size < 100):
            raise ValueError("Invalid chunk limits")
        self.provider = provider
        self.chunk_size = chunk_size
        self.overlap = overlap
        self.max_chunks = max_chunks
        self.max_fragment_size = max_fragment_size
        self.fragment_chunk_size = fragment_chunk_size or chunk_size
        self.structured_fast_path = structured_fast_path
        self.review_window_days = review_window_days

    def run_info(self, prompt_version: str) -> RunInfo:
        return RunInfo(provider=self.provider.name, model=self.provider.model,
                       prompt_version=prompt_version, created_at=datetime.now(timezone.utc))

    async def extract_facts(self, request: ExtractionRequest | ContextExtractionRequest,
                            *, progress_callback=None) -> ExtractionResult:
        if request.schema_version == "0.3":
            from .context_extraction import (
                context_field_groups, distribute_context_budget, documents_for_context_group, extract_context,
            )

            fields = getattr(request, "fields", None)
            if fields and len(fields) > 3:
                # Small, typed groups share one extraction budget.
                results = []
                groups = [
                    (group, documents)
                    for kind, group in context_field_groups(fields)
                    if (documents := documents_for_context_group(request.documents, kind, group))
                ]
                if not groups:
                    return await extract_context(self, request, progress_callback=progress_callback)
                parts = [request.model_copy(update={"fields": group, "documents": documents})
                         for group, documents in groups]
                limits = distribute_context_budget(parts, self.chunk_size, self.max_chunks)
                for part, chunk_limit in zip(parts, limits):
                    allowed = {field.value for field in part.fields}
                    result = await extract_context(
                        self, part, chunk_limit=chunk_limit, progress_callback=progress_callback,
                        interleave_sources=True,
                    )
                    result = result.model_copy(
                        update={
                            "facts": [
                                fact for fact in result.facts
                                if fact.field.value in allowed
                            ]
                        }
                    )
                    results.append(result)
                return results[0].model_copy(
                    update={
                        "facts": [fact for result in results for fact in result.facts],
                        "gaps": list(dict.fromkeys(
                            gap for result in results for gap in result.gaps
                        )),
                        "errors": [error for result in results for error in result.errors],
                        "complete": all(result.complete for result in results),
                    }
                )
            if progress_callback is None:
                return await extract_context(self, request)
            return await extract_context(self, request, progress_callback=progress_callback)
        if request.schema_version == "0.2":
            from .fragment_extraction import extract_with_fragments
            if progress_callback is None:
                return await extract_with_fragments(self, request)
            return await extract_with_fragments(self, request, progress_callback=progress_callback)
        prompt = (PROMPTS / "extract.txt").read_text(encoding="utf-8")
        facts, errors, gaps = [], [], []
        seen = set()
        processed = 0
        for document in request.documents:
            digest = hashlib.sha256(document.text.encode("utf-8")).hexdigest()
            for start, end, text in chunks(document.text, self.chunk_size, self.overlap):
                chunk_id = f"{document.source_id}:{start}-{end}"
                if processed >= self.max_chunks:
                    errors.append(PipelineError(source_id=document.source_id,
                                                chunk_id=chunk_id, code="chunk_limit_exceeded"))
                    break
                processed += 1
                payload = {
                    "institution": request.institution.model_dump(mode="json"),
                    "requested_fields": request.fields,
                    "document": {"source_id": document.source_id, "title": document.title,
                                 "chunk_id": chunk_id, "text": text},
                }
                try:
                    output = await complete_validated(
                        self.provider,
                        ExtractionOutput,
                        prompt,
                        payload,
                        ExtractionOutput.model_json_schema(),
                    )
                except (ValidationError, LLMError) as exc:
                    errors.append(PipelineError(source_id=document.source_id, chunk_id=chunk_id,
                                                code=str(exc) if isinstance(exc, LLMError)
                                                else "invalid_extraction_json"))
                    if progress_callback:
                        progress_callback(chunk_id)
                    continue
                if progress_callback:
                    progress_callback(chunk_id)
                gaps.extend(output.gaps)
                for proposal in output.facts:
                    issues, evidence = [], []
                    if request.fields is not None and proposal.field.value not in request.fields:
                        issues.append("field_not_requested")
                    for item in proposal.evidence:
                        if item.source_id != document.source_id:
                            issues.append("unknown_source_id")
                            continue
                        if normalize(item.quote) not in normalize(text):
                            issues.append("quote_not_found")
                            continue
                        # Name and literal value in quote are necessary, not sufficient,
                        # evidence of ownership; a reviewer must still check semantics.
                        if not person_name_in_quote(proposal.subject.person_name, item.quote):
                            issues.append("owner_not_in_quote")
                        if proposal.field in {
                            FactField.POSITION, FactField.EMAIL,
                            FactField.PHONE, FactField.DEPARTMENT,
                        } and folded(normalize(proposal.value)) not in folded(normalize(item.quote)):
                            issues.append("value_not_in_quote")
                        if proposal.field == FactField.NAME and not person_name_in_quote(proposal.value, item.quote):
                            issues.append("value_not_in_quote")
                        evidence.append(Evidence(
                            **item.model_dump(), url=str(document.url),
                            retrieved_at=document.retrieved_at, published_at=document.published_at,
                            content_sha256=digest, chunk_id=chunk_id,
                        ))
                    if proposal.field == FactField.EMAIL and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", proposal.value):
                        issues.append("invalid_email")
                    if proposal.field == FactField.PHONE and not 7 <= len(re.sub(r"\D", "", proposal.value)) <= 15:
                        issues.append("invalid_phone")
                    if (proposal.field == FactField.NAME
                            and folded(proposal.value) != folded(proposal.subject.person_name)):
                        issues.append("name_context_mismatch")
                    key = (document.source_id, proposal.subject.model_dump_json(), proposal.field,
                           proposal.value, tuple((e.source_id, e.quote) for e in evidence), tuple(issues))
                    if key in seen:
                        continue
                    seen.add(key)
                    facts.append(Fact(
                        fact_id=f"fact_{uuid4().hex}", institution_id=request.institution.id,
                        subject=proposal.subject, field=proposal.field, value=proposal.value,
                        evidence=evidence, issues=sorted(set(issues)),
                        validation_status="failed" if issues else "passed",
                        verification_status="rejected" if issues else "pending",
                    ))
        # A validated full name already extracted into subject is also an atomic fact.
        # This projection does not create a new identity or imply manual approval.
        named = {folded(f.subject.person_name) for f in facts
                 if f.field == FactField.NAME and f.validation_status == "passed"}
        if request.fields is None or FactField.NAME.value in request.fields:
            for fact in list(facts):
                key = folded(fact.subject.person_name)
                if fact.validation_status != "passed" or key in named:
                    continue
                named.add(key)
                facts.append(Fact(
                    fact_id=f"fact_{uuid4().hex}", institution_id=request.institution.id,
                    subject=fact.subject, field=FactField.NAME, value=fact.subject.person_name,
                    evidence=fact.evidence, origin="subject_projection",
                    validation_status="passed", verification_status="pending",
                ))
        # Potential conflicts are conservative review flags, never identity merges.
        groups = {}
        for fact in facts:
            if fact.validation_status != "passed" or fact.field not in {
                FactField.POSITION, FactField.STATUS, FactField.DEPARTMENT,
            }:
                continue
            key = (normalize(fact.subject.person_name), fact.field)
            groups.setdefault(key, []).append(fact)
        for group in groups.values():
            if len({normalize(f.value) for f in group}) > 1:
                for fact in group:
                    fact.verification_status = "conflict"
                    fact.issues.append("possible_identity_or_value_conflict")
        # Different people presented as rector/director also require manual resolution.
        leaders = [f for f in facts if f.validation_status == "passed"
                   and f.field == FactField.POSITION
                   and not f.subject.department
                   and re.fullmatch(r"(?:(?:и\.?\s*о\.?\s+)?(?:ректор|директор)"
                                    r"|исполняющий обязанности (?:ректора|директора))", f.value, re.I)]
        if len({f.subject.person_name for f in leaders}) > 1:
            for fact in leaders:
                fact.verification_status = "conflict"
                fact.issues.append("multiple_head_candidates")
        return ExtractionResult(
            institution=request.institution, run=self.run_info("extract-v4"), facts=facts,
            gaps=list(dict.fromkeys(gaps)), errors=errors,
            complete=not errors and all(f.validation_status == "passed" for f in facts),
        )

    async def generate_materials(self, request: GenerationRequest) -> DraftResult:
        now = datetime.now(timezone.utc)
        ids = [fact.fact_id for fact in request.facts]
        if len(ids) != len(set(ids)):
            raise DraftValidationError("duplicate_fact_id")
        for fact in request.facts:
            if fact.field in INSTITUTION_METRICS and fact.metric_context is None:
                raise DraftValidationError("student_metric_context_required" if fact.field == FactField.STUDENTS
                                           else "institution_metric_context_required")
            context_field = fact.field.value.startswith(("institution.", "project.", "event."))
            if context_field or isinstance(fact.subject, EntitySubject):
                if request.schema_version != "0.3":
                    raise DraftValidationError("context_facts_require_schema_0_3")
                if (not isinstance(fact.subject, EntitySubject)
                        or not fact.field.value.startswith(fact.subject.entity_kind + ".")
                        or fact.contact_owner is not None):
                    raise DraftValidationError("context_subject_field_mismatch")
            if fact.field in {FactField.EMAIL, FactField.PHONE} and (
                request.schema_version in {"0.2", "0.3"} or fact.contact_owner is not None
                or any(e.fragment_id is not None for e in fact.evidence)
            ):
                owner = fact.contact_owner
                if owner is None or owner.kind == "unknown":
                    raise DraftValidationError("contact_owner_required")
                if owner.kind == "person":
                    if not fact.subject.person_name or folded(owner.label) != folded(fact.subject.person_name):
                        raise DraftValidationError("person_owner_subject_mismatch")
                elif fact.subject.person_name is not None:
                    raise DraftValidationError("non_person_contact_has_person_subject")
            if (fact.institution_id != request.institution.id
                    or fact.validation_status != "passed" or fact.verification_status != "verified"
                    or fact.issues or (not fact.evidence and fact.origin != "manual_edit") or not fact.reviewed_by
                    or not fact.reviewed_at or fact.reviewed_at.utcoffset() is None
                    or fact.reviewed_at > now):
                raise DraftValidationError("only_reviewed_facts_from_this_institution_are_allowed")
            # Pilot pre-meeting window. Historical data still needs a recorded check.
            if fact_needs_recheck(fact, now, self.review_window_days):
                raise DraftValidationError("facts_require_freshness_check")
        has_context = any(isinstance(f.subject, EntitySubject) for f in request.facts)
        prompt = (PROMPTS / ("draft_context.txt" if has_context else "draft.txt")).read_text(encoding="utf-8")
        # Evidence may mention facts which have not been approved individually.
        # Keep it in the source registry, but do not send it to the drafting model.
        payload = request.model_dump(mode="json")
        aliases = {f"fact_{index}": fact.fact_id for index, fact in enumerate(request.facts, 1)}
        payload["facts"] = [{
            "fact_id": alias, "field": fact.field.value, "value": fact.value,
            "person_name": fact.subject.person_name,
            **({"department": fact.subject.department} if getattr(fact.subject, "department", None) else {}),
            **({"metric_context": fact.metric_context.model_dump(mode="json")} if fact.metric_context else {}),
            **({"contact_owner": fact.contact_owner.model_dump(mode="json")} if fact.contact_owner else {}),
            **({"entity": {"kind": fact.subject.entity_kind, "name": fact.subject.entity_name}}
               if isinstance(fact.subject, EntitySubject) else {}),
        } for alias, fact in zip(aliases, request.facts)]
        schema = DraftOutput.model_json_schema()
        for definition, field in (("GroundedStatement", "fact_ids"),
                                   ("MeetingQuestion", "basis_fact_ids")):
            schema["$defs"][definition]["properties"][field]["items"] = {
                "type": "string", "enum": list(aliases),
            }
        try:
            draft = await complete_validated(self.provider, DraftOutput, prompt, payload, schema, attempts=1)
        except ValidationError:
            # Rebuild from the approved input rather than repairing arbitrary
            # output without the fact values and their allowed references.
            retry_prompt = (prompt + "\nПредыдущий ответ не соответствовал схеме. Заново сформируй непустые "
                            "brief_sections и slides по приведённой структуре, сохрани допустимые fact_ids. "
                            "При отсутствии вопросов верни questions: [].")
            try:
                draft = await complete_validated(self.provider, DraftOutput, retry_prompt, payload, schema, attempts=1)
            except ValidationError:
                raise DraftValidationError("invalid_draft_json") from None
        fact_map = {fact.fact_id: fact for fact in request.facts}
        statements = [s for section in draft.brief_sections for s in section.statements]
        theses = [s for slide in draft.slides for s in slide.theses]
        for statement in [*statements, *theses]:
            statement.text = strip_reference_annotations(statement.text, statement.fact_ids)
            statement.fact_ids = [aliases.get(fid, fid) for fid in statement.fact_ids]
        for question in draft.questions:
            question.question = strip_reference_annotations(question.question, question.basis_fact_ids)
            question.basis_fact_ids = [aliases.get(fid, fid) for fid in question.basis_fact_ids]
        if not statements or not theses:
            raise DraftValidationError("empty_material")
        if len(" ".join(s.text for s in statements).split()) > 800:
            raise DraftValidationError("brief_too_long")
        for part in [*draft.brief_sections, *draft.slides]:
            self._validate_references(part.title, ids, fact_map)
        for statement in [*statements, *theses]:
            self._validate_references(statement.text, statement.fact_ids, fact_map)
            if request.schema_version in {"0.2", "0.3"}:
                canonical = contact_statement([fact_map[fid] for fid in statement.fact_ids])
                if canonical is not None:
                    statement.text = canonical
                canonical = leadership_statement([fact_map[fid] for fid in statement.fact_ids])
                if canonical is not None:
                    statement.text = canonical
            selected = [fact_map[fid] for fid in statement.fact_ids]
            if any(isinstance(f.subject, EntitySubject) for f in selected):
                canonical = context_statement(selected)
                if canonical is None:
                    raise DraftValidationError("context_statement_requires_single_entity")
                statement.text = canonical
        for part in [*draft.brief_sections, *draft.slides]:
            items = part.statements if hasattr(part, "statements") else part.theses
            unique, seen = [], set()
            for item in items:
                key = (item.text, tuple(sorted(set(item.fact_ids))))
                if key not in seen:
                    seen.add(key)
                    unique.append(item)
            if hasattr(part, "statements"):
                part.statements = unique
            else:
                part.theses = unique
            items = unique
            selected = [fact_map[fid] for s in items for fid in s.fact_ids]
            canonical_title = context_title(selected)
            if canonical_title is not None:
                part.title = canonical_title
        # A model may refer to a long source paragraph several times in one
        # section. Count the unique, canonical statements that will be exported.
        if sum(len(s.text.split()) for section in draft.brief_sections for s in section.statements) > 800:
            raise DraftValidationError("brief_too_long")
        for question in draft.questions:
            self._validate_references(question.question, question.basis_fact_ids, fact_map)
        return DraftResult(
            **draft.model_dump(), schema_version=request.schema_version,
            institution=request.institution, meeting=request.meeting,
            run=self.run_info("draft-context-v3" if has_context else "draft-v6"),
            sources={fid: f.evidence for fid, f in fact_map.items()},
            warnings=["Черновик: требуется проверка сотрудником. Ссылки и числа проверены "
                      "автоматически; смысловая подтверждённость всего текста не гарантируется."],
        )

    @staticmethod
    def _validate_references(text: str, ids: list[str], facts: dict[str, Fact]):
        if re.search(r"\bfact_[a-zA-Z0-9_]+\b", text):
            raise DraftValidationError("internal_fact_id_in_text")
        if not set(ids) <= facts.keys():
            raise DraftValidationError("unknown_fact_reference")
        # Numeric checks are deliberately narrow, not a semantic entailment claim.
        allowed = " ".join(facts[fid].value + " " + (
            " ".join(facts[fid].metric_context.model_dump(exclude_none=True).values()) if facts[fid].metric_context else "") for fid in ids)
        if not set(re.findall(r"\d+", text)) <= set(re.findall(r"\d+", allowed)):
            raise DraftValidationError("unsupported_number")
