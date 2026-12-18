# Reduce repeated pull request updates

Base `e3e0a03c96d4b97198daa26bf27815682f2337f6` on main.
Branch `fix/reduce-pr-update-conflicts-20261218`.

## Task and verification plan

1. Replace shared log writes in the coding instructions and handoff prompts with
   one file per task. Preserve the archived log byte for byte. Replay parallel
   note edits with Git and keep the existing ancestry and scope tests passing.
2. Add a dedicated main-only workflow and a small GitHub CLI client. Find the
   oldest eligible PR. Refresh at most that one against main, guard the exact
   head, and let regular PR CI run. Do not auto-merge or change the ruleset.
3. Cover stale and current branches, conflicts, draft and fork exclusions,
   protected branches, stale observations and API failures. Review the PR's
   exact CI results before merging. Verify the workflow registration on main.

The December 12–18 replay found eight conflicts in 60 branch updates. Six
affected only PROGRESS.md. The remaining two also needed human decisions
about routing and tests. Separate notes address the shared-file cause.

## Boundaries

Use only the repository workflow token. Never run PR code with it. No changes
to application services, secrets, deployments or release qualification. To stop
automatic updates, disable the Refresh next PR workflow. Existing notes and
branch history remain intact.

## Implementation evidence

The workflow, client and task-note instructions are implemented. The local
selection, ancestry, CI scope, reuse and ruleset suites passed 297 tests with
no skips. Actionlint passed. The archived log still has Git blob
`90d34a71aa8e263c13402b8ed0b6186cd2c6f401`. See the PR for final-head checks.
Hosted operation requires merging the workflow into main. Staging and
production qualification are outside this change.
