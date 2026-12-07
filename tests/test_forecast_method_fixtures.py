import hashlib
import json
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures" / "forecast_method"


def test_forecast_chain_fixture_matches_its_manifest() -> None:
    fixture = FIXTURES / "chain_golden.json"
    manifest = json.loads((FIXTURES / "chain_golden.manifest.json").read_text(encoding="utf-8"))
    contents = fixture.read_bytes()

    assert len(contents) <= 500_000
    assert len(contents) == manifest["bytes"]
    assert hashlib.sha256(contents).hexdigest() == manifest["sha256"]
