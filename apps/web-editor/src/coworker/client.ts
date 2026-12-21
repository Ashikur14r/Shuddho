import { fetchWithTimeout } from "../lib/fetchWithTimeout";

export type TaskState = "queued" | "running" | "cancelling" | "completed" | "needs_input" | "failed" | "cancelled";
export type CoworkerView = "drafts" | "goals" | "automations" | "browser" | "sandbox" | "transactions" | "negotiations" | "actions" | "agent" | "conversations" | "projects" | "library" | "settings";
export type Artifact = { id: string; filename: string; content_type: string; byte_size: number; sha256: string; created_at?: string };
export type ArtifactDetail = { artifact: Artifact; task_id: string; origin: { conversation_id: string | null; project_id: string | null } };

const TEXT_ARTIFACT_TYPES = new Set(["text/plain", "text/markdown"]);
const MAX_TEXT_ARTIFACT_BYTES = 1024 * 1024;
const MAX_SOURCE_DOCUMENT_BYTES = 8 * 1024 * 1024;

/** Only plain-text and Markdown files are opened in the editor. */
export function isTextArtifact(artifact: Pick<Artifact, "filename" | "content_type">): boolean {
  const mime = artifact.content_type.split(";")[0]?.trim().toLowerCase();
  const extension = artifact.filename.toLowerCase().split(".").pop() ?? "";
  return TEXT_ARTIFACT_TYPES.has(mime ?? "") && ["txt", "md", "markdown"].includes(extension);
}
export type SkillId = "report_email" | "email" | "document" | "career" | "social" | "meeting" | "daily_plan" | "personal_plan" | "presentation" | "spreadsheet" | "research";
export type ResearchOptions = { query: string; time_range: "any" | "day" | "week" | "month" | "year" };
export type ResearchSource = { id: string; label: string; sha256: string; kind?: "web"; url?: string; retrieved_at?: string; source_date?: string | null; truncated?: boolean };
export type WorkSkill = { id: SkillId; name: string; description: string; instruction: string; output: string };
export type DraftMetadata = { output_language: string; missing_information: string[] };
export type WorkSection = { heading: string; paragraphs: string[]; bullets: string[]; source_ids: string[] };
export type EmailDraft = { subject: string; body: string };
export type ConnectedAccount = { id: string; provider: "google" | "microsoft" | "linkedin" | "opentable"; capability: "email" | "calendar" | "drive" | "social" | "restaurant_reservation" | "email_read" | "calendar_read"; email: string; active: boolean };
export type ActionRecipient = { id: string; name: string; email: string; created_at: string; updated_at: string };
export type EmailAction = { kind: "email_send"; to: string[]; cc: string[]; bcc: string[]; subject: string; body: string };
export type AttachmentEmailAction = { kind: "email_send_with_attachments"; to: string[]; cc: string[]; bcc: string[]; subject: string; body: string };
export type EmailThreadReplyAction = { kind: "email_thread_reply"; parent_action_id: string; to: string[]; cc: string[]; bcc: []; subject: string; body: string };
export type NegotiationTerm = { name: string; value: string };
export type NegotiationCommitmentAction = { kind: "negotiation_commitment_email"; to: string[]; cc: string[]; bcc: string[]; subject: string; body: string; counterparty: string; commitment_summary: string; terms: NegotiationTerm[] };
export type CalendarAction = { kind: "calendar_create"; title: string; description: string; location: string; start_at: string; end_at: string; time_zone: string; attendees: string[] };
export type CalendarReminderAction = { kind: "calendar_create_with_reminder"; title: string; description: string; location: string; start_at: string; end_at: string; time_zone: string; attendees: string[]; reminder_minutes_before_start: 5 | 10 | 15 | 30 | 60 | 120 | 1440 };
export type DocumentShareAction = { kind: "document_share"; recipients: string[] };
export type LinkedInSocialPublishAction = { kind: "social_publish_linkedin"; text: string };
export type RestaurantReservationAction = { kind: "restaurant_reservation_create"; restaurant_id: number; restaurant_name: string; date_time: string; time_zone: string; party_size: number; reservation_attribute: "default" | "hightop" | "bar" | "counter" | "outdoor"; dining_area_id: number | null; environment: "Indoor" | "Outdoor" | null; guest_first_name: string; guest_last_name: string; guest_email: string; guest_phone_number: string; guest_phone_country_code: string; special_request: string; opentable_terms_accepted: true; opentable_terms_version: "2026-07-22"; guest_contact_sharing_approved: true; availability_sha256: string; availability_observed_at: string; no_payment_required: true };
export type ActionPayload = EmailAction | AttachmentEmailAction | EmailThreadReplyAction | NegotiationCommitmentAction | CalendarAction | CalendarReminderAction | DocumentShareAction | LinkedInSocialPublishAction | RestaurantReservationAction;
export type ActionInput = { connection_id: string; payload: ActionPayload; attachment_ids?: string[]; artifact_ids?: string[] };
export type ActionAttachment = { id: string; filename: string; content_type: string; byte_size: number; sha256: string };
export type AgentRunState = "queued" | "planning" | "running" | "awaiting_approval" | "needs_input" | "blocked" | "completed" | "failed" | "cancelled";
export type AgentFinalState = "completed" | "partially_completed" | "waiting_for_user" | "waiting_for_approval" | "blocked" | "cancelled" | "failed";
export type AgentTool = {
  name: string;
  version: string;
  kind: "task" | "approved_action" | "sandbox" | "browser_read";
  capability: string;
  input_schema: Record<string, unknown>;
  output_schema: Record<string, unknown>;
  permissions: string[];
  read_write_classification: "read" | "write" | "read_write" | "compute";
  risk_class: "low" | "medium" | "high" | "critical";
  timeout: number;
  timeout_seconds: number;
  retry_policy: { mode: "none" | "bounded"; max_attempts: number; initial_backoff_seconds: number; retryable_errors: string[] };
  idempotency_policy: { mode: "server_idempotency_key" | "provider_idempotency_key" | "reconcile_only"; key_scope: string; outcome_unknown_policy: string };
  approval_requirement: "none" | "explicit_user_approval";
  consequential: boolean;
  approval_required: boolean;
  max_result_bytes: number;
  circuit_breaker: { failure_threshold: number; cooldown_seconds: number };
};
export type AgentActionProposal = {
  id: string; kind: EmailAction["kind"] | CalendarAction["kind"] | LinkedInSocialPublishAction["kind"]; payload: EmailAction | CalendarAction | LinkedInSocialPublishAction; rationale: string;
  proposal_hash: string; state: "suggested" | "promoting" | "promoted" | "dismissed" | "expired";
  promoted_action_id: string | null; created_at: string; expires_at: string; promoted_at: string | null; dismissed_at: string | null;
};
export type AgentStep = { id: string; ordinal: number; tool: string | null; state: string; error_code: string | null; depends_on: number[] };
export type PersonalGoalState = "draft" | "active" | "paused" | "blocked" | "completed" | "cancelled" | "archived";
export type PersonalGoal = {
  id: string; objective: string; success_criteria: string[]; constraints: string[];
  deadline_at: string | null; timezone: string; project_id?: string | null; revision: number; state: PersonalGoalState;
  milestones: { label: string; due_at: string | null; completed: boolean }[];
  budget: { max_runs: number; max_planner_tokens: number | null };
  authorized_resources: { kind: "document" | "memory_namespace"; reference: string }[];
  next_review_at: string | null; created_at: string; updated_at: string;
  run_links: { run_id: string; goal_revision: number; state: AgentRunState; created_at: string }[];
};
export type PersonalGoalCreate = {
  objective: string; success_criteria: string[]; constraints: string[]; deadline_at: string | null;
  timezone: string; project_id?: string | null; state: "draft" | "active"; milestones: { label: string; due_at: string | null; completed: boolean }[];
  budget: { max_runs: number; max_planner_tokens: number | null }; authorized_resources: { kind: "document" | "memory_namespace"; reference: string }[]; next_review_at: string | null;
};
export type PersonalSuggestionPreferences = {
  available: boolean; enabled: boolean; delivery_available: boolean; delivery_enabled: boolean;
  event_delivery_available: boolean; event_delivery_enabled: boolean; event_timezone: string;
  model_relevance_available: boolean; dismissed_count: number;
};
export type PersonalSuggestion = {
  id: string;
  kind: "goal_review_due" | "goal_deadline_due" | "goal_schedule_due" | "goal_context_ready";
  goal_id: string; goal_revision: number; relevance_score: number; reason: string;
  due_at: string | null; action: "review_goal" | "open_automations"; context_resource_count: number;
};
export type AutomationSchedule =
  | { kind: "daily" | "weekly"; hour: number; minute: number; weekdays: string[] }
  | { kind: "once"; run_at: string }
  | { kind: "event"; grant_id: string }
  | { kind: "meeting"; grant_id: string; preparation_minutes: number; scan_interval_minutes: 5 | 10 | 15 | 30 | 60 };
export type PersonalAutomation = {
  id: string; goal_id: string; goal_revision: number; revision: number; state: "active" | "paused" | "cancelled";
  timezone: string; schedule: AutomationSchedule; run_profile: "goal" | "reminder" | "briefing" | "meeting" | "email" | "deadline" | "proactive"; connector_read_grant_ids: string[];
  tool_allowlist: ("report.create" | "document.create" | "career.create" | "social.draft" | "daily_plan.create" | "personal_plan.create" | "email.draft" | "meeting.prepare")[];
  output_language: string; overlap_policy: "skip" | "buffer_one";
  catchup_window_seconds: number; quiet_hours: { start: string; end: string } | null; expires_at: string | null;
  schedule_applied_revision: number | null; schedule_applied_enabled: boolean; schedule_error_code: string | null;
  created_at: string; updated_at: string;
};
export type AutomationHistoryItem = {
  occurrence_id: string; trigger_type: "schedule" | "event" | "meeting"; due_at: string;
  occurrence_state: string; reason: string | null; run_id: string | null; run_state: AgentRunState | null;
  run_message: string | null; run_updated_at: string | null;
};
export type MemoryPin = { fact_id: string; expected_version: number };
export type MemoryFact = {
  id: string; namespace: "profile" | "preferences" | "project" | "organization" | "writing";
  key: string; value: string; language: string; version: number; active: boolean; expires_at?: string | null;
};
export type MemoryProposal = {
  id: string; run_id: string; namespace: MemoryFact["namespace"]; key: string; value: string; language: string;
  source_refs: { source_id: string; type: string; document_id?: string; version_id?: string; sha256?: string }[];
  state: "proposed" | "accepted" | "rejected" | "expired"; accepted_fact_id: string | null;
  expires_at: string; created_at: string; reviewed_at: string | null;
};
export type AgentContext = {
  enabled: boolean;
  items: { source_id: string; label: string; excerpt: string; sha256: string; provenance: { document_id?: string; version_id?: string; grant_id?: string; snapshot_id?: string; provider?: string; capability?: string } }[];
  invalidated: { source_id: string; label: string; reason: string }[];
  memory: { facts: { namespace: string; key: string; value: string; language: string }[]; provenance: { id: string; version: number }[] };
};

export type ConnectorReadGrant = {
  id: string; connection_id: string; provider: "google" | "microsoft"; capability: "email_read" | "calendar_read";
  operation: string; version: string; purpose: "agent_context"; destination: "planner_context";
  state: "active" | "revoked" | "expired"; expires_at: string; created_at: string; revoked_at: string | null;
};
export type ConnectorReadSubscription = {
  id: string; grant_id: string; connection_id: string; provider: "google" | "microsoft";
  capability: "email_read" | "calendar_read"; kind: "gmail_pubsub" | "calendar_webhook" | "microsoft_graph_webhook";
  generation: number; state: "pending" | "active" | "renewing" | "superseded" | "revoked" | "failed";
  provider_subscription_id: string | null; provider_resource_id: string | null;
  expires_at: string | null; renew_after: string | null; attempts: number; last_error_code: string | null;
};


