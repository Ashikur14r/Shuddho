import { useEffect, useRef, useState, type FormEvent } from "react";
import type { ConnectorReadGrant, CoworkerClient, PersonalAutomation, PersonalGoal, ProjectDetail } from "./client";
import { WorkspaceError } from "./client";
import OutputLanguagePicker, { outputLanguages, validCustomLanguageTag } from "./OutputLanguagePicker";

const days = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"];
const english = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
const bangla = ["রবিবার", "সোমবার", "মঙ্গলবার", "বুধবার", "বৃহস্পতিবার", "শুক্রবার", "শনিবার"];

// A suggestion only. Nothing is admitted from a message or an assistant reply.
export function weeklyIntent(text: string) {
  if (!/brief|summary|report|সারাংশ|প্রতিবেদন|রিপোর্ট|ব্রিফ/i.test(text)) return null;
  const words = text.toLowerCase().replace(/\s+/g, " ");
  const recurring = /সাপ্তাহিক|প্রতি সপ্তাহ|\bweekly\b/i.test(words)
    || bangla.some(day => words.includes("প্রতি " + day))
    || english.some(day => words.includes("every " + day.toLowerCase()));
  if (recurring && /ঢাকা|\bDhaka\b/i.test(text)) return "create";
  if (/আগামী সপ্তাহ থেকে|from next week|starting next week/i.test(text)) return "revise";
  return null;
}

export function nextDhaka(day: number, time: string, now: number) {
  // This shortcut is specific to Dhaka. Temporal owns actual schedule execution.
  const [hour, minute] = time.split(":").map(Number);
  const local = new Date(now + 6 * 3600000);
  local.setUTCDate(local.getUTCDate() + (day - local.getUTCDay() + 7) % 7);
  local.setUTCHours(hour - 6, minute, 0, 0);
  if (local.getTime() <= now) local.setUTCDate(local.getUTCDate() + 7);
  return local.toISOString();
}

type Props = { client: CoworkerClient; project: ProjectDetail; messageId: string; text: string };
type Binding = { goal: PersonalGoal; automation: PersonalAutomation };

