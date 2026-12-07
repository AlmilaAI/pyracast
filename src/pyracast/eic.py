import re

EIC_PATTERN = r"[A-Z0-9-]{16}"


def is_eic(value: str) -> bool:
    return re.fullmatch(EIC_PATTERN, value) is not None
