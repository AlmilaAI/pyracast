import re
from pathlib import Path

MAX_SUMMARY_BYTES = 1024 * 1024
TERMINAL_ESCAPE = re.compile(
    r"""
    \x1b
    (?:
        \[ [0-?]* [ -/]* [@-~]             # ESC [ control sequence
      | \x5d [^\x07\x1b]* (?:\x07|\x1b\\)  # ESC ] operating-system command, ended by BEL or ST
      | [@-_]                              # two-character escape, tried last
    )
    """,
    re.VERBOSE,
)
MARKDOWN_ESCAPES = str.maketrans(
    {symbol: f"&#{ord(symbol)};" for symbol in "\\\x60*_{}[]()#+-.!|~"}
    | {"&": "&amp;", "<": "&lt;", ">": "&gt;"}
)


def plain_text(value: str) -> str:
    return "".join(char if char.isprintable() else " " for char in TERMINAL_ESCAPE.sub("", value))


def literal_markdown(value: str) -> str:
    return plain_text(value).translate(MARKDOWN_ESCAPES)


def append_summary(path: str | None, heading: str, lines: list[str]) -> None:
    if not path:
        return
    title = f"\n### {literal_markdown(heading)}\n\n"
    content = "\n".join(lines) + "\n"
    payload = (title + content).encode("utf-8")
    with Path(path).open("ab") as stream:
        remaining = MAX_SUMMARY_BYTES - stream.tell()
        if len(payload) > remaining:
            unit = "line" if len(lines) == 1 else "lines"
            location = f"{heading} details ({len(lines)} {unit})"
            print(f"{location}:\n{content}", flush=True)
            payload = f"{title}See {literal_markdown(location)} in this step's log.\n".encode()
        if len(payload) <= remaining:
            stream.write(payload)
