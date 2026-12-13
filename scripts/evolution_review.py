"""Import approved CI receipts and materialize a local-only review branch.

Trusted operator API for an operator-owned development clone and database.
The operator authenticates CI custody and approval before calling. No model,
candidate code execution, network operations, GitHub token or release grants.
"""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path
import re
import subprocess
import tempfile
from uuid import UUID, uuid5

from services.coworker.errors import CoworkerError
from scripts.evolution_fly_trial import verified_proposal
from scripts.evolution_repair import TARGETS
from scripts.fly_stdio_profile import canonical_bytes, strict_json


def _git(repo: Path, *args: str, data: bytes = b"", timestamp: int | None = None) -> bytes:
    # Only local, pre-fetched objects. No inherited credential or Git environment.
    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
           "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_NO_REPLACE_OBJECTS": "1"}
    if timestamp is not None:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"@{timestamp} +0000"
        env["GIT_AUTHOR_NAME"] = env["GIT_COMMITTER_NAME"] = "Evolution Development"
        env["GIT_AUTHOR_EMAIL"] = env["GIT_COMMITTER_EMAIL"] = "evolution@example.invalid"
    result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                             "-c", "user.name=Evolution Development", "-c", "user.email=evolution@example.invalid",
                             *args], cwd=repo, env=env, input=data, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=30, check=True)
    return result.stdout


def observation(repository: Path, revision: str, report: dict) -> dict:
    """Bind the exact caller-approved commit, file and full trial before admission."""
    case = report["case"]
    if case not in TARGETS or not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Expected a pinned development revision and target.")
    target = TARGETS[case]
    if _git(repository, "cat-file", "-t", revision) != b"commit\n":
        raise ValueError("Expected a commit.")
    entry = _git(repository, "ls-tree", revision, "--", target.path, target.test_path)
    if (not entry.startswith(b"100644 blob ") or len(entry.splitlines()) != 1
            or not entry.endswith(b"\t" + target.path.encode() + b"\n")):
        raise ValueError("Require one original regular file and an unused regression path.")
    blob = entry.split()[2].decode()
    if int(_git(repository, "cat-file", "-s", blob)) > 65536:
        raise ValueError("Source exceeds the development limit.")
    original = _git(repository, "cat-file", "blob", blob)
    verified_proposal(case, original, report)
    return {"case_id": case, "source": "development_test", "source_revision": revision,
            "source_blob_sha": blob, "observation_sha256": sha256(canonical_bytes(report)).hexdigest()}


def _materialize(repository, revision, target, proposal, branch, check):
    """Install an exact two-file tree once. No checkout of the rest of the repository."""
    ref = "refs/heads/" + branch
    with tempfile.TemporaryDirectory(prefix="evolution-review-") as tmp:
        workspace = Path(tmp) / "work"
        _git(repository, "worktree", "add", "--quiet", "--detach", "--no-checkout", str(workspace), revision)
        try:
            _git(workspace, "read-tree", revision)
            _git(workspace, "apply", "--cached", "--whitespace=error", data=proposal.patch)
            paths = _git(workspace, "diff", "--cached", "--no-renames", "--name-only", revision).decode().splitlines()
            if sorted(paths) != sorted([target.path, target.test_path]):
                raise ValueError("Unexpected patch inventory.")
            for path, content in ((target.path, proposal.source), (target.test_path, proposal.test)):
                if _git(workspace, "cat-file", "blob", ":" + path) != content:
                    raise ValueError("Generated file differs from reviewed bytes.")
            # Untouched entries may reference intentionally absent blobs in a partial
            # clone. Both changed files were read back above. Compare the resulting
            # tree without fetching any unrelated content or running rename detection.
            tree = _git(workspace, "write-tree", "--missing-ok").decode().strip()
            actual = _git(workspace, "diff-tree", "-r", "--no-renames", "--name-only", revision, tree)
            if sorted(actual.decode().splitlines()) != sorted(paths):
                raise ValueError("Final tree differs from the reviewed inventory.")
        finally:
            _git(repository, "worktree", "remove", "--force", str(workspace))
    check()
    # Recompute the same object on restart, including metadata, even after a lost ref.
    epoch = int(_git(repository, "show", "-s", "--format=%ct", revision))
    commit = _git(repository, "commit-tree", tree, "-p", revision, "-m",
                  "Evolution development trial " + proposal.patch_sha256, timestamp=epoch + 1).decode().strip()
    if not _git(repository, "for-each-ref", "--format=%(objectname)", ref).strip():
        check()
        try:
            _git(repository, "update-ref", "--no-deref", ref, commit, "0" * 40)
        except subprocess.CalledProcessError:
            if not _git(repository, "for-each-ref", "--format=%(objectname)", ref).strip():
                raise
    head = _git(repository, "rev-parse", "--verify", ref).decode().strip()
    if head != commit or _git(repository, "for-each-ref", "--format=%(symref)", ref).strip():
        raise ValueError("Existing review branch drifted. Refusing to overwrite.")
    return head


