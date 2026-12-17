const stopped = new Set(["completed", "failed", "cancelled", "needs_input", "blocked"]);

/** Read-only polling with a bounded reconnect budget for one owned run. */
export function watchConversationRun<T extends { id: string; state: string }>(
  runId: string,
  read: (id: string, signal: AbortSignal) => Promise<T>,
  onRun: (run: T) => void,
  onError: (cause: unknown, retrying: boolean) => void,
  isTransient: (cause: unknown) => boolean,
): () => void {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  let retries = 0;
  const schedule = (delay: number) => {
    if (!controller.signal.aborted) timer = setTimeout(() => { void load(); }, delay);
  };
  async function load() {
    if (controller.signal.aborted) return;
    let run: T;
    try {
      run = await read(runId, controller.signal);
    } catch (cause) {
      if (controller.signal.aborted) return;
      const retrying = isTransient(cause) && retries < 2;
      onError(cause, retrying);
      if (retrying) schedule(++retries * 5000);
      return;
    }
    if (controller.signal.aborted) return;
    if (!run || run.id !== runId) {
      onError(new Error("Agent response does not match this conversation's run."), false);
      return;
    }
    retries = 0;
    onRun(run);
    if (!stopped.has(run.state)) schedule(5000);
  }
  void load();
  return () => { controller.abort(); if (timer !== undefined) clearTimeout(timer); };
}
