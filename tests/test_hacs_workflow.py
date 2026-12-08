"""Exercise the HACS pull request fallback with simulated GitHub API responses."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/hacs.yml"
LANDED_SHA = "a" * 40
EVENT_MERGE_SHA = "b" * 40
HEAD_SHA = "c" * 40
OTHER_HEAD_SHA = "d" * 40


@pytest.fixture
def check_head(tmp_path, monkeypatch):
    """Run the workflow's head check with a simulated branch lookup."""
    workflow = yaml.safe_load(WORKFLOW.read_text())
    steps = workflow["jobs"]["validate"]["steps"]
    step = next(step for step in steps if step.get("id") == "head")
    event_values = {
        "${{ github.event.pull_request.head.sha }}": HEAD_SHA,
        "${{ github.event.pull_request.merge_commit_sha }}": EVENT_MERGE_SHA,
    }
    for key, value in step["env"].items():
        if value in event_values:
            monkeypatch.setenv(key, event_values[value])
    curl = tmp_path / "curl"
    curl.write_text('#!/bin/bash\nprintf "%s" "$BRANCH_RESPONSE"\n')
    curl.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.invalid")
    monkeypatch.setenv("HEAD_REPO", "example/example")
    monkeypatch.setenv("HEAD_REF", "feature/test")
    monkeypatch.setenv("GH_TOKEN", "test")
    output = tmp_path / "output"
    output.touch()
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    def run(status, message):
        body = json.dumps({"message": message})
        monkeypatch.setenv("BRANCH_RESPONSE", f"{body}\n{status}")
        result = subprocess.run(
            ["bash", "-eu", "-o", "pipefail", "-c", step["run"]],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        return result.returncode, output.read_text()

    return run


@pytest.mark.skipif(shutil.which("jq") is None, reason="workflow uses jq")
@pytest.mark.parametrize(
    ("status", "message", "expected"),
    [(200, "OK", 0), (404, "Not Found", 1), (403, "Forbidden", 1)],
)
def test_branch_lookup_preserves_hacs_validation(check_head, status, message, expected):
    assert check_head(status, message) == (expected, "")


@pytest.mark.skipif(shutil.which("jq") is None, reason="mock gh uses jq")
@pytest.mark.parametrize(
    ("status", "conclusion", "run_sha", "pr_head", "expected"),
    [
        pytest.param("missing", None, LANDED_SHA, HEAD_SHA, 1, id="missing"),
        pytest.param("in_progress", None, LANDED_SHA, HEAD_SHA, 1, id="pending"),
        pytest.param("completed", "failure", LANDED_SHA, HEAD_SHA, 1, id="failed"),
        pytest.param("completed", "success", LANDED_SHA, HEAD_SHA, 0, id="landed"),
        pytest.param("unavailable", None, LANDED_SHA, HEAD_SHA, 1, id="unavailable"),
        pytest.param(
            "completed", "success", EVENT_MERGE_SHA, HEAD_SHA, 1, id="test-merge-run"
        ),
        pytest.param(
            "completed", "success", LANDED_SHA, OTHER_HEAD_SHA, 1, id="stale-head"
        ),
        pytest.param("completed", "success", LANDED_SHA, None, 1, id="unmerged"),
    ],
)
def test_merged_pr_hacs_failure_requires_successful_merge_run(
    tmp_path, monkeypatch, check_head, status, conclusion, run_sha, pr_head, expected
):
    """Only a completed, successful run for the merged commit settles the check."""
    gh = tmp_path / "gh"
    gh.write_text(
        r"""#!/bin/bash
set -eu
if [[ "$*" == "api $PR_URL" ]]; then
  printf '%s\n' "$PR_RESPONSE"
  exit 0
elif [[ "$*" == "api --method GET $HACS_RUNS_URL -f branch=main -f event=push "\
"-f head_sha=$LANDED_SHA -f per_page=1 --jq "* ]]; then
  [[ "$HACS_RESPONSE" != unavailable ]] || exit 1
  response=$HACS_RESPONSE
else
  exit 2
fi
exec jq -r "${!#}" <<< "$response"
"""
    )
    gh.chmod(0o755)
    monkeypatch.setenv("PR_URL", "repos/example/example/pulls/42")
    monkeypatch.setenv(
        "HACS_RUNS_URL", "repos/example/example/actions/workflows/hacs.yml/runs"
    )
    monkeypatch.setenv("LANDED_SHA", LANDED_SHA)
    monkeypatch.setenv(
        "PR_RESPONSE",
        json.dumps(
            {
                "merged": pr_head is not None,
                "head": {"sha": pr_head or HEAD_SHA},
                "merge_commit_sha": LANDED_SHA,
            }
        ),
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

    assert check_head(404, "Branch not found") == (
        expected,
        "deleted=true\n" if expected == 0 else "",
    )
