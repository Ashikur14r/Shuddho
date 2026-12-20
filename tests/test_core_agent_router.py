from __future__ import annotations

from dataclasses import replace

import pytest

from services.coworker.agent_router import qualify_agent_goal
from services.coworker.config import Settings


def settings() -> Settings:
    return Settings(
        database_url="sqlite://",
        auth_issuer="https://identity.example.test/auth/v1",
        environment="development",
        storage_backend="local",
        work_services_enabled=True,
        artifact_services_enabled=True,
        research_services_enabled=True,
        agent_runtime_enabled=True,
        intelligent_planner_enabled=True,
    )


@pytest.mark.parametrize(
    ("goal", "execution", "capability", "tools"),
    [
        ("What is a semiconductor?", "direct_answer", "chat", []),
        ("Create a professional project document.", "agent_run", "document", ["document.create"]),
        ("Draft a professional follow-up email to the team.", "agent_run", "email", ["email.draft"]),
        (
            "Research the latest AI coworker market and summarize the findings.",
            "agent_run",
            "agent_workflow",
            ["research.search", "report.create"],
        ),
        ("Book a flight from Dhaka to Singapore next Friday.", "transactions", "transactions", []),
        ("Remind me tomorrow at 8 AM to review the release.", "automation", "automation", []),
        ("Send this on Slack.", "unsupported", "unregistered_connector_action", []),
        ("Send it.", "clarify", "unknown_action", []),
    ],
)
def test_core_agent_phase1_required_routes(goal, execution, capability, tools):
    route = qualify_agent_goal(goal, settings())
    assert route.execution == execution
    assert route.capability == capability
    assert route.tools == tools


def test_report_route_uses_public_capability_not_legacy_task_skill():
    from services.coworker.agent_tools import tool

    spec = tool("report.create")
    assert spec.capability == "report"
    assert spec.skill_id == "report_email"  # Retain the durable legacy execution contract.

    route = qualify_agent_goal("Create a concise project status report.", settings())
    assert route.execution == "agent_run"
    assert route.capability == spec.capability
    assert route.tools == [spec.name]
    assert route.consequential is False


@pytest.mark.parametrize("goal", [
    "সংযুক্ত তথ্যের ভিত্তিতে প্রকল্পের একটি বিস্তারিত প্রতিবেদন তৈরি করুন।",
    "প্রকল্পের অগ্রগতি নিয়ে একটি রিপোর্ট লিখুন।",
    "সংযুক্ত নথির একটি সারসংক্ষেপ তৈরি করুন।",
])
def test_bangla_report_requests_use_existing_private_report_tool(goal):
    route = qualify_agent_goal(goal, settings())
    assert route.execution == "agent_run"
    assert route.capability == "report"
    assert route.tools == ["report.create"]
    assert route.consequential is False


@pytest.mark.parametrize("question", ["প্রতিবেদন কী?", "রিপোর্ট কেন লেখা হয়?", "সারসংক্ষেপ কী?"])
def test_bangla_report_questions_remain_tool_free(question):
    route = qualify_agent_goal(question, settings())
    assert route.execution == "direct_answer"
    assert route.tools == []
    assert route.consequential is False


def test_current_sources_do_not_force_web_research_for_meeting_pack():
    route = qualify_agent_goal(
        "Prepare an investor meeting pack from my current sources.",
        settings(),
    )
    assert route.execution == "agent_run"
    assert route.capability == "meeting"
    assert route.tools == ["meeting.prepare"]
    assert route.provider == "coworker_model"


def test_router_treats_email_suggestion_as_non_consequential_draft():
    route = qualify_agent_goal(
        "Draft a project update and suggest an email to recipient@example.org with subject Agent project update and body The project is ready for review.",
        settings(),
    )
    assert route.execution == "agent_run"
    assert route.tools == ["email.draft"]
    assert route.capability == "email"
    assert route.consequential is False


def test_router_distinguishes_draft_from_consequential_send():
    draft = qualify_agent_goal("Draft an email to the finance team.", settings())
    send = qualify_agent_goal("Send this email to the finance team.", settings())
    assert draft.execution == "agent_run"
    assert draft.tools == ["email.draft"]
    assert draft.consequential is False
    assert send.execution == "actions"
    assert send.capability == "email"
    assert send.consequential is True


