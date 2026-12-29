from __future__ import annotations

import re

_DATE_PATTERN = re.compile(r"\b(?:\d{4}[.-]\d{2}[.-]\d{2}|\d{2}[.-]\d{2}[.-]\d{4})\b")
_PHONE_SEPARATORS = frozenset("().-")


def _contains_email(text: str) -> bool:
    if "@" not in text:
        return False
    for word in text.split():
        at = word.find("@", 1)
        if at != -1 and word.find(".", at + 2, len(word) - 1) != -1:
            return True
    return False


def _is_phone_char(ch: str) -> bool:
    return ch.isdecimal() or ch.isspace() or ch in _PHONE_SEPARATORS


def _contains_phone(text: str) -> bool:
    without_dates = _DATE_PATTERN.sub(" ", text)
    length = len(without_dates)
    index = 0
    while index < length:
        if not _is_phone_char(without_dates[index]):
            index += 1
            continue
        first_digit = -1
        last_digit = -1
        digit_count = 0
        while index < length and _is_phone_char(without_dates[index]):
            if without_dates[index].isdecimal():
                if first_digit == -1:
                    first_digit = index
                last_digit = index
                digit_count += 1
            index += 1
        if first_digit != -1 and last_digit - first_digit + 1 >= 8 and digit_count >= 7:
            return True
    return False


def contains_contact_details(text: str) -> bool:
    return _contains_email(text) or _contains_phone(text)