def prepare(*, repository: Path, revision: str, owner: str, intake, report: dict,
            approved_digest: str, active=lambda: True) -> dict:
    """Replay both observed attempts, then stop at independent review.

    A retry after interruption checks the original candidate IDs, immutable
    receipts and existing branch. There is no automatic publish operation.
    """
    # Freeze caller-owned nested objects before the first callback or SQL operation.
    report = strict_json(canonical_bytes(report))
    if active() is not True:
        raise InterruptedError
    evidence = observation(repository, revision, report)
    case = evidence["case_id"]
    original = _git(repository, "cat-file", "blob", evidence["source_blob_sha"])
    proposal = verified_proposal(case, original, report)
    exp = intake.intake(owner, evidence, approved_digest=approved_digest)
    eid = exp["id"]

    def check():
        if active() is not True:
            raise InterruptedError
        current = intake.get(owner, eid)
        if current["state"] not in {"baseline_captured", "candidate_generated", "coding", "testing", "repairing",
                                     "evaluation_pending", "evaluation_passed", "review_pending"}:
            raise CoworkerError("evolution_review_inactive", "Review is no longer active.", 409)

    # The first Fly proposal is a failed intermediate attempt, not a second
    # durable candidate. Keep its patch, snapshot and receipt as immutable
    # history on the final candidate so the bounded two-candidate budget still
    # has one slot for a later CI correction.
    first, final = report["attempts"]
    cid = str(uuid5(UUID(eid), final["patch_sha256"]))
    intake.register_candidate(owner, eid, cid, final["patch_sha256"], exp["baseline"])
    steps = [
        ("coding", first["patch_sha256"]),
        ("testing", first["snapshot_sha256"]),
        ("repairing", first["receipt_sha256"]),
        ("testing", final["snapshot_sha256"]),
        ("evaluation_pending", final["receipt_sha256"]),
        ("evaluation_passed", evidence["observation_sha256"]),
        ("review_pending", final["patch_sha256"]),
    ]
    for sequence, (state, reference) in enumerate(steps):
        check()
        intake.checkpoint(owner, eid, cid, sequence, state, reference)

    def check_review():
        check()
        current = intake.get(owner, eid)
        selected = [c for c in current["candidates"] if c["state"] == "review_pending"]
        if (current["state"] != "review_pending" or len(selected) != 1 or selected[0]["id"] != cid
                or selected[0]["patch_sha256"] != proposal.patch_sha256):
            raise CoworkerError("evolution_review_mismatch", "The selected candidate changed.", 409)

    check_review()
    branch = "evolution/development-" + eid
    head = _materialize(repository, revision, TARGETS[case], proposal, branch, check_review)
    check_review()
    return {"experiment_id": eid, "candidate_id": cid, "base_sha": revision, "head_sha": head,
            "branch": branch, "state": "review_pending", "patch_sha256": proposal.patch_sha256,
            "evaluation_sha256": evidence["observation_sha256"], "publication_authorized": False}
