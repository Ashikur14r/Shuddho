"""Operator-only bridge from isolated Fly receipts to review and regression planning.

The caller authenticates the original report and grants access to a disposable
development repository. A verified trial is useful for regression selection
while human review is pending. It never grants permission to apply a patch.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path

from scripts import evolution_repair as repair
from scripts.evolution_draft_delivery import completed_lesson
from scripts.evolution_fly_trial import verified_proposal
from scripts.evolution_pr_handoff import Candidate, FileChange, _digest, _require, _sha, candidate_sha256
from scripts.evolution_review import _git, observation
from scripts.fly_stdio_profile import canonical_bytes, strict_json
from services.coworker.evolution_intake import EvolutionIntake, _seal


@dataclass(frozen=True)
class Package:
    candidate: Candidate
    tree_sha: str
    timestamp: int
    failure_counts: tuple[int, ...]
    source: bytes = field(repr=False)
    test: bytes = field(repr=False)


def _selected(exp: dict, cid: str) -> dict:
    item = next((c for c in exp["candidates"] if c["id"] == cid), None)
    _require(item is not None and item["state"] == exp["state"]
             and item["state"] in {"review_pending", "pr_ready", "pr_opened",
                                  "awaiting_human_approval", "approved", "completed"},
             "An evaluated and current trial is required.")
    return item


def _trial(exp, cid, repo, report):
    item = _selected(exp, cid)
    base = exp["baseline"]["source_revision"]
    evidence = observation(repo, base, report)
    _require(evidence == exp["evidence"] and any(
        e["state"] == "evaluation_passed" and e["evidence_sha256"] == evidence["observation_sha256"]
        for e in item["history"]), "The trial does not match the persisted evaluation.")
    original = _git(repo, "cat-file", "blob", evidence["source_blob_sha"])
    proposal = verified_proposal(evidence["case_id"], original, report)
    _require(proposal.patch_sha256 == item["patch_sha256"], "Patch identity changed.")
    return original, proposal


def _counts(report):
    return tuple(len(step["failed"]) for step in (report["baseline"], *report["attempts"]))


def record_outcome(intake: EvolutionIntake, owner: str, experiment_id: str, candidate_id: str,
                   *, repository: Path, report: dict) -> str:
    """Attach one reproducible result to the selected candidate, never raw logs."""
    frozen = strict_json(canonical_bytes(report))
    exp = intake.get(owner, experiment_id)
    _, proposal = _trial(exp, candidate_id, repository, frozen)
    outcome = {
        "version": 1,
        "observation_sha256": exp["evidence"]["observation_sha256"],
        "source_sha256": sha256(proposal.source).hexdigest(),
        "test_sha256": sha256(proposal.test).hexdigest(),
        "failure_counts": list(_counts(frozen)),
    }
    with intake._write() as db:
        row = intake._row(db, owner, experiment_id, lock=True)
        current = _selected(intake._snapshot(row), candidate_id)
        _require(row.selected_id == candidate_id and current["patch_sha256"] == proposal.patch_sha256
                 and row.event_digest == exp["approval_digest"]
                 and current.get("trial_outcome", outcome) == outcome, "Trial was superseded or changed.")
        if "trial_outcome" not in current:
            row.candidates = [{**item, "trial_outcome": outcome} if item["id"] == candidate_id else item
                              for item in row.candidates]
            _seal(row)
    return _digest(outcome)


def _same_files(repository, revision, target, outcome):
    for path, key in ((target.path, "source_sha256"), (target.test_path, "test_sha256")):
        entry = _git(repository, "ls-tree", revision, "--", path)
        if not entry.startswith(b"100644 blob ") or not entry.endswith(b"\t" + path.encode() + b"\n"):
            return False
        blob = entry.split()[2].decode()
        if (int(_git(repository, "cat-file", "-s", blob)) > 131072
                or sha256(_git(repository, "cat-file", "blob", blob)).hexdigest() != outcome[key]):
            return False
    return True


def next_cycle(intake: EvolutionIntake, owner: str, experiment_id: str, candidate_id: str,
               *, repository: Path, revision: str) -> dict:
    """Return an inert regression target for a separately approved revision."""
    exp = intake.get(owner, experiment_id)
    item = _selected(exp, candidate_id)
    outcome = item.get("trial_outcome")
    _require(outcome is not None and _sha(revision, 40) and _git(repository, "cat-file", "-t", revision) == b"commit\n",
             "A persisted result and pinned commit are required.")
    case = exp["evidence"]["case_id"]
    target = repair.TARGETS[case]
    same = _same_files(repository, revision, target, outcome)
    _selected(intake.get(owner, experiment_id), candidate_id)
    plan = {"case_id": case, "revision": revision, "patch_sha256": item["patch_sha256"],
            "failure_counts": outcome["failure_counts"], "result_sha256": _digest(outcome),
            "action": "retest_existing" if same else "fresh_evidence_required",
            "test": target.test_path if same else None, "approval": "pending", "publication_authorized": False}
    if exp["state"] == "completed":
        plan["lesson"] = completed_lesson(intake, owner, experiment_id, candidate_id)
        plan["approval"] = "completed"
    return plan


def review_package(*, repository: Path, report: dict, intake: EvolutionIntake, owner: str,
                   experiment_id: str, candidate_id: str, project_id: str, repository_id: int,
                   proposer_id: str) -> Package:
    """Independently derive the two changed files, parent and exact local commit."""
    exp = intake.get(owner, experiment_id)
    frozen = strict_json(canonical_bytes(report))
    original, proposal = _trial(exp, candidate_id, repository, frozen)
    target = repair.TARGETS[exp["evidence"]["case_id"]]
    base = exp["baseline"]["source_revision"]
    ref = "refs/heads/evolution/development-" + exp["id"]
    head = _git(repository, "rev-parse", "--verify", ref).decode().strip()
    _require(_sha(head, 40) and not _git(repository, "for-each-ref", "--format=%(symref)", ref).strip(),
             "Expected a direct local review branch.")
    tree = _git(repository, "rev-parse", head + "^{tree}").decode().strip()
    timestamp = int(_git(repository, "show", "-s", "--format=%ct", base)) + 1
    expected = _git(repository, "commit-tree", tree, "-p", base, "-m",
                    "Evolution development trial " + proposal.patch_sha256, timestamp=timestamp).decode().strip()
    paths = _git(repository, "diff-tree", "-r", "--no-renames", "--name-only", "-z", base, head)
    source_sha, test_sha = sha256(proposal.source).hexdigest(), sha256(proposal.test).hexdigest()
    _require(expected == head and sorted(paths.decode().split("\0")) == ["", *sorted((target.path, target.test_path))]
             and _same_files(repository, head, target, {"source_sha256": source_sha, "test_sha256": test_sha}),
             "Review branch differs from the evaluated patch.")
    changes = (FileChange(target.path, sha256(original).hexdigest(), source_sha),
               FileChange(target.test_path, None, test_sha, before_mode=None))
    candidate = Candidate(owner, project_id, experiment_id, candidate_id, repository_id, "main", base, head,
                          proposal.patch_sha256, exp["evidence"]["observation_sha256"], proposer_id, changes)
    candidate_sha256(candidate)
    return Package(candidate, tree, timestamp, _counts(frozen), proposal.source, proposal.test)
