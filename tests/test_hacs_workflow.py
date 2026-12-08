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
HEAD_SHA = "c" * 40
TEST_MERGE_SHA = "d" * 40


@pytest.fixture
def check_head(tmp_path, monkeypatch):
    """Run the workflow's head check with a simulated branch lookup."""
    workflow = yaml.safe_load(WORKFLOW.read_text())
    steps = workflow["jobs"]["validate"]["steps"]
    script = next(step["run"] for step in steps if step.get("id") == "head")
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
            ["bash", "-eu", "-o", "pipefail", "-c", script],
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
    ("status", "conclusion", "run_sha", "pr_head_sha", "event_merge_sha", "expected"),
    [
        pytest.param("missing", None, MERGE_SHA, HEAD_SHA, MERGE_SHA, 1, id="missing"),
        pytest.param(
            "in_progress", None, MERGE_SHA, HEAD_SHA, MERGE_SHA, 1, id="pending"
        ),
        pytest.param(
            "completed", "failure", MERGE_SHA, HEAD_SHA, MERGE_SHA, 1, id="failed"
        ),
        pytest.param(
            "completed", "success", MERGE_SHA, HEAD_SHA, MERGE_SHA, 0, id="success"
        ),
        pytest.param(
            "unavailable", None, MERGE_SHA, HEAD_SHA, MERGE_SHA, 1, id="unavailable"
        ),
        pytest.param(
            "completed", "success", OTHER_SHA, HEAD_SHA, MERGE_SHA, 1, id="wrong-run"
        ),
        pytest.param(
            "completed",
            "success",
            MERGE_SHA,
            HEAD_SHA,
            TEST_MERGE_SHA,
            0,
            id="different-test-and-final-merge-shas",
        ),
        pytest.param(
            "completed",
            "success",
            MERGE_SHA,
            OTHER_SHA,
            MERGE_SHA,
            1,
            id="changed-head",
        ),
        pytest.param(
            "completed", "success", MERGE_SHA, None, MERGE_SHA, 1, id="unmerged"
        ),
    ],
)
def test_merged_pr_hacs_failure_requires_successful_merge_run(
    tmp_path,
    monkeypatch,
    check_head,
    status,
    conclusion,
    run_sha,
    pr_head_sha,
    event_merge_sha,
    expected,
):
    """Only a completed, successful run for the merged commit settles the check."""
    gh = tmp_path / "gh"
    gh.write_text(
        r"""#!/bin/bash
set -eu
if [[ "$*" == "api $PR_URL --jq "* ]]; then
  response=$PR_RESPONSE
elif [[ "$*" == "api --method GET $HACS_RUNS_URL -f branch=main -f event=push "\
"-f head_sha=$EXPECTED_MERGE_SHA -f per_page=1 --jq "* ]]; then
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
    monkeypatch.setenv("HEAD_SHA", HEAD_SHA)
    monkeypatch.setenv("MERGE_SHA", event_merge_sha)
    monkeypatch.setenv("EXPECTED_MERGE_SHA", MERGE_SHA)
    monkeypatch.setenv(
        "PR_RESPONSE",
        json.dumps(
            {
                "merged": pr_head_sha is not None,
                "head": {"sha": pr_head_sha or HEAD_SHA},
                "merge_commit_sha": MERGE_SHA,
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
