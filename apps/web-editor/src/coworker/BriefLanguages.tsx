import type { TaskBrief } from "./client";
import { outputLanguages, validCustomLanguageTag } from "./OutputLanguagePicker";

export function renameDeliverables(brief: TaskBrief, text: string): Partial<TaskBrief> {
  const deliverables = text.split("\n").map(value => value.trim());
  const previous = brief.deliverable_languages;
  if (!previous) return { deliverables };
  // Preserve exact names through reordering. Carry a single unambiguous rename.
  // When the lines become ambiguous, clear the lost binding for explicit review.
  const removed = brief.deliverables.filter(name => !deliverables.includes(name));
  const added = deliverables.filter(name => !brief.deliverables.includes(name));
  const entries = Object.entries(previous).filter(([name]) => deliverables.includes(name));
  if (removed.length === 1 && added.length === 1 && added[0] && Object.hasOwn(previous, removed[0])) {
    entries.push([added[0], previous[removed[0]]]);
  }
  return { deliverables, deliverable_languages: Object.fromEntries(entries) };
}

export function briefIssue(brief: TaskBrief): string {
  const names = brief.deliverables;
  if (!names.length || names.length > 10 || names.some(name => !name.trim() || name.length > 500))
    return "Use one name per line, up to ten deliverables. Remove empty lines.";
  if (new Set(names).size !== names.length) return "Give each deliverable a different name.";
  const tags = [brief.interaction_language, ...(brief.source_languages ?? []), ...Object.values(brief.deliverable_languages ?? {})];
  if ((brief.output_language !== "auto" && !validCustomLanguageTag(brief.output_language))
    || tags.some(tag => tag != null && !validCustomLanguageTag(tag)))
    return "Use language codes such as bn, en-GB, es or ar.";
  return "";
}

export default function BriefLanguages({ brief, edit, disabled }: {
  brief: TaskBrief; edit: (patch: Partial<TaskBrief>) => void; disabled: boolean;
}) {
  const issue = briefIssue(brief);
  return <fieldset className="rw-languages" disabled={disabled}>
    <legend>Output languages</legend>
    <datalist id="rw-languages">
      {outputLanguages.map(([tag, label]) => <option key={tag} value={tag}>{label}</option>)}
    </datalist>
    <label>Default
      <input aria-label="Task output language" dir="ltr" list="rw-languages" value={brief.output_language}
        maxLength={35} onChange={event => edit({ output_language: event.target.value })} />
    </label>
    {brief.deliverables.map((name, index) => name && <label key={index}>
      <bdi>{name}</bdi>
      <input aria-label={"Language for " + name} dir="ltr" maxLength={35} list="rw-languages"
        placeholder={brief.output_language}
        value={Object.hasOwn(brief.deliverable_languages ?? {}, name) ? brief.deliverable_languages![name] : ""}
        onChange={event => {
          const languages = { ...brief.deliverable_languages };
          const tag = event.target.value.trim();
          if (tag && tag !== "auto") edit({ deliverable_languages: { ...languages, [name]: tag } });
          else { delete languages[name]; edit({ deliverable_languages: Object.keys(languages).length ? languages : undefined }); }
        }} />
    </label>)}
    <small>Leave a language blank to use the default. Auto follows the source.</small>
    <details><summary>Conversation and source languages</summary>
      <label>Conversation
        <input aria-label="Interaction language" dir="ltr" list="rw-languages" maxLength={35}
          value={brief.interaction_language ?? ""} placeholder="Automatic"
          onChange={event => edit({ interaction_language: event.target.value || undefined })} />
      </label>
      <label>Sources
        <input aria-label="Source languages" dir="ltr" placeholder="bn, en"
          value={brief.source_languages?.join(", ") ?? ""}
          onChange={event => edit({ source_languages: event.target.value
            ? event.target.value.split(",").map(tag => tag.trim()) : undefined })} />
      </label>
    </details>
    {brief.timezone != null && <label>Time zone
      <input aria-label="Task time zone" dir="ltr" value={brief.timezone} maxLength={64}
        onChange={event => edit({ timezone: event.target.value })} />
    </label>}
    {issue && <p role="alert" className="cw-error">{issue}</p>}
  </fieldset>;
}