def test_router_selects_current_server_owned_providers():
    research = qualify_agent_goal("Research the latest market changes.", settings())
    document = qualify_agent_goal("Create a project memo.", settings())
    assert research.provider == "tavily"
    assert document.provider == "coworker_model"


def test_disabled_capability_fails_cleanly_instead_of_falling_back():
    disabled = replace(settings(), artifact_services_enabled=False)
    route = qualify_agent_goal("Create a presentation for the board.", disabled)
    assert route.execution == "unsupported"
    assert route.reason_code == "capability_disabled"
    assert route.capability_available is False


def test_unknown_imperative_does_not_become_document_tool():
    route = qualify_agent_goal("Rotate the production encryption keys.", settings())
    assert route.execution == "unsupported"
    assert route.reason_code == "no_registered_capability"
    assert route.tools == []


def test_nonexistent_connector_cannot_be_selected_as_a_tool():
    route = qualify_agent_goal("Send this message on Discord.", settings())
    assert route.execution == "unsupported"
    assert route.tools == []
    assert route.provider == "none"
    assert route.reason_code == "connector_not_registered"


def test_informational_how_to_question_is_direct_not_transaction():
    route = qualify_agent_goal("How do I book a flight safely?", settings())
    assert route.execution == "direct_answer"
    assert route.consequential is False


@pytest.mark.parametrize("goal", [
    "Revise the selected original email into Arabic only",
    "Translate the selected email into Arabic.",
    "Rewrite the email in Bangla.",
    "REVISE   the e-mail in Spanish.",
])
def test_email_revision_routes_to_private_draft(goal):
    route = qualify_agent_goal(goal, settings())
    assert route.execution == "agent_run"
    assert route.capability == "email"
    assert route.tools == ["email.draft"]
    assert route.consequential is False


@pytest.mark.parametrize("goal", [
    "Revise the email and send it to the team.",
    "Translate the email and send it to the team.",
])
def test_private_revision_request_preserves_send_approval(goal):
    route = qualify_agent_goal(goal, settings())
    assert route.execution == "actions"
    assert route.consequential is True
    assert route.tools == []


def test_email_revision_cannot_enable_a_disabled_work_service():
    route = qualify_agent_goal(
        "Translate the selected email into Arabic.",
        replace(settings(), work_services_enabled=False),
    )
    assert route.execution == "unsupported"
    assert route.reason_code == "capability_disabled"
    assert route.capability_available is False


def test_email_revision_does_not_override_other_route_boundaries():
    assert qualify_agent_goal("How do I translate an email into Arabic?", settings()).execution == "direct_answer"
    assert qualify_agent_goal("Translate the email and send it via Slack.", settings()).execution == "unsupported"
    route = qualify_agent_goal("Translate the presentation into Arabic.", settings())
    assert route.tools == ["presentation.create"]
    assert qualify_agent_goal("The email translation is complete.", settings()).execution == "unsupported"


@pytest.mark.parametrize("goal", [
    "Revise the selected original email into Arabic only",
    "Translate the selected email into Arabic.",
    "Rewrite the original e-mail in Bangla.",
    "Please edit the selected mail in Spanish.",
])
def test_private_email_revision_uses_existing_draft_tool(goal):
    route = qualify_agent_goal(goal, settings())
    assert route.execution == "agent_run"
    assert route.capability == "email"
    assert route.tools == ["email.draft"]
    assert route.access == "write"
    assert route.provider == "coworker_model"
    assert route.consequential is False


@pytest.mark.parametrize("goal", [
    "Revise the email and send it to the team.",
    "Translate the email and send it.",
])
def test_email_revision_does_not_bypass_send_approval(goal):
    route = qualify_agent_goal(goal, settings())
    assert route.execution == "actions"
    assert route.capability == "email"
    assert route.tools == []
    assert route.consequential is True