export type BrowserSessionState = "prepared" | "queued" | "running" | "takeover" | "cancelled" | "completed" | "expired" | "failed";
export type BrowserSession = {
  id: string; purpose: "research" | "form_prepare"; start_url: string; allowed_origins: string[];
  state: BrowserSessionState; takeover_required: boolean; takeover_reason: "login" | "mfa" | "captcha" | "webauthn" | "sensitive_input" | null; cancel_requested: boolean;
  last_url: string | null; last_title: string | null; error_code: string | null;
  created_at: string; updated_at: string; expires_at: string;
  execution: {
    worker_attached: boolean; network_revalidation_required: boolean; arbitrary_script_execution: boolean; downloads_enabled: boolean;
    page_content_trust: "untrusted"; page_content_exposed_to_planner: boolean; takeover_frame_exposed_to_planner: boolean;
    authenticated_state_available: boolean; storage_state_version: number;
    takeover_frame_available: boolean; takeover_frame_version: number; takeover_frame_updated_at: string | null;
    takeover_live_context_available: boolean; takeover_live_context_expires_at: string | null;
  };
};
export type BrowserCommand = {
  id: string; sequence: number; kind: "navigate" | "prepare_form" | "takeover_input" | "takeover_frame" | "takeover_interaction"; target_url: string | null;
  state: string; error_code: string | null; attempts: number;
  result: { final_url?: string; title?: string | null; redirect_chain?: string[]; prepared_fields?: string[]; submission_performed?: boolean; takeover_frame_version?: number; interaction_performed?: boolean };
  created_at: string; started_at: string | null; finished_at: string | null;
};
export type BrowserFormField = { by: "label" | "name"; field: string; value: string };

export type SandboxPurpose = "data_analysis" | "code_task" | "interactive_artifact";
export type SandboxArtifact = {
  id: string; filename: string; content_type: "text/html; charset=utf-8"; byte_size: number; sha256: string;
  artifact_class: "sandbox_interactive"; preview_available: true; expires_at: string;
};
export type SandboxExecution = {
  id: string; sequence: number; kind: "python"; source_sha256: string; source_bytes: number;
  state: "prepared" | "running" | "succeeded" | "failed" | "cancelled"; error_code: string | null; attempts: number;
  result: { exit_code?: number; stdout?: string; stderr?: string; elapsed_ms?: number; output_trust?: "untrusted"; artifact?: SandboxArtifact | null };
  created_at: string; started_at: string | null; finished_at: string | null;
};
export type SandboxSession = {
  id: string; purpose: SandboxPurpose; runtime: "python311";
  state: "prepared" | "queued" | "running" | "cancelled" | "completed" | "expired" | "failed";
  cancel_requested: boolean; cleanup_state: string; created_at: string; updated_at: string; expires_at: string;
  policy: { network: "none"; dependencies: []; mounts: []; resource_limits: { wall_seconds: number; cpu_seconds: number; memory_mb: number; disk_mb: number; output_bytes: number }; artifacts?: { interactive_html?: { path: string; content_type: string; max_bytes: number } } };
  execution: { executor_attached: boolean; code_executed: boolean; planner_tool_registered: false; source_trust: "untrusted" };
};
export type SandboxPreview = {
  artifact_id: string; url: string; expires_at: number;
  sandbox: { scripts: false; network: false; forms: false; privileged_api_bridge: false; workspace_credentials: false };
};

export type AgentNotification = {
  id: string; automation_id: string | null; occurrence_id: string | null; kind: string; title: string; message: string;
  state: "delivered" | "read"; visible_at: string; read_at: string | null; created_at: string;
};
export type NotificationPreferences = {
  in_app_enabled: boolean;
  automation_updates_enabled: boolean;
  browser_push_enabled: boolean;
};
export type BrowserPushConfig = {
  enabled: boolean;
  application_server_key: string;
};
export type BrowserPushSubscriptionInput = {
  endpoint: string;
  p256dh: string;
  auth: string;
  expiration_time: number | null;
};
export type NotificationDigest = {
  id: string; kind: string; title: string; count: number; unread_count: number;
  latest_at: string; notifications: (AgentNotification & { read_digest_id: string })[];
};
export type CodeReviewDecision = {
  proposal_id: string; review_sha256: string; decision: "approve" | "reject";
  decided_at: string; expires_at: string; revoked: boolean; expired: boolean;
  execution_authorized: false; code_executed: false;
};
export type CodeProposalSummary = {
  id: string; run_id: string; state: "unreviewed"; review_sha256: string;
  created_at: string; expires_at: string;
  human_review?: CodeReviewDecision;
  execution_authorized: false; code_executed: false;
};
export type CodeProposalDetail = {
  id: string; run_id: string; state: "unreviewed"; review_sha256: string;
  created_at: string; expires_at: string;
  approval_granted: false; code_executed: false;
  human_review?: CodeReviewDecision;
  proposal: {
    schema_version: 1; owner_id: string; run_id: string;
    source: string; source_sha256: string;
    input_versions: { owner_id: string; document_id: string; version_id: string; source_sha256: string }[];
    limits: { cpu_seconds: number; wall_seconds: number; memory_mb: number; disk_mb: number; stdout_bytes: number };
    egress_profile: "none"; destinations: [];
    created_at: string; expires_at: string;
  };
};

export type AgentRun = {
  id: string; persistent_goal_id: string | null; persistent_goal_revision: number | null; goal: string; output_language: string; document_ids: string[]; artifact_ids: string[];
  project_context: Record<string, unknown>; steering_revision: number;
  steering_instructions: { revision: number; instruction: string; created_at: string }[];
  action_ids: string[]; action_proposals: AgentActionProposal[];
  plan: { step_id: string; ordinal: number; tool: string | null; state: string; invocation_id: string | null; depends_on: number[] }[];
  current_step: { step_id: string; ordinal: number; tool: string | null; state: string; invocation_id: string | null } | null;
  completed_steps: { id: string; ordinal: number; tool: string | null; invocation_id: string | null }[];
  tool_results: { invocation_id: string; tool: string; status: string; resource_type: string | null; resource_id: string | null; summary: Record<string, unknown>; created_at: string }[];
  pending_approval: { invocation_id: string; step_id: string; tool: string } | null;
  retry_state: { planner_calls_used: number; planner_calls_remaining: number; planner_tokens_reserved: number; tool_steps_used: number; tool_steps_remaining: number; temporal_activity_retries_bounded: boolean };
  final_state: AgentFinalState | null;
  checkpoints: { id: string; kind: string; step_id: string | null; invocation_id: string | null; resource_type: string | null; resource_id: string | null; evidence: Record<string, unknown>; created_at: string }[];
  resume_from: string;
  evidence: { verified_receipt_count: number; verified_invocation_ids: string[]; deadline_at: string; planner_decision_count: number };
  connector_read_grant_ids: string[];
  memory_namespaces: string[]; state: AgentRunState; phase: string; message: string; error_code: string | null; cancel_requested: boolean;
  event_sequence: number; planner_calls: number; planner_tokens: number; planner_mode: string | null;
  runtime_version: number; planner_actual_tokens: number; planner_cost_microusd: number;
  decisions: { sequence: number; planner_call: number; decision: string; payload: Record<string, unknown>; model: string; prompt_sha256: string; tool_schema_sha256: string; observation_count: number; total_tokens: number | null; cost_microusd: number | null; created_at: string }[];
  created_at: string; updated_at: string; deadline_at: string;
  steps: AgentStep[]; tool_invocations: { id: string; step_id: string; tool: string; version: string; state: string; consequential: boolean; approval_required: boolean;
    receipt: { status: string; resource_type: string; resource_id: string | null; summary: Record<string, unknown>; created_at: string } | null }[];
};
export type AgentRunInput = { goal: string; document_ids: string[]; action_ids: string[]; memory_namespaces: string[]; connector_read_grant_ids: string[]; output_language: string };
export type ExternalAction = {
  id: string; connection_id: string; kind: ActionPayload["kind"];
  state: "awaiting_approval" | "queued" | "executing" | "succeeded" | "failed" | "cancelled" | "expired" | "outcome_unknown";
  preview: { account: string; provider: "google" | "microsoft" | "linkedin" | "opentable"; payload: ActionPayload; attachments?: ActionAttachment[]; shared_artifact?: ActionAttachment; document_sharing?: { source: string; access: "reader"; notifications: "recipient" }; reply_context?: { parent_action_id: string; root_action_id: string; thread_id: string; parent_message_id: string; parent_provider_id: string; references: string[] }; source_binding?: { type: "negotiation_proposal"; proposal_id: string; proposal_hash: string; case_id: string; case_revision: number; history_sequence: number }; transaction_binding?: { transaction_id: string; transaction_revision: number; terms_revision: number; terms_sha256: string }; transaction?: ({ class: "binding_negotiation_commitment"; approval: "exact_final_terms"; changed_terms: "fresh_preview_required"; uncertain_outcome: "do_not_retry"; provider_idempotency: "provider_specific_only" } | { class: "restaurant_reservation"; approval: "exact_final_terms"; changed_terms: "fresh_preview_required"; uncertain_outcome: "do_not_retry"; provider_idempotency: "provider_specific_only"; transaction_binding: "required" }); expires_at: string; calendar: string | null; guest_notifications: string | null };
  preview_hash: string; message: string; error_code: string | null; created_at: string; expires_at: string;
  approved_at: string | null; finished_at: string | null;
  receipt: { provider: string; provider_id?: string; thread_id?: string; status: string; confirmed_at?: string; accepted_at?: string; message_id?: string; recipient?: string; access?: string; artifact_sha256?: string; author?: string; visibility?: string; confirmation_number?: number; restaurant_id?: number; restaurant_name?: string; date_time?: string; time_zone?: string; party_size?: number; reservation_attribute?: string; dining_area_id?: number | null; environment?: string | null; manage_reservation_url?: string | null; booking_policy_message?: string | null; provider_request_id?: string | null; payment_required?: boolean } | null;
  audit?: { action: string; created_at: string }[];
};
export type NegotiationLimit = { name: string; comparison: "at_most" | "at_least" | "exact" | "avoid"; value: string };
export type NegotiationOfferTerm = { name: string; value: string };
export type TransactionState = "draft" | "terms_ready" | "awaiting_review" | "awaiting_approval" | "approved" | "executing" | "confirmed" | "cancelled" | "expired" | "failed" | "outcome_unknown";
export type TransactionPrice = {
  currency: string; subtotal_minor: number; tax_minor: number; fees_minor: number;
  shipping_minor: number; discount_minor: number; total_minor: number;
};
export type TransactionTerm = { name: string; value: string };
export type TransactionRecord = {
  id: string; transaction_kind: string; provider: "internal" | string; connection_id: string | null;
  provider_account_ref: string | null; state: TransactionState; revision: number; current_terms_revision: number | null;
  currency: string | null; counterparty: string | null; expires_at: string | null; created_at: string; updated_at: string;
};
export type TransactionTermsSnapshot = {
  transaction_id: string; revision: number; terms: TransactionTerm[]; price: TransactionPrice;
  currency: string; total_minor: number; terms_sha256: string; provider_quote_id: string | null;
  quoted_at: string; quote_expires_at: string; created_at: string;
};
export type TransactionEvent = {
  sequence: number; revision: number; state: TransactionState; event_type: string;
  details: Record<string, unknown>; created_at: string;
};
export type TransactionSurface = {
  transaction: TransactionRecord; terms: TransactionTermsSnapshot | null; events: TransactionEvent[];
  execution: { available: false; boundary: "external_action_only" };
};
export type TransactionExecutionLink = {
  id: string; transaction_id: string; transaction_revision: number; terms_revision: number;
  terms_sha256: string; external_action_id: string; preview_hash: string;
  provider: string; action_kind: string; created_at: string;
};
export type TransactionReconciliationEvidence = {
  id: string; sequence: number; transaction_revision: number; external_action_id: string;
  action_state: ExternalAction["state"]; provider: string; action_kind: string; preview_hash: string;
  receipt: Record<string, unknown> | null; receipt_sha256: string | null; error_code: string | null;
  evidence_sha256: string; action_finished_at: string | null; observed_at: string;
};
export type TransactionExecutionSurface = {
  transaction: TransactionRecord;
  link: TransactionExecutionLink | null;
  evidence: TransactionReconciliationEvidence[];
  reconciliation: { available: boolean; mode?: "read_only_provider_receipt" | null };
};
export type TransactionCreate = {
  transaction_kind: string; counterparty: string; currency?: string | null; expires_at?: string | null;
};
export type TransactionTermsInput = {
  terms: TransactionTerm[]; price: TransactionPrice; provider_quote_id?: string | null;
  quoted_at: string; quote_expires_at: string;
};

