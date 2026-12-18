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


@pytest.fixture
def workflow_steps():
    """Read the testable steps from the actual workflow."""
    workflow = yaml.safe_load(WORKFLOW.read_text())
    steps = workflow["jobs"]["validate"]["steps"]
    return {step["id"]: step for step in steps if "id" in step}


@pytest.fixture
def run_step(tmp_path, monkeypatch, workflow_steps):
    """Run a workflow script with a simulated branch lookup."""
    curl = tmp_path / "curl"
    curl.write_text(
        "#!/bin/bash\n"
        '[[ "$BRANCH_RESPONSE" != unavailable ]] || exit 28\n'
        'printf "%s" "$BRANCH_RESPONSE"\n'
    )
    curl.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.invalid")
    monkeypatch.setenv("HEAD_REPO", "example/example")
    monkeypatch.setenv("HEAD_REF", "feature/test")
    monkeypatch.setenv("GH_TOKEN", "test")
    output = tmp_path / "output"
    output.touch()
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    def run(step_id, status, message):
        body = json.dumps({"message": message})
        response = "unavailable" if status is None else f"{body}\n{status}"
        monkeypatch.setenv("BRANCH_RESPONSE", response)
        output.write_text("")
        result = subprocess.run(
            ["bash", "-eu", "-o", "pipefail", "-c", workflow_steps[step_id]["run"]],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        return result, output.read_text()

    return run


@pytest.mark.skipif(shutil.which("jq") is None, reason="workflow uses jq")
@pytest.mark.parametrize(
    ("status", "message", "expected", "expected_output"),
    [
        (200, "OK", 0, ""),
        (404, "Branch not found", 0, "deleted=true\n"),
        (404, "Not Found", 1, ""),
        (403, "Forbidden", 1, ""),
    ],
)
def test_branch_lookup_preserves_hacs_validation(
    run_step, status, message, expected, expected_output
):
    result, output = run_step("head", status, message)
    assert result.returncode == expected
    assert output == expected_output


def test_hacs_fallback_is_wired_to_pull_request_failures(workflow_steps):
    hacs = workflow_steps["hacs"]
    fallback = workflow_steps["confirm_main"]
    assert hacs["uses"] == "hacs/action@main"
    assert hacs["if"] == "steps.head.outputs.deleted != 'true'"
    assert hacs["continue-on-error"] == "${{ github.event_name == 'pull_request' }}"
    step_ids = list(workflow_steps)
    assert step_ids.index("hacs") < step_ids.index("confirm_main")
    assert fallback["if"] == (
        "github.event_name == 'pull_request' && "
        "(steps.head.outputs.deleted == 'true' || steps.hacs.outcome == 'failure')"
    )
    assert fallback["env"]["HEAD_DELETED"] == "${{ steps.head.outputs.deleted }}"
    assert "continue-on-error" not in fallback


@pytest.fixture
def mock_main_run(tmp_path, monkeypatch):
    """Mock the pull request and the queried workflow runs."""
    gh = tmp_path / "gh"
    gh.write_text(
        r"""#!/bin/bash
set -eu
if [[ "$*" == "api $PR_URL --jq "* ]]; then
  response=$PR_RESPONSE
elif [[ "$*" == "api --method GET $HACS_RUNS_URL -f branch=main -f event=push "\
"-f head_sha=$MERGE_SHA -f per_page=1 --jq "* ]]; then
  calls=$(( $(cat "$HACS_CALLS") + 1 ))
  echo "$calls" > "$HACS_CALLS"
  [[ "$HACS_RESPONSE" != unavailable ]] || exit 1
  response=$HACS_RESPONSE
  (( calls > HACS_PENDING_CALLS )) || response=$HACS_PENDING_RESPONSE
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
    monkeypatch.setenv("HEAD_SHA", HEAD_SHA)
    monkeypatch.setenv("MAIN_RUN_ATTEMPTS", "3")
    monkeypatch.setenv("MAIN_RUN_INTERVAL_SECONDS", "0")
    calls = tmp_path / "hacs-calls"
    monkeypatch.setenv("HACS_CALLS", str(calls))

    def run_response(status, conclusion, run_sha):
        run = {
            "head_sha": run_sha,
            "head_branch": "main",
            "event": "push",
            "status": status,
            "conclusion": conclusion,
        }
        if status == "unavailable":
            return "unavailable"
        runs = [] if status == "missing" else [run]
        return json.dumps({"workflow_runs": runs})

    def mock(
        status="completed",
        conclusion="success",
        run_sha=MERGE_SHA,
        pr_sha=MERGE_SHA,
        pr_head=HEAD_SHA,
        pending_calls=0,
    ):
        calls.write_text("0")
        # The run query must use the pull request's final merge commit.
        monkeypatch.setenv("MERGE_SHA", pr_sha or MERGE_SHA)
        monkeypatch.setenv(
            "PR_RESPONSE",
            json.dumps(
                {
                    "merged": pr_sha is not None,
                    "head": {"sha": pr_head},
                    "merge_commit_sha": pr_sha,
                }
            ),
        )
        monkeypatch.setenv("HACS_RESPONSE", run_response(status, conclusion, run_sha))
        monkeypatch.setenv("HACS_PENDING_CALLS", str(pending_calls))
        monkeypatch.setenv(
            "HACS_PENDING_RESPONSE", run_response("in_progress", None, MERGE_SHA)
        )
        return lambda: int(calls.read_text())

    return mock


@pytest.mark.skipif(shutil.which("jq") is None, reason="workflow uses jq")
@pytest.mark.parametrize(
    "already_deleted", [False, True], ids=["action-failed", "precheck"]
)
@pytest.mark.parametrize(
    ("status", "conclusion", "run_sha", "pr_sha", "expected"),
    [
        pytest.param("missing", None, MERGE_SHA, MERGE_SHA, 1, id="missing"),
        pytest.param("in_progress", None, MERGE_SHA, MERGE_SHA, 1, id="pending"),
        pytest.param("completed", "failure", MERGE_SHA, MERGE_SHA, 1, id="failed"),
        pytest.param("completed", "success", MERGE_SHA, MERGE_SHA, 0, id="success"),
        pytest.param("unavailable", None, MERGE_SHA, MERGE_SHA, 1, id="unavailable"),
        pytest.param("completed", "success", OTHER_SHA, MERGE_SHA, 1, id="wrong-run"),
        pytest.param(
            "completed", "success", OTHER_SHA, OTHER_SHA, 0, id="final-merge-sha"
        ),
        pytest.param("completed", "success", MERGE_SHA, None, 1, id="unmerged"),
    ],
)
def test_merged_pr_hacs_failure_requires_successful_merge_run(
    monkeypatch,
    run_step,
    mock_main_run,
    already_deleted,
    status,
    conclusion,
    run_sha,
    pr_sha,
    expected,
):
    """Only a completed, successful run for the merged commit settles the check."""
    mock_main_run(status, conclusion, run_sha, pr_sha)
    head_status = 404 if already_deleted else 200
    precheck, output = run_step("head", head_status, "Branch not found")
    assert precheck.returncode == 0
    assert output == ("deleted=true\n" if already_deleted else "")
    monkeypatch.setenv("HEAD_DELETED", "true" if output else "")

    # If the branch initially existed, simulate the fallback after HACS failed.
    # If it was already deleted, the fallback should use the precheck's proof.
    retry_status = None if already_deleted else 404
    result, _ = run_step("confirm_main", retry_status, "Branch not found")
    assert result.returncode == expected, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("jq") is None, reason="workflow uses jq")
@pytest.mark.parametrize(
    ("status", "message"), [(200, "OK"), (404, "Not Found"), (None, "")]
)
def test_hacs_failure_requires_confirmed_branch_deletion(
    monkeypatch, run_step, mock_main_run, status, message
):
    mock_main_run()
    precheck, output = run_step("head", 200, "OK")
    assert precheck.returncode == 0
    assert output == ""
    monkeypatch.setenv("HEAD_DELETED", "")

    result, _ = run_step("confirm_main", status, message)
    assert result.returncode != 0
    assert "::notice::" not in result.stdout


@pytest.mark.skipif(shutil.which("jq") is None, reason="workflow uses jq")
def test_fallback_rejects_a_merged_pr_whose_head_moved(
    monkeypatch, run_step, mock_main_run
):
    """An event for an older head cannot borrow a later head's main run."""
    hacs_calls = mock_main_run(pr_head=OTHER_SHA)
    monkeypatch.setenv("HEAD_DELETED", "true")
    result, _ = run_step("confirm_main", None, "")
    assert result.returncode == 1
    assert "could not be confirmed" in result.stdout
    assert hacs_calls() == 0


@pytest.mark.skipif(shutil.which("jq") is None, reason="workflow uses jq")
@pytest.mark.parametrize(
    ("pending_calls", "conclusion", "expected", "expected_calls"),
    [
        pytest.param(2, "success", 0, 3, id="finishes-within-budget"),
        pytest.param(3, "success", 1, 3, id="still-running-after-budget"),
        pytest.param(0, "failure", 1, 1, id="completed-failure-is-final"),
    ],
)
def test_fallback_waits_a_bounded_time_for_the_main_run(
    monkeypatch,
    run_step,
    mock_main_run,
    pending_calls,
    conclusion,
    expected,
    expected_calls,
):
    hacs_calls = mock_main_run(conclusion=conclusion, pending_calls=pending_calls)
    monkeypatch.setenv("HEAD_DELETED", "true")
    result, _ = run_step("confirm_main", None, "")
    assert result.returncode == expected, result.stdout + result.stderr
    assert hacs_calls() == expected_calls
