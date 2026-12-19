"""Validate the scope of an assistant-proposed collection before creating a job."""

import re
from urllib.parse import urlsplit

from parser.public_http import public_url
from pydantic import HttpUrl

from .card_lookup import card_names, mentioned_cards
from .changes import normalized
from .institution_names import institution_name_in_request


URL = re.compile(r"https?://[^\s<>«»\"']+", re.I)


def refresh_scope(question, card, cards, *, target=None, context=None):
    """Validate the selected entity; language intent is decided by the tool router."""
    question = URL.sub("", question).strip()
    target = target or {}
    ref, name = target.get("context_ref", ""), target.get("institution_name", "")
    if ref:
        entity = context.resolve(ref=ref) if context else None
        if entity is None or entity.card_id != card["id"]:
            return {"text": f"Сейчас открыта карточка «{card['name']}». Выберите нужное учреждение для обновления.",
                    "sources": [], "cards": [item for item in cards if entity and item["id"] == entity.card_id]}
    if name:
        if normalized(name) in card_names(card) or institution_name_in_request(name, card["name"]):
            return None
        return {"text": f"Для этого обновления выберите нужное учреждение. Сейчас открыта карточка «{card['name']}».",
                "sources": [], "cards": [item for item in cards if normalized(name) in card_names(item)
                                          or institution_name_in_request(name, item["name"])]}
    targets = mentioned_cards(cards, question)
    known_ids = {item["id"] for item in targets}
    targets += [item for item in cards if item["id"] not in known_ids
                and institution_name_in_request(item["name"], question)]
    if any(target["id"] != card["id"] for target in targets):
        return {"text": f"Сейчас открыта карточка «{card['name']}». Выберите нужное учреждение для обновления.",
                "sources": [], "cards": targets[:10]}
    return None


def refresh_sources(question, website):
    host = (urlsplit(website).hostname or "").removeprefix("www.").casefold()
    seen = set()
    for match in URL.finditer(question):
        url = str(HttpUrl(match[0].rstrip(".,;!?)")))
        public_url(url)
        source_host = (urlsplit(url).hostname or "").removeprefix("www.").casefold()
        if not host or (source_host != host and not source_host.endswith("." + host)):
            raise ValueError("official_source_required")
        seen.add(url)
        if len(seen) > 3:
            raise ValueError("too_many_sources")
    return sorted(seen)
