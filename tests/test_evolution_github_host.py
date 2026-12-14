"""Real commit and SQL boundaries, controlled GitHub transport only."""
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha1
import json

import httpx
import pytest

pytest.importorskip("sqlalchemy")
from scripts.evolution_cycle import review_package
from scripts.evolution_pr_handoff import Review, candidate_sha256
from scripts.evolution_publication import EvolutionPublication
from services.coworker.errors import CoworkerError
from tests.test_evolution_cycle import git, prepared, sessions, trial_source
from tests.test_evolution_publication import NOW


class Repository:
    def __init__(self, prepared):
        repo, self.intake, result, report = prepared
        self.inputs = dict(repository=repo, report=report, owner="alice", experiment_id=result["experiment_id"],
                           candidate_id=result["candidate_id"], project_id="dev", proposer_id="generator")
        self.metadata = {"id": 1178653125, "full_name": "rumman52/Shuddho"}
        self.package = review_package(intake=self.intake, repository_id=self.metadata["id"], **self.inputs)
        self.c = self.package.candidate
        self.base_tree = git(repo, "rev-parse", self.c.base_sha + "^{tree}")
        self.review = Review("independent", candidate_sha256(self.c), "approve", NOW + timedelta(minutes=5))
        self.branch = None
        self.prs = []
        self.posts = []
        self.calls = []
        self.lose = set()
        self.fault = ""
        self.cancel = False

    def respond(self, request):
        assert request.url.host == "api.github.com"
        assert request.url.path.startswith("/repos/rumman52/Shuddho")
        assert "authorization" in request.headers
        path = request.url.path.removeprefix("/repos/rumman52/Shuddho")
        self.calls.append(path)
        if self.fault == "redirect":
            return httpx.Response(307, headers={"Location": "https://example.invalid/"})
        if request.method == "POST":
            payload = json.loads(request.content)
            self.posts.append(path)
            if path == "/git/trees":
                assert payload["base_tree"] == self.base_tree
                assert [row["path"] for row in payload["tree"]] == [change.path for change in self.c.changes]
                assert [row["content"].encode() for row in payload["tree"]] == [self.package.source, self.package.test]
                result = {"sha": "0" * 40 if self.fault == "tree" else self.package.tree_sha}
            elif path == "/git/commits":
                assert payload["parents"] == [self.c.base_sha] and payload["tree"] == self.package.tree_sha
                assert self.c.patch_sha256 in payload["message"]
                author = payload["author"]
                assert author == payload["committer"]
                stamp = int(datetime.fromisoformat(author["date"]).timestamp())
                identity = f'{author["name"]} <{author["email"]}> {stamp} +0000'
                data = (f'tree {payload["tree"]}\nparent {payload["parents"][0]}\nauthor {identity}\n'
                        f'committer {identity}\n\n{payload["message"]}').encode()
                oid = sha1(f"commit {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()
                assert oid == self.c.head_sha
                result = {"sha": "1" * 40 if self.fault == "commit" else oid}
            elif path == "/git/refs":
                assert self.branch is None and payload["ref"].startswith("refs/heads/evolution/review-")
                assert payload["sha"] == self.c.head_sha
                self.branch = payload["ref"].removeprefix("refs/heads/")
                result = {}
            elif path == "/pulls":
                assert payload["draft"] is True and payload["head"] == self.branch and payload["base"] == "main"
                assert self.c.patch_sha256 in payload["body"] and self.c.evaluation_sha256 in payload["body"]
                self.prs = [self.pr()]
                self.draft_body = payload["body"]
                result = self.prs[0]
            else:
                pytest.fail("Unexpected write")
            if path == "/git/commits":
                if self.fault == "new_pr":
                    self.prs = [dict(self.pr(), state="closed")]
                if self.fault == "transferred":
                    self.metadata = dict(self.metadata, id=1)
            if path in self.lose:
                if self.fault == "invisible":
                    self.prs = []
                    if path == "/git/refs":
                        self.branch = None
                raise httpx.ReadTimeout("lost response")
            return httpx.Response(201, json=result)
        assert request.method == "GET"
        if path == "":
            result = dict(self.metadata, id=1) if self.fault == "identity" else self.metadata
        elif path == "/git/ref/heads/main":
            sha = "0" * 40 if self.fault == "base" or self.fault == "late" and self.branch else self.c.base_sha
            result = {"ref": "refs/heads/main", "object": {"sha": sha, "type": "commit"}}
        elif path.startswith("/git/matching-refs/heads/evolution/review-"):
            sha = "0" * 40 if self.fault == "branch" else self.c.head_sha
            result = [{"ref": "refs/heads/" + self.branch, "object": {"sha": sha, "type": "commit"}}] if self.branch else []
        elif path == "/git/commits/" + self.c.base_sha:
            result = {"sha": self.c.base_sha, "tree": {"sha": self.base_tree}}
        elif path == "/git/commits/" + self.c.head_sha:
            result = {"sha": self.c.head_sha, "tree": {"sha": self.package.tree_sha},
                      "parents": [{"sha": self.c.base_sha}]}
            if self.fault == "parent":
                result["parents"].append({"sha": "e" * 40})
        elif path == "/pulls":
            assert request.url.params["state"] == "all" and request.url.params["head"].startswith("rumman52:evolution/")
            page, size = (int(request.url.params[key]) for key in ("page", "per_page"))
            result = self.prs[(page - 1) * size:page * size]
            if self.fault == "truncated":
                return httpx.Response(200, json=[], headers={"Link": '<https://example.invalid/>; rel="next"'})
            if self.fault == "unknown":
                return httpx.Response(503, text="private failure")
            if self.fault == "cancel":
                self.intake.cancel("alice", self.c.experiment_id)
        else:
            pytest.fail("Unexpected read")
        return httpx.Response(200, json=result)

    def pr(self):
        return {"number": 1234, "state": "open", "draft": True, "merged_at": None,
                "head": {"repo": self.metadata, "sha": self.c.head_sha, "ref": self.branch},
                "base": {"repo": self.metadata, "sha": self.c.base_sha, "ref": "main"}}

    def run(self, **overrides):
        from scripts.evolution_github_host import publish_review
        args = dict(**self.inputs, review=self.review, authorized=lambda h: True,
                    publication=EvolutionPublication(self.intake.sessions, enabled=True),
                    clock=lambda: NOW, transport=httpx.MockTransport(self.respond),
                    credential=lambda: "fixture-only")
        args.update(overrides)
        return publish_review(**args)


def test_end_to_end_exact_branch_draft_reconciliation_and_replay(prepared):
    host = Repository(prepared)
    host.lose = {"/git/refs", "/pulls"}
    assert host.run().pull_request_number == host.run().pull_request_number == 1234
    assert host.posts == ["/git/trees", "/git/commits", "/git/refs", "/pulls"]
    assert host.intake.get("alice", host.c.experiment_id)["state"] == "pr_opened"


@pytest.mark.parametrize("fault", ["identity", "base", "redirect", "unknown", "cancel", "tree",
                                   "commit", "branch", "parent", "late"])
def test_failed_preflight_and_drift_never_create_a_pr(prepared, fault):
    host = Repository(prepared)
    host.fault = fault
    with pytest.raises((ValueError, CoworkerError)) as err:
        host.run()
    assert "/pulls" not in host.posts
    if fault in {"identity", "base", "redirect", "unknown", "cancel"}:
        assert not host.posts
    assert "private failure" not in str(err.value) and "fixture-only" not in str(err.value)


def test_no_network_on_disabled_revoked_expired_or_unreviewed_input(prepared):
    host = Repository(prepared)
    for change in [dict(publication=EvolutionPublication(host.intake.sessions)), dict(authorized=lambda h: False),
                   dict(review=replace(host.review, reviewer_id="Generator")),
                   dict(review=replace(host.review, candidate_sha256="c" * 64)),
                   dict(clock=lambda: host.review.expires_at), dict(credential=lambda: "")]:
        with pytest.raises((ValueError, CoworkerError)):
            host.run(**change)
    assert not host.calls


@pytest.mark.parametrize("path", ["/git/refs", "/pulls"])
def test_uncertain_submission_with_no_visible_result_never_blindly_repeats(prepared, path):
    host = Repository(prepared)
    host.lose = {path}
    host.fault = "invisible"
    for _ in range(2):
        assert host.run().status == "reconcile_required"
    assert host.posts.count(path) == 1
    assert host.posts.count("/git/trees") == host.posts.count("/git/commits") == 1


def test_foreign_or_closed_pr_inventory_cannot_be_reused(prepared):
    host = Repository(prepared)
    assert host.run().status == "published"
    for row in [dict(host.pr(), state="closed"), dict(host.pr(), merged_at="2026-12-13"),
                dict(host.pr(), draft=False), dict(host.pr(), merged=True),
                dict(host.pr(), base={**host.pr()["base"], "sha": "d" * 40}),
                dict(host.pr(), head={**host.pr()["head"], "sha": "b" * 40})]:
        host.prs = [row]
        with pytest.raises(ValueError):
            host.run()
    assert host.posts.count("/pulls") == 1


def test_lease_expiry_during_credential_refresh_prevents_dispatch(prepared):
    host = Repository(prepared)
    now = NOW

    def credential():
        nonlocal now
        exp = host.intake.get("alice", host.c.experiment_id)
        item = next(i for i in exp["candidates"] if i["id"] == host.c.candidate_id)
        if item.get("publication", {}).get("submitted_at"):
            now = NOW + timedelta(seconds=20)
        return "fixture-only"

    claim = host.run(credential=credential, clock=lambda: now,
                     publication=EvolutionPublication(host.intake.sessions, enabled=True, lease_seconds=15))
    assert claim.status == "reconcile_required"
    assert "/pulls" not in host.posts


def test_changed_approval_after_uncertain_branch_is_rejected(prepared):
    host = Repository(prepared)
    host.lose = {"/git/refs"}
    host.fault = "invisible"
    assert host.run().status == "reconcile_required"
    host.branch = next(path.split("/heads/")[1] for path in host.calls if "/matching-refs/" in path)
    with pytest.raises(ValueError):
        host.run(review=replace(host.review, reviewer_id="different"))
    assert "/pulls" not in host.posts

def test_all_pages_must_agree_on_one_draft(prepared, monkeypatch):
    from scripts import evolution_github_host
    host = Repository(prepared)
    assert host.run().status == "published"
    monkeypatch.setattr(evolution_github_host, "PAGE_SIZE", 1)
    assert host.run().pull_request_number == 1234
    host.prs.append(dict(host.pr(), number=1235, state="closed"))
    with pytest.raises(ValueError):
        host.run()
    assert host.posts.count("/pulls") == 1


@pytest.mark.parametrize("fault", ["new_pr", "transferred", "truncated"])
def test_incomplete_or_changed_inventory_blocks_branch_creation(prepared, fault):
    host = Repository(prepared)
    host.fault = fault
    with pytest.raises(ValueError):
        host.run()
    assert "/git/refs" not in host.posts and "/pulls" not in host.posts
    if fault == "truncated":
        assert not host.posts


def test_credential_refresh_cannot_leak_broker_failures_or_outlive_review(prepared):
    host = Repository(prepared)

    def issue():
        raise RuntimeError("broker details")

    def revoke():
        host.intake.cancel("alice", host.c.experiment_id)
        return "fixture-only"

    for callback in (issue, revoke):
        with pytest.raises(ValueError) as exc:
            host.run(credential=callback)
        assert "broker details" not in str(exc.value)
        assert not host.calls


def test_draft_distinguishes_observed_isolated_runs_and_pending_ci(prepared):
    host = Repository(prepared)
    assert host.run().status == "published"
    assert "3 → 1 → 0" in host.draft_body
    assert "python -m pytest -q " + host.c.changes[1].path in host.draft_body
    assert "pending" in host.draft_body and "0 skipped" in host.draft_body


def test_another_authorized_publisher_wins_during_staging(prepared):
    host = Repository(prepared)
    original = host.respond

    def concurrent(request):
        response = original(request)
        if request.method == "POST" and request.url.path.endswith("/git/commits"):
            assert host.run().status == "published"
        return response

    result = host.run(transport=httpx.MockTransport(concurrent))
    assert result.status == "reconcile_required"
    assert host.run().pull_request_number == 1234
    assert host.posts.count("/git/refs") == host.posts.count("/pulls") == 1
