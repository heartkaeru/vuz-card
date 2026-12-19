"""Read the institution name and official URL supplied by the employee."""

import re
from urllib.parse import urlsplit, urlunsplit

from pydantic import Field, HttpUrl, field_validator

from parser.public_http import public_url, website_key

from .card_lookup import card_names, matches_abbreviation, words
from .institution_names import institution_name_in_request
from .models import StrictModel
from .names import analyzer
from .workflow_models import WorkflowError


class CollectCard(StrictModel):
    name: str = Field(min_length=1, max_length=300)
    city: str = Field(default="", max_length=160)
    website: str | None = Field(default=None, min_length=1, max_length=2048)
    context_ref: str = Field(default="", max_length=100, description="ref учреждения из структурированного контекста, если пользователь ссылается на ранее обсуждённое учреждение.")

    @field_validator("website", mode="before")
    @classmethod
    def empty_website_is_missing(cls, value):
        return None if isinstance(value, str) and not value.strip() else value


def collect_tool_schema():
    schema = CollectCard.model_json_schema()
    # GigaChat expects a concrete property type. A missing website is still valid.
    website = schema["properties"]["website"]
    schema["properties"]["website"] = next(
        variant for variant in website["anyOf"] if variant["type"] == "string"
    )
    return schema


COLLECT_TOOL = {
    "name": "collect_card",
    "description": "Создаёт черновик и запускает сбор по официальному сайту; если адрес не указан, сервер найдёт его по названию.",
    "parameters": collect_tool_schema(),
}
COLLECT_PROMPT = """Для явной просьбы создать карточку или собрать сведения о новом вузе вызови collect_card.
Название, сайт и город бери из последнего сообщения или из учреждения структурированного контекста,
на которое явно ссылается сотрудник. Во втором случае передай context_ref. Передай аббревиатуру дословно.
Не дополняй название словами из памяти модели. Русские падежные формы допустимы,
но при сомнении скопируй название дословно из сообщения.
Если город не указан, оставь его пустым.
Используй официальный URL, только если он явно указан в сообщении. Если URL нет, оставь website пустым:
сервер найдёт сайт по названию. Если не хватает названия, воздержись от вызова.
Не запускай сбор по ссылке, приведённой как пример или в вопросе о возможностях."""

SUPPLIED_URLS = re.compile(r"https?://[^\s<>«»\"']+", flags=re.IGNORECASE)
CREATION_NOT_CONFIRMED = (
    "Карточка не создана: подтверждённая команда создания не получена. "
    "Укажите название учреждения и попросите создать карточку. Если знаете официальный сайт, добавьте ссылку."
)
INSTITUTION_REFERENCE_WORDS = {
    "карточка", "карточку", "новая", "новую", "для", "вуз", "вуза", "учреждение", "учреждения",
    "университет", "университета", "колледж", "колледжа", "институт", "института",
    "ее", "его", "их", "эту", "этот", "мне", "нам", "пожалуйста",
}


def creation_clarification():
    return {"text": CREATION_NOT_CONFIRMED, "sources": []}


def is_short_name(name):
    return bool(re.fullmatch(r"[А-ЯЁа-яёA-Za-z]{2,12}", name)
                and (len(name) <= 5 or sum(letter.isupper() for letter in name) >= 2))


def registry_intake_options(name, cards, city=""):
    options = {}
    for card in cards:
        if city and card.get("city") and not (
                len(words(city)) == len(words(card["city"])) and institution_name_in_request(city, card["city"])):
            continue
        full_name_match = (len(words(name)) == len(words(card["name"]))
                           and institution_name_in_request(name, card["name"]))
        if full_name_match or name.casefold() in card_names(card) or matches_abbreviation(name.casefold(), card):
            website = card.get("website") or ""
            try:
                public_url(website)
            except ValueError:
                continue
            options[website_key(website)] = {field: card[field] for field in ("name", "city", "website")}
    return list(options.values())[:5]


def intake_options_answer(name, choices):
    if not choices:
        return {"text": f"Уточните, какой вуз вы имеете в виду под «{name}». Укажите полное название, "
                        "город или повторите просьбу со ссылкой на официальный сайт.", "sources": []}
    lines = [f"{index}. {item['name']}" + (f" ({item['city']})" if item["city"] else "")
             + f" — {item['website']}" for index, item in enumerate(choices, 1)]
    instruction = ("Подтвердите, если это нужный вуз." if len(choices) == 1
                   else "Выберите номер нужного вуза.")
    return {"text": f"Уточните, какой вуз вы имеете в виду под «{name}».\n"
                    + "\n".join(lines) + "\n" + instruction,
            "sources": [], "intake_options": choices}


