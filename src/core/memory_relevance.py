"""Local lexical matching for the memory shown in a dialogue turn."""

import re
import unicodedata


_WORDS = re.compile(r"[^\W_\u3400-\u9fff]+|[\u3400-\u9fff]+")
_FILLER = frozenset({
    "about", "and", "are", "can", "did", "for", "how", "please", "remember",
    "tell", "that", "the", "this", "was", "what", "when", "where", "with", "you", "your",
    "一下", "什么", "你们", "你的", "可以", "怎么", "想问", "我们", "我的", "知道",
    "能不", "记得", "请问", "还记", "那个", "这个", "是不是", "告诉我", "还记得",
})


def memory_text_key(text: str) -> str:
    """Compare complete text without erasing punctuation, case, or qualifiers."""
    return " ".join(unicodedata.normalize("NFC", text).split())


def _terms(text: str) -> dict[str, int]:
    terms = {}
    for word in _WORDS.findall(unicodedata.normalize("NFKC", text).casefold()):
        if "\u3400" <= word[0] <= "\u9fff":
            for size in (2, 3):
                for start in range(len(word) - size + 1):
                    term = word[start : start + size]
                    if term not in _FILLER:
                        terms[term] = 2 if size == 2 else 4
        elif len(word) >= 2 and word not in _FILLER:
            terms[word] = 3
    return terms


class MemoryQuery:
    def __init__(self, text: str):
        self.terms = _terms(text)

    def score(self, *texts: str) -> int:
        if not self.terms:
            return 0
        matches = set()
        for text in texts:
            matches.update(self.terms.keys() & _terms(text).keys())
        return sum(self.terms[term] for term in matches)