export type RestaurantReservationRequest = {
  restaurant_id: number; restaurant_name: string; date_time: string; time_zone: string; party_size: number;
  reservation_attribute: "default" | "hightop" | "bar" | "counter" | "outdoor"; dining_area_id?: number | null;
  environment?: "Indoor" | "Outdoor" | null; guest_first_name: string; guest_last_name: string; guest_email: string;
  guest_phone_number: string; guest_phone_country_code: string; special_request?: string; opentable_terms_accepted: true; opentable_terms_version?: "2026-07-22"; guest_contact_sharing_approved: true;
};
export type RestaurantReservationSurface = TransactionSurface & {
  reservation: {
    transaction_id: string; request: RestaurantReservationRequest; request_sha256: string;
    availability: Record<string, unknown>; availability_sha256: string; observed_at: string; created_at: string;
  };
};

export type NegotiationOffer = {
  id: string; sequence: number; direction: "ours" | "theirs"; kind: "proposal" | "counteroffer" | "commitment" | "response";
  summary: string; terms: NegotiationOfferTerm[]; external_action_id: string | null; occurred_at: string; created_at: string;
};
export type NegotiationProposal = {
  id: string; case_id: string; case_revision: number; history_sequence: number;
  kind: "proposal" | "counteroffer" | "response"; output_language: string;
  summary: string; terms: NegotiationOfferTerm[]; message: string; rationale: string; risk_notes: string[];
  proposal_hash: string; state: "suggested" | "promoted" | "dismissed" | "expired" | "stale";
  promoted_action_id: string | null; promoted_at: string | null;
  model: string; prompt_sha256: string; created_at: string; expires_at: string; reviewed_at: string | null;
};
export type NegotiationCase = {
  id: string; connection_id: string; provider: "google" | "microsoft";
  counterparty_name: string; counterparty_address: string; subject: string; objective: string;
  limits: NegotiationLimit[]; revision: number; state: "active" | "paused" | "closed" | "cancelled";
  created_at: string; updated_at: string; offers: NegotiationOffer[]; proposals: NegotiationProposal[];
};
export type NegotiationCaseCreate = {
  connection_id: string; counterparty_name: string; counterparty_address: string;
  subject: string; objective: string; limits: NegotiationLimit[];
};

export type CellFormat = "text" | "number" | "integer" | "percent";
export type TablePreview = { columns: { id: string; label: string; format: CellFormat; aggregate: string; calculated: boolean }[]; rows: (string | number | null)[][]; totals: (number | null)[] };
export type CoworkerDraft = DraftMetadata & (
  | { kind?: never; report: { title: string; summary: string; sections: { heading: string; paragraphs: string[]; source_ids: string[] }[] }; email: EmailDraft }
  | { kind: "email"; email: EmailDraft; source_ids: string[] }
  | { kind: "document"; document: { title: string; summary: string; sections: WorkSection[] } }
  | { kind: "social"; title: string; posts: { platform: "facebook" | "linkedin" | "other"; label: string; text: string; suggested_timing: string | null; source_ids: string[] }[] }
  | { kind: "meeting"; title: string; summary: string; labels: { notes: string; decisions: string; actions: string; owner: string; deadline: string; recorded: string; suggested: string };
      notes: { text: string; source_ids: string[] }[]; decisions: { text: string; source_ids: string[] }[];
      actions: { text: string; owner: string | null; deadline: string | null; basis: "recorded" | "suggested"; source_ids: string[] }[] }
  | { kind: "plan"; title: string; overview: string; labels: Record<"high" | "normal" | "low" | "provided" | "suggested", string>;
      items: { task: string; when: string; priority: "high" | "normal" | "low"; basis: "provided" | "suggested"; source_ids: string[] }[] }
  | { kind: "presentation"; title: string; slides: { layout: "cover" | "content" | "chart"; title: string; bullets: string[]; speaker_notes: string; source_ids: string[];
      chart: { kind: "bar" | "line"; categories: string[]; series: { label: string; values: number[] }[]; unit: string } | null }[] }
  | { kind: "spreadsheet"; title: string; summary: string; summary_label: string; sheet_name: string; source_ids: string[]; chart: { title: string } | null }
  | { kind: "research"; title: string; labels: Record<"sources" | "evidence" | "retrieved" | "source_date" | "undated" | "gaps", string>;
      findings: { heading: string; text: string; citations: { source_id: string; quote: string }[] }[] }
);
export type CoworkerTask = {
  id: string; state: TaskState; phase: string; message: string; error_code: string | null;
  instruction: string; output_language: string; created_at: string; event_sequence: number;
  skill_id?: SkillId; workflow_version?: string;
  input: { notes: string; document_ids: string[]; research?: ResearchOptions } | null;
  artifacts: Artifact[]; usage: { model_attempts: number; accounted_tokens: number };
  draft: CoworkerDraft | null;
  preview?: TablePreview | null;
  sources: ResearchSource[];
  research?: (ResearchOptions & { retrieved_at: string; skipped_results: number }) | null;
};
export type ProjectResource = { resource_type: "conversation" | "document"; resource_id: string; title: string };
export type ProjectRecord = { id: string; name: string; description: string; revision: number; created_at: string; updated_at: string; conversation_count?: number };
export type ProjectDetail = ProjectRecord & { resources: ProjectResource[] };
export type GitHubStatus = { enabled: boolean };
export type GitHubRepository = {
  id: number; full_name: string; default_branch: string; private: boolean;
  permissions: { pull?: boolean; push?: boolean; admin?: boolean };
};
export type GitHubInstallation = {
  id: string; github_user_id: number; installation_id: number; github_login: string; account_login: string;
  account_type: string; permissions: Record<string, string>; active: boolean;
};
export type GitHubRepositoryBinding = {
  id: string; project_id: string; installation_record_id: string; github_user_id: number; repository_id: number;
  full_name: string; default_branch: string; permissions: Record<string, unknown>;
  can_read_contents: boolean; can_write_contents: boolean; active: boolean; updated_at: string;
};
export type GitHubRepositoryTree = {
  repository: string; branch: string; commit_sha: string;
  files: { path: string; sha: string; size: number }[]; truncated: boolean;
};
export type GitHubRepositoryFile = {
  repository: string; branch: string; commit_sha: string; path: string;
  content: string; blob_sha: string; sha256: string; byte_size: number;
};
export type FlyCodeStatus = {
  generation_enabled: boolean; repository_execution_enabled: boolean; automated_repair_enabled: boolean;
  github_write_enabled: false; max_workspace_files: number; max_workspace_bytes: number; max_patch_files: number;
  supported_test_profiles?: string[]; qualified_test_profiles?: string[]; max_repair_attempts?: number;
};
export type FlyFileOrigin = { repository: string; branch: string; commit_sha: string; blob_sha: string; source_sha256: string };
export type FlyWorkspaceFile = {
  path: string; document_id: string; version_id: string; sha256: string; byte_size: number;
  origin: FlyFileOrigin | null; content: string;
};
export type FlyWorkspaceManifest = {
  project_id: string; revision: number; sha256: string; repository: string; branch: string; commit_sha: string;
  files: FlyWorkspaceFile[];
  application?: { proposal_id: string; review_sha256: string; applied_revision: number; applied_manifest_sha256: string };
};
export type FlyWorkspaceSync = {
  expected_revision: number; repository: string; branch: string; commit_sha: string;
  files: Array<Omit<FlyWorkspaceFile, "content">>;
};
export type FlyPatchChange = {
  path: string; operation: "create" | "update" | "delete"; rationale: string;
  before_sha256: string | null; after_sha256: string | null; diff: string;
};
export type FlyPatchProposal = {
  id: string; state: "generating" | "unreviewed" | "applied" | "failed" | "rejected" | "expired";
  summary: string; base_revision: number; base_manifest_sha256: string; review_sha256: string;
  file_summaries: Array<Omit<FlyPatchChange, "diff"> & { after_byte_size: number }>;
  changes?: FlyPatchChange[]; repair_of_execution_id: string | null; repair_attempt: number;
  review: { decision: "approve" | "reject"; review_sha256: string; expires_at: string; revoked_at: string | null } | null;
  created_at: string; expires_at: string; applied_revision: number | null; applied_manifest_sha256?: string | null;
};
export type FlyTestProfile = "python_unittest" | "python_stdio_v1";
export type FlyStdioPlan = {
  case_manifest_path: string; case_manifest_sha256: string; plan_sha256: string; entrypoint: string;
  case_manifest_version_id: string; case_ids: string[]; declared_cases: number;
};
export type FlyRepositoryTest = Omit<SandboxExecution, "kind" | "state" | "result"> & {
  kind: "repository_test"; state: SandboxExecution["state"] | "expired";
  fly_project_id: string; fly_workspace_revision: number; fly_manifest_sha256: string; fly_patch_proposal_id: string | null;
  test_profile?: FlyTestProfile | null; stdio_plan?: FlyStdioPlan | null;
  result: SandboxExecution["result"] & {
    stdout_sha256?: string; stderr_sha256?: string; executor_contract?: string;
    test_result_verified?: boolean; test_evidence_trust?: "untrusted_framework_report" | "trusted_stdio_supervisor";
    test_runners?: Array<{ kind: string; files: string[] }>;
    repository_test?: { version: number; profile: string; tests_run: number; failures: number; errors: number; skipped: number; outcome: string;
      declared_cases?: number; case_manifest_path?: string; case_manifest_sha256?: string; plan_sha256?: string;
      snapshot_sha256?: string; attempt?: number; entrypoint?: string;
      cases?: Array<{ id: string; exit_code: number; stdout_bytes: number; stdout_sha256: string;
        stderr_bytes: number; stderr_sha256: string; elapsed_ms: number; passed: boolean }> };
  };
};
export type FlyTestOptions = { profile: FlyTestProfile; case_manifest_path?: string };
export type FlyTestAdmission = { session_id: string; session: SandboxSession; execution: FlyRepositoryTest; idempotent: boolean };
export type Workspace = {
  account_id: string; workspace_name: string; preferences: { language?: string; writing_goal?: string; tone_goal?: string; personal_dictionary?: string[] };
  usage: { tasks_today: number }; limits: { daily_tasks: number; upload_bytes: number };
};
export type SourceDocument = { id: string; version_id?: string; filename: string; kind?: string; state: string; byte_size: number; sha256?: string; created_at?: string };
export type TaskInput = { skill_id?: SkillId; instruction: string; notes: string; document_ids: string[]; output_language: string; research?: ResearchOptions };
export type ProgressEvent = { sequence: number; state: TaskState; phase: string; message: string };
export const terminal = (state: TaskState) => ["completed", "needs_input", "failed", "cancelled"].includes(state);

export class WorkspaceError extends Error {
  constructor(message: string, readonly status = 0, readonly code?: string) { super(message); }
}

export function sourceLink(value?: string): string | undefined {
  if (!value || value.length > 2048 || /[\s\\\x00-\x1f\x7f]/.test(value)) return;
  try {
    if (/[\x00-\x1f\x7f\\]/.test(decodeURIComponent(value))) return;
    const url = new URL(value);
    if (!["https:", "http:"].includes(url.protocol) || url.username || url.password || url.port ||
        !/^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}$/.test(url.hostname) ||
        /\.(localhost|local|internal|lan|home|invalid|test|onion)$/.test(url.hostname)) return;
    return url.href;
  } catch { return; }
}

export function trustedBase(base: string): string {
  if (base === "" || base === "/backend") return base;
  const value = new URL(base);
  if ((value.protocol !== "https:" && !(value.protocol === "http:" && ["localhost", "127.0.0.1", "[::1]"].includes(value.hostname))) ||
      value.username || value.password || value.search || value.hash) {
    throw new Error("Workspace API must use a configured HTTPS origin.");
  }
  return value.href.replace(/\/$/, "");
}

const identifier = (value: string) => {
  if (!/^[a-f0-9-]{36}$/i.test(value)) throw new WorkspaceError("This workspace item is invalid.");
  return value;
};

const codeReviewRequestKey = (value: string) => {
  if (!/^[A-Za-z0-9_.:-]{8,110}$/.test(value)) throw new WorkspaceError("The model review request key is invalid.");
  return value;
};

const digestIdentifier = (value: string) => {
  if (!/^[a-f0-9]{64}$/.test(value)) throw new WorkspaceError("This suggestion is invalid.");
  return value;
};

export function parseProgress(frame: string): ProgressEvent | null {
  const data = frame.split("\n").filter(line => line.startsWith("data:")).map(line => line.slice(5).trim()).join("\n");
  if (!data) return null;
  const value = JSON.parse(data) as ProgressEvent;
  if (!Number.isSafeInteger(value.sequence) || value.sequence < 1 || typeof value.message !== "string" ||
      typeof value.phase !== "string" || !["queued", "running", "cancelling", "completed", "needs_input", "failed", "cancelled"].includes(value.state)) {
    throw new WorkspaceError("The progress connection was interrupted.");
  }
  return value;
}