export default function WeeklyBriefing({ client, project, messageId, text }: Props) {
  const intent = weeklyIntent(text);
  const bn = /[\u0980-\u09ff]/.test(text);
  const tr = (local: string, other: string) => bn ? local : other;
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState<PersonalAutomation>();
  const [bindings, setBindings] = useState<Binding[]>([]);
  const [target, setTarget] = useState("");
  const [acceptRevision, setAcceptRevision] = useState(false);
  const [unscheduled, setUnscheduled] = useState<PersonalGoal>();
  const [uncertain, setUncertain] = useState(false);
  const [documents, setDocuments] = useState<string[]>([]);
  const [grants, setGrants] = useState<ConnectorReadGrant[]>([]);
  const [calendar, setCalendar] = useState("");
  const [day, setDay] = useState(() => days.findIndex((_, i) =>
    text.includes(bangla[i]) || text.toLowerCase().includes(english[i].toLowerCase())));
  const [time, setTime] = useState(() => {
    const digits = text.replace(/[০-৯]/g, digit => String(digit.charCodeAt(0) - 0x09e6));
    const match = digits.match(/(?:সকাল\s*|\bat\s+)([01]?\d|2[0-3])(?::([0-5]\d))?(?=টা|\s|$)/i);
    return match && !/\bpm\b/i.test(digits) ? match[1].padStart(2, "0") + ":" + (match[2] ?? "00") : "";
  });
  const [choice, setChoice] = useState(/স্প্যানিশ|spanish/i.test(text) ? "es" : /আরবি|arabic/i.test(text) ? "ar" : "auto");
  const [custom, setCustom] = useState("");
  const language = choice === "custom" ? custom : choice;
  const [now, setNow] = useState(Date.now);
  const active = useRef<CoworkerClient | null>(client);
  useEffect(() => {
    active.current = client;
    return () => { active.current = null; };
  }, [client]);

  if (!intent) return null;
  const revise = intent === "revise";
  const binding = bindings.find(b => b.automation.id === target);
  const changed = binding && binding.goal.revision !== binding.automation.goal_revision;
  const sources = project.resources.filter(r => r.resource_type === "document");
  const existing = binding?.automation.schedule;
  const due = day >= 0 && time ? nextDhaka(day, time, now) : "";
  const expiry = due ? new Date(Date.parse(due) + 28 * 86400000 - 1000).toISOString() : "";
  const changeDue = existing?.kind === "weekly" && binding?.automation.timezone === "Asia/Dhaka"
    ? existing.weekdays.map(d => nextDhaka(days.indexOf(d), existing.hour + ":" + existing.minute, now)).sort()[0] : "";
  const ready = (choice !== "custom" || validCustomLanguageTag(custom)) && (revise
    ? Boolean(binding && (!changed || acceptRevision) && changeDue && Date.parse(changeDue) < Date.parse(binding.automation.expires_at!) && language !== binding.automation.output_language)
    : Boolean(due && documents.length && documents.every(id => sources.some(s => s.resource_id === id))
      && text.length <= 4000));
  const label = revise ? tr("রিপোর্টের ভাষা পরিবর্তন", "Change briefing language")
    : tr("সাপ্তাহিক সারাংশ পর্যালোচনা", "Review weekly briefing");

  async function review() {
    setBusy(true); setError("");
    try {
      const [goals, schedules, reads] = await Promise.all([
        client.goals(), client.automations(), client.connectorReadGrants(),
      ]);
      if (active.current !== client) return;
      if (!goals.enabled || !schedules.enabled) throw new Error(tr("স্বয়ংক্রিয় কাজ চালু নেই।", "Scheduling is disabled."));
      setBindings(schedules.automations.flatMap(automation => {
        const goal = goals.goals.find(g => g.id === automation.goal_id && g.state === "active" && g.project_id === project.id);
        return goal && automation.state === "active" && automation.run_profile === "briefing"
          && automation.schedule.kind === "weekly" && automation.timezone === "Asia/Dhaka" && !!automation.expires_at && Date.parse(automation.expires_at) > Date.now()
          ? [{ goal, automation }] : [];
      }));
      setGrants(reads.enabled ? reads.grants.filter(g => g.state === "active" && g.capability === "calendar_read"
        && g.purpose === "agent_context" && g.destination === "planner_context" && Date.parse(g.expires_at) > Date.now()) : []);
      setNow(Date.now()); setTarget(""); setAcceptRevision(false); setCalendar(""); setOpen(true);
    } catch (e) { setError(String(e)); }
    finally { setBusy(false); }
  }

  async function approve(event: FormEvent) {
    event.preventDefault();
    if (busy || !ready) return;
    setBusy(true); setError("");
    try {
      if (!revise && calendar && !uncertain) {
        const { subscription } = await client.connectorReadSubscription(calendar);
        if (active.current !== client) return;
        if (subscription?.grant_id !== calendar || !["pending", "active", "renewing"].includes(subscription.state))
          throw new Error(tr("ক্যালেন্ডার সিঙ্ক চালু করুন অথবা ক্যালেন্ডার সরিয়ে দিন।", "Enable calendar sync or remove this calendar."));
      }
      if (Date.parse(revise ? changeDue : due) <= Date.now()) {
        if (uncertain) throw new Error(tr("Automations-এ সময়সূচি যাচাই করুন।", "Check the schedule in Automations before proceeding."));
        setNow(Date.now());
        throw new Error(tr("সময় পেরিয়েছে। নতুন তারিখ যাচাই করুন।", "Review the new date. The previous time has passed."));
      }
      if (binding) {
        setSaved(await client.updateAutomation(binding.automation.id, binding.automation.revision, {
          goal_revision: binding.goal.revision, output_language: language,
        }));
      } else if (!revise) {
        const authorized_resources = documents.slice().sort().map(reference => ({ kind: "document" as const, reference }));
        let goal = unscheduled ?? await client.createGoal({
          objective: text, timezone: "Asia/Dhaka", project_id: project.id, state: "active", deadline_at: null,
          constraints: ["Private briefing only. Never send."], success_criteria: [], milestones: [], next_review_at: null,
          budget: { max_runs: 4, max_planner_tokens: null },
          authorized_resources,
        }, "weekly-goal-" + messageId);
        if (active.current !== client) return;
        if (goal.state !== "active" || goal.revision !== (unscheduled?.revision ?? 1) || goal.project_id !== project.id)
          throw new Error(tr("লক্ষ্য বদলেছে। আবার যাচাই করুন।", "The goal changed. Review it in Goals."));
        if (unscheduled && !uncertain && JSON.stringify(goal.authorized_resources.map(r => r.reference).sort()) !== JSON.stringify(documents.slice().sort())) {
          goal = await client.updateGoal(goal.id, goal.revision, { authorized_resources });
          if (active.current !== client) return;
          setUnscheduled(goal);
        }
        const [hour, minute] = time.split(":").map(Number);
        setSaved(await client.createAutomation({
          goal_id: goal.id, goal_revision: goal.revision, timezone: "Asia/Dhaka",
          schedule: { kind: "weekly", weekdays: [days[day]], hour, minute },
          output_language: language, run_profile: "briefing", tool_allowlist: [],
          connector_read_grant_ids: calendar ? [calendar] : [], overlap_policy: "skip",
          catchup_window_seconds: 3600, quiet_hours: { start: "22:00", end: "07:00" }, expires_at: expiry,
        }, "weekly-schedule-" + messageId).catch(error => {
          // A lost reply is ambiguous. Only a definite rejection allows a scope correction.
          setUnscheduled(goal);
          setUncertain(!(error instanceof WorkspaceError && (error.status === 422 || error.status === 429
            || error.code === "briefing_source_subscription_unavailable" || error.code === "briefing_source_unavailable")));
          throw error;
        }));
      }
    } catch (e) { setError(String(e)); }
    finally { setBusy(false); }
  }

  if (saved) return <p role="status">{tr("সংরক্ষিত। Automations-এ অগ্রগতি দেখুন বা থামান।", "Saved. Check progress or pause in Automations.")} · {saved.state} · {saved.output_language}</p>;
  if (uncertain) return <form onSubmit={approve} lang={bn ? "bn" : "en"}>
    <p role="alert">{tr("সময়সূচি নিশ্চিত করা যায়নি। একই অনুরোধ আবার যাচাই করুন অথবা Automations দেখুন।",
      "Schedule unconfirmed. Retry the same request or check Automations.")} · {due} · {language}</p>
    {error && <p>{error}</p>}
    <button type="submit" disabled={!ready || busy}>{tr("একই অনুরোধ পুনরায় চেষ্টা করুন", "Retry same request")}</button>
  </form>;
  return <section className="cw-agent-run" lang={bn ? "bn" : "en"}>
    {error && <p role="alert">{error}</p>}
    {!open ? <button type="button" className="cw-secondary" disabled={busy} onClick={review}>{label}</button> :
      <form onSubmit={approve}><fieldset disabled={busy}>
        <legend>{label} · {project.name}</legend>
        {revise ? <>
          <select aria-label="Weekly briefing" value={target} onChange={e => { setTarget(e.target.value); setAcceptRevision(false); }}>
            <option value="">{tr("রিপোর্ট বেছে নিন", "Choose a briefing")}</option>
            {bindings.map(({ automation: a, goal }) => <option key={a.id} value={a.id}>{goal.objective} · {a.output_language} · {a.id}</option>)}
          </select>
          {!bindings.length && <p>{tr("এই প্রকল্পে সক্রিয় ঢাকা সময়ের সাপ্তাহিক রিপোর্ট নেই।", "No active Dhaka weekly briefings for this project.")}</p>}
          {binding && changed && <label><input type="checkbox" checked={acceptRevision} onChange={e => setAcceptRevision(e.target.checked)} />
            {tr("পরিবর্তিত লক্ষ্য ও উৎস অনুমোদন করছি", "I approve the changed goal and sources")} · {binding.automation.goal_revision} → {binding.goal.revision}
            <br />{binding.goal.constraints.join(" · ")} · {tr("পরিকল্পনার টোকেন সীমা", "Planner token limit")} {binding.goal.budget.max_planner_tokens ?? "—"}
          </label>}
          {binding && <p>{tr("পরবর্তী নির্ধারিত রান থেকে কার্যকর", "Applies from the next scheduled run")} · {binding.automation.timezone}
            <br />{new Date(changeDue).toLocaleString(bn ? "bn-BD" : "en-GB", { timeZone: "Asia/Dhaka" })} · {changeDue}
            <br />{tr("মেয়াদ শেষ", "Expires")} {binding.automation.expires_at} · {tr("সর্বোচ্চ রান", "Run limit")} {binding.goal.budget.max_runs}
            <br />{binding.goal.objective} · {tr("লক্ষ্যের সংস্করণ", "Goal revision")} {binding.goal.revision}
            <br />{binding.goal.authorized_resources.map(r => sources.find(s => s.resource_id === r.reference)?.title ?? r.reference).join(", ")}
            <br />{tr("অনুমোদিত সংযোগ", "Read grants")} {binding.automation.connector_read_grant_ids.join(", ") || "0"}</p>}
        </> : <>
          {unscheduled && <p role="status">{tr("লক্ষ্য সংরক্ষিত। সময়সূচি তৈরি হয়নি। আবার অনুমোদন করলে একই লক্ষ্য আপডেট হবে।",
            "Goal saved without a schedule. Approving again updates this goal.")} · {unscheduled.id}</p>}
          <label>{tr("দিন", "Weekday")}<select value={day} onChange={e => setDay(Number(e.target.value))}>
            <option value={-1}>—</option>{(bn ? bangla : english).map((d, i) => <option value={i} key={d}>{d}</option>)}
          </select></label>
          <label>Asia/Dhaka<input type="time" required value={time} onChange={e => setTime(e.target.value)} /></label>
          {due && <p>{tr("পরবর্তী সময়", "Next run")} {new Date(due).toLocaleString(bn ? "bn-BD" : "en-GB", { timeZone: "Asia/Dhaka" })} · {due}</p>}
          <p>{tr("প্রকল্পের ১–৫টি নথি বেছে নিন। সর্বশেষ অনুমোদিত সংস্করণ ব্যবহার করা হবে।", "Select 1–5 project documents. Each run reads their current authorized versions.")}</p>
          {!sources.length && <p>{tr("আগে প্রকল্পে নথি যোগ করুন।", "Add documents to the project first.")}</p>}
          {sources.map(s => <label key={s.resource_id}><input type="checkbox" checked={documents.includes(s.resource_id)}
            disabled={documents.length >= 5 && !documents.includes(s.resource_id)}
            onChange={e => setDocuments(e.target.checked ? [...documents, s.resource_id] : documents.filter(id => id !== s.resource_id))} />{s.title}</label>)}
          {!!grants.length && <label>{tr("ক্যালেন্ডার", "Calendar")}<select aria-label="Calendar" value={calendar} onChange={e => setCalendar(e.target.value)}>
            <option value="">{tr("কোনোটিই নয়", "None")}</option>
            {grants.map(g => <option value={g.id} key={g.id}>{g.provider} · {g.id}</option>)}
          </select></label>}
          <p>{tr("সর্বোচ্চ ৪ বার। মেয়াদ শেষ", "Up to four runs. Expires")} {expiry} · {tr("সর্বোচ্চ ১ ঘণ্টা দেরি। নীরব সময় ২২:০০–০৭:০০।", "One hour catch-up. Quiet hours 22:00–07:00.")}</p>
        </>}
        <OutputLanguagePicker choice={choice} customTag={custom} onChoice={setChoice} onCustomTag={setCustom} />
        <p>{tr("ভাষা", "Output")} · <bdi>{outputLanguages.find(([tag]) => tag === language)?.[1] ?? language}</bdi> · {tr("শুধু আপনার জন্য। টিমকে পাঠাতে আলাদা অনুমোদন লাগবে।", "Private review only. Sending to the team needs separate approval.")}</p>
        <button className="cw-primary" type="submit" disabled={!ready || busy}>{tr("যাচাই করে অনুমোদন করুন", "Approve this briefing")}</button>
        <button type="button" onClick={() => setOpen(false)}>{tr("বাতিল", "Cancel")}</button>
      </fieldset></form>}
  </section>;
}
