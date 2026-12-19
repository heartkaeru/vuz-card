"""Opt-in project/event contract; identities and exact quotes come from the service."""

from enum import Enum
from typing import Literal

from pydantic import Field, model_validator

from .models import Institution, MetricContext, SourceDocument, StrictModel


class ContextField(str, Enum):
    PROFILE = "institution.profile"
    TYPE = "institution.type"
    LOCATION = "institution.location"
    FOUNDED = "institution.founded"
    EDUCATION_AREAS = "institution.education_areas"
    EDUCATION_LEVELS = "institution.education_levels"
    STUDENTS = "institution.students"
    STAFF = "institution.teaching_staff"
    BUDGET_STUDENTS = "institution.budget_students"
    DORMITORY_CAPACITY = "institution.dormitory_capacity"
    DORMITORY_OCCUPANCY = "institution.dormitory_occupancy"
    STRUCTURE = "institution.structure"
    PROJECT_NAME = "project.name"
    PROJECT_PROGRAM = "project.program"
    PROJECT_ROLE = "project.role"
    PROJECT_PARTNER = "project.partner"
    PROJECT_STATUS = "project.status"
    PROJECT_PERIOD = "project.period"
    PROJECT_DESCRIPTION = "project.description"
    EVENT_NAME = "event.name"
    EVENT_TYPE = "event.type"
    EVENT_DATE = "event.date"
    EVENT_STATUS = "event.status"
    EVENT_DESCRIPTION = "event.description"


class ContextFragment(StrictModel):
    fragment_id: str = Field(min_length=1)
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    # Parser-defined scope: one article/project/event, not a whole university website.
    entity_scope_id: str | None = Field(default=None, min_length=1)
    entity_anchor_id: str | None = Field(default=None, min_length=1)
    # Only dedicated institutional reference pages, never project/news pages.
    institution_anchor_id: str | None = Field(default=None, min_length=1)
    page_number: int | None = Field(default=None, ge=1)


class ContextDocument(SourceDocument):
    # Keep source classification so the service can prioritize relevant pages
    # when it splits a large context request into smaller field groups.
    section: str = ""
    category: str = "other"
    fragments: list[ContextFragment] = Field(min_length=1)
    # Optional scope assigned by collection for dedicated reference pages.
    fields: list[ContextField] | None = Field(default=None, min_length=1)
    report_page_groups: dict[str, list[int]] = Field(default_factory=dict)
    dossier_topic: Literal["profile", "projects"] | None = None

    @model_validator(mode="after")
    def valid_fragments(self):
        previous_end, ids = 0, set()
        for fragment in sorted(self.fragments, key=lambda f: f.start):
            if fragment.fragment_id in ids:
                raise ValueError("Duplicate fragment_id")
            ids.add(fragment.fragment_id)
            if not previous_end <= fragment.start < fragment.end <= len(self.text):
                raise ValueError("Fragments must be in bounds and non-overlapping")
            if not self.text[fragment.start:fragment.end].strip():
                raise ValueError("Blank fragment")
            previous_end = fragment.end
        if any(f.institution_anchor_id and f.institution_anchor_id not in ids for f in self.fragments):
            raise ValueError("Unknown institution anchor fragment")
        if any(f.entity_anchor_id and f.entity_anchor_id not in ids for f in self.fragments):
            raise ValueError("Unknown entity anchor fragment")
        return self


class ContextExtractionRequest(StrictModel):
    schema_version: Literal["0.3"] = "0.3"
    institution: Institution
    documents: list[ContextDocument] = Field(min_length=1, max_length=50)
    fields: list[ContextField] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def unique_sources_and_fields(self):
        ids = [d.source_id for d in self.documents]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate source_id")
        if self.fields is not None:
            self.fields = list(dict.fromkeys(self.fields))
        return self


class ContextSubjectProposal(StrictModel):
    entity_kind: Literal["institution", "project", "event"]
    entity_name: str = Field(min_length=1)
    entity_fragment_id: str = Field(min_length=1)


class ContextFactProposal(StrictModel):
    subject: ContextSubjectProposal
    field: ContextField
    # A literal passage; paraphrasing belongs to the reviewed drafting stage.
    value: str | None = Field(default=None, min_length=1)
    value_fragment_id: str | None = Field(default=None, min_length=1)
    fragment_ids: list[str] = Field(min_length=1)
    metric_context: MetricContext | None = None

    @model_validator(mode="after")
    def one_value_representation(self):
        if self.value is None and self.value_fragment_id is None:
            raise ValueError("Provide value or value_fragment_id")
        return self


class ContextExtractionOutput(StrictModel):
    facts: list[ContextFactProposal]
    gaps: list[str]


def flatten_context_schema(schema):
    """Expose one flat object per fact to the model, retain the internal typed subject."""
    definitions = schema["$defs"]
    subject = definitions.pop("ContextSubjectProposal")
    fact = definitions["ContextFactProposal"]
    del fact["properties"]["subject"]
    fact["properties"] = {**subject["properties"], **fact["properties"]}
    fact["required"] = [*subject["required"], *(key for key in fact["required"] if key != "subject")]
    return schema


def context_response_items(items):
    """Normalize explicit field/subject representations without guessing values or IDs."""
    result = []
    field_names = {field.value for field in ContextField}
    for raw in items:
        if not isinstance(raw, dict):
            result.append(raw)
            continue
        item = dict(raw)
        subject = item.get("subject")
        kind = item.get("entity_kind", subject if isinstance(subject, str) else None)
        if (kind in ("institution", "project", "event") and isinstance(item.get("entity_name"), str)
                and isinstance(item.get("entity_fragment_id"), str)
                and (subject is None or subject == kind)):
            item.pop("entity_kind", None)
            item["subject"] = {"entity_kind": kind, "entity_name": item.pop("entity_name"),
                               "entity_fragment_id": item.pop("entity_fragment_id")}
        # A value-fragment selection is already an explicit evidence reference.
        # Reuse that supplied ID when the model omitted the redundant list.
        if ("fragment_ids" not in item or item["fragment_ids"] == []) and isinstance(item.get("value_fragment_id"), str):
            item["fragment_ids"] = [item["value_fragment_id"]]
        fields = [key for key in item if key in field_names]
        # Some responses represent all properties of an entity as named keys.
        # Only expand explicit scalar facts with the supplied common evidence IDs.
        if "field" not in item and fields and isinstance(item.get("fragment_ids"), list):
            common = {key: value for key, value in item.items() if key not in field_names}
            if not set(common) - {"subject", "fragment_ids"} and all(isinstance(item[key], str) for key in fields):
                result.extend({**common, "field": key, "value": item[key]} for key in fields)
                continue
        result.append(item)
    return result