export function pause(ms: number, signal: AbortSignal) {
  return new Promise<void>((resolve, reject) => {
    if (signal.aborted) { reject(new DOMException("Aborted", "AbortError")); return; }
    const done = () => { signal.removeEventListener("abort", cancel); resolve(); };
    const timer = setTimeout(done, ms);
    const cancel = () => { clearTimeout(timer); signal.removeEventListener("abort", cancel); reject(new DOMException("Aborted", "AbortError")); };
    signal.addEventListener("abort", cancel, { once: true });
  });
}

export type WorkspaceManifest = {
  schema_version: number; workspace_id: string; workspace_name: string;
  revision_sha256: string;
  documents: Array<{
    document_id: string; version_id: string; name: string;
    version: number; sha256: string; available: boolean; trust: "untrusted_source";
  }>;
  artifacts: Array<{
    artifact_id: string; name: string; sha256: string;
    available: boolean; trust: "untrusted_source";
  }>;
  memory: Array<{ fact_id: string; namespace: string; key: string; version: number; active: boolean }>;
  truncated: { documents: boolean; artifacts: boolean; memory: boolean };
};

export type ConversationRecord = {
  id: string; title: string; message_sequence: number; created_at: string; updated_at: string;
};
export type GroundedReplySource = { source_id: string; label: string; resource_type: "document_version" | "artifact" };
export type AssistantReply = { state: "generating" | "completed" | "failed" | "interrupted"; text: string; error?: string | null; context_truncated?: boolean; started_at?: string; completed_at?: string; sources?: GroundedReplySource[] };
export type TaskBrief = {
  objective: string; constraints: string[]; deliverables: string[];
  source_ids: string[]; output_language: string;
  relevant_message_ids?: string[] | null;
  interaction_language?: string | null;
  source_languages?: string[] | null;
  timezone?: string | null;
  deliverable_languages?: Record<string, string> | null;
};
export type TaskBriefPreview = {
  state: "ready" | "needs_input"; brief: TaskBrief | null;
  canonical_digest: string | null; question?: string | null;
  selected_sources?: Array<Record<string, unknown>>;
  project_context?: Record<string, unknown>;
  memory_pins?: MemoryPin[];
};
export type ConversationMessageRecord = {
  assistant_reply?: AssistantReply | null;
  id: string; conversation_id: string; sequence: number; text: string;
  selected_sources: Array<Record<string, unknown>>;
  resource_links: Array<{ resource_type: string; resource_id: string }>;
  created_at: string;
};
export type ConversationActivityRecord = {
  message_id: string; sequence: number; run_id: string; state: string; phase: string;
  cancel_requested: boolean; event_sequence: number; steering_revision: number; runtime_version: number;
  updated_at: string; detail: string;
};

export class CoworkerClient {
  private readonly base: string;
  constructor(base: string, private readonly getToken: () => Promise<string | null>) {
    // Build configuration only. Never use the writing editor's localStorage
    // API override for authenticated workspace traffic.
    this.base = trustedBase(base);
  }

  private async headers(extra?: HeadersInit) {
    const token = await this.getToken();
    if (!token) throw new WorkspaceError("Please sign in again to continue.", 401);
    const headers = new Headers(extra);
    headers.set("Authorization", "Bearer " + token);
    return headers;
  }

  private async response(path: string, options: RequestInit = {}, timeout = 20000) {
    if (!path.startsWith("/api/v1/") || path.includes("..") || path.includes("\\")) throw new WorkspaceError("Invalid workspace route.");
    const response = await fetchWithTimeout(this.base + path, {
      ...options, headers: await this.headers(options.headers), credentials: "omit", redirect: "error", cache: "no-store",
    }, timeout);
    if (!response.ok) {
      const body = await response.json().catch(() => null);
      throw new WorkspaceError(typeof body?.error?.message === "string" ? body.error.message : "Your workspace could not be reached. Please try again.", response.status,
        typeof body?.error?.code === "string" ? body.error.code : undefined);
    }
    return response;
  }

  private async json<T>(path: string, options: RequestInit = {}): Promise<T> {
    return (await this.response(path, options)).json() as Promise<T>;
  }
  runtimeManifest(signal?: AbortSignal) {
    return this.json<{
      capabilities: { agent_runtime?: boolean; runtime_v3?: boolean; conversation_replies?: boolean; grounded_conversation_replies?: boolean; projects?: boolean; fly_github?: boolean };
      editor_route_support?: {
        conversation_task_briefs?: boolean;
        weekly_briefing_create?: boolean;
        document_metadata?: boolean;
        artifact_metadata?: boolean;
      };
    }>("/api/v1/runtime-manifest?editor_route_support=true", { signal });
  }
  async replyToConversationMessageStream(
    id: string, messageId: string, sequence: number,
    onUpdate: (reply: AssistantReply) => void, signal?: AbortSignal, projectId?: string,
  ): Promise<AssistantReply> {
    const response = await this.response(
      `/api/v1/conversations/${identifier(id)}/messages/${identifier(messageId)}/reply/stream`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json", "Accept": "text/event-stream" },
        signal,
        body: JSON.stringify({ expected_sequence: sequence, ...(projectId ? { project_id: identifier(projectId) } : {}) }),
      },
      75000,
    );
    if (!response.headers.get("content-type")?.toLowerCase().includes("text/event-stream") || !response.body) {
      throw new WorkspaceError("The AI reply stream is unavailable. Check the reply again.");
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let current: AssistantReply | null = null;
    let final: AssistantReply | null = null;
    let replyBytes = 0;

    const processFrame = (frame: string) => {
      let event = "message";
      const data: string[] = [];
      for (const line of frame.split("\n")) {
        if (line.startsWith(":")) continue;
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""));
      }
      if (!data.length || event === "keepalive") return;
      let value: unknown;
      try { value = JSON.parse(data.join("\n")); }
      catch { throw new WorkspaceError("The AI reply stream contained an invalid event."); }

