import hashlib
import json
import os
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

from django.conf import settings

from pyracast.market_rules.catalog import RULES
from pyracast.market_rules.register import Entry, active, history, revision


def public_decision(entry: Entry) -> dict[str, object]:
    row = entry.decision
    return {
        "firstDay": row.first_day.isoformat(),
        "sourceId": row.source_id or f"decision{row.pk}",
        "source": {"title": row.title, "url": row.gazette_url, "readOn": row.read_on.isoformat()},
        "article": row.article,
        "isFinal": row.is_final,
        "values": {
            code: [
                format(value.normalize(), "f") if isinstance(value, Decimal) else value,
                RULES[code].unit,
            ]
            for code, value in entry.values.items()
        },
    }


def destination() -> Path | None:
    root = settings.PYRACAST_MARKET_RULES_DIR
    return Path(root) / "TR.json" if root else None


def _checksum(decisions: object) -> str:
    encoded = json.dumps(decisions, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def published_revision(file: Path) -> int | None:
    try:
        data = json.loads(file.read_bytes())
        if data["checksum"] != _checksum(data["decisions"]):
            return None
        return int(data["revision"])
    except OSError, ValueError, TypeError, KeyError:
        return None


def publish() -> None:
    file = destination()
    if file is None or published_revision(file) == revision():
        return
    write_snapshot(file)


def write_snapshot(file: Path) -> None:
    entries = history()
    if not entries:
        raise ValueError("Empty market register")
    data = {
        "revision": entries[0].decision.pk,
        "decisions": [public_decision(e) for e in reversed(active(entries))],
    }
    data["checksum"] = _checksum(data["decisions"])
    replace_file(file, json.dumps(data, ensure_ascii=False).encode())


def replace_file(file: Path, content: bytes) -> None:
    with NamedTemporaryFile(dir=file.parent, delete_on_close=False) as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
        temp = Path(stream.name)
        temp.chmod(0o644)
        temp.replace(file)
