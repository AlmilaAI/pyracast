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


def test_layout_golden_fixture_matches_its_manifest() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    fixture = FIXTURES / "layout_golden.json"
    manifest = json.loads((FIXTURES / "layout_golden.manifest.json").read_text(encoding="utf-8"))
    contents = fixture.read_bytes()

    assert manifest["file"] == "layout_golden.json"
    assert len(contents) <= 500_000
    assert len(contents) == manifest["bytes"]
    assert hashlib.sha256(contents).hexdigest() == manifest["sha256"]
    assert manifest["versions"]["pvlib"] == "0.16.1"

    generator_path = repo_root / manifest["generator"]["path"]
    assert (
        hashlib.sha256(generator_path.read_bytes()).hexdigest() == manifest["generator"]["sha256"]
    )
    for rel_path, expected_sha in manifest["inputs"].items():
        assert hashlib.sha256((repo_root / rel_path).read_bytes()).hexdigest() == expected_sha

    chain_manifest = json.loads(
        (FIXTURES / "chain_golden.manifest.json").read_text(encoding="utf-8")
    )
    assert chain_manifest["sha256"] == (
        "8e63b8babde8f8ff7d1cddc230ec6f78d22db1bca9323b033b3ce48a3d5cd33c"
    )
    assert (
        hashlib.sha256((FIXTURES / "chain_golden.json").read_bytes()).hexdigest()
        == (chain_manifest["sha256"])
    )
# Run once beside this change.
