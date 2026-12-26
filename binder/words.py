"""Plain word matching, shared by the local search and the sentence picker."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable

STOP_WORDS = frozenset(
    "a about all am an and any are as at be been before but by can could did do does each else for from get had has"
    " have he her hers him his how i if in into is it its just may me my need no not now of off on or other our out"
    " own right she should so some than that the their them then there these they this those to up us was we were"
    " what when where which while who whom whose why will with would you your many much long take happen happens".split()
)
# "The original will" is a document and "I will" is not. Only the noun follows one of these.
_WILL = re.compile(r"\b(?:the|a|her|his|my|your|original|signed|last)\s+(?:original\s+|signed\s+)*(will)\b")


# Everyday words for the same thing, and words that `stem` would get wrong.
_SAME = {
    "paid": "pay", "died": "die", "dies": "die", "dying": "die", "kept": "keep",
    "job": "work", "cars": "auto", "car": "auto", "vehicle": "auto", "home": "house",
    "kid": "child", "kids": "child", "children": "child", "pictures": "photo", "picture": "photo",
    "cell": "phone", "cellphone": "phone", "physician": "doctor",
}
_AS_IT_IS = {"checking", "savings"}  # kinds of bank account, not "check" and "save"


def stem(word: str) -> str:
    """Enough to match photos/photo and copies/copy. Not real linguistics."""
    if word in _AS_IT_IS:
        return word
    word = _SAME.get(word, word)
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    for ending in ("ing", "ed", "es", "s"):
        if word.endswith(ending) and len(word) - len(ending) >= 3 and not word.endswith("ss"):
            word = word[: -len(ending)]
            break
    return word[:-1] if len(word) > 4 and word.endswith("e") else word


def terms(text: str, ignore: Iterable[str] = ()) -> list[str]:
    text = text.casefold().replace("\u2019", "'").replace("**", "")
    found = [stem(w) for w in re.findall(r"[a-z0-9]+", text.replace("'s", "")) if w not in STOP_WORDS]
    found += ["will(document)"] * len(_WILL.findall(text))
    skip = {stem(w.casefold()) for w in ignore}
    return [t for t in found if t not in skip]


class Weights:
    """How telling a word is: rare words count for more, and unknown words the most."""

    def __init__(self, texts: Iterable[str]) -> None:
        texts = [set(terms(t)) for t in texts]
        self._count, self._in = len(texts), Counter(t for words in texts for t in words)

    def __call__(self, term: str) -> float:
        return math.log(1 + (self._count + 0.5) / (self._in[term] + 0.5))

    def share(self, wanted: Iterable[str], found: Iterable[str]) -> float:
        """How much of what was asked is there, from 0 to 1."""
        wanted, found = set(wanted), set(found)
        total = sum(map(self, wanted))
        return sum(self(t) for t in wanted & found) / total if total else 0.0
