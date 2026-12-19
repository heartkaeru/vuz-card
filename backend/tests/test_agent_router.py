import asyncio

from gigachat.models import Choices, Messages
import pytest
from pydantic import ValidationError

from app.services.llm.agent_context import AgentContext, action_result, conversation_context, remember_answer
from app.services.llm.card_chat import answer_card
from app.services.llm.collection_intent import refresh_scope
from app.services.llm.general_chat import answer_general


CARD = {"id": "example", "name": "Северный технический университет", "city": "Город N",
        "website": "https://university.example", "version": 1}


class Provider:
    def __init__(self, *replies, decision="execute"):
        self.replies, self.calls, self.decision = iter(replies), [], decision

    async def complete(self, system, payload, schema):
        assert "proposed_action" in payload
        return '{"decision":"' + self.decision + '"}'

    async def chat(self, messages, **options):
        self.calls.append({"messages": messages, **options})
        reply = next(self.replies)
        if "text" in reply:
            return Choices(index=0, finish_reason="stop", message=Messages(role="assistant", content=reply["text"]))
        return Choices(index=0, finish_reason="function_call", message=Messages(
            role="assistant", function_call={"name": reply["tool"], "arguments": reply.get("args", {})},
        ))


@pytest.mark.parametrize("question", [
    "Занеси в реестр Северный технический университет.",
    "Нужна новая карточка Северный технический университет.",
    "Пополняем реестр: Северный технический университет.",
    "Создай карточку Северного технического университета и объясни, как проверить результат.",
])
def test_tool_choice_is_not_overridden_by_phrasing(question):
    provider = Provider({"tool": "collect_card", "args": {"name": CARD["name"]}})
    answer = asyncio.run(answer_general(provider, [], question))
    assert answer["collection_request"]["name"] == CARD["name"]
    assert len(provider.calls) == 1 and provider.calls[0]["function_call"] == "auto"


@pytest.mark.parametrize("question", [
    "Как создать карточку Северного технического университета?",
    "Не создавай карточку, пока объясни порядок работы.",
    "Покажи пример команды на создание карточки.",
])
def test_explanation_is_a_semantic_tool_decision(question):
    provider = Provider({"tool": "guide_workflow", "args": {"topic": "collection"}})
    answer = asyncio.run(answer_general(provider, [], question))
    assert answer["action_result"] == {"kind": "guide_workflow", "status": "answered"}
    assert "collection_request" not in answer and len(provider.calls) == 1


@pytest.mark.parametrize("scope", ["general", "card"])
def test_raw_model_success_never_becomes_an_action_confirmation(scope):
    provider = Provider({"text": "Готово, карточка создана."}, {"text": "Всё уже сохранено."})
    question = "Занеси институт в реестр"
    answer = asyncio.run(answer_general(provider, [], question) if scope == "general" else
                         answer_card(provider, CARD, None, [], question))
    assert answer["action_result"]["status"] == "needs_clarification"
    assert "collection_request" not in answer and "refresh_request" not in answer
    assert "создана" not in answer["text"] and "сохранено" not in answer["text"]
    assert [call["function_call"] for call in provider.calls] == ["auto", "auto"]


def test_generic_repair_can_choose_a_guide_instead_of_forced_read_or_creation():
    provider = Provider({"text": "Для подготовки нужны принятые сведения."},
                        {"tool": "guide_workflow", "args": {"topic": "presentation"}})
    answer = asyncio.run(answer_card(provider, CARD, None, [], "Сделай мне презентацию к встрече"))
    assert answer["action_result"]["kind"] == "guide_workflow"
    assert all(call["function_call"] == "auto" for call in provider.calls)


def test_refresh_paraphrase_no_longer_needs_a_whitelisted_verb():
    provider = Provider({"tool": "refresh_card"})
    question = "Данные устарели. Приведи их в актуальное состояние."
    answer = asyncio.run(answer_card(provider, CARD, None, [], question))
    assert answer["refresh_request"]
    assert refresh_scope(question, CARD, [CARD], target=answer["refresh_target"]) is None


def test_another_institution_cannot_refresh_the_open_card():
    other = {**CARD, "id": "other", "name": "Южный аграрный университет", "website": "https://other.example"}
    provider = Provider({"tool": "refresh_card", "args": {"institution_name": other["name"]}})
    question = "Подтяни актуальную информацию о Южном аграрном университете"
    answer = asyncio.run(answer_card(provider, CARD, None, [], question))
    blocked = refresh_scope(question, CARD, [CARD, other], target=answer["refresh_target"])
    assert blocked and blocked["cards"][0]["id"] == "other"


