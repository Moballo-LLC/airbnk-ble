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


def hacs_run(**overrides):
    """Build a simulated main push HACS run."""
    return {
        "head_sha": MERGE_SHA,
        "head_branch": "main",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        **overrides,
    }


@pytest.mark.skipif(shutil.which("jq") is None, reason="mock gh uses jq")
@pytest.mark.parametrize(
    ("responses", "pr_sha", "expected", "attempts"),
    [
        pytest.param(
            [None, hacs_run(status="in_progress", conclusion=None), hacs_run()],
            MERGE_SHA,
            0,
            3,
            id="delayed-listing-and-completion",
        ),
        pytest.param([hacs_run()], MERGE_SHA, 0, 1, id="success"),
        pytest.param([None], MERGE_SHA, 1, 13, id="missing-timeout"),
        pytest.param(
            [hacs_run(status="in_progress")], MERGE_SHA, 1, 13, id="pending-timeout"
        ),
        pytest.param([hacs_run(conclusion="failure")], MERGE_SHA, 1, 13, id="failed"),
        pytest.param(["unavailable"], MERGE_SHA, 1, 13, id="unavailable"),
        pytest.param([hacs_run(head_sha=OTHER_SHA)], MERGE_SHA, 1, 13, id="wrong-run"),
        pytest.param(
            [hacs_run(head_branch="other")], MERGE_SHA, 1, 13, id="wrong-branch"
        ),
        pytest.param(
            [hacs_run(event="pull_request")], MERGE_SHA, 1, 13, id="wrong-event"
        ),
        pytest.param([hacs_run()], OTHER_SHA, 1, 0, id="stale-event"),
        pytest.param([hacs_run()], None, 1, 0, id="unmerged"),
    ],
)
def test_merged_pr_hacs_failure_requires_successful_merge_run(
    tmp_path, monkeypatch, check_head, responses, pr_sha, expected, attempts
):
    """Poll within the retry limit and require a successful exact merge run."""
    requests = tmp_path / "requests"
    requests.touch()
    monkeypatch.setenv("HACS_REQUESTS", str(requests))
    pauses = tmp_path / "pauses"
    pauses.touch()
    monkeypatch.setenv("HACS_PAUSES", str(pauses))
    sleep = tmp_path / "sleep"
    sleep.write_text('#!/bin/bash\nprintf "%s\\n" "$1" >> "$HACS_PAUSES"\n')
    sleep.chmod(0o755)
    gh = tmp_path / "gh"
    gh.write_text(
        r"""#!/bin/bash
set -eu
if [[ "$*" == "api $PR_URL --jq "* ]]; then
  response=$PR_RESPONSE
elif [[ "$*" == "api --method GET $HACS_RUNS_URL -f branch=main -f event=push "\
"-f head_sha=$MERGE_SHA -f per_page=1 --jq "* ]]; then
  index=$(wc -l < "$HACS_REQUESTS")
  printf 'request\n' >> "$HACS_REQUESTS"
  response=$(jq -c --argjson index "$((index))" '.[$index] // .[-1]' \
    <<< "$HACS_RESPONSES")
  [[ "$response" != '"unavailable"' ]] || exit 1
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
    monkeypatch.setenv("MERGE_SHA", MERGE_SHA)
    monkeypatch.setenv(
        "PR_RESPONSE",
        json.dumps({"merged": pr_sha is not None, "merge_commit_sha": pr_sha}),
    )
    monkeypatch.setenv(
        "HACS_RESPONSES",
        json.dumps(
            [
                run
                if run == "unavailable"
                else {"workflow_runs": [] if run is None else [run]}
                for run in responses
            ]
        ),
    )

    assert check_head(404, "Branch not found") == (
        expected,
        "deleted=true\n" if expected == 0 else "",
    )
    assert requests.read_text().splitlines() == ["request"] * attempts
    assert pauses.read_text().splitlines() == ["5"] * max(attempts - 1, 0)
