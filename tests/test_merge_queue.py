import runpy
from pathlib import Path

import pytest

from scripts import merge_queue

SHA = "0123456789abcdef0123456789abcdef01234567"
BRANCH = f"gh-readonly-queue/main/pr-82-{SHA}"


@pytest.mark.parametrize(
    ("branch", "pull_request"),
    [
        (BRANCH, 82),
        (f"gh-readonly-queue/main/pr-1-{SHA}", 1),
        (f"gh-readonly-queue/main/pr-9999999999-{SHA}", 9999999999),
    ],
)
def test_the_queued_pull_request_is_read_from_the_merge_queue_ref(
    branch: str, pull_request: int, tmp_path: Path
) -> None:
    output = tmp_path / "output"
    output.write_text("earlier=1\n", encoding="utf-8")

    assert merge_queue.queue_entry(f"refs/heads/{branch}") == merge_queue.QueueEntry(
        branch, pull_request
    )
    assert (
        merge_queue.main({"GITHUB_REF": f"refs/heads/{branch}", "GITHUB_OUTPUT": str(output)}) == 0
    )
    assert output.read_text(encoding="utf-8") == (
        f"earlier=1\nbranch={branch}\npull_request={pull_request}\n"
    )


@pytest.mark.parametrize(
    "ref",
    [
        f"refs/heads/gh-readonly-queue/release/pr-82-{SHA}",
        f"refs/heads/gh-readonly-queue/main/pr-82-{SHA}/next",
        f"refs/heads/gh-readonly-queue/main/pr-0-{SHA}",
        f"refs/heads/gh-readonly-queue/main/pr-082-{SHA}",
        f"refs/heads/gh-readonly-queue/main/pr-10000000000-{SHA}",
        f"refs/heads/gh-readonly-queue/main/pr-x-{SHA}",
        f"refs/heads/gh-readonly-queue/main/pr-82-{SHA[:-1]}",
        f"refs/heads/gh-readonly-queue/main/pr-82-{SHA}0",
        f"refs/heads/gh-readonly-queue/main/pr-82-{SHA.upper()}",
        f"refs/heads/gh-readonly-queue/main/-pr-82-{SHA}",
        "refs/heads/gh-readonly-queue/main/pr-82",
        "refs/heads/gh-readonly-queue/main/pr 82",
        "refs/heads/gh-readonly-queue/main/pr-$82",
        "refs/heads/gh-readonly-queue/main/pr-'82",
        f"refs/heads/gh-readonly-queue/main/{'a' * 200}",
        "refs/heads/gh-readonly-queue/main/",
        f"refs/heads/{BRANCH}\n",
        f"heads/{BRANCH}",
        "refs/heads/main",
        "refs/pull/82/merge",
        "",
    ],
)
def test_any_other_ref_is_refused_and_nothing_is_written(
    ref: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "output"

    with pytest.raises(ValueError, match="Not a merge queue ref of main") as refused:
        merge_queue.queue_entry(ref)

    assert str(refused.value) == f"Not a merge queue ref of main: {ref}"
    assert merge_queue.main({"GITHUB_REF": ref, "GITHUB_OUTPUT": str(output)}) == 1
    assert capsys.readouterr().err == f"Not a merge queue ref of main: {ref}\n"
    assert not output.exists()


def test_the_command_reads_the_ref_of_its_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_REF", f"refs/heads/{BRANCH}")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    with pytest.raises(SystemExit) as finished:
        runpy.run_path(str(Path(merge_queue.__file__)), run_name="__main__")

    assert finished.value.code == 0
    assert output.read_text(encoding="utf-8") == f"branch={BRANCH}\npull_request=82\n"
