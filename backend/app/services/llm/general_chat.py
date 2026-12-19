"""Semantic tool selection for the general chat, without phrase-driven actions."""

from .agent_context import action_result, conversation_context
from .agent_router import (
    CLARIFY_TOOL, CONTEXT_LIMIT, GUIDE_TOOL, REGISTRY_TOOL, RESOLVE_TOOL, ClarifyRequest,
    FindCards, GuideWorkflow, ResolveIntake, clarification, context_prompt, select_action,
)
from .card_chat import WORKFLOW_GUIDE
from .card_intake import COLLECT_PROMPT, COLLECT_TOOL, CollectCard, resolve_pending, supplied_website
from .card_lookup import search_cards


GENERAL_PROMPT = """Ты помощник ВУЗ-CRM в общем чате без открытой карточки.
Найди карточку через find_cards, если сотрудник хочет найти, открыть или прочитать учреждение.
Для просьбы создать карточку или собрать сведения вызови collect_card. Сбор выполняется в фоне.
Можно сослаться на учреждение, найденное в предыдущих репликах: используй его name и context_ref.
Для объяснения порядка работы используй guide_workflow. Для фактов об учреждении сначала найди карточку.
Для обновления известной карточки можно повторно собрать сведения через collect_card с её context_ref.
Если название или выбор учреждения неоднозначны, уточни. Если ожидается выбор или подтверждение,
используй resolve_intake только для явного согласия, выбора или отказа; вопрос о варианте не подтверждает его.
Произвольные правки и подбор без открытого учреждения недоступны: объясни следующий шаг.
Для подготовки материалов найди учреждение и объясни сверку фактов и кнопку «Презентация».
Не считай историю источником фактов. Ответь вызовом инструмента."""


async def answer_general(provider, history, question, *, context=None):
    context = context or conversation_context(history)
    messages = [{"role": "system", "content": f"{GENERAL_PROMPT}\n{COLLECT_PROMPT}\n{context_prompt(context)}"}]
    for turn in history[-CONTEXT_LIMIT:]:
        messages.extend([{"role": "user", "content": turn["question"]},
                         {"role": "assistant", "content": turn["answer"]["text"]}])
    messages.append({"role": "user", "content": question})
    tools = [REGISTRY_TOOL, COLLECT_TOOL, GUIDE_TOOL, CLARIFY_TOOL]
    validators = {
        "find_cards": FindCards.model_validate,
        "collect_card": lambda data: supplied_website(CollectCard.model_validate(data), question, context),
        "guide_workflow": GuideWorkflow.model_validate,
        "clarify_request": ClarifyRequest.model_validate,
    }
    if context.pending:
        tools.append(RESOLVE_TOOL)
        validators["resolve_intake"] = ResolveIntake.model_validate
    selected = await select_action(provider, messages, tools, validators, context=context)
    if selected is None:
        return clarification()
    args = selected.arguments
    if selected.name == "find_cards":
        context.pending = None
        return {"registry_query": args.query}
    if selected.name == "collect_card":
        context.pending = None
        return {"collection_request": args}
    if selected.name == "resolve_intake":
        return resolve_pending(args, context, question)
    if selected.name == "guide_workflow":
        text = WORKFLOW_GUIDE[args.topic]
        if args.topic == "capabilities":
            text = "Могу найти карточку учреждения, создать новую и запустить сбор сведений. В карточке доступны сверка фактов, подбор и подготовка материалов."
        return {"text": text, "sources": [], "action_result": action_result("guide_workflow", "answered")}
    return clarification(args.reason)


def registry_answer(cards, query):
    matches = search_cards(cards, query)
    receipt = action_result("find_cards", "completed")
    if not matches:
        if query:
            return {"text": "Подходящей карточки в реестре нет. Могу подобрать официальный сайт и создать карточку.",
                    "sources": [], "cards": [], "pending_institution": query[:300], "action_result": receipt}
        text = "В реестре пока нет карточек."
    elif len(matches) > 10:
        text = f"Найдено карточек: {len(matches)}. Показаны первые 10. Уточните название или город."
    else:
        text = "Выберите карточку, чтобы открыть диалог по вузу."
    return {"text": text, "sources": [], "cards": matches[:10], "action_result": receipt}