def test_current_reference_cannot_hide_a_conflicting_refresh_name():
    context = conversation_context([], CARD)
    other = {**CARD, "id": "other", "name": "Южный аграрный университет"}
    blocked = refresh_scope("Обнови сведения о Южном аграрном университете", CARD, [CARD, other],
                            target={"context_ref": context.focus_ref, "institution_name": other["name"]}, context=context)
    assert blocked and blocked["cards"][0]["id"] == "other"


def test_reference_to_previous_card_uses_trusted_structured_context():
    answer = remember_answer({"text": "Найдена карточка.", "cards": [CARD], "sources": [],
                              "action_result": action_result("find_cards", "completed")}, AgentContext())
    history = [{"id": 12, "question": "Найди карточку", "answer": answer}]
    context = conversation_context(history)
    provider = Provider({"tool": "collect_card", "args": {"name": CARD["name"], "context_ref": context.focus_ref}})
    result = asyncio.run(answer_general(provider, history, "Тогда собери по нему свежие сведения"))
    assert result["collection_request"]["_context_card_id"] == CARD["id"]
    assert result["collection_request"]["website"] == CARD["website"]


def test_invented_context_reference_does_not_authorize_creation():
    bad = {"tool": "collect_card", "args": {"name": CARD["name"], "context_ref": "invented"}}
    result = asyncio.run(answer_general(Provider(bad, bad), [], "Собери по нему сведения"))
    assert result["action_result"]["status"] == "needs_clarification"
    assert "collection_request" not in result


def test_explicit_new_institution_overrides_a_stale_reference():
    context = conversation_context([], CARD)
    provider = Provider({"tool": "collect_card", "args": {
        "name": "Южный аграрный университет", "website": "https://south.example",
        "city": CARD["city"], "context_ref": context.focus_ref,
    }})
    result = asyncio.run(answer_card(provider, CARD, None, [],
        "Создай карточку Южный аграрный университет https://south.example", context=context))
    args = result["collection_request"]
    assert args == {"name": "Южный аграрный университет", "city": "", "website": "https://south.example"}


def test_missing_model_website_can_be_an_empty_string():
    provider = Provider({"tool": "collect_card", "args": {
        "name": "Приозёрный колледж", "website": "", "city": "Приозёрск",
    }})
    result = asyncio.run(answer_general(provider, [], "Заведи Приозёрный колледж в реестр"))
    assert result["collection_request"] == {"name": "Приозёрный колледж", "city": "", "website": None}
    assert len(provider.calls) == 1


def test_pending_institution_survives_an_intervening_question():
    options = {"text": "Подтвердите учреждение.", "sources": [], "intake_options": [CARD]}
    history = [{"id": 15, "question": "Создай карточку", "answer": remember_answer(options, AgentContext())}]
    context = conversation_context(history)
    guide = asyncio.run(answer_general(Provider({"tool": "guide_workflow", "args": {"topic": "collection"}}),
                                       history, "Что произойдёт после подтверждения?", context=context))
    history.append({"id": 16, "question": "Что произойдёт после подтверждения?",
                    "answer": remember_answer(guide, context)})
    result = asyncio.run(answer_general(Provider({"tool": "resolve_intake", "args": {"action": "confirm", "option": 1}}),
                                        history, "Да, этот вариант подходит"))
    assert result["confirmed_turn_id"] == 15
    assert result["collection_request"]["name"] == CARD["name"]


def test_confirmation_without_a_specific_choice_keeps_ambiguity():
    other = {**CARD, "id": "other", "name": "Другое учреждение", "website": "https://other.example"}
    history = [{"id": 1, "question": "Создай карточку", "answer": {
        "text": "Выберите учреждение.", "sources": [], "intake_options": [CARD, other],
    }}]
    answer = asyncio.run(answer_general(Provider({"tool": "resolve_intake", "args": {"action": "confirm"}}), history, "Да"))
    assert "collection_request" not in answer and len(answer["intake_options"]) == 2


@pytest.mark.parametrize("details", [{}, {"card_saved": True}, {"card_id": "x", "job_id": "j"}])
def test_collection_receipt_requires_saved_card_and_job(details):
    with pytest.raises(ValidationError):
        action_result("collect_card", "queued", **details)


