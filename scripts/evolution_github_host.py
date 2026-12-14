"""Opt-in GitHub host for reviewed Fly trials, separate from the read-only Fly App.

Only an authenticated operator may supply the review, scoped installation
credential and revocable authorization callback. No worker gets this client.
There is no merge, update-ref, workflow dispatch, or deployment operation.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import httpx

from scripts.evolution_cycle import Package, review_package
from scripts.evolution_draft_delivery import Snapshot, _binding, deliver
from scripts.evolution_pr_handoff import Handoff, PullRequest, Review, _require, _sha, prepare_handoff
from scripts.evolution_publication import EvolutionPublication, PublicationClaim
from scripts.fly_stdio_profile import strict_json
from scripts.independent_review_gate import MAX_PAGES, PAGE_SIZE
from services.coworker.evolution_intake import _seal
from services.coworker.models import utcnow


REPOSITORY = "rumman52/Shuddho"
REPOSITORY_ID = 1178653125
_ROOT = "https://api.github.com/repos/" + REPOSITORY


def _repository(value):
    _require(type(value) is dict and type(value.get("id")) is int and value["id"] == REPOSITORY_ID
             and value.get("full_name") == REPOSITORY, "Repository identity changed.")


def _pr(row: dict, base_sha: str) -> PullRequest:
    _require(type(row) is dict and type(row.get("base")) is dict and type(row.get("head")) is dict
             and "merged_at" in row and type(row.get("draft")) is bool,
             "Incomplete GitHub pull request evidence.")
    base, head = row["base"], row["head"]
    _require(base.get("sha") == base_sha and row.get("merged", False) is False,
             "PR base changed or merge state is inconsistent.")
    _repository(base.get("repo"))
    _repository(head.get("repo"))
    return PullRequest(row.get("number"), base["repo"]["id"], head["repo"]["id"], base.get("ref"),
                       head.get("ref"), head.get("sha"), row.get("state"), row["draft"],
                       row["merged_at"] is not None)


def _reserve_branch(publication, handoff, digest):
    """Persist the one permitted ref attempt before sending, even on host loss."""
    c, intake = handoff.candidate, publication.intake
    with intake._write() as db:
        row = intake._row(db, c.owner_id, c.experiment_id, lock=True)
        intake._active(row)
        _require(row.selected_id == c.candidate_id and row.state == "review_pending",
                 "Review is no longer eligible for branch creation.")
        candidate = next(item for item in row.candidates if item["id"] == c.candidate_id)
        if "branch_attempt" in candidate:
            _require(candidate["branch_attempt"] == digest, "Branch approval changed.")
            return False
        row.candidates = [{**item, "branch_attempt": digest} if item["id"] == c.candidate_id else item
                          for item in row.candidates]
        _seal(row)
        return True


class _GitHub:
    def __init__(self, client, handoff, package, credential, active):
        self.client, self.handoff, self.package = client, handoff, package
        self.credential, self.active = credential, active

    def request(self, path, *, body=None, params=None):
        method = "GET" if body is None else "POST"
        _require(self.active() is True, "Review or publication no longer active.")
        try:
            token = self.credential()
        except Exception:
            raise ValueError("GitHub credential unavailable.") from None
        _require(type(token) is str and token.isascii() and token.isprintable() and bool(token.strip()),
                 "A separate GitHub installation credential is required.")
        headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2026-03-10"}
        _require(self.active(path if body is not None else None) is True, "Publication authorization changed.")
        try:
            with self.client.stream(method, _ROOT + path, headers=headers, params=params, json=body) as response:
                _require(response.status_code == (200 if body is None else 201), "GitHub request refused.")
                data = bytearray()
                for block in response.iter_bytes(chunk_size=65536):
                    _require(len(data) + len(block) <= 4194304, "GitHub response too large.")
                    data.extend(block)
                result = strict_json(bytes(data))
                if "next" in response.links:
                    _require(method == "GET" and path == "/pulls" and type(result) is list
                             and len(result) == PAGE_SIZE, "Incomplete GitHub inventory.")
                return result
        except (httpx.HTTPError, ValueError, UnicodeError):
            raise ValueError("GitHub evidence unavailable or incomplete.") from None

    def main(self):
        value = self.request("/git/ref/heads/main")
        _require(type(value) is dict and value.get("ref") == "refs/heads/main"
                 and type(value.get("object")) is dict and value["object"].get("type") == "commit"
                 and value["object"].get("sha") == self.handoff.candidate.base_sha,
                 "The approved main revision changed.")

    def branch(self):
        name = "heads/" + self.handoff.branch
        refs = self.request("/git/matching-refs/" + name)
        _require(type(refs) is list and len(refs) <= 1, "Ambiguous branch inventory.")
        if not refs:
            return None
        ref = refs[0]
        _require(type(ref) is dict and ref.get("ref") == "refs/" + name
                 and type(ref.get("object")) is dict and ref["object"].get("type") == "commit"
                 and ref["object"].get("sha") == self.handoff.candidate.head_sha, "Branch changed.")
        return ref["object"]["sha"]

    def pulls(self):
        found = []
        for page in range(1, MAX_PAGES + 1):
            rows = self.request("/pulls", params={"state": "all", "head": "rumman52:" + self.handoff.branch,
                                                   "per_page": PAGE_SIZE, "page": page})
            _require(type(rows) is list and len(rows) <= PAGE_SIZE, "Incomplete PR listing.")
            found.extend(_pr(row, self.handoff.candidate.base_sha) for row in rows)
            if len(rows) < PAGE_SIZE:
                return tuple(found)
        raise ValueError("PR history exceeds the bounded read limit.")

    def snapshot(self) -> Snapshot:
        c = self.handoff.candidate
        _repository(self.request(""))
        _require(self.branch() == c.head_sha, "The approved branch is unavailable.")
        commit = self.request("/git/commits/" + c.head_sha)
        _require(type(commit) is dict and commit.get("sha") == c.head_sha
                 and type(commit.get("tree")) is dict and commit["tree"].get("sha") == self.package.tree_sha
                 and type(commit.get("parents")) is list and len(commit["parents"]) == 1
                 and type(commit["parents"][0]) is dict and commit["parents"][0].get("sha") == c.base_sha,
                 "The remote tree or parent differs from the verified local Git inventory.")
        inventory = self.pulls()
        self.main()
        _require(self.branch() == c.head_sha, "Branch moved during readback.")
        return Snapshot(REPOSITORY, REPOSITORY_ID, c.base_sha, c.head_sha, c.base_sha, c.changes, inventory)

    def stage_objects(self):
        """Only content-addressed objects, no ref update, arbitrary paths or modes."""
        c = self.handoff.candidate
        base = self.request("/git/commits/" + c.base_sha)
        _require(type(base) is dict and base.get("sha") == c.base_sha and type(base.get("tree")) is dict
                 and _sha(base["tree"].get("sha"), 40), "Invalid base tree.")
        files = [{"type": "blob", "path": change.path, "mode": "100644", "content": content.decode("utf-8")}
                 for change, content in zip(c.changes, (self.package.source, self.package.test), strict=True)]
        tree = self.request("/git/trees", body={"base_tree": base["tree"]["sha"], "tree": files})
        _require(type(tree) is dict and tree.get("sha") == self.package.tree_sha, "Tree mismatch.")
        identity = {"name": "Evolution Development", "email": "evolution@example.invalid",
                    "date": datetime.fromtimestamp(self.package.timestamp, timezone.utc).isoformat()}
        commit = self.request("/git/commits", body={
            "tree": self.package.tree_sha, "parents": [c.base_sha], "author": identity, "committer": identity,
            "message": "Evolution development trial " + c.patch_sha256 + "\n"})
        _require(type(commit) is dict and commit.get("sha") == c.head_sha, "Commit mismatch.")

    def open_draft(self, handoff):
        _require(handoff == self.handoff, "Handoff changed.")
        snapshot = self.snapshot()
        _require(not snapshot.pull_requests, "A matching pull request already exists.")
        c = handoff.candidate
        counts = " → ".join(map(str, self.package.failure_counts))
        body = (f"Reviewed development repair against `{c.base_sha}` at `{c.head_sha}`.\n\n"
                f"Patch SHA-256 `{c.patch_sha256}`\n\nEvaluation SHA-256 `{c.evaluation_sha256}`\n\n"
                f"Changed `{c.changes[0].path}` and added `{c.changes[1].path}`.\n\n"
                f"Isolated Fly failures across baseline and two attempts were {counts}. "
                "The final run of the five pinned cases had 5 passed, 0 failed and 0 skipped. "
                "The evaluator checked the source, isolation and cleanup receipts outside the worker.\n\n"
                f"Repository CI is pending. Run `python -m pytest -q {c.changes[1].path}` on this commit. "
                "Independent release review remains required. "
                "No automatic merge or activation. Revert the two-file patch for rollback.")
        self.request("/pulls", body={"base": "main", "head": handoff.branch, "draft": True,
                                     "title": "Evolution development repair " + c.patch_sha256[:12], "body": body})


def publish_review(*, publication: EvolutionPublication, repository: Path, report: dict, owner: str,
                   experiment_id: str, candidate_id: str, project_id: str, proposer_id: str, review: Review,
                   authorized: Callable[[Handoff], bool], credential: Callable[[], str],
                   clock: Callable[[], datetime] = utcnow, transport: httpx.BaseTransport | None = None
                   ) -> PublicationClaim:
    """Rebuild the independently reviewed proposal, publish once, and reconcile."""
    publication._enabled()
    package: Package = review_package(repository=repository, report=report, intake=publication.intake, owner=owner,
                                      experiment_id=experiment_id, candidate_id=candidate_id, project_id=project_id,
                                      repository_id=REPOSITORY_ID, proposer_id=proposer_id)
    c = package.candidate
    paths = tuple(file.path for file in c.changes)
    handoff = prepare_handoff(c, review, permitted_paths=paths, observed_changes=c.changes,
                              observed_parent_sha=c.base_sha, now=clock())
    _require(review.reviewer_id.casefold() != proposer_id.casefold(), "An independent reviewer is required.")
    digest = _binding(handoff, REPOSITORY, paths).digest()

    def current():
        exp = publication.intake.get(owner, experiment_id)
        item = next((i for i in exp["candidates"] if i["id"] == candidate_id), None)
        _require(item is not None and item["state"] == exp["state"]
                 and item["state"] in {"review_pending", "pr_ready", "pr_opened"}
                 and item["patch_sha256"] == c.patch_sha256
                 and item.get("branch_attempt", digest) == digest, "Candidate or approval changed.")
        return item

    def active(write_path=None):
        if authorized(handoff) is not True:
            return False
        item = current()
        now = clock()
        if now >= review.expires_at:
            return False
        if write_path == "/pulls":
            state = item.get("publication", {})
            return (item["state"] == "pr_ready" and state.get("status") == "reconcile_required"
                    and state.get("binding_sha256") == digest and "submission_deadline" in state
                    and now < datetime.fromisoformat(state["submission_deadline"]))
        return write_path is None or item["state"] == "review_pending"

    with httpx.Client(timeout=15, trust_env=False, follow_redirects=False, transport=transport) as client:
        api = _GitHub(client, handoff, package, credential, active)
        _repository(api.request(""))
        api.main()
        if api.branch() is None:
            _require(not api.pulls(), "Existing PR without a branch requires reconciliation.")
            item = current()
            if "branch_attempt" in item or item["state"] != "review_pending":
                return PublicationClaim("reconcile_required")
            api.stage_objects()
            _repository(api.request(""))
            inventory, branch = api.pulls(), api.branch()
            api.main()
            # A concurrent host may have reserved this exact binding during
            # staging. Leave reconciliation to that host or a fresh read.
            if "branch_attempt" in current():
                return PublicationClaim("reconcile_required")
            _require(not inventory and branch is None, "Branch or PR appeared during staging.")
            if not _reserve_branch(publication, handoff, digest):
                return PublicationClaim("reconcile_required")
            try:
                api.request("/git/refs", body={"ref": "refs/heads/" + handoff.branch, "sha": c.head_sha})
            except ValueError:
                # The ref may exist despite a lost reply. Never reissue a ref write.
                if api.branch() is None:
                    return PublicationClaim("reconcile_required")
        return deliver(publication=publication, handoff=handoff, repository=REPOSITORY, permitted_paths=paths,
                       read=api.snapshot, create_draft=api.open_draft, authorized=authorized, clock=clock)
