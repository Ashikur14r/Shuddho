"""Branch selection and write boundaries for the trusted main workflow."""
from pathlib import Path
from subprocess import CalledProcessError
from unittest.mock import Mock

import pytest

from scripts import refresh_next_pr as refresh

BASE, HEAD = "a" * 40, "b" * 40
REPO = "rumman52/Shuddho"


def pr(number=1, **overrides):
    return {
        "number": number, "state": "open", "draft": False, "mergeable": True,
        "head": {"ref": f"fix/pr-{number}", "sha": HEAD, "repo": {"full_name": REPO}},
        "base": {"ref": "main", "sha": BASE, "repo": {"full_name": REPO}},
        **overrides,
    }


@pytest.fixture
def server(monkeypatch):
    records = {
        "pulls/1": pr(), "pulls/2": pr(2),
        "branches/main": {"name": "main", "protected": True, "commit": {"sha": BASE}},
        f"compare/{BASE}...{HEAD}?per_page=1": {"behind_by": 1},
    }
    for n in (1, 2):
        records[f"branches/fix%2Fpr-{n}"] = {
            "name": f"fix/pr-{n}", "protected": False, "commit": {"sha": HEAD},
        }

    def read(path, *args):
        if path.startswith("pulls?"):
            assert "base=main" in path and "state=open" in path
            assert "sort=created" in path and "direction=asc" in path
            assert args == ("--paginate", "--slurp")
            return [[pr()], [pr(2)]]
        return records[path]

    api = Mock(side_effect=read)
    update = Mock()
    monkeypatch.setattr(refresh, "get", api)
    monkeypatch.setattr(refresh, "update", update)
    monkeypatch.setattr(refresh.time, "sleep", lambda _: None)
    return records, update


def test_updates_only_first_clean_stale_head(server):
    _, update = server
    refresh.run(BASE)
    update.assert_called_once_with(1, HEAD)


def test_current_first_pr_holds_its_place_until_merged(server):
    records, update = server
    records[f"compare/{BASE}...{HEAD}?per_page=1"]["behind_by"] = 0
    refresh.run(BASE)
    update.assert_not_called()
    assert not any(c.args[0] == "pulls/2" for c in refresh.get.call_args_list)


@pytest.mark.parametrize("change", [
    {"draft": True}, {"state": "closed"}, {"mergeable": False},
    {"head": {**pr()["head"], "repo": {"full_name": "fork/Shuddho"}}},
    {"head": {**pr()["head"], "repo": None}},
    {"head": {**pr()["head"], "ref": "main"}},
    {"base": {**pr()["base"], "ref": "release"}},
])
def test_skips_ineligible_pr_and_moves_to_next_page(server, change):
    records, update = server
    records["pulls/1"].update(change)
    refresh.run(BASE)
    update.assert_called_once_with(2, HEAD)


def test_skips_protected_target(server):
    records, update = server
    records["branches/fix%2Fpr-1"]["protected"] = True
    refresh.run(BASE)
    update.assert_called_once_with(2, HEAD)


@pytest.mark.parametrize("where", ["main", "branch", "pull", "base"])
def test_race_stops_before_any_mutation(server, where):
    records, update = server
    {
        "main": records["branches/main"]["commit"],
        "branch": records["branches/fix%2Fpr-1"]["commit"],
        "pull": records["pulls/1"]["head"],
        "base": records["pulls/1"]["base"],
    }[where]["sha"] = "e" * 40
    refresh.run(BASE)
    update.assert_not_called()


def test_unknown_mergeability_is_bounded_and_never_treated_as_clean(server):
    records, update = server
    records["pulls/1"]["mergeable"] = None
    refresh.run(BASE)
    update.assert_not_called()
    assert 1 < sum(c.args[0] == "pulls/1" for c in refresh.get.call_args_list) <= 5


def test_update_failure_does_not_retry_or_touch_a_different_pr(server):
    _, update = server
    update.side_effect = CalledProcessError(1, "gh")
    with pytest.raises(CalledProcessError):
        refresh.run(BASE)
    update.assert_called_once_with(1, HEAD)


def test_write_uses_github_update_branch_with_head_guard(monkeypatch):
    command = Mock()
    monkeypatch.setattr(refresh.subprocess, "run", command)
    refresh.update(17, HEAD)
    command.assert_called_once()
    args = command.call_args.args[0]
    assert args[:2] == ["gh", "api"]
    assert "PUT" in args and f"repos/{REPO}/pulls/17/update-branch" in args
    assert f"expected_head_sha={HEAD}" in args
    assert command.call_args.kwargs["check"]


def test_trusted_workflow_and_progress_instructions():
    workflow = Path(".github/workflows/refresh-next-pr.yml").read_text()
    assert "github.ref == 'refs/heads/main'" in workflow
    assert "github.repository == 'rumman52/Shuddho'" in workflow
    assert "ref: ${{ github.sha }}" in workflow
    assert "persist-credentials: false" in workflow
    assert "cancel-in-progress: false" in workflow
    assert "pull_request_target" not in workflow and "secrets." not in workflow
    assert "python3 -I scripts/refresh_next_pr.py" in workflow
    for file in ("AGENTS.md", ".agents/skills/shuddho-engineering/SKILL.md",
                 "docs/coworker-roadmap/CHATBOT_WORKFLOW.md"):
        text = Path(file).read_text()
        assert "docs/coworker-roadmap/progress/" in text
        assert "Update PROGRESS.md" not in text


def test_no_pull_requests_never_writes(server):
    _, update = server
    refresh.get.side_effect = lambda *args: [[]]
    refresh.run(BASE)
    update.assert_not_called()


def test_invalid_comparison_never_writes(server):
    records, update = server
    records[f"compare/{BASE}...{HEAD}?per_page=1"]["behind_by"] = None
    refresh.run(BASE)
    update.assert_not_called()


def test_unprotected_main_never_writes(server):
    records, update = server
    records["branches/main"]["protected"] = False
    refresh.run(BASE)
    update.assert_not_called()
