# V-01 ruleset inspection credential (staging prerequisite)

## Why the native ruleset can exist while CI fails

GitHub deliberately **redacts `bypass_actors`** from the GET
`/repos/{owner}/{repo}/rulesets/{id}` response unless the caller has
**write access to that ruleset**. A standard `GITHUB_TOKEN` with
`contents: read` can see the required checks and approvals while still
being unable to verify that bypass actors are absent. The source audit
must **fail closed** in that case; never interpret a missing
`bypass_actors` field as an empty list.

Official documentation: https://docs.github.com/en/rest/repos/rules#get-a-repository-ruleset

## Main CI and release qualification

The protected `main` push in `ci.yml` selects `main-ci`. Its native status
check minimum is the strict, GitHub Actions-owned `test-and-build` check.
`coworker` and `ci-merge-gate` still report CI results. The repository
does not require either as a condition for merging under this policy.
The audit still requires a protected main branch, an active repository
ruleset with the exact main selector, an explicitly empty bypass list,
pull requests, resolved review conversations and protection against
deletion and force pushes. Missing credentials and failed audits fail CI.

All other callers default to `release`. PA-10 and the V-01 release tools
still require all three status checks in the native ruleset. The stricter
`infra/github/main-ruleset.json` is the release target. The drift report
will flag the two additional checks while the current merge policy is in
effect. A green main push always reports `qualified=false`. It grants no
staging or production authority.

## Operator-controlled credential prerequisite

1. Install the dedicated GitHub App and configure the two GitHub Actions
   environments using the [infrastructure runbook](../infra/README.md#authorize-the-github-ruleset-audit).
2. The main-push audit mints a short-lived installation token restricted to
   Shuddho. The audit uses it to read the protected branch and ruleset details.
3. PA-10 `source_gate` uses `github.token` to check exact-head CI. A separate
   live ruleset audit in `v01-governance` must pass before the workflow enters
   `pa10-staging`. After staging approval, the workflow repeats the audit
   before accessing the database or invoking Render and other providers.
4. Verify the audit result on the exact protected `main` SHA, then
   verify `test-and-build`, `coworker`, `governance-audit` and
   `ci-merge-gate` conclusions are successful on that same run.
   Staging source validation must reject pending/old/failed runs.
5. Verify the effective native protection with a harmless negative-control PR
   whose checks are pending or failing and a positive-control PR with green
   current-head checks and zero approvals. Record evidence in
   issue #484. No CI result or audit can replace this operator test.

## Missing App inputs and existing main ruleset: operator checklist

- In GitHub **Settings → Environments → v01-governance**, restrict deployments to
  main and configure the Actions environment variable
  `V01_RULESET_APP_CLIENT_ID` and environment secret
  `V01_RULESET_APP_PRIVATE_KEY`. The existing PA-10 runbook separately describes
  the already-approved `pa10-staging` binding; do not change staging in WP01.
- Use the complete downloaded PEM, including both boundary lines. The SHA256
  fingerprint shown on the App page cannot sign a token. Main CI can also
  restore missing boundaries around an intact PKCS#1 RSA body after a local
  OpenSSL check. Only a boolean is written to the step output. The saved
  secret stays unchanged. Incomplete key data requires a fresh copy of the
  full PEM. The release policy continues to use the original input directly.
- Install the dedicated App on Shuddho only, with repository Contents: Read
  and Administration: Read and write (needed for unredacted bypass actors).
  Do not add the App to the ruleset bypass list.
- A missing/blank input fails the composite action with `BLOCKED_OPERATOR`
  and the exact missing setting name. Do not paste values in chat, source,
  issues or logs. Never replace the App with an elevated workflow token or PAT.
- Inspect the current main SHA and ruleset ID 27324410. From a secure,
  administrator-authorized environment with the existing scoped audit
  credential supplied as `GITHUB_TOKEN` through the secure environment
  (never printed or embedded in a command), use the already-reviewed
  reconciler in dry-run mode:

  ```bash
  python -m scripts.reconcile_main_ruleset --repository rumman52/Shuddho --expected-main-sha "<current-full-main-sha>"
  ```

  Do not pass `--apply` for WP01. Review the fingerprint and drift against
  `infra/github/main-ruleset.json`.
- Keep the current **Shuddho main review and CI** ruleset at zero required
  approvals, with stale-review dismissal and last-push approval off. Keep the
  main CI protections above. Adding `coworker` and `ci-merge-gate` to native
  requirements needs a separate release decision. Review the offline drift
  report before any future change.
- Re-run the protected main governance audit only once the App inputs are
  configured. The read-only audit is not native merge-control proof. Verify
  pending or failed required checks and unresolved threads block merges. Verify eligibility
  with a harmless PR that has green current-head checks and zero approvals.
  Record the rule, SHA and check IDs without secrets in #484 and #727.
  No actual merge or production activation is authorized by this checklist.

## Staging work remains separately gated

An active native ruleset is **not** a license to provision paid worker
compute, recreate an old database, expose private keys, or turn on high
authority features. The PA-10 workflow additionally requires the
operator's explicit `PROVISION` dispatch, valid scoped staging
credentials, successful live database migration check, and an
approved spending boundary.

If an audit fails with "redacted bypass_actors", correct the GitHub
credential's **ruleset inspection access**. Do not change the code to
assume an empty bypass list, add an undocumented bypass actor, or remove
a required check just to obtain a green pipeline.


## Day 1: reproducible, non-mutating ruleset drift evidence

The offline tool \`scripts/day1_ruleset_drift.py\` reports which specific
configuration requirements are missing from ruleset 27324410. It reads
previously captured GitHub JSON snapshots; it never contacts GitHub, creates
an App token, modifies a ruleset, approves a review, or exercises a merge.

From an administrator-approved session, capture fresh API readbacks into a
private directory (do not commit the files or print credentials):

\`\`\`bash
umask 077
gh api repos/rumman52/Shuddho/branches/main > /secure/day1/main-branch.json
gh api repos/rumman52/Shuddho/rulesets/27324410 > /secure/day1/main-ruleset.json
uv run --extra coworker python -m scripts.day1_ruleset_drift \
  --branch-json /secure/day1/main-branch.json \
  --ruleset-json /secure/day1/main-ruleset.json \
  --expected-main-sha "<exact-current-40-character-main-commit>" \
  --output /secure/day1/ruleset-drift.json
\`\`\`

The tool exits **1** for configuration drift, **2** for untrusted/malformed
input, and **0** only for a configuration *candidate*. Even a zero exit
prints \`qualified=false\`: administrator-authenticated effective-rule
inspection, protected GitHub App audit credentials, exact-head CI,
and native denied/permitted merge-control exercises are
still required. This is a diagnostic complement to
\`main_protection_audit.py\`, not an alternate release gate.

The compared policy is always loaded from the checked-in
\`infra/github/main-ruleset.json\` by default. The diagnostic rejects policies
with inconsistent review settings or weaker required checks. Inputs are bounded and output is
created once with private permissions. Never commit the captured
administrator readbacks or evidence files.
