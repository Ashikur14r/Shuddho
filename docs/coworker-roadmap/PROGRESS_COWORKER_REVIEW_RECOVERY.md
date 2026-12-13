# Coworker task review and browser recovery

The continuity test enabled v3 after the Chat page had already read its capabilities.
The client correctly kept Work disabled. The test now reopens the page after the
fixture transition and checks the authenticated runtime manifest. It continues
to require a visible Start task control, a fresh preview after edits and explicit
confirmation. The preview digest is again visible outside the collapsed sources
panel, and the browser verifies it against the server response for all three tasks.

The failure on main at 75a19e1 was reproduced locally. The existing browser workflow
passed after the fix with local Temporal, Chromium and fixture providers. All 393
web editor tests and the production frontend build passed. CI and live activation
remain separate. Roll back the UI and browser test together. No permissions,
workflow rules, production flags or provider settings changed.
