from functools import cache
from pathlib import Path

_BRAND_DIR = Path(__file__).parent
MARK_PNG_PIXELS = 64


@cache
def mark_png() -> bytes:
    return (_BRAND_DIR / "mark.png").read_bytes()


@cache
def mark_svg() -> str:
    return (_BRAND_DIR / "templates" / "brand" / "mark.svg").read_text(encoding="utf-8").strip()
