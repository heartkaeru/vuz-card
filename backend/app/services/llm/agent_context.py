"""Server-owned dialogue context, stored in the existing chat answer JSON."""

from hashlib import sha256
from typing import Literal

from pydantic import Field, ValidationError, model_validator

from .institution_names import institution_name_in_request
from .models import StrictModel


class ActionResult(StrictModel):
    kind: Literal["collect_card", "refresh_card", "find_cards", "guide_workflow", "clarify_request", "cancel_intake"]
    status: Literal["queued", "running", "completed", "failed", "cancelling", "cancelled", "answered", "needs_clarification"]
    card_saved: bool | None = None
    card_id: str | None = None
    job_id: str | None = None

    @model_validator(mode="after")
    def require_execution_ids(self):
        if self.kind in {"collect_card", "refresh_card"}:
            if not self.card_id or not self.job_id or self.status in {"answered", "needs_clarification"}:
                raise ValueError("collection_receipt_requires_saved_job")
        if self.kind == "collect_card" and self.card_saved is not True:
            raise ValueError("collection_receipt_requires_saved_card")
        if self.card_saved and self.kind != "collect_card":
            raise ValueError("only_collection_can_confirm_saved_card")
        return self


class ContextInstitution(StrictModel):
    ref: str
    name: str = Field(min_length=1, max_length=300)
    city: str = Field(default="", max_length=160)
    website: str = Field(default="", max_length=2048)
    card_id: str = ""


class PendingInstitution(StrictModel):
    kind: Literal["choose_institution", "choose_card", "create_missing"]
    refs: list[str] = Field(default_factory=list)
    name: str = ""
    goal: str = ""
    turn_id: int = 0


class AgentContext(StrictModel):
    version: Literal[1] = 1
    institutions: list[ContextInstitution] = Field(default_factory=list)
    focus_ref: str = ""
    focus_person: str = Field(default="", max_length=160)
    pending: PendingInstitution | None = None
    last_action: dict = Field(default_factory=dict)
    last_job: ActionResult | None = None

    def add(self, data):
        name = data.get("name", "")
        if not name:
            return None
        website, card_id = data.get("website") or "", data.get("card_id") or data.get("id") or ""
        previous = next((item for item in self.institutions if
                         (card_id and item.card_id == card_id) or
                         (website and not (card_id and item.card_id) and
                          item.website.rstrip("/") == website.rstrip("/"))), None)
        ref = previous.ref if previous else "institution:" + sha256(
            f"{card_id}|{website}|{name}|{data.get('city', '')}".encode()).hexdigest()[:16]
        try:
            item = ContextInstitution(ref=ref, name=name, city=data.get("city") or "", website=website,
                                      card_id=card_id or (previous.card_id if previous else ""))
        except ValidationError:
            return None
        self.institutions = [existing for existing in self.institutions if existing.ref != ref] + [item]
        # A pending choice must remain addressable even after unrelated questions.
        protected = set(self.pending.refs) if self.pending else set()
        self.institutions = [item for index, item in enumerate(self.institutions)
                             if index >= len(self.institutions) - 12 or item.ref in protected]
        return item

    def resolve(self, *, ref="", name="", city=""):
        matches = [item for item in self.institutions if
                   (item.ref == ref if ref else institution_name_in_request(name, item.name))
                   and (not city or institution_name_in_request(city, item.city))]
        return matches[0] if len(matches) == 1 else None


def _fold_answer(context, answer, turn_id=0):
    for data in answer.get("cards", []):
        item = context.add(data)
        if item and len(answer["cards"]) == 1:
            if context.focus_ref != item.ref:
                context.focus_person = ""
            context.focus_ref = item.ref
    name = answer.get("person_context")
    if isinstance(name, str) and 0 < len(name) <= 160:
        context.focus_person = name
    if len(answer.get("cards", [])) > 1 and (answer.get("action_result") or {}).get("kind") == "find_cards":
        context.pending = PendingInstitution(kind="choose_card", refs=[
            item.ref for data in answer["cards"] if (item := context.add(data))], turn_id=turn_id)
    if answer.get("intake_options"):
        refs = [item.ref for data in answer["intake_options"] if (item := context.add(data))]
        context.pending = PendingInstitution(kind="choose_institution", refs=refs,
                                             goal=answer.get("intake_goal") or "", turn_id=turn_id)
    elif answer.get("pending_institution"):
        context.pending = PendingInstitution(kind="create_missing", name=answer["pending_institution"],
                                             goal=answer.get("intake_goal") or "", turn_id=turn_id)
    action = answer.get("action_result") or {}
    if action:
        context.last_action = action
        if action.get("kind") in {"collect_card", "refresh_card"}:
            try:
                context.last_job = ActionResult.model_validate(action)
            except ValidationError:
                pass
        if action.get("card_saved") or action.get("kind") in {"refresh_card", "cancel_intake"}:
            context.pending = None


def conversation_context(history, card=None, accepted_facts=()):
    context = AgentContext()
    for turn in history:
        answer = turn["answer"]
        if answer.get("agent_context"):
            try:
                context = AgentContext.model_validate(answer["agent_context"])
            except ValidationError:
                pass
        _fold_answer(context, answer, turn.get("id", 0))
    if card:
        item = context.add(card)
        if item:
            if context.focus_ref and context.focus_ref != item.ref:
                context.focus_person = ""
            context.focus_ref = item.ref
    # Older turns predate the person context. Recover the referent only from
    # their source IDs that still belong to accepted facts in the current card.
    if not context.focus_person and accepted_facts:
        by_id = {fact.fact_id: fact for fact in accepted_facts}
        for turn in reversed(history):
            names = {fact.subject.person_name for source in turn["answer"].get("sources", [])
                     if (fact := by_id.get(source.get("fact_id"))) and fact.subject.person_name}
            if names:
                if len(names) == 1:
                    context.focus_person = next(iter(names))
                break
    return context


def remember_answer(answer, context, *, clear_pending=False):
    context = context.model_copy(deep=True)
    if clear_pending:
        context.pending = None
    _fold_answer(context, answer)
    return {**answer, "agent_context": context.model_dump(mode="json")}


def action_result(kind, status, **details):
    return ActionResult(kind=kind, status=status, **details).model_dump(exclude_none=True)
