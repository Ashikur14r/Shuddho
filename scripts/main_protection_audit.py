"""Read-only V-01 configuration audit for Shuddho's default branch.

This is defense in depth, NOT a native merge-permission control and NOT
proof that required reviewers / checks cannot be bypassed. A repository
administrator must additionally perform negative and positive merge tests.
"""
from __future__ import annotations

import argparse
import json
import os
import re
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


MAIN_CI_CHECKS = frozenset({"test-and-build"})
CHECKS = MAIN_CI_CHECKS | {"coworker", "ci-merge-gate"}


class GovernanceAuditError(ValueError):
    """Governance configuration missing, inconsistent or not inspectable."""


def _targets_main(rule: dict) -> bool:
    if not isinstance(rule, dict):
        return False
    if rule.get("target") != "branch" or rule.get("enforcement") != "active":
        return False
    conditions = rule.get("conditions")
    if not isinstance(conditions, dict):
        return False
    refs = conditions.get("ref_name")
    if not isinstance(refs, dict):
        return False
    includes, excludes = refs.get("include"), refs.get("exclude")
    if not isinstance(includes, list) or not isinstance(excludes, list):
        return False
    # Explicit main/default-branch targeting only; unreviewed glob semantics
    # are not accepted as sufficient evidence for production qualification.
    if not any(x in ("refs/heads/main", "~DEFAULT_BRANCH") for x in includes):
        return False
    # Even a non-literal exclusion can be a branch-matching glob. Only an
    # empty exclusion list proves main is not exempt from this ruleset.
    return not excludes


def _exact_main_scope(rule: dict) -> bool:
    """Require precisely one reviewed main selector for V-01 readback evidence.

    Keep _targets_main permissive for creation-policy validation and detecting
    possibly overlapping native rulesets; this is solely an audit evidence gate.
    """
    if not _targets_main(rule):
        return False
    conditions = rule.get("conditions")
    if not isinstance(conditions, dict) or set(conditions) != {"ref_name"}:
        return False
    refs = conditions.get("ref_name")
    return (
        isinstance(refs, dict)
        and set(refs) == {"include", "exclude"}
        and refs.get("include") in (["refs/heads/main"], ["~DEFAULT_BRANCH"])
        and refs.get("exclude") == []
    )


def _repository_owned_ruleset(rule: dict, repository: str) -> bool:
    """Only the inspected repository's own rule can establish V-01 ownership."""
    return (
        isinstance(rule, dict)
        and rule.get("source_type") == "Repository"
        and rule.get("source") == repository
    )


def _active_main_ruleset(rule: dict) -> bool:
    # Preserve the policy-template validator used by apply_main_ruleset:
    # creation templates have no server-assigned source/source_type fields.
    # Live provenance is checked separately by audit_governance below.
    # Missing bypass_actors is NOT equivalent to an empty bypass list.
    return _targets_main(rule) and rule.get("bypass_actors") == []


def _review_settings_valid(parameters: dict, dismiss_key: str = "dismiss_stale_reviews_on_push") -> bool:
    """Accept the previous required-review policy during the optional-review rollout."""
    count = parameters.get("required_approving_review_count")
    if type(count) is not int or count < 0:
        return False
    last_push = parameters.get("require_last_push_approval")
    dismiss_stale = parameters.get(dismiss_key)
    if count == 0:
        return last_push is False and type(dismiss_stale) is bool
    return last_push is True and dismiss_stale is True


def _has_required_rules(rule: dict, *, main_ci: bool = False) -> bool:
    rules = rule.get("rules")
    if not isinstance(rules, list):
        return False
    # Reject malformed or duplicate rules instead of allowing one strong
    # version to mask a second weaker/ambiguous entry of the same type.
    # The local native-policy auditor already applies this rule; keep both
    # Day 1 governance checks consistent and fail closed.
    types = []
    for entry in rules:
        if not isinstance(entry, dict) or not isinstance(entry.get("type"), str):
            return False
        types.append(entry["type"])
    if len(set(types)) != len(types):
        return False
    if not {"deletion", "non_fast_forward", "pull_request", "required_status_checks"}.issubset(types):
        return False

    reviews = [
        entry.get("parameters")
        for entry in rules
        if isinstance(entry, dict) and entry.get("type") == "pull_request"
    ]
    checks = [
        entry.get("parameters")
        for entry in rules
        if isinstance(entry, dict) and entry.get("type") == "required_status_checks"
    ]

    def valid_reviews(p):
        return (
            isinstance(p, dict)
            and _review_settings_valid(p)
            and p.get("required_review_thread_resolution") is True
        )

    def valid_checks(p):
        if (
            not isinstance(p, dict)
            or p.get("strict_required_status_checks_policy") is not True
            or p.get("do_not_enforce_on_create") is not False
        ):
            # A missing or truthy native exemption is not proof that required
            # status checks also apply when a matching ref is first created.
            return False
        required = p.get("required_status_checks")
        if not isinstance(required, list):
            return False
        # Inspect every required row, not only those named in CHECKS:
        # duplicate or untrusted extra checks make the native policy ambiguous.
        # One additional uniquely named first-party check can strengthen the
        # minimum policy without replacing any mandatory check.
        observed: set[str] = set()
        for row in required:
            if not isinstance(row, dict) or set(row) != {"context", "integration_id"}:
                return False
            context = row.get("context")
            if (
                not isinstance(context, str)
                or not context.strip()
                or context in observed
                or type(row.get("integration_id")) is not int
                or row["integration_id"] != 15368
            ):
                return False
            observed.add(context)
        minimum = MAIN_CI_CHECKS if main_ci is True else CHECKS
        return minimum.issubset(observed)

    return any(valid_reviews(p) for p in reviews) and any(valid_checks(p) for p in checks)


