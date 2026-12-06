"""Text helpers shared by the search index and the search API.

Both sides must normalize text the same way: the index stores titles through
``normalize_search_text`` and the API compares the query normalized by the same
function, so "Léon", "ЛЕОН" and "Тёмный" meet "leon", "леон" and "темный".
"""

import re
import unicodedata
from collections.abc import Iterable

# Combining marks are dropped (é -> e, ё -> е, ї -> і), except the breve on Cyrillic
# и / у: й and ў are separate letters, and "мой" must not turn into "мои".
_BREVE = "̆"
_KEEP_BREVE_ON = frozenset("иу")
_NOT_WORD = re.compile(r"[\W_]+")

# Lines separate the names inside GlobalSearchIndex.search_title, so an exact match
# is "the query equals one whole line" (see services/search.py).
SEARCH_TITLE_SEPARATOR = "\n"

# A Latin-only query typed with the Russian layout switched off: QWERTY key -> ЙЦУКЕН key.
_QWERTY = "`qwertyuiop[]asdfghjkl;'zxcvbnm,.~{}:\"<>"
_JCUKEN = "ёйцукенгшщзхъфывапролджэячсмитьбюёхъжэбю"
LAYOUT_TABLE = str.maketrans(_QWERTY, _JCUKEN)
# The query may hold only these characters to be worth converting.
_LAYOUT_CANDIDATE = re.compile(r"[a-z0-9\s`\[\];',.~{}:\"<>]+")
_LATIN_LETTER = re.compile(r"[a-z]")


def normalize_search_text(value: object) -> str:
    """Lower case, no diacritics, ё -> е, punctuation -> single spaces."""
    if value is None:
        return ""
    decomposed = unicodedata.normalize("NFD", str(value).casefold())
    kept: list[str] = []
    for char in decomposed:
        if unicodedata.combining(char):
            if char == _BREVE and kept and kept[-1] in _KEEP_BREVE_ON:
                kept.append(char)
            continue
        kept.append(char)
    text = unicodedata.normalize("NFC", "".join(kept))
    return " ".join(_NOT_WORD.sub(" ", text).split())


def build_search_title(names: Iterable[object]) -> str:
    """Every distinct normalized name on its own line, in the given order."""
    unique: list[str] = []
    for name in names:
        normalized = normalize_search_text(name)
        if normalized and normalized not in unique:
            unique.append(normalized)
    return SEARCH_TITLE_SEPARATOR.join(unique)


def convert_keyboard_layout(query: str) -> str | None:
    """"gbkf" -> "пила" for a query typed in the English layout by mistake.

    Returns None when the query is not Latin-only (it already has Cyrillic or other
    letters) or has no Latin letter at all, so there is nothing to convert.
    """
    lowered = query.casefold()
    if not _LATIN_LETTER.search(lowered) or not _LAYOUT_CANDIDATE.fullmatch(lowered):
        return None
    return lowered.translate(LAYOUT_TABLE)