@pytest.mark.parametrize(("goal", "execution", "tools"), [
    ("How do I revise the email?", "direct_answer", []),
    ("Revise the email and delete it.", "unsupported", []),
    ("Inspect the selected email.", "unsupported", []),
    ("Revise the selected document.", "agent_run", ["document.create"]),
])
def test_email_revision_preserves_other_routing_boundaries(goal, execution, tools):
    route = qualify_agent_goal(goal, settings())
    assert route.execution == execution
    assert route.tools == tools


def test_email_revision_respects_disabled_work_capability():
    disabled = replace(settings(), work_services_enabled=False)
    route = qualify_agent_goal("Revise the selected original email into Arabic only", disabled)
    assert route.execution == "unsupported"
    assert route.reason_code == "capability_disabled"
    assert route.capability_available is False
    assert route.tools == []


@pytest.mark.parametrize("goal", [
    "Revise the original email in Arabic only. Do not send it.",
    "Rewrite the team email in Arabic; don't send.",
    "Edit the email draft and keep it unsent.",
    "আগের ইমেইলটা আরবিতে সংশোধন করো, পাঠাবে না।",
    "Update the selected email in Bangla.",
    "Revisar el correo original en árabe. No enviar.",
    "ترجم البريد الأصلي. لا ترسل.",
])
def test_email_revision_routes_to_private_drafting_without_send(goal):
    route = qualify_agent_goal(goal, settings())
    assert route.execution == "agent_run"
    assert route.tools == ["email.draft"]
    assert route.capability == "email"
    assert route.consequential is False


@pytest.mark.parametrize("goal", [
    "Send this email to the finance team.",
    "Please send the revised email now.",
    "Revise the email. Do not send it yet. Send it to the finance team tomorrow.",
])
def test_explicit_email_send_remains_consequential_after_revision_support(goal):
    route = qualify_agent_goal(goal, settings())
    assert route.execution == "actions"
    assert route.capability == "email"
    assert route.consequential is True


@pytest.mark.parametrize("goal", [
    "The email update is complete.",
    "Revise the email and delete it. Do not send it.",
])
def test_email_revision_markers_do_not_admit_status_or_destructive_requests(goal):
    route = qualify_agent_goal(goal, settings())
    assert route.execution == "unsupported"
    assert route.tools == []


@pytest.mark.parametrize("goal", [
    "মায়াকে ৩১ ডিসেম্বর ২০২৬-এর মধ্যে ৩০০ টাকা দেওয়ার কথা মনে করিয়ে দেওয়ার জন্য ইংরেজিতে একটি খসড়া লিখুন। পাঠাবেন না।",
    "Write a draft in English to remind Maya to pay BDT 300 by 31 December 2026. Do not send.",
    "Redacta un borrador en árabe para recordarle a Maya que pague 300 BDT antes del 31 de diciembre de 2026. No enviar.",
])
def test_unsent_reminder_draft_routes_to_private_document_not_automation(goal):
    route = qualify_agent_goal(goal, settings())
    assert route.execution == "agent_run"
    assert route.capability == "document"
    assert route.tools == ["document.create"]
    assert route.consequential is False


def test_private_reminder_draft_does_not_override_explicit_schedule():
    route = qualify_agent_goal(
        "প্রতিদিন মায়াকে টাকা দেওয়ার কথা মনে করিয়ে দেওয়ার জন্য একটি খসড়া লিখুন। পাঠাবেন না।",
        settings(),
    )
    assert route.execution == "automation"
    assert route.tools == []


def test_private_reminder_draft_does_not_override_another_explicit_action():
    route = qualify_agent_goal(
        "Write a draft to remind Maya to pay 300 BDT. Do not send. Book a flight tomorrow.",
        settings(),
    )
    assert route.execution == "transactions"
    assert route.tools == []


def test_private_reminder_draft_does_not_override_following_send_instruction():
    route = qualify_agent_goal(
        "Write a draft to remind Maya to pay BDT 300. Do not send yet. Send it tomorrow.",
        settings(),
    )
    assert route.execution == "unsupported"
    assert route.tools == []


def test_private_reminder_draft_respects_disabled_work_service():
    route = qualify_agent_goal(
        "Write a draft to remind Maya to pay BDT 300. Do not send.",
        replace(settings(), work_services_enabled=False),
    )
    assert route.execution == "unsupported"
    assert route.reason_code == "capability_disabled"
    assert route.tools == []
