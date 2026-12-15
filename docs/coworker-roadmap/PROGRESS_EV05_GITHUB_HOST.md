# EV-05 • Reviewed GitHub delivery and the next development cycle

## Operator workflow

Use the existing development intake and review process from #1087 and the draft
claims from #1095. The operator authenticates the Fly report and intake consent
outside the coding sandbox. The worker never receives a publishing credential.

1. Call `scripts.evolution_cycle.record_outcome` with the approved experiment,
   candidate, local development clone and authenticated trial report. The
   selected candidate retains the verified observation, file digests and failure
   counts under the existing integrity seal. Replays converge on one result.
2. For regression planning, `next_cycle` accepts a pinned commit in that clone.
   It returns a test path only if both files match the verified result. Otherwise
   gather fresh evidence. A plan grants no publication or release permission.
3. Build `review_package` for the exact owner, project, proposer and repository.
   Arrange independent review of the diff and the candidate digest. Keep the
   default-off host disabled until the caller has authenticated that decision.
4. On the trusted operator host, `scripts.evolution_github_host.publish_review`
   rebuilds the package, checks revocable authorization and uses a separate
   installation credential. It may create the approved branch and one draft
   in rumman52/Shuddho. It cannot force-update an existing branch or merge.
5. On an uncertain response, repeat the read with the same binding. If the
   result remains uncertain, reconcile the branch and all-state PR history with
   the operator. Never issue a second write on inferred absence. Use the existing
   CI and feedback handlers after confirmed publication.

## Evidence and scope

The two development receipts in [run 49102446547](https://github.com/rumman52/Shuddho/actions/runs/49102446547)
were replayed against the original Git objects. The Writing case went from three
failures to one to zero. The diagnosis case went from two to one to zero.
After reopening the database, the selected regressions passed (two Writing
tests and one diagnosis test). Human review remained pending. Both repairs are
already in main, so neither is eligible for a fresh publication.

The automated GitHub tests use a controlled transport with real Git and SQL.
They cover incorrect identities, late changes, stale leases, concurrent publishers,
ambiguous responses and independent review. Live end-to-end delivery still
needs a new eligible case, separate reviewer and authorized host. No deployed
runtime, credentials, production flags or protected evaluation data changed.

## Rollback

Keep the host disabled and revert this change. The optional candidate fields
use the existing JSON record and require no DDL. Keep historical evidence and
outstanding publication claims for reconciliation. Treat an already created
draft as a separate human review decision.

## Retry continuity

After the same-candidate retest was added, a restart could cycle the same
patch through repair and testing repeatedly. The intake now reads the sealed
candidate history under the existing lock. One retest and its idempotent replay
are allowed. Further repair cycles on that candidate fail before mutation.
A changed patch still requires a distinct candidate under the original budget.


## 15 December 2026 — Current CI failure after a prior green observation

Baseline: `34daa001765c348f884496629e4c0a9bd7b3b5c3`. The existing trusted
feedback path accepted scoped review findings after a green CI result but
could not append a current technical CI failure; it tried to overwrite the
green checkpoint. Preserve the historical green result and append the current
failure before requesting bounded correction. If the candidate budget is
exhausted, retain the failure and refuse correction or subsequent approval.
Identical feedback replays remain idempotent; conflicting observations cannot
replace recorded evidence. Governance-only failures remain ineligible.

A local copied-function fixture harness reproduced two failures (2 passed)
and verified the change (4 passed). The full checkout was unavailable due to
DNS; the new repository integration regressions require exact-head CI.
This is a manually authored development implementation, not a new autonomous
Fly repair. The historical supervised trial is documented in #1099 and #1100.
No credentials, production flags, protected evaluation, deployment or approval
authority changed. Independent review and current CI are required. Roll back by
reverting the implementation commits; retain existing recorded evidence.


### Follow-up — review feedback with no correction budget

The previous draft head failed ancestry because main advanced. Synchronization
commit `3c00a6522ef2796d8dc80b80256f3ee0c82c9c79` includes the prior PR head and
main `da7e9af3dfee581599a04a8b9dbdaa7cefe31bce`; all original PR blobs were
preserved. The refreshed run 49533207357 passed ancestry and frontend checks
before this follow-up.

A trusted changes-requested review could leave a published candidate eligible
for approval when both candidates were exhausted: the attempted correction
checkpoint failed before recording the review. Reuse the existing locked
checkpoint and terminal rejection state. An authenticated in-scope finding
now records rejection if no correction budget remains. Identical feedback can
replay without mutation; altered findings, CI success after rejection, and
subsequent approval fail closed. Existing CI-failure and available-budget
behavior is unchanged.

Local copied-function fixture harness: RED 2 failed / 5 passed; GREEN 7 passed.
The fixture substitutes the storage and trusted host boundaries; it is not a
full checkout or hosted evaluation. Two new integration cases exercise the
actual repository interfaces before and after a green CI result. Exact-head CI
and independent review remain required. Update the existing draft #1103; no
new publishing permission, deployment, production activation, protected
evaluator changes or autonomous Fly claim. Revert the bounded follow-up to
roll back source changes; preserve durable rejection evidence.