def supplied_website(args, question, context=None):
    supplied = SUPPLIED_URLS.findall(question)
    supplied = {url.rstrip(".,;!?)") for url in supplied}

    def canonical(url):
        parts = urlsplit(str(HttpUrl(url)))
        return urlunsplit(parts._replace(path=parts.path.rstrip("/"), fragment=""))

    if len(supplied) > 1:
        raise WorkflowError("chat_collection_url_required")
    name_context = SUPPLIED_URLS.sub(" ", question)
    entity = None
    named_now = institution_name_in_request(args.name, name_context)
    if context is not None and not named_now:
        entity = context.resolve(ref=args.context_ref, name=args.name, city=args.city)
        if entity is None or not institution_name_in_request(args.name, entity.name):
            raise WorkflowError("chat_collection_name_required")
        name_context = " ".join((entity.name, entity.city))
    elif context is not None and args.context_ref:
        candidate = context.resolve(ref=args.context_ref)
        # A newly named institution is authoritative over a stale model-selected ref.
        if candidate and institution_name_in_request(args.name, candidate.name):
            entity = candidate
    if (not set(words(args.name)) - INSTITUTION_REFERENCE_WORDS
            or not institution_name_in_request(args.name, name_context)):
        raise WorkflowError("chat_collection_name_required")
    city = args.city if institution_name_in_request(args.city, name_context) else ""

    if entity is not None:
        if supplied and entity.website and canonical(next(iter(supplied))) != canonical(entity.website):
            raise WorkflowError("chat_collection_url_required")
        return {"name": entity.name, "city": entity.city, "website": entity.website or None,
                **({"_context_card_id": entity.card_id} if entity.card_id else {})}

    if not supplied:
        # Ignore any URL the model may invent; discovery uses the server-side search.
        return {"name": args.name, "city": city, "website": None}
    try:
        candidate = canonical(next(iter(supplied)))
    except ValueError:
        raise WorkflowError("chat_collection_url_required") from None
    if args.website:
        try:
            website = canonical(str(HttpUrl(args.website)))
            public_url(website)
        except ValueError:
            raise WorkflowError("public_website_required") from None
        if website != candidate:
            raise WorkflowError("chat_collection_url_required")
    else:
        website = candidate
        try:
            public_url(website)
        except ValueError:
            raise WorkflowError("public_website_required") from None
    if website != candidate:
        raise WorkflowError("chat_collection_url_required")
    return {"name": args.name, "city": city, "website": website}


def supported_choice(args, choices, question):
    """Ground a numbered choice in the user's words, never in the model's guess."""
    quote = " ".join(words(args.choice_quote))
    request = " " + " ".join(words(question)) + " "
    if not quote or " " + quote + " " not in request:
        return False
    tokens = words(args.choice_quote)
    # This is value normalization for a numbered list, not request-intent routing.
    ordinals = {word: number for number, word in enumerate(
        ("первый", "второй", "третий", "четвертый", "пятый", "шестой", "седьмой", "восьмой", "девятый", "десятый"), 1)}
    numbers = {int(word) for word in tokens if word.isascii() and word.isdigit()}
    numbers.update(ordinals[parse.normal_form.replace("ё", "е")]
                   for word in tokens for parse in analyzer().parse(word)
                   if parse.is_known and parse.normal_form.replace("ё", "е") in ordinals)
    if numbers:
        return numbers == {args.option}
    significant = [word for word in tokens if word not in INSTITUTION_REFERENCE_WORDS]
    matching = {index for index, item in enumerate(choices, 1) if significant and all(
        institution_name_in_request(word, item.name + " " + item.city) for word in significant)}
    return matching == {args.option}


def resolve_pending(args, context, question):
    from .agent_context import action_result
    from .agent_router import clarification

    pending = context.pending
    if not pending:
        return clarification()
    if args.action == "cancel":
        context.pending = None
        return {"text": "Выбор учреждения отменён. Уточните следующую задачу.", "sources": [],
                "action_result": action_result("cancel_intake", "cancelled")}
    if pending.kind == "create_missing":
        if args.action not in {"create_missing", "confirm"}:
            return clarification("institution_required")
        return {"collection_request": {"name": pending.name, "city": "", "website": None},
                "requires_confirmation": True, "intake_goal": pending.goal}
    if args.action not in {"confirm", "select"}:
        return clarification("institution_ambiguous")
    choices = [item for ref in pending.refs if (item := context.resolve(ref=ref))]
    selected = args.option or (1 if len(choices) == 1 else 0)
    if not 1 <= selected <= len(choices) or (len(choices) > 1 and not supported_choice(args, choices, question)):
        return {**intake_options_answer(pending.name or "выбранным учреждением", [
            {"name": item.name, "city": item.city, "website": item.website} for item in choices]),
                "intake_goal": pending.goal}
    item = choices[selected - 1]
    if pending.kind == "choose_card":
        if not item.card_id:
            return clarification("institution_required")
        context.pending = None
        return {"registry_selection": item.card_id}
    return {"collection_request": {"name": item.name, "city": item.city, "website": item.website,
                                   **({"_context_card_id": item.card_id} if item.card_id else {})},
            "confirmed_turn_id": pending.turn_id, "intake_goal": pending.goal}


async def plan_collection(provider, question):
    from .agent_context import AgentContext
    from .agent_router import (
        CLARIFY_TOOL, GUIDE_TOOL, ClarifyRequest, GuideWorkflow, context_prompt, select_action,
    )
    context = AgentContext()
    messages = [{"role": "system", "content": COLLECT_PROMPT + "\n" + context_prompt(context)},
                {"role": "user", "content": question}]
    selected = await select_action(provider, messages, [COLLECT_TOOL, GUIDE_TOOL, CLARIFY_TOOL], {
        "collect_card": lambda data: supplied_website(CollectCard.model_validate(data), question),
        "guide_workflow": GuideWorkflow.model_validate, "clarify_request": ClarifyRequest.model_validate,
    }, context=context)
    return selected.arguments if selected and selected.name == "collect_card" else None
