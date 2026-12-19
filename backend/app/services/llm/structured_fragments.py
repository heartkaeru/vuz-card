"""Conservative routing for source rows already represented by typed parser data."""

import re

from .names import folded


# Only column labels and punctuation may remain after the actual values are removed.
# Free prose, dates, degrees, extra contacts and unknown owners keep the LLM route.
ROW_LABELS = re.compile(
    r"\b(?:фамилия|имя|отчество|фио|должность|занимаемая|замещаемая|"
    r"контактный|контактные|рабочий|рабочие|телефон|телефоны|тел|"
    r"адрес|электронной|электронная|почты|почта|email|e-mail)\b",
)
EXTRA_PERSON_DATA = re.compile(
    r"\b(?:доктор\w*|кандидат\w*|профессор\w*|доцент\w*|образован\w*|"
    r"родил\w*|наград\w*|лауреат\w*|заслуженн\w*|стаж\w*|\d{4})\b",
)


def normalized(text):
    return folded(" ".join(text.split()))


def structured_fragment_ids(document, *, fields, project_contacts):
    """Return only closed rows; leave all source anchors available to the model."""
    protected = {fid for fragment in document.fragments for hint in fragment.contact_hints
                 for fid in hint.context_fragment_ids}
    protected.update(fragment.biography_subject.anchor_fragment_id for fragment in document.fragments
                     if fragment.biography_subject)
    requested = set(fields) if fields is not None else None
    result = set()
    for fragment in document.fragments:
        leader, hints = fragment.leadership_position, fragment.contact_hints
        if (fragment.fragment_id in protected or fragment.biography_subject
                or not (leader or hints)):
            continue
        # Name-only requests currently have no independent leadership projection.
        if requested is not None and "person.name" in requested and "appointment.position" not in requested:
            continue
        if hints and not project_contacts and (requested is None or requested & {"contact.email", "contact.phone"}):
            continue
        if any(hint.owner.kind == "unknown" for hint in hints):
            continue
        owners = {}
        for hint in hints:
            owners.setdefault((hint.field, normalized(hint.value)), set()).add(
                (hint.owner.kind, normalized(hint.owner.label)))
        if any(len(values) > 1 for values in owners.values()):
            continue
        people = {normalized(hint.owner.label) for hint in hints if hint.owner.kind == "person"}
        if leader:
            people.add(normalized(leader.person_name))
        if len(people) > 1:
            continue
        if leader and re.search(r"[,;\n]|\d|\bph\.?\s*d\b|\b[дк]\.\s*[а-я]+\.\s*н\.", leader.position, re.I):
            continue
        quote = normalized(document.text[fragment.start:fragment.end])
        person_context = quote
        for hint in hints:
            person_context = person_context.replace(normalized(hint.value), " ")
        if EXTRA_PERSON_DATA.search(person_context):
            continue
        values = {fragment.subject_department} if fragment.subject_department else set()
        if leader:
            values.update((leader.person_name, leader.position))
        for hint in hints:
            values.update((hint.value, hint.owner.label))
        remainder = quote
        for value in sorted(map(normalized, values), key=len, reverse=True):
            remainder = re.sub(r"(?<!\w)" + re.escape(value) + r"(?!\w)", " ", remainder)
        # A small leading table-row index is not a factual numeric value.
        remainder = re.sub(r"^\s*\d{1,3}[.)]?\s+", " ", remainder)
        remainder = ROW_LABELS.sub(" ", remainder)
        if re.fullmatch(r"[\s|:;,.()№–—-]*", remainder):
            result.add(fragment.fragment_id)
    return result