def test_pending_reference_survives_history_window_and_cancellation():
    answer = remember_answer({"text": "Выберите учреждение", "sources": [], "intake_options": [CARD]}, AgentContext())
    history = [{"id": 10, "question": "Создай карточку", "answer": answer}]
    for turn_id in range(11, 33):
        context = conversation_context(history[-20:])
        answer = remember_answer({"text": "Порядок сверки", "sources": [],
                                  "action_result": action_result("guide_workflow", "answered")}, context)
        history.append({"id": turn_id, "question": "Объясни сверку", "answer": answer})
    context = conversation_context(history[-20:])
    assert context.pending.turn_id == 10
    result = asyncio.run(answer_general(Provider({"tool": "resolve_intake", "args": {"action": "cancel"}}),
                                       history[-20:], "Нет, передумал", context=context))
    saved = remember_answer(result, context)
    assert conversation_context([{"id": 33, "answer": saved}]).pending is None


def test_unrecognized_confirmation_action_does_not_create_from_options():
    history = [{"id": 10, "question": "Создай карточку", "answer": {
        "text": "Подтвердите учреждение", "sources": [], "intake_options": [CARD],
    }}]
    result = asyncio.run(answer_general(Provider({"tool": "resolve_intake", "args": {"action": "create_missing"}}),
                                       history, "Создай"))
    assert "collection_request" not in result


def test_context_keeps_distinct_cards_with_a_shared_official_website():
    context = AgentContext()
    first = context.add(CARD)
    second = context.add({**CARD, "id": "branch", "name": "Филиал Северного технического университета"})
    assert first.ref != second.ref
    assert context.resolve(ref=first.ref).card_id == CARD["id"]
    assert context.resolve(ref=second.ref).card_id == "branch"


@pytest.mark.parametrize("scope,tool,args,question", [
    ("general", "collect_card", {"name": CARD["name"]}, "Как создать карточку Северного технического университета?"),
    ("card", "refresh_card", {}, "Как обновить сведения?"),
    ("card", "collect_card", {"name": CARD["name"]}, "Объясни команду «Создай карточку Северный технический университет»"),
])
def test_separate_intent_review_can_correct_a_wrong_mutating_tool(scope, tool, args, question):
    provider = Provider({"tool": tool, "args": args}, decision="explain")
    answer = asyncio.run(answer_general(provider, [], question) if scope == "general" else
                         answer_card(provider, CARD, None, [], question))
    assert answer["action_result"]["kind"] == "guide_workflow"
    assert "collection_request" not in answer and "refresh_request" not in answer


@pytest.mark.parametrize("decision", ["decline", "clarify"])
def test_unconfirmed_intent_never_executes_selected_refresh(decision):
    answer = asyncio.run(answer_card(Provider({"tool": "refresh_card"}, decision=decision),
                                     CARD, None, [], "Пока обновлять не нужно"))
    assert answer["action_result"]["status"] == "needs_clarification"
    assert "refresh_request" not in answer


@pytest.mark.parametrize("quote", ["", "Да", "второй"])
def test_model_guess_cannot_turn_ambiguous_yes_into_a_numbered_choice(quote):
    other = {**CARD, "id": "other", "name": "Южный аграрный университет", "website": "https://south.example"}
    history = [{"id": 1, "question": "Создай карточку", "answer": {
        "text": "Выберите учреждение", "sources": [], "intake_options": [CARD, other],
    }}]
    provider = Provider({"tool": "resolve_intake", "args": {"action": "confirm", "option": 2, "choice_quote": quote}})
    answer = asyncio.run(answer_general(provider, history, "Да"))
    assert "collection_request" not in answer
    assert len(answer["intake_options"]) == 2


@pytest.mark.parametrize("question,quote", [("Второй, аграрный", "Второй"), ("Аграрный подходит", "Аграрный"), ("Берём 2", "2")])
def test_numbered_choice_is_supported_by_the_users_words(question, quote):
    other = {**CARD, "id": "other", "name": "Южный аграрный университет", "website": "https://south.example"}
    history = [{"id": 1, "question": "Создай карточку", "answer": {
        "text": "Выберите учреждение", "sources": [], "intake_options": [CARD, other],
    }}]
    provider = Provider({"tool": "resolve_intake", "args": {"action": "select", "option": 2, "choice_quote": quote}})
    answer = asyncio.run(answer_general(provider, history, question))
    assert answer["collection_request"]["name"] == other["name"]
