# Evolution development trial for Fly size limits

The classifier at `69b4f65f0f8d8c677d8ab9b4d12dda5a5f31c36c` returns an unknown diagnosis for both size errors emitted by the worker. This trial registers one development case, reuses the existing read-only classifier fixture and runs five observations per attempt. It checks the two missing classifications, timeout, a provider error and an unknown code.

The pinned repair proposes one mapping first. A remaining failure can trigger one correction. Both proposals carry the same regression test. The actual fix belongs in a separate reviewed draft. Once the classifier changes, the old source pin stops execution. No provider, deployment, live publisher, protected evaluation or production toggle is involved.

Six focused cases failed before implementation and passed afterwards. The broader Evolution, Fly, core and quality run passed 387 tests with no skips. Both prior archived proposals still verify against their original sources. The local tests exercise the harness. A hosted run must produce a verified functional improvement before delivery.
