from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from scripts import staging_live_restaurant_reservations as live


def test_wrong_hash_changes_valid_digest():
    value = "a" * 64
    changed = live.wrong_hash(value)
    assert changed != value
    assert len(changed) == 64


def test_validate_authority_requires_exact_bounded_restaurant_scope():
    live.validate_authority({
        "schema_version": 2,
        "source_revision": "a" * 40,
        "personal_transactions_enabled": True,
        "restaurant_reservations_enabled": True,
        "shopping_checkout_enabled": False,
        "travel_booking_enabled": False,
        "operations": [live.OPERATION],
    })
    with pytest.raises(live.RestaurantReservationProbeError):
        live.validate_authority({
            "schema_version": 2,
            "source_revision": "a" * 40,
            "personal_transactions_enabled": True,
            "restaurant_reservations_enabled": True,
            "shopping_checkout_enabled": True,
            "travel_booking_enabled": False,
            "operations": [live.OPERATION],
        })


def test_validate_review_surface_enforces_zero_payment():
    value = {
        "transaction": {
            "transaction_kind": "restaurant_reservation",
            "provider": "opentable",
            "state": "terms_ready",
            "currency": "XXX",
        },
        "terms": {"currency": "XXX", "total_minor": 0},
        "reservation": {
            "availability_sha256": "b" * 64,
            "availability": {"payment_required": False},
        },
    }
    live.validate_review_surface(value)
    value["reservation"]["availability"]["payment_required"] = True
    with pytest.raises(live.RestaurantReservationProbeError):
        live.validate_review_surface(value)


def test_receipt_evidence_requires_provider_confirmation_and_no_payment():
    prepared, value = approved_booking()
    digest = live.receipt_evidence(value, prepared=prepared)
    assert len(digest) == 64

    value["receipt"]["payment_required"] = True
    with pytest.raises(live.RestaurantReservationProbeError):
        live.receipt_evidence(value, prepared=prepared)


def approved_booking():
    payload = {
        "restaurant_id": 42,
        "restaurant_name": "Synthetic Test Restaurant",
        "time_zone": "America/New_York",
        "party_size": 2,
        "reservation_attribute": "default",
        "dining_area_id": None,
        "environment": "sandbox",
        "date_time": "2026-12-30T18:30:00-05:00",
        "no_payment_required": True,
    }
    prepared = {
        "id": "11111111-1111-1111-1111-111111111111",
        "preview_hash": "a" * 64,
        "preview": {"payload": payload},
    }
    completed = {
        **prepared,
        "state": "succeeded",
        "receipt": {
            **payload,
            "date_time": "2026-12-30T18:30:00",
            "provider": "opentable",
            "status": "reservation_confirmed",
            "payment_required": False,
            "confirmation_number": 12345,
        },
    }
    return prepared, completed


@pytest.mark.parametrize(("field", "value"), [
    ("restaurant_id", 43),
    ("party_size", 3),
    ("date_time", "2026-12-30T19:30:00"),
    ("time_zone", "America/Chicago"),
    ("confirmation_number", True),
])
def test_receipt_evidence_requires_exact_reservation_details(field, value):
    prepared, completed = approved_booking()
    assert len(live.receipt_evidence(completed, prepared=prepared)) == 64
    completed["receipt"][field] = value
    with pytest.raises(live.RestaurantReservationProbeError):
        live.receipt_evidence(completed, prepared=prepared)


@pytest.mark.parametrize(("field", "value"), [
    ("id", "22222222-2222-2222-2222-222222222222"),
    ("preview_hash", "b" * 64),
    ("preview", {"payload": {"no_payment_required": True}}),
])
def test_receipt_evidence_requires_the_prepared_action(field, value):
    prepared, completed = approved_booking()
    completed[field] = value
    with pytest.raises(live.RestaurantReservationProbeError):
        live.receipt_evidence(completed, prepared=prepared)
