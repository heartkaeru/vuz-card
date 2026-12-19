"""Ground institution and city names in the request, allowing known case forms."""

import re
from functools import lru_cache

from .names import analyzer, folded


TOKENS = re.compile(r"[^\W_]+(?:-[^\W_]+)*")


@lru_cache(maxsize=4096)
def word_forms(word):
    # Unknown words, abbreviations and digits only match exactly. Do not guess stems.
    return frozenset(
        (folded(item.normal_form), item.tag.POS, item.tag.gender, item.tag.number)
        for item in analyzer().parse(word)
        if item.is_known and item.tag.POS in {"NOUN", "ADJF", "PRTF", "NUMR"}
    )


def institution_name_in_request(name, question):
    expected = [folded(token.group()) for token in TOKENS.finditer(name)]
    observed = [folded(token.group()) for token in TOKENS.finditer(question)]
    if not expected:
        return False
    for start in range(len(observed) - len(expected) + 1):
        window = observed[start:start + len(expected)]
        if all(left == right or bool(word_forms(left) & word_forms(right))
               for left, right in zip(expected, window)):
            return True
    return False
