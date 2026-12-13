import { useState } from "react";
import type { AssistantReply } from "./client";
import MarkdownMessage from "./MarkdownMessage";
import ReadAloudButton from "./ReadAloudButton";

export default function ConversationReply({ reply, pending, error, retry, disabled, grounded, turnIntoWork }: {
  grounded?: boolean; turnIntoWork?: () => void;
  reply?: AssistantReply | null; pending: boolean; error?: string; retry: () => void; disabled: boolean;
}) {
  const [copyStatus, setCopyStatus] = useState("");
  const complete = reply?.state === "completed";
  const generating = reply?.state === "generating";
  const hasPartialText = !grounded && generating && Boolean(reply.text.trim());
  return <section className="rukh-chat-answer" aria-label="Rukh AI reply" aria-busy={(pending || generating) && !error}>
    <div className="rukh-answer-heading"><span className="rukh-chat-mark" aria-hidden="true">R</span><strong>Rukh AI</strong></div>
    {complete ? <>
      <div className="rukh-answer-text"><MarkdownMessage content={reply.text} /></div>
      {reply.context_truncated && <p className="rukh-muted">This answer used the most recent messages that fit in the conversation context.</p>}
      {Boolean(reply.sources?.length) && <div className="rukh-answer-sources" aria-label="Answer sources">
        <strong>Sources</strong>
        <ul>{reply.sources!.map(source => <li key={source.source_id}>
          <span>{source.label}</span> <small>[{source.source_id}]</small>
        </li>)}</ul>
      </div>}

      <div className="rukh-speech-actions">
        <button type="button" className="cw-text-button" aria-label="Copy AI reply" onClick={async () => {
          try { await navigator.clipboard.writeText(reply.text); setCopyStatus("Copied"); }
          catch { setCopyStatus("Could not copy. Select the answer to copy it."); }
        }}>Copy answer</button>
        {turnIntoWork && <button type="button" className="cw-text-button" aria-label="Turn into work"
          disabled={disabled} onClick={turnIntoWork}>Turn into work</button>}
        <ReadAloudButton text={reply.text} disabled={disabled} />
      </div>
      <span className="rukh-copy-status" role="status">{copyStatus}</span>
    </> : error ? <>{hasPartialText && <div className="rukh-answer-text"><MarkdownMessage content={reply.text} /></div>}<p className="cw-error" role="alert">{error}</p><button type="button" className="cw-text-button" aria-label="Retry AI reply" disabled={disabled} onClick={retry}>Check reply again</button></> :
      hasPartialText ? <>
        <div className="rukh-answer-text"><MarkdownMessage content={reply.text} /></div>
        {reply.context_truncated && <p className="rukh-muted">This answer is using the most recent messages that fit in the conversation context.</p>}
        <p className="rukh-reply-pending" role="status"><span aria-hidden="true">•••</span> {grounded ? "Checking selected files and citations…" : "Rukh is replying…"}</p>
      </> :
      pending || generating ? <p className="rukh-reply-pending" role="status"><span aria-hidden="true">•••</span> {grounded ? "Checking selected files and citations…" : "Rukh is replying…"}</p> :
      <p className="cw-error" role="alert">{reply?.error ?? "This reply could not be completed. Send a new message to try again."}</p>}
  </section>;
}
