# EV-05 reviewed draft delivery

Branch `feat/evolution-reviewed-draft-delivery` builds on #1087 at
`cbee95313c70c1c2d8bfbe37ff167113627578c7`, including #1084 and main at
`75a19e1b14b693a2bc5a622b87eb8e9f8c9a0dbf`. Reuse the publication prototype
from `4995055fb2d453f81b50322a292d368c29aa8b9d`, the existing reviewed
handoff, exact-head CI observer and checkpoint store. The draft PR records
the published revision, checks and review status.

## Scope and operation

A trusted host supplies a separately reviewed commit and existing branch,
the complete authenticated diff and all-state PR inventory, an exact current
authorization check and a single draft-only write operation. The host must
follow pagination or signal missing evidence. It must enforce the approved
repository, scope and identities at the actual write boundary. No credentials
or raw feedback enter experiment state. No new application schema or route.

Recheck the candidate and remote inventory before a write. Commit uncertainty
before sending. After a lost reply, reconcile only, including after expiry.
Never treat absence as permission to repeat a possible submission. A full
workflow pass stops at human approval. A verified failure or scoped independent
review may request correction within the existing two-candidate budget.
Completed development outcomes are read-only evidence for the same owner.

## Verification and rollback

The missing delivery interface, missing feedback handling and incorrect
baseline, review and evaluation acceptance reproduced before fixes.
`python -m pytest -q tests/test_evolution_draft_delivery.py tests/test_evolution_publication.py --tb=short`
passed 43 tests with zero failures or skips. This exercises real database
claims and controlled host callbacks. No live autonomous publisher was used.

Disabled by default. No human approval, deployment or activation follows from
these results. Revert the implementation and retain experiment evidence to
roll back. Next qualify a separate draft-only host with independently approved
credentials, exact branch provisioning and complete remote readback. Verify
interruption and stale reviews before any operational use.
