"""Localized one-line prompts for a manually opened Hub."""

import re

_TEXT = {
    "ja": "Hubとして受信を開始してください",
    "en": "Start listening as the Hub.",
}
_LOCALE = re.compile(r"(ja|en)(?:[-_][a-z]{2})?(?:\.[a-z0-9]+(?:-[a-z0-9]+)*)?",
                     re.IGNORECASE | re.ASCII)


def startup_prompt(language: str) -> str:
    if not isinstance(language, str) or language not in _TEXT:
        raise ValueError("unsupported_language")
    return _TEXT[language]


def select_language(*, explicit=None, saved=None, conversation=None, locale=None) -> str:
    if explicit is not None:
        if not isinstance(explicit, str) or explicit not in _TEXT:
            raise ValueError("unsupported_language")
        return explicit
    for candidate in (saved, conversation, locale):
        if isinstance(candidate, str) and (match := _LOCALE.fullmatch(candidate)):
            return match[1].lower()
    return "en"