def audit_governance(
    branch: dict, rulesets: list[dict], *, repository: str = "rumman52/Shuddho",
    main_ci: bool = False,
) -> int:
    """Return matching active ruleset ID; no implication of tested enforcement."""
    if not isinstance(branch, dict) or branch.get("name") != "main" or branch.get("protected") is not True:
        raise GovernanceAuditError("main branch protection is not confirmed")
    if not isinstance(rulesets, list):
        raise GovernanceAuditError("ruleset listing is not available")
    for item in rulesets:
        if (
            not _repository_owned_ruleset(item, repository)
            or not _active_main_ruleset(item)
            or not _exact_main_scope(item)
            or not _has_required_rules(item, main_ci=main_ci)
        ):
            continue
        ruleset_id = item.get("id")
        if type(ruleset_id) is int and ruleset_id > 0:
            return ruleset_id
    # A normal GITHUB_TOKEN can read the ruleset's public configuration but
    # GitHub omits bypass_actors without ruleset write access. Report the
    # missing evidence explicitly, without trusting absent data as no bypass.
    if any(
        _repository_owned_ruleset(item, repository)
        and _exact_main_scope(item)
        and _has_required_rules(item, main_ci=main_ci)
        and isinstance(item, dict)
        and item.get("bypass_actors") is None
        for item in rulesets
    ):
        raise GovernanceAuditError(
            "active main ruleset has redacted bypass_actors; the audit credential "
            "needs ruleset write access to establish that no bypass is configured"
        )
    policy = "main CI" if main_ci is True else "V-01"
    raise GovernanceAuditError(f"no enforceable main ruleset matching the {policy} minimum policy")


class _NoCredentialRedirect(HTTPRedirectHandler):
    """Reject all 30x rather than replay a GitHub bearer token."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _get_json(url: str, token: str):
    request = Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "shuddho-v01-main-governance-audit",
        },
    )
    try:
        # urllib's default 30x handler forwards Authorization to redirects.
        # Do not follow even same-origin redirects when auditing GitHub.
        with build_opener(_NoCredentialRedirect()).open(request, timeout=20) as response:
            return json.load(response)
    except (HTTPError, URLError, ValueError, OSError) as exc:
        code = getattr(exc, "code", "unavailable")
        raise GovernanceAuditError(f"GitHub governance data unavailable (status={code})") from exc


def inspect_repository(
    repository: str, token: str, *, ruleset_token: str | None = None, main_ci: bool = False,
) -> int:
    if (
        not isinstance(repository, str)
        or re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) is None
        or any(part in {".", ".."} for part in repository.split("/"))
        or not isinstance(token, str)
        or not token
    ):
        raise GovernanceAuditError("invalid repository or missing GitHub token")
    audit_token = token if ruleset_token is None else ruleset_token
    if not audit_token:
        raise GovernanceAuditError("GitHub ruleset audit token is missing")

    root = f"https://api.github.com/repos/{repository}"
    # The workflow token can list CI and ruleset IDs, but cannot reliably
    # observe the effective protected-branch state. Use the repository-scoped
    # audit identity for both protection state and sensitive bypass details.
    branch = _get_json(root + "/branches/main", audit_token)
    items = _get_json(root + "/rulesets?includes_parents=true&per_page=100", token)
    if not isinstance(items, list) or len(items) >= 100:
        raise GovernanceAuditError("ruleset listing invalid or possibly truncated")
    details = []
    for item in items:
        if not isinstance(item, dict):
            raise GovernanceAuditError("malformed ruleset listing")
        if item.get("target") != "branch" or item.get("enforcement") != "active":
            continue
        rid = item.get("id")
        if type(rid) is not int or rid < 1:
            raise GovernanceAuditError("invalid active ruleset identifier")
        details.append(_get_json(root + f"/rulesets/{rid}", audit_token))
    return audit_governance(branch, details, repository=repository, main_ci=main_ci)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--policy", choices=("release", "main-ci"), default="release")
    args = parser.parse_args()
    main_ci = args.policy == "main-ci"
    ruleset_token = os.environ.get("GITHUB_RULESET_AUDIT_TOKEN")
    try:
        # An opt-in from PA-10, a fork or a different workflow must fail closed.
        if main_ci and not (
            args.repository == os.getenv("GITHUB_REPOSITORY") == "rumman52/Shuddho"
            and os.getenv("GITHUB_EVENT_NAME") == "push"
            and os.getenv("GITHUB_REF") == "refs/heads/main"
            and os.getenv("GITHUB_WORKFLOW_REF") == f"{args.repository}/.github/workflows/ci.yml@refs/heads/main"
            and ruleset_token and ruleset_token.strip()
        ):
            raise GovernanceAuditError("main-ci requires the protected Shuddho CI push and audit credential")
        matching_rule = inspect_repository(
            args.repository,
            os.environ.get("GITHUB_TOKEN", ""),
            ruleset_token=ruleset_token,
            main_ci=main_ci,
        )
    except GovernanceAuditError as exc:
        print(json.dumps({"status": "failed", "policy": args.policy, "reason": str(exc)}))
        parser.exit(1, f"{args.policy} governance configuration audit failed.\n")
    print(json.dumps({
        "status": "main_ci_verified" if main_ci else "configuration_candidate",
        "policy": args.policy,
        "ruleset_id": matching_rule,
        "qualified": False,
        "required_next": ("Full V-01 audit before release qualification" if main_ci else
                          "Owner-admin negative-control and positive-control native merge tests"),
    }))


if __name__ == "__main__":
    main()
