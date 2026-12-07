"""Exercise the HACS pull request fallback with simulated GitHub API responses."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/hacs.yml"
MERGE_SHA = "a" * 40
OTHER_SHA = "b" * 40


@pytest.mark.skipif(shutil.which("jq") is None, reason="mock gh uses jq")
@pytest.mark.parametrize(
    ("status", "conclusion", "run_sha", "pr_sha", "expected"),
    [
        pytest.param("missing", None, MERGE_SHA, MERGE_SHA, 1, id="missing"),
        pytest.param("in_progress", None, MERGE_SHA, MERGE_SHA, 1, id="pending"),
        pytest.param("completed", "failure", MERGE_SHA, MERGE_SHA, 1, id="failed"),
        pytest.param("completed", "success", MERGE_SHA, MERGE_SHA, 0, id="success"),
        pytest.param("unavailable", None, MERGE_SHA, MERGE_SHA, 1, id="unavailable"),
        pytest.param("completed", "success", OTHER_SHA, MERGE_SHA, 1, id="wrong-run"),
        pytest.param("completed", "success", MERGE_SHA, OTHER_SHA, 1, id="stale-event"),
    ],
)
def test_merged_pr_hacs_failure_requires_successful_merge_run(
    tmp_path, monkeypatch, status, conclusion, run_sha, pr_sha, expected
):
    """Only a completed, successful run for the merged commit settles the check."""
    workflow = yaml.safe_load(WORKFLOW.read_text())
    steps = workflow["jobs"]["validate"]["steps"]
    fallback = next(step["run"] for step in steps if "run" in step)
    gh = tmp_path / "gh"
    gh.write_text(
        r"""#!/bin/bash
set -eu
if [[ "$*" == "api $PR_URL --jq "* ]]; then
  response=$PR_RESPONSE
elif [[ "$*" == "api --method GET $HACS_RUNS_URL -f branch=main -f event=push "\
"-f head_sha=$MERGE_SHA -f per_page=1 --jq "* ]]; then
  [[ "$HACS_RESPONSE" != unavailable ]] || exit 1
  response=$HACS_RESPONSE
else
  exit 2
fi
exec jq -r "${!#}" <<< "$response"
"""
    )
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    monkeypatch.setenv("PR_URL", "repos/example/example/pulls/42")
    monkeypatch.setenv(
        "HACS_RUNS_URL", "repos/example/example/actions/workflows/hacs.yml/runs"
    )
    monkeypatch.setenv("MERGE_SHA", MERGE_SHA)
    monkeypatch.setenv(
        "PR_RESPONSE", json.dumps({"merged": True, "merge_commit_sha": pr_sha})
    )
    run = {
        "head_sha": run_sha,
        "head_branch": "main",
        "event": "push",
        "status": status,
        "conclusion": conclusion,
    }
    if status == "unavailable":
        response = "unavailable"
    else:
        response = json.dumps({"workflow_runs": [] if status == "missing" else [run]})
    monkeypatch.setenv("HACS_RESPONSE", response)

    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", fallback],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )

    assert result.returncode == expected, result.stdout + result.stderr