      if (event === "snapshot" || event === "final") {
        if (!value || typeof value !== "object") throw new WorkspaceError("The AI reply stream contained an invalid reply.");
        const reply = value as AssistantReply;
        if (!["generating", "completed", "failed", "interrupted"].includes(reply.state) ||
            typeof reply.text !== "string" ||
            (reply.error !== undefined && reply.error !== null && typeof reply.error !== "string")) {
          throw new WorkspaceError("The AI reply stream contained an invalid reply.");
        }
        if (reply.sources !== undefined && (
          !Array.isArray(reply.sources) || reply.sources.length > 5 ||
          new Set(reply.sources.map(source => source.source_id)).size !== reply.sources.length ||
          reply.sources.some(source => !source || typeof source !== "object" ||
            !/^src-[1-5]$/.test(source.source_id) ||
            typeof source.label !== "string" || source.label.length > 160 ||
            !["document_version", "artifact"].includes(source.resource_type))
        )) throw new WorkspaceError("The AI reply contains invalid source references.");
        replyBytes = new TextEncoder().encode(reply.text).length;
        if (replyBytes > 16000) throw new WorkspaceError("The AI reply exceeded the allowed size.");
        if (event === "final" && reply.state === "generating") {
          throw new WorkspaceError("The AI reply stream ended before completion.");
        }
        current = reply;
        if (event === "final") final = reply;
        onUpdate(reply);
        return;
      }
      if (event === "delta") {
        if (!value || typeof value !== "object" || typeof (value as { delta?: unknown }).delta !== "string" ||
            !current || current.state !== "generating") {
          throw new WorkspaceError("The AI reply stream contained an unexpected text delta.");
        }
        const delta = (value as { delta: string }).delta;
        replyBytes += new TextEncoder().encode(delta).length;
        if (replyBytes > 16000) throw new WorkspaceError("The AI reply exceeded the allowed size.");
        current = { ...current, text: current.text + delta };
        onUpdate(current);
        return;
      }
      if (event === "error") {
        const message = value && typeof value === "object" && typeof (value as { error?: unknown }).error === "string"
          ? (value as { error: string }).error : "The AI reply could not be completed.";
        throw new WorkspaceError(message);
      }
    };

    try {
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        buffer = buffer.replace(/\r\n/g, "\n");
        let boundary: number;
        while ((boundary = buffer.indexOf("\n\n")) >= 0) {
          const frame = buffer.slice(0, boundary);
          if (frame.length > 65536) throw new WorkspaceError("The AI reply stream event was too large.");
          processFrame(frame);
          buffer = buffer.slice(boundary + 2);
        }
        if (buffer.length > 65536) throw new WorkspaceError("The AI reply stream event was too large.");
      }
      buffer += decoder.decode();
      if (buffer.trim()) processFrame(buffer);
      if (!current) throw new WorkspaceError("The AI reply stream ended without a reply.");
      return final ?? current;
    } finally {
      try { await reader.cancel(); } catch { /* The stream may already be closed. */ }
      reader.releaseLock();
    }
  }

  async replyToConversationMessage(id: string, messageId: string, sequence: number, signal?: AbortSignal, projectId?: string) {
    return (await this.response(`/api/v1/conversations/${identifier(id)}/messages/${identifier(messageId)}/reply`, {
      method: "POST", headers: { "Content-Type": "application/json" }, signal,
      body: JSON.stringify({ expected_sequence: sequence, ...(projectId ? { project_id: identifier(projectId) } : {}) }),
    }, 75000)).json() as Promise<AssistantReply>;
  }
  workspaceManifest(signal?: AbortSignal) {
    return this.json<WorkspaceManifest>("/api/v1/workspace-manifest", { signal });
  }
  projects(signal?: AbortSignal) { return this.json<{ items: ProjectRecord[] }>("/api/v1/projects", { signal }); }
  project(id: string, signal?: AbortSignal) { return this.json<ProjectDetail>(`/api/v1/projects/${identifier(id)}`, { signal }); }
  flyCodeStatus(signal?: AbortSignal) { return this.json<FlyCodeStatus>("/api/v1/fly/code/status", { signal }); }
  flyWorkspace(projectId: string, signal?: AbortSignal) {
    return this.json<FlyWorkspaceManifest>(`/api/v1/projects/${identifier(projectId)}/fly/workspace`, { signal });
  }
  syncFlyWorkspace(projectId: string, payload: FlyWorkspaceSync) {
    return this.json<Omit<FlyWorkspaceManifest, "files"> & { files: Array<Pick<FlyWorkspaceFile, "path" | "sha256" | "byte_size" | "origin">> }>(
      `/api/v1/projects/${identifier(projectId)}/fly/workspace`,
      { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) },
    );
  }
  flyPatchProposals(projectId: string, signal?: AbortSignal) {
    return this.json<FlyPatchProposal[]>(`/api/v1/projects/${identifier(projectId)}/fly/patch-proposals`, { signal });
  }
  generateFlyPatch(projectId: string, revision: number, instruction: string, key: string) {
    return this.response(`/api/v1/projects/${identifier(projectId)}/fly/patch-proposals/generate`, {
      method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": codeReviewRequestKey(key) },
      body: JSON.stringify({ expected_revision: revision, instruction }),
    }, 75000).then(response => response.json() as Promise<FlyPatchProposal>);
  }
  flyPatchProposal(projectId: string, proposalId: string, signal?: AbortSignal) {
    return this.json<FlyPatchProposal>(`/api/v1/projects/${identifier(projectId)}/fly/patch-proposals/${identifier(proposalId)}`, { signal });
  }
  reviewFlyPatch(projectId: string, proposalId: string, digest: string, decision: "approve" | "reject") {
    return this.json<FlyPatchProposal>(`/api/v1/projects/${identifier(projectId)}/fly/patch-proposals/${identifier(proposalId)}/review`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ review_sha256: digestIdentifier(digest), decision }),
    });
  }
  applyFlyPatch(projectId: string, proposalId: string, digest: string) {
    return this.json<FlyWorkspaceManifest>(`/api/v1/projects/${identifier(projectId)}/fly/patch-proposals/${identifier(proposalId)}/apply`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ review_sha256: digestIdentifier(digest) }),
    });
  }
  flyRepositoryTests(projectId: string, signal?: AbortSignal) {
    return this.json<{ items: FlyRepositoryTest[] }>(`/api/v1/projects/${identifier(projectId)}/fly/tests`, { signal });
  }
  flyRepositoryTest(projectId: string, executionId: string, signal?: AbortSignal) {
    return this.json<FlyRepositoryTest>(`/api/v1/projects/${identifier(projectId)}/fly/tests/${identifier(executionId)}`, { signal });
  }
  runFlyRepositoryTests(projectId: string, revision: number, key: string, proposalId?: string, options?: FlyTestOptions) {
    return this.json<FlyTestAdmission>(`/api/v1/projects/${identifier(projectId)}/fly/tests`, {
      method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": codeReviewRequestKey(key) },
      body: JSON.stringify({ expected_revision: revision, ...(proposalId ? { patch_proposal_id: identifier(proposalId) } : {}),
        ...(options ? { profile: options.profile, ...(options.case_manifest_path ? { case_manifest_path: options.case_manifest_path } : {}) } : {}) }),
    });
  }
  cancelFlyRepositoryTest(projectId: string, executionId: string) {
    return this.json<FlyRepositoryTest>(`/api/v1/projects/${identifier(projectId)}/fly/tests/${identifier(executionId)}`, { method: "DELETE" });
  }
  generateFlyRepair(projectId: string, executionId: string, key: string) {
    return this.response(`/api/v1/projects/${identifier(projectId)}/fly/tests/${identifier(executionId)}/repair`, {
      method: "POST", headers: { "Idempotency-Key": codeReviewRequestKey(key) },
    }, 75000).then(response => response.json() as Promise<FlyPatchProposal>);
  }
  githubStatus(signal?: AbortSignal) {
    return this.json<GitHubStatus>("/api/v1/github/status", { signal });
  }
  githubStart(projectId: string) {
    return this.json<{ authorization_url: string; expires_in_seconds: number }>(
      `/api/v1/projects/${identifier(projectId)}/github/connect/start`,
      { method: "POST" },
    );
  }
  githubFinishOAuth(code: string, state: string) {
    return this.json<{ github_login: string; github_user_id: number; install_url: string; state: string; expires_in_seconds: number }>(
      "/api/v1/github/connect/finish",
      { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code, state }) },
    );
  }
  githubCompleteInstall(state: string, installationId: number) {
    return this.json<{ project_id: string; installation: GitHubInstallation; repositories: GitHubRepository[] }>(
      "/api/v1/github/connect/complete",
      { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ state, installation_id: installationId }) },
    );
  }
  githubInstallations(signal?: AbortSignal) {
    return this.json<{ items: GitHubInstallation[] }>("/api/v1/github/installations", { signal });
  }
  githubRepositories(installationRecordId: string, signal?: AbortSignal) {
    return this.json<{ installation: string; repositories: GitHubRepository[] }>(
      `/api/v1/github/installations/${identifier(installationRecordId)}/repositories`, { signal },
    );
  }
  githubRepository(projectId: string, signal?: AbortSignal) {
    return this.json<{ repository: GitHubRepositoryBinding | null }>(
      `/api/v1/projects/${identifier(projectId)}/github/repository`, { signal },
    );
  }
  githubBindRepository(projectId: string, installationRecordId: string, repositoryId: number, expectedRevision: number) {
    return this.json<GitHubRepositoryBinding>(
      `/api/v1/projects/${identifier(projectId)}/github/repository`,
      { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({
        installation_record_id: identifier(installationRecordId), repository_id: repositoryId, expected_revision: expectedRevision,
      }) },
    );
  }
  githubDisconnectRepository(projectId: string) {
    return this.json<{ message: string }>(`/api/v1/projects/${identifier(projectId)}/github/repository`, { method: "DELETE" });
  }
  githubDisconnectInstallation(installationRecordId: string) {
    return this.json<{ message: string }>(`/api/v1/github/installations/${identifier(installationRecordId)}`, { method: "DELETE" });
  }
  githubRepositoryTree(projectId: string, signal?: AbortSignal) {
    return this.json<GitHubRepositoryTree>(`/api/v1/projects/${identifier(projectId)}/github/repository/tree`, { signal });
  }
  githubRepositoryFile(projectId: string, path: string, commitSha: string, signal?: AbortSignal) {
    return this.json<GitHubRepositoryFile>(
      `/api/v1/projects/${identifier(projectId)}/github/repository/file?path=${encodeURIComponent(path)}&commit_sha=${encodeURIComponent(commitSha)}`, { signal },
    );
  }
  createProject(name: string, description: string, key: string) {
    return this.json<ProjectRecord>("/api/v1/projects", { method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": key }, body: JSON.stringify({ name, description }) });
  }
  editProject(id: string, name: string, description: string, revision: number) {
    return this.json<ProjectRecord>(`/api/v1/projects/${identifier(id)}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name, description, expected_revision: revision }) });
  }
  linkProjectResource(id: string, resourceType: "conversation" | "document", resourceId: string, revision: number) {
    return this.json<ProjectDetail>(`/api/v1/projects/${identifier(id)}/resources`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ resource_type: resourceType, resource_id: identifier(resourceId), expected_revision: revision }) });
  }
  unlinkProjectResource(id: string, resourceType: "conversation" | "document", resourceId: string, revision: number) {
    return this.json<ProjectDetail>(`/api/v1/projects/${identifier(id)}/resources/${resourceType}/${identifier(resourceId)}`, { method: "DELETE", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ expected_revision: revision }) });
  }
  deleteProject(id: string, revision: number) {
    return this.json<{ message: string }>(`/api/v1/projects/${identifier(id)}`, { method: "DELETE", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ expected_revision: revision }) });
  }
  conversations(signal?: AbortSignal) {
    return this.json<{ items: ConversationRecord[] }>("/api/v1/conversations", { signal });
  }
  conversation(id: string, signal?: AbortSignal) {
    return this.json<ConversationRecord>(`/api/v1/conversations/${identifier(id)}`, { signal });
  }
  createConversation(title: string, key: string) {
    return this.json<ConversationRecord>("/api/v1/conversations", {
      method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": key },
      body: JSON.stringify({ title }),
    });
  }
  renameConversation(id: string, title: string, expectedUpdatedAt: string) {
    return this.json<ConversationRecord>(`/api/v1/conversations/${identifier(id)}`, {
      method: "PATCH", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title, expected_updated_at: expectedUpdatedAt }),
    });
  }
  conversationMessages(id: string, signal?: AbortSignal) {
    return this.json<{ items: ConversationMessageRecord[]; next_cursor: number }>(
      `/api/v1/conversations/${identifier(id)}/messages`, { signal });
  }
  async conversationHistory(id: string, signal?: AbortSignal) {
    // Existing API is cursor-paginated; never silently hide recent messages
    // once the first page reaches 50 items.
    const items: ConversationMessageRecord[] = [];
    let cursor = 0;
    for (let page = 0; page < 20; page += 1) {
      const batch = await this.json<{ items: ConversationMessageRecord[]; next_cursor: number }>(
        `/api/v1/conversations/${identifier(id)}/messages?after=${cursor}&limit=100`, { signal });
      items.push(...batch.items);
      if (batch.items.length < 100) return { items, next_cursor: batch.next_cursor };
      if (batch.next_cursor <= cursor) throw new WorkspaceError("Conversation pagination did not advance.");
      cursor = batch.next_cursor;
    }
    return { items, next_cursor: cursor };
  }
  appendConversationMessage(id: string, text: string, key: string, selectedResourceIds: string[] = []) {
    return this.json<ConversationMessageRecord>(`/api/v1/conversations/${identifier(id)}/messages`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, client_request_key: key, selected_resource_ids: selectedResourceIds }),
    });
  }
  proposeConversationTaskBrief(id: string, messageId: string, sequence: number, projectId?: string | null, signal?: AbortSignal, referenceMessageId?: string) {
    return this.json<TaskBriefPreview>(
      "/api/v1/conversations/" + identifier(id) + "/messages/" + identifier(messageId) + "/task-brief/propose", {
        signal, method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ expected_sequence: sequence,
          ...(referenceMessageId ? { reference_message_id: identifier(referenceMessageId) } : {}),
          ...(projectId ? { project_id: identifier(projectId) } : {}) }),
      });
  }
  previewConversationTaskBrief(id: string, messageId: string, sequence: number, brief: TaskBrief,
                               projectId?: string | null, memoryPins?: MemoryPin[], signal?: AbortSignal) {
    return this.json<TaskBriefPreview>(
      "/api/v1/conversations/" + identifier(id) + "/messages/" + identifier(messageId) + "/task-brief/preview", {
        signal, method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ expected_sequence: sequence, brief,
          ...(projectId ? { project_id: identifier(projectId) } : {}),
          ...(memoryPins !== undefined ? { memory_pins: memoryPins } : {}) }),
      });
  }
  dispatchConversationMessage(id: string, messageId: string, sequence: number,
                              projectId?: string | null, memoryPins?: MemoryPin[],
                              reviewedBrief?: TaskBrief, canonicalDigest?: string) {
    return this.json<{ run_id: string; state: string; replayed: boolean }>(
      `/api/v1/conversations/${identifier(id)}/messages/${identifier(messageId)}/dispatch`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          expected_sequence: sequence,
          output_language: reviewedBrief?.output_language ?? "auto",
          ...(projectId ? { project_id: identifier(projectId) } : {}),
          ...(memoryPins !== undefined ? { memory_pins: memoryPins } : {}),
          ...(reviewedBrief && canonicalDigest
            ? { reviewed_brief: reviewedBrief, expected_digest: canonicalDigest } : {}),
        }),
      });
  }
  steerConversationAgent(id: string, messageId: string, sequence: number, expectedSteeringRevision: number, instruction: string) {
    return this.json<{ run_id: string; state: string; steering_revision: number; event_sequence: number }>(
      `/api/v1/conversations/${identifier(id)}/messages/${identifier(messageId)}/steer`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          expected_sequence: sequence,
          expected_steering_revision: expectedSteeringRevision,
          instruction,
        }),
      });
  }
  cancelConversationAgent(id: string, messageId: string, sequence: number, eventSequence: number) {
    return this.json<{ run_id: string; state: string; event_sequence: number }>(
      `/api/v1/conversations/${identifier(id)}/messages/${identifier(messageId)}/cancel`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ expected_sequence: sequence, expected_event_sequence: eventSequence }),
      });
  }
  conversationActivity(id: string, signal?: AbortSignal, after?: string, limit = 50) {
    const query = after === undefined ? "" : `?after=${encodeURIComponent(after)}&limit=${limit}`;
    return this.json<{ items: ConversationActivityRecord[]; message_sequence: number; next_cursor: string; has_more: boolean }>(
      `/api/v1/conversations/${identifier(id)}/activity${query}`, { signal });
  }
  async conversationActivityHistory(id: string, signal?: AbortSignal) {
    // Keyset-replay all activity cards (including older than the latest 50).
    // Re-fetching is intentionally read-only: run states may change without
    // a new message, so a message cursor is not a run-event subscription.
    const items: ConversationActivityRecord[] = [];
    let cursor = "start";
    for (let page = 0; page < 20; page += 1) {
      const result = await this.conversationActivity(id, signal, cursor, 100);
      items.push(...result.items);
      if (!result.has_more) return { items, message_sequence: result.message_sequence };
      if (result.next_cursor === cursor) {
        throw new WorkspaceError("Conversation activity pagination did not advance.");
      }
      cursor = result.next_cursor;
    }
    throw new WorkspaceError("Conversation activity exceeds the supported page limit.");
  }
  deleteConversation(id: string) {
    return this.json<{ id: string; deleted: boolean }>(
      `/api/v1/conversations/${identifier(id)}`, { method: "DELETE" });
  }
  savePreferences(value: { language: string; writing_goal: string; tone_goal: string; personal_dictionary: string[] }) {
    return this.json<{ language: string; writing_goal: string; tone_goal: string; personal_dictionary: string[] }>("/api/v1/preferences", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(value) });
  }
  me(signal?: AbortSignal) { return this.json<Workspace>("/api/v1/me", { signal }); }
  skills(signal?: AbortSignal) { return this.json<{ skills: WorkSkill[]; upload_formats?: string[] }>("/api/v1/skills", { signal }); }
  list(signal?: AbortSignal) { return this.json<{ tasks: CoworkerTask[] }>("/api/v1/tasks", { signal }); }
  documents(signal?: AbortSignal) { return this.json<{ documents: SourceDocument[] }>("/api/v1/documents", { signal }); }
  deleteDocument(id: string) { return this.json<{ message: string }>(`/api/v1/documents/${identifier(id)}`, { method: "DELETE" }); }
  task(id: string, signal?: AbortSignal) { return this.json<CoworkerTask>(`/api/v1/tasks/${identifier(id)}`, { signal }); }
  cancel(id: string) { return this.json<CoworkerTask>(`/api/v1/tasks/${identifier(id)}/cancel`, { method: "POST" }); }
  connections(signal?: AbortSignal) { return this.json<{ enabled: boolean; reads_enabled: boolean; reminders_enabled: boolean; document_sharing_enabled: boolean; threading_enabled: boolean; social_publishing_enabled: boolean; personal_transactions_enabled: boolean; restaurant_reservations_enabled: boolean; transaction_operations?: string[]; connections: ConnectedAccount[] }>("/api/v1/connections", { signal }); }
  connectGoogle(capability: "email" | "calendar" | "drive" | "email_read" | "calendar_read") {
    return this.json<{ authorization_url: string; state: string }>("/api/v1/connections/google/start", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ capability }) });
  }
  finishGoogle(code: string, state: string) {
    return this.response("/api/v1/connections/google/finish", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code, state }) }, 45000).then(response => response.json() as Promise<ConnectedAccount>);
  }
  connectMicrosoft(capability: "email" | "calendar" | "email_read" | "calendar_read") {
    return this.json<{ authorization_url: string; state: string }>("/api/v1/connections/microsoft/start", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ capability }) });
  }
  finishMicrosoft(code: string, state: string) {
    return this.response("/api/v1/connections/microsoft/finish", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code, state }) }, 45000).then(response => response.json() as Promise<ConnectedAccount>);
  }
  connectLinkedIn() {
    return this.json<{ authorization_url: string; state: string }>("/api/v1/connections/linkedin/start", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ capability: "social" }) });
  }
  finishLinkedIn(code: string, state: string) {
    return this.response("/api/v1/connections/linkedin/finish", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code, state }) }, 45000).then(response => response.json() as Promise<ConnectedAccount>);
  }
  disconnect(id: string) { return this.json<{ message: string }>(`/api/v1/connections/${identifier(id)}`, { method: "DELETE" }); }
  connectorReadGrants(signal?: AbortSignal) { return this.json<{ enabled: boolean; grants: ConnectorReadGrant[] }>("/api/v1/connector-read-grants", { signal }); }
  createConnectorReadGrant(connectionId: string, expiresAt: string, key: string) {
    return this.json<ConnectorReadGrant>("/api/v1/connector-read-grants", { method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": key }, body: JSON.stringify({ connection_id: identifier(connectionId), purpose: "agent_context", destination: "planner_context", expires_at: expiresAt }) });
  }
  revokeConnectorReadGrant(id: string) { return this.json<ConnectorReadGrant>(`/api/v1/connector-read-grants/${identifier(id)}`, { method: "DELETE" }); }
  syncConnectorReadGrant(id: string, forceFull = false) {
    return this.response(`/api/v1/connector-read-grants/${identifier(id)}/sync`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ force_full: forceFull, max_items: 30 }) }, 65000).then(response => response.json() as Promise<{ grant_id: string; inserted: number; updated: number; deleted: number; ignored: number; cursor_recovered: boolean }>);
  }
  subscribeConnectorReadGrant(id: string) {
    return this.json<ConnectorReadSubscription>(`/api/v1/connector-read-grants/${identifier(id)}/subscribe`, { method: "POST" });
  }
  connectorReadSubscription(id: string, signal?: AbortSignal) {
    return this.json<{ subscription: ConnectorReadSubscription | null }>(`/api/v1/connector-read-grants/${identifier(id)}/subscription`, { signal });
  }

  browserSessions(signal?: AbortSignal) { return this.json<{ enabled: boolean; sessions: BrowserSession[] }>("/api/v1/browser-sessions", { signal }); }
  browserSession(id: string, signal?: AbortSignal) { return this.json<BrowserSession>(`/api/v1/browser-sessions/${identifier(id)}`, { signal }); }
  createBrowserSession(purpose: "research" | "form_prepare", startUrl: string, key: string) {
    return this.json<BrowserSession>("/api/v1/browser-sessions", { method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": key }, body: JSON.stringify({ purpose, start_url: startUrl }) });
  }
  browserCommands(id: string, signal?: AbortSignal) { return this.json<{ commands: BrowserCommand[] }>(`/api/v1/browser-sessions/${identifier(id)}/commands`, { signal }); }
  navigateBrowser(id: string, url: string) {
    return this.json<BrowserCommand>(`/api/v1/browser-sessions/${identifier(id)}/navigate`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ url }) });
  }
  prepareBrowserForm(id: string, url: string, fields: BrowserFormField[]) {
    return this.json<BrowserCommand>(`/api/v1/browser-sessions/${identifier(id)}/prepare-form`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ url, fields }) });
  }
  requestBrowserTakeover(id: string, reason: "login" | "mfa" | "captcha" | "webauthn" | "sensitive_input") {
    return this.json<BrowserSession>(`/api/v1/browser-sessions/${identifier(id)}/takeover`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ reason }) });
  }
  prepareBrowserTakeoverInput(id: string, input: { by: "label" | "name"; field: string; value: string; submit: boolean }) {
    return this.json<BrowserCommand>(`/api/v1/browser-sessions/${identifier(id)}/takeover-input`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(input),
    });
  }
  requestBrowserTakeoverFrame(id: string) {
    return this.json<BrowserCommand>(`/api/v1/browser-sessions/${identifier(id)}/takeover-frame`, { method: "POST" });
  }
  browserTakeoverFrame(id: string, signal?: AbortSignal) {
    return this.response(`/api/v1/browser-sessions/${identifier(id)}/takeover-frame`, { signal }).then(response => response.blob());
  }
  interactBrowserTakeover(id: string, input: { frame_version: number; kind: "click" | "key"; x?: number; y?: number; key?: "Tab" | "Escape" | "ArrowUp" | "ArrowDown" | "ArrowLeft" | "ArrowRight" }) {
    return this.json<BrowserCommand>(`/api/v1/browser-sessions/${identifier(id)}/takeover-interaction`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(input),
    });
  }
  resumeBrowser(id: string) { return this.json<BrowserSession>(`/api/v1/browser-sessions/${identifier(id)}/resume`, { method: "POST" }); }
  cancelBrowser(id: string) { return this.json<BrowserSession>(`/api/v1/browser-sessions/${identifier(id)}`, { method: "DELETE" }); }

  sandboxSessions(signal?: AbortSignal) { return this.json<{ enabled: boolean; sessions: SandboxSession[] }>("/api/v1/sandbox-sessions", { signal }); }
  sandboxSession(id: string, signal?: AbortSignal) { return this.json<SandboxSession>(`/api/v1/sandbox-sessions/${identifier(id)}`, { signal }); }
  createSandboxSession(purpose: SandboxPurpose, key: string) {
    return this.json<SandboxSession>("/api/v1/sandbox-sessions", { method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": key }, body: JSON.stringify({ purpose, runtime: "python311" }) });
  }
  sandboxExecutions(id: string, signal?: AbortSignal) { return this.json<{ executions: SandboxExecution[] }>(`/api/v1/sandbox-sessions/${identifier(id)}/executions`, { signal }); }
  runSandbox(id: string, source: string) {
    return this.json<SandboxExecution>(`/api/v1/sandbox-sessions/${identifier(id)}/executions`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ source }) });
  }
  cancelSandbox(id: string) { return this.json<SandboxSession>(`/api/v1/sandbox-sessions/${identifier(id)}`, { method: "DELETE" }); }
  sandboxPreview(id: string) { return this.json<SandboxPreview>(`/api/v1/sandbox-artifacts/${identifier(id)}/preview-url`); }

  actionRecipients(signal?: AbortSignal) { return this.json<{ enabled: boolean; recipients: ActionRecipient[] }>("/api/v1/action-recipients", { signal }); }
  createActionRecipient(name: string, email: string) {
    return this.json<ActionRecipient>("/api/v1/action-recipients", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name, email }) });
  }
  updateActionRecipient(id: string, name: string, email: string) {
    return this.json<ActionRecipient>(`/api/v1/action-recipients/${identifier(id)}`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name, email }) });
  }
  deleteActionRecipient(id: string) { return this.json<{ deleted: boolean; id: string }>(`/api/v1/action-recipients/${identifier(id)}`, { method: "DELETE" }); }
  actionArtifacts(signal?: AbortSignal) { return this.json<{ attachments_enabled: boolean; document_sharing_enabled: boolean; artifacts: Artifact[] }>("/api/v1/artifacts", { signal }); }
  actions(signal?: AbortSignal) { return this.json<{ actions: ExternalAction[] }>("/api/v1/actions", { signal }); }
  action(id: string, signal?: AbortSignal) { return this.json<ExternalAction>(`/api/v1/actions/${identifier(id)}`, { signal }); }
  prepareAction(input: ActionInput, key: string) {
    return this.json<ExternalAction>("/api/v1/actions", { method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": key }, body: JSON.stringify(input) });
  }
  approveAction(action: ExternalAction) {
    return this.json<ExternalAction>(`/api/v1/actions/${identifier(action.id)}/approve`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ preview_hash: action.preview_hash }) });
  }
  cancelAction(id: string) { return this.json<ExternalAction>(`/api/v1/actions/${identifier(id)}/cancel`, { method: "POST" }); }
  reconcileAction(id: string) { return this.response(`/api/v1/actions/${identifier(id)}/reconcile`, { method: "POST" }, 65000).then(response => response.json() as Promise<ExternalAction>); }
  createRestaurantReservation(input: RestaurantReservationRequest, key: string) {
    return this.json<RestaurantReservationSurface>("/api/v1/restaurant-reservations", {
      method: "POST",
      headers: { "Content-Type": "application/json", "Idempotency-Key": key },
      body: JSON.stringify(input),
    });
  }
  restaurantReservation(id: string, signal?: AbortSignal) {
    return this.json<RestaurantReservationSurface>(`/api/v1/restaurant-reservations/${identifier(id)}`, { signal });
  }
  prepareRestaurantReservationAction(id: string, revision: number, termsSha256: string) {
    return this.json<{ transaction: TransactionRecord; reservation: RestaurantReservationSurface["reservation"]; action: ExternalAction; link: TransactionExecutionLink }>(
      `/api/v1/restaurant-reservations/${identifier(id)}/prepare-action`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ expected_revision: revision, terms_sha256: digestIdentifier(termsSha256) }),
      },
    );
  }
  transactions(signal?: AbortSignal) { return this.json<{ enabled: boolean; execution_available?: boolean; transactions: TransactionRecord[] }>("/api/v1/transactions", { signal }); }
  transaction(id: string, signal?: AbortSignal) { return this.json<TransactionSurface>(`/api/v1/transactions/${identifier(id)}`, { signal }); }
  createTransaction(input: TransactionCreate, key: string) {
    return this.json<TransactionRecord>("/api/v1/transactions", { method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": key }, body: JSON.stringify(input) });
  }
  replaceTransactionTerms(id: string, revision: number, input: TransactionTermsInput) {
    return this.json<{ transaction: TransactionRecord; terms: TransactionTermsSnapshot }>(`/api/v1/transactions/${identifier(id)}/terms`, {
      method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ expected_revision: revision, ...input }),
    });
  }
  startTransactionReview(id: string, revision: number) {
    return this.json<TransactionRecord>(`/api/v1/transactions/${identifier(id)}/review`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ expected_revision: revision }),
    });
  }
  confirmTransactionReview(id: string, revision: number, termsSha256: string) {
    return this.json<{ transaction: TransactionRecord; review_binding: { transaction_id: string; transaction_revision: number; terms_revision: number; terms_sha256: string; currency: string; total_minor: number; provider_quote_id: string | null; quoted_at: string; quote_expires_at: string }; execution: { available: false; boundary: "external_action_only" } }>(`/api/v1/transactions/${identifier(id)}/review/confirm`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ expected_revision: revision, terms_sha256: digestIdentifier(termsSha256) }),
    });
  }
  cancelTransaction(id: string, revision: number) {
    return this.json<TransactionRecord>(`/api/v1/transactions/${identifier(id)}/cancel`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ expected_revision: revision }),
    });
  }
  transactionExecution(id: string, signal?: AbortSignal) {
    return this.json<TransactionExecutionSurface>(`/api/v1/transactions/${identifier(id)}/execution`, { signal });
  }
  syncTransactionExecution(id: string) {
    return this.json<{ transaction: TransactionRecord; link: TransactionExecutionLink; evidence: TransactionReconciliationEvidence }>(`/api/v1/transactions/${identifier(id)}/execution/sync`, { method: "POST" });
  }
  reconcileTransaction(id: string) {
    return this.response(`/api/v1/transactions/${identifier(id)}/reconcile`, { method: "POST" }, 65000)
      .then(response => response.json() as Promise<{ transaction: TransactionRecord; link: TransactionExecutionLink; evidence: TransactionReconciliationEvidence }>);
  }
  negotiations(signal?: AbortSignal) { return this.json<{ enabled: boolean; proposals_enabled?: boolean; proposal_promotion_enabled?: boolean; cases: NegotiationCase[] }>("/api/v1/negotiations", { signal }); }
  negotiation(id: string, signal?: AbortSignal) { return this.json<NegotiationCase>(`/api/v1/negotiations/${identifier(id)}`, { signal }); }
  createNegotiation(input: NegotiationCaseCreate, key: string) {
    return this.json<NegotiationCase>("/api/v1/negotiations", { method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": key }, body: JSON.stringify(input) });
  }
  updateNegotiation(id: string, revision: number, input: { subject?: string; objective?: string; limits?: NegotiationLimit[] }) {
    return this.json<NegotiationCase>(`/api/v1/negotiations/${identifier(id)}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ expected_revision: revision, ...input }) });
  }
  transitionNegotiation(id: string, revision: number, state: "active" | "paused" | "closed" | "cancelled") {
    return this.json<NegotiationCase>(`/api/v1/negotiations/${identifier(id)}/transition`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ expected_revision: revision, state }) });
  }
  appendNegotiationOffer(id: string, input: { direction: "ours" | "theirs"; kind: "proposal" | "counteroffer" | "commitment" | "response"; summary: string; terms: NegotiationOfferTerm[]; external_action_id?: string | null; occurred_at: string }, key: string) {
    return this.json<NegotiationOffer>(`/api/v1/negotiations/${identifier(id)}/offers`, { method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": key }, body: JSON.stringify(input) });
  }
  generateNegotiationProposal(id: string, revision: number, kind: "proposal" | "counteroffer" | "response", outputLanguage: string, key: string) {
    return this.json<NegotiationProposal>(`/api/v1/negotiations/${identifier(id)}/proposals`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "Idempotency-Key": key },
      body: JSON.stringify({ expected_revision: revision, kind, output_language: outputLanguage }),
    });
  }
  dismissNegotiationProposal(caseId: string, proposal: NegotiationProposal) {
    return this.json<NegotiationProposal>(`/api/v1/negotiations/${identifier(caseId)}/proposals/${identifier(proposal.id)}/dismiss`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ proposal_hash: proposal.proposal_hash }),
    });
  }
  promoteNegotiationProposal(caseId: string, proposal: NegotiationProposal) {
    return this.json<ExternalAction>(`/api/v1/negotiations/${identifier(caseId)}/proposals/${identifier(proposal.id)}/promote`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ proposal_hash: proposal.proposal_hash }),
    });
  }
  recordConfirmedNegotiationSend(caseId: string, proposal: NegotiationProposal) {
    return this.json<NegotiationOffer>(`/api/v1/negotiations/${identifier(caseId)}/proposals/${identifier(proposal.id)}/record-confirmed-send`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ proposal_hash: proposal.proposal_hash }),
    });
  }

  goals(signal?: AbortSignal) { return this.json<{ enabled: boolean; goals: PersonalGoal[] }>("/api/v1/goals", { signal }); }
  personalSuggestionPreferences(signal?: AbortSignal) { return this.json<PersonalSuggestionPreferences>("/api/v1/personal-suggestion-preferences", { signal }); }
  savePersonalSuggestionPreferences(
    enabled: boolean,
    deliveryEnabled = false,
    eventDeliveryEnabled = false,
    eventTimezone = "UTC",
  ) {
    return this.json<PersonalSuggestionPreferences>("/api/v1/personal-suggestion-preferences", {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        enabled,
        delivery_enabled: deliveryEnabled,
        event_delivery_enabled: eventDeliveryEnabled,
        event_timezone: eventTimezone,
      }),
    });
  }
  personalSuggestions(signal?: AbortSignal) { return this.json<{ available: boolean; enabled: boolean; suggestions: PersonalSuggestion[] }>("/api/v1/personal-suggestions", { signal }); }
  rankPersonalSuggestions() {
    return this.json<{
      available: boolean; enabled: boolean; mode: "deterministic" | "model";
      model: string | null; prompt_sha256: string | null; latency_ms: number;
      suggestions: PersonalSuggestion[];
    }>("/api/v1/personal-suggestions/rank", { method: "POST" });
  }
  dismissPersonalSuggestion(id: string) { return this.json<{ id: string; state: "dismissed" }>(`/api/v1/personal-suggestions/${digestIdentifier(id)}/dismiss`, { method: "POST" }); }
  goal(id: string, signal?: AbortSignal) { return this.json<PersonalGoal>(`/api/v1/goals/${identifier(id)}`, { signal }); }
  createGoal(input: PersonalGoalCreate, key: string) {
    return this.json<PersonalGoal>("/api/v1/goals", { method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": key }, body: JSON.stringify(input) });
  }
  updateGoal(id: string, revision: number, input: Partial<Pick<PersonalGoalCreate, "objective" | "success_criteria" | "constraints" | "deadline_at" | "timezone" | "milestones" | "budget" | "authorized_resources" | "next_review_at">>) {
    return this.json<PersonalGoal>(`/api/v1/goals/${identifier(id)}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ expected_revision: revision, ...input }) });
  }
  transitionGoal(id: string, revision: number, action: "pause" | "resume" | "cancel") {
    return this.json<PersonalGoal>(`/api/v1/goals/${identifier(id)}/${action}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ expected_revision: revision }) });
  }
  runGoal(id: string, revision: number, outputLanguage: string, key: string) {
    return this.json<AgentRun>(`/api/v1/goals/${identifier(id)}/run`, { method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": key }, body: JSON.stringify({ expected_revision: revision, output_language: outputLanguage }) });
  }
  automations(signal?: AbortSignal) { return this.json<{ enabled: boolean; automations: PersonalAutomation[] }>("/api/v1/automations", { signal }); }
  createWeeklyBriefing(input: {
    objective: string; project_id: string; document_ids: string[]; first_due_at: string;
    output_language: string; calendar_grant_id: string | null;
  }, messageId: string) {
    return this.json<PersonalAutomation>("/api/v1/automations/weekly-briefing", {
      method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": messageId },
      body: JSON.stringify(input),
    });
  }
  createAutomation(input: {
    goal_id: string; goal_revision: number; timezone: string; schedule: AutomationSchedule;
    run_profile: "goal" | "reminder" | "briefing" | "meeting" | "email" | "deadline" | "proactive"; connector_read_grant_ids: string[];
    tool_allowlist: PersonalAutomation["tool_allowlist"]; output_language: string;
    overlap_policy: "skip" | "buffer_one"; catchup_window_seconds: number;
    quiet_hours: { start: string; end: string } | null; expires_at: string | null;
  }, key: string) {
    return this.json<PersonalAutomation>("/api/v1/automations", { method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": key }, body: JSON.stringify(input) });
  }
  updateAutomation(id: string, revision: number, input: {
    goal_revision?: number; output_language?: string;
    schedule?: AutomationSchedule; quiet_hours?: { start: string; end: string } | null;
    timezone?: string; tool_allowlist?: PersonalAutomation["tool_allowlist"];
    connector_read_grant_ids?: string[];
  }) {
    return this.json<PersonalAutomation>(`/api/v1/automations/${identifier(id)}`, {
      method: "PATCH", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ expected_revision: revision, ...input }),
    });
  }
  automationHistory(id: string, signal?: AbortSignal) {
    return this.json<{ history: AutomationHistoryItem[] }>(`/api/v1/automations/${identifier(id)}/history`, { signal });
  }
  transitionAutomation(id: string, revision: number, action: "pause" | "resume" | "cancel") {
    return this.json<PersonalAutomation>(`/api/v1/automations/${identifier(id)}/${action}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ expected_revision: revision }) });
  }
  notificationPreferences(signal?: AbortSignal) { return this.json<NotificationPreferences>("/api/v1/notification-preferences", { signal }); }
  saveNotificationPreferences(value: NotificationPreferences) {
    return this.json<NotificationPreferences>("/api/v1/notification-preferences", {
      method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(value),
    });
  }
  browserPushConfig(signal?: AbortSignal) { return this.json<BrowserPushConfig>("/api/v1/browser-push/config", { signal }); }
  saveBrowserPushSubscription(value: BrowserPushSubscriptionInput) {
    return this.json<{ id: string; active: boolean; expires_at: string | null }>("/api/v1/browser-push/subscriptions", {
      method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(value),
    });
  }
  browserPushSubscriptionStatus(endpoint: string, signal?: AbortSignal) {
    return this.json<{ active: boolean }>("/api/v1/browser-push/subscriptions/status", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ endpoint }), signal,
    });
  }
  deactivateBrowserPushSubscription(endpoint: string) {
    return this.json<{ id: string; active: false }>("/api/v1/browser-push/subscriptions/deactivate", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ endpoint }),
    });
  }
  notifications(signal?: AbortSignal) { return this.json<{ enabled: boolean; notifications: AgentNotification[] }>("/api/v1/notifications", { signal }); }
  notificationDigests(signal?: AbortSignal) { return this.json<{ enabled: boolean; digests: NotificationDigest[] }>("/api/v1/notification-digests", { signal }); }
  readNotificationDigest(id: string, notificationIds: string[]) {
    return this.json<{ id: string; notifications: { id: string; state: "read"; read_at: string | null }[] }>(`/api/v1/notification-digests/${digestIdentifier(id)}/read`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ notification_ids: notificationIds }),
    });
  }
  readNotification(id: string) { return this.json<{ id: string; state: "read"; read_at: string }>(`/api/v1/notifications/${identifier(id)}/read`, { method: "POST" }); }
  memory(signal?: AbortSignal) { return this.json<{ enabled: boolean; facts: MemoryFact[]; max_selected_facts?: number }>("/api/v1/memory", { signal }); }
  updateMemoryFact(id: string, value: string, language: string, expectedVersion: number, expiresAt: string | null) {
    return this.json<MemoryFact>(`/api/v1/memory/${identifier(id)}`, {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ value, language, expected_version: expectedVersion, expires_at: expiresAt }),
    });
  }
  deleteMemoryFact(id: string) {
    return this.json<{ id: string; deleted: boolean }>(`/api/v1/memory/${identifier(id)}`, { method: "DELETE" });
  }
  memoryProposals(signal?: AbortSignal) { return this.json<{ enabled: boolean; proposals: MemoryProposal[] }>("/api/v1/memory-proposals", { signal }); }
  acceptMemoryProposal(id: string) { return this.json<{ proposal: MemoryProposal; fact: MemoryFact | null }>(`/api/v1/memory-proposals/${identifier(id)}/accept`, { method: "POST" }); }
  rejectMemoryProposal(id: string) { return this.json<MemoryProposal>(`/api/v1/memory-proposals/${identifier(id)}/reject`, { method: "POST" }); }
  reviewableCodeProposals(runId: string, signal?: AbortSignal) {
    return this.json<{ proposals: CodeProposalSummary[]; execution_authorized: false; generation_enabled: boolean }>(
      `/api/v1/agent-runs/${identifier(runId)}/code-proposals`, { signal },
    );
  }
  async generateModelCodeProposal(runId: string, key: string) {
    return this.json<CodeProposalDetail>(
      `/api/v1/agent-runs/${identifier(runId)}/code-proposals/generate`,
      { method: "POST", headers: { "Idempotency-Key": codeReviewRequestKey(key) } },
    );
  }
  codeProposal(runId: string, proposalId: string, signal?: AbortSignal) {
    return this.json<CodeProposalDetail>(
      `/api/v1/agent-runs/${identifier(runId)}/code-proposals/${identifier(proposalId)}`, { signal },
    );
  }
  reviewCodeProposal(runId: string, proposalId: string, hash: string, decision: "approve" | "reject", expiresAt: string) {
    return this.json<CodeReviewDecision>(
      `/api/v1/agent-runs/${identifier(runId)}/code-proposals/${identifier(proposalId)}/review`,
      { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ review_sha256: hash, decision, expires_at: expiresAt }) },
    );
  }
  revokeCodeProposal(runId: string, proposalId: string, hash: string) {
    return this.json<{ id: string; state: "revoked"; source_erased: true; approval_granted: false; code_executed: false }>(
      `/api/v1/agent-runs/${identifier(runId)}/code-proposals/${identifier(proposalId)}/revoke`,
      { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ review_sha256: hash }) },
    );
  }
  agentContext(id: string, signal?: AbortSignal) { return this.json<AgentContext>(`/api/v1/agent-runs/${identifier(id)}/context`, { signal }); }
  agentTools(signal?: AbortSignal) { return this.json<{ enabled: boolean; tools: AgentTool[] }>("/api/v1/agent-tools", { signal }); }
  agentRuns(signal?: AbortSignal) { return this.json<{ runs: AgentRun[] }>("/api/v1/agent-runs", { signal }); }
  agentRun(id: string, signal?: AbortSignal) { return this.json<AgentRun>(`/api/v1/agent-runs/${identifier(id)}`, { signal }); }
  createAgentRun(input: AgentRunInput, key: string) {
    return this.json<AgentRun>("/api/v1/agent-runs", { method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": key }, body: JSON.stringify(input) });
  }
  cancelAgentRun(id: string) { return this.json<AgentRun>(`/api/v1/agent-runs/${identifier(id)}/cancel`, { method: "POST" }); }
  promoteActionProposal(runId: string, proposalId: string, proposalHash: string, connectionId: string) {
    return this.json<ExternalAction>(`/api/v1/agent-runs/${identifier(runId)}/action-proposals/${identifier(proposalId)}/promote`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ connection_id: identifier(connectionId), proposal_hash: proposalHash }),
    });
  }
  dismissActionProposal(runId: string, proposalId: string, proposalHash: string) {
    return this.json<AgentActionProposal>(`/api/v1/agent-runs/${identifier(runId)}/action-proposals/${identifier(proposalId)}/dismiss`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ proposal_hash: proposalHash }),
    });
  }
  create(input: TaskInput, key: string) {
    return this.json<CoworkerTask>("/api/v1/tasks", { method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": key }, body: JSON.stringify(input) });
  }

  document(id: string, signal?: AbortSignal) {
    return this.json<SourceDocument>(`/api/v1/documents/${identifier(id)}`, { signal });
  }

  artifact(id: string, signal?: AbortSignal) {
    return this.json<ArtifactDetail>(`/api/v1/artifacts/${identifier(id)}`, { signal });
  }

  async upload(file: File, idempotencyKey?: string): Promise<SourceDocument> {
    if (!/\.(txt|docx|pdf|csv|xlsx|pptx)$/i.test(file.name) || file.size < 0 ||
      (file.size === 0 && !/\.txt$/i.test(file.name)) || file.size > 8 * 1024 * 1024) {
      throw new WorkspaceError("Choose a TXT, DOCX, PDF, CSV, XLSX, or PPTX file up to 8 MB.");
    }
    const digest = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
    const sha256 = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
    if (idempotencyKey !== undefined && !/^[A-Za-z0-9_.:-]{8,128}$/.test(idempotencyKey)) {
      throw new WorkspaceError("The upload request key is invalid.");
    }
    const document = await this.json<SourceDocument>("/api/v1/documents", { method: "POST", headers: { "Content-Type": "application/json", ...(idempotencyKey ? { "Idempotency-Key": idempotencyKey } : {}) },
      body: JSON.stringify({ filename: file.name, byte_size: file.size, sha256 }) });
    return (await this.response(`/api/v1/documents/${identifier(document.id)}/content`, { method: "PUT", body: file }, 40000)).json();
  }

  /**
   * Read a bounded plain-text source document through the owner-authenticated
   * content route. The server rechecks ownership and object integrity; the
   * browser independently verifies the returned bytes before decoding UTF-8.
   */
  async readTextDocument(source: SourceDocument, signal?: AbortSignal): Promise<string> {
    if ((source.kind && source.kind !== "txt") || !source.filename.toLowerCase().endsWith(".txt")) {
      throw new WorkspaceError("Only plain-text TXT files can be opened in the editor.");
    }
    if (!Number.isSafeInteger(source.byte_size) || source.byte_size < 0 || source.byte_size > MAX_TEXT_ARTIFACT_BYTES) {
      throw new WorkspaceError("This text file is too large to preview. Download it instead.");
    }
    if (!source.sha256 || !/^[a-f0-9]{64}$/i.test(source.sha256)) {
      throw new WorkspaceError("This file is missing a valid integrity checksum.");
    }
    const id = identifier(source.id);
    const response = await this.response(`/api/v1/documents/${id}/content`, { signal });
    const bytes = await response.arrayBuffer();
    if (bytes.byteLength !== source.byte_size) {
      throw new WorkspaceError("The downloaded file size does not match its saved metadata.");
    }
    const digest = await crypto.subtle.digest("SHA-256", bytes);
    const actual = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
    if (actual !== source.sha256.toLowerCase()) {
      throw new WorkspaceError("The downloaded file failed its integrity check. Upload it again.");
    }
    try {
      return new TextDecoder("utf-8", { fatal: true }).decode(bytes);
    } catch {
      throw new WorkspaceError("This TXT file is not valid UTF-8 text and cannot be opened safely.");
    }
  }

  /** Download a source document through the same-origin owner-authenticated route. */
  async downloadSourceDocument(source: SourceDocument, signal?: AbortSignal): Promise<void> {
    const emptyText = source.filename.toLowerCase().endsWith(".txt") && (!source.kind || source.kind === "txt");
    if (!Number.isSafeInteger(source.byte_size) || source.byte_size < 0 ||
      (source.byte_size === 0 && !emptyText) || source.byte_size > MAX_SOURCE_DOCUMENT_BYTES) {
      throw new WorkspaceError("This source file exceeds the 8 MB download limit.");
    }
    if (source.sha256 && !/^[a-f0-9]{64}$/i.test(source.sha256)) {
      throw new WorkspaceError("This file is missing a valid integrity checksum.");
    }
    const id = identifier(source.id);
    const response = await this.response(`/api/v1/documents/${id}/content`, { signal });
    const blob = await response.blob();
    signal?.throwIfAborted();
    if (blob.size !== source.byte_size) {
      throw new WorkspaceError("The downloaded file size does not match its saved metadata.");
    }
    const href = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = href;
    anchor.download = source.filename;
    anchor.rel = "noreferrer";
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(href), 10000);
  }

  async download(artifact: Artifact, signal?: AbortSignal) {
    const id = identifier(artifact.id);
    const value = await this.json<{ url: string | null; content_path: string | null }>(
      `/api/v1/artifacts/${id}/download`, { signal },
    );
    signal?.throwIfAborted();
    let href: string;
    let revoke = false;
    if (value.url) {
      const url = new URL(value.url);
      if (url.protocol !== "https:" || url.username || url.password) throw new WorkspaceError("The download link is invalid.");
      href = url.href;
    } else {
      const expected = `/api/v1/artifacts/${id}/content`;
      if (value.content_path !== expected) throw new WorkspaceError("The download link is invalid.");
      const blob = await (await this.response(expected, { signal })).blob();
      signal?.throwIfAborted();
      href = URL.createObjectURL(blob);
      revoke = true;
    }
    // Never attach the account token to an object-storage URL.
    const anchor = document.createElement("a");
    anchor.href = href; anchor.download = artifact.filename; anchor.rel = "noreferrer";
    document.body.append(anchor); anchor.click(); anchor.remove();
    if (revoke) setTimeout(() => URL.revokeObjectURL(href), 10000);
  }

  /**
   * Read a bounded text artifact through the authenticated owner-scoped API.
   * Signed object-storage URLs are deliberately ignored: the content route
   * rechecks ownership and integrity without exposing a bearer token off-origin.
   */
  async readTextArtifact(artifact: Artifact, signal?: AbortSignal): Promise<string> {
    if (!isTextArtifact(artifact)) throw new WorkspaceError("Only plain-text and Markdown files can be opened in the editor.");
    if (!Number.isSafeInteger(artifact.byte_size) || artifact.byte_size < 0 || artifact.byte_size > MAX_TEXT_ARTIFACT_BYTES) {
      throw new WorkspaceError("This text file is too large to preview. Download it instead.");
    }
    if (!/^[a-f0-9]{64}$/i.test(artifact.sha256)) throw new WorkspaceError("This file is missing a valid integrity checksum.");
    const id = identifier(artifact.id);
    const expected = `/api/v1/artifacts/${id}/content`;
    const metadata = await this.json<{ url: string | null; content_path: string | null }>(
      `/api/v1/artifacts/${id}/download`, { signal },
    );
    if (metadata.content_path !== null && metadata.content_path !== expected) {
      throw new WorkspaceError("The artifact content route did not match this file.");
    }
    if (metadata.url === null && metadata.content_path !== expected) {
      throw new WorkspaceError("The owner-authenticated content route is unavailable for this file.");
    }
    if (metadata.url !== null && (typeof metadata.url !== "string" || !metadata.url)) {
      throw new WorkspaceError("The artifact download metadata is invalid.");
    }

    const response = await this.response(expected, { signal }, 25000);
    const expectedMime = artifact.content_type.split(";")[0]?.trim().toLowerCase();
    const responseMime = response.headers.get("content-type")?.split(";")[0]?.trim().toLowerCase();
    if (!expectedMime || !TEXT_ARTIFACT_TYPES.has(expectedMime) || responseMime !== expectedMime) {
      throw new WorkspaceError("The server returned a different file type. Download it instead.");
    }
    const bytes = new Uint8Array(await response.arrayBuffer());
    if (bytes.byteLength !== artifact.byte_size || bytes.byteLength > MAX_TEXT_ARTIFACT_BYTES) {
      throw new WorkspaceError("The text file size did not match its saved metadata.");
    }
    if (!globalThis.crypto?.subtle) throw new WorkspaceError("This browser cannot verify the file. Download it instead.");
    const digest = await globalThis.crypto.subtle.digest("SHA-256", bytes);
    const actualSha256 = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
    if (actualSha256 !== artifact.sha256.toLowerCase()) {
      throw new WorkspaceError("This file failed its integrity check. Download it again.");
    }
    try {
      return new TextDecoder("utf-8", { fatal: true }).decode(bytes);
    } catch {
      throw new WorkspaceError("This file is not valid UTF-8 text and cannot be previewed.");
    }
  }

  private async stream(id: string, after: number, signal: AbortSignal, receive: (event: ProgressEvent) => void) {
    const controller = new AbortController();
    const abort = () => controller.abort();
    signal.addEventListener("abort", abort, { once: true });
    if (signal.aborted) controller.abort();
    const timer = setTimeout(abort, 30000);
    let reader: ReadableStreamDefaultReader<Uint8Array> | undefined;
    try {
      const response = await fetch(`${this.base}/api/v1/tasks/${identifier(id)}/events?stream=true&after=${after}`, {
        headers: await this.headers({ Accept: "text/event-stream" }), signal: controller.signal,
        credentials: "omit", redirect: "error", cache: "no-store",
      });
      if (!response.ok || !response.headers.get("Content-Type")?.includes("text/event-stream") || !response.body) {
        throw new WorkspaceError("Reconnecting to your task…", response.status);
      }
      reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        if (buffer.length > 65536) throw new WorkspaceError("Progress response was too large.");
        let boundary: number;
        while ((boundary = buffer.indexOf("\n\n")) >= 0) {
          const event = parseProgress(buffer.slice(0, boundary));
          buffer = buffer.slice(boundary + 2);
          if (event) receive(event);
        }
      }
    } finally {
      clearTimeout(timer); signal.removeEventListener("abort", abort);
      await reader?.cancel().catch(() => undefined);
    }
  }

  async watch(id: string, signal: AbortSignal, snapshot: (task: CoworkerTask) => void,
              progress: (event: ProgressEvent) => void, connection: (message: string) => void) {
    let cursor = 0;
    while (!signal.aborted) {
      try {
        const task = await this.task(id, signal);
        if (signal.aborted) return;
        cursor = Math.max(cursor, task.event_sequence);
        snapshot(task); connection("");
        if (terminal(task.state)) return;
        await this.stream(id, cursor, signal, event => {
          if (signal.aborted || event.sequence <= cursor) return;
          cursor = event.sequence; progress(event);
        });
        await pause(700, signal);
      } catch (error) {
        if (signal.aborted) return;
        if (error instanceof WorkspaceError && [401, 404].includes(error.status)) { connection(error.message); return; }
        connection("Reconnecting. Your task continues in the background.");
        // Fetching the snapshot at the top of the loop is the polling fallback.
        await pause(4000, signal).catch(() => undefined);
      }
    }
  }
}
