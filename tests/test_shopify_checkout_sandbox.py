from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from services.coworker.action_registry import ACTION_SPECS, stable_digest
from services.coworker.shopping_cart_schemas import ShoppingCartReviewRequest
from services.coworker.shopping_checkout_adapter import ShoppingCheckoutProviderAdapter
from services.coworker.shopify_checkout_sandbox import (
    ShopifySandboxCheckoutAdapter,
    ShopifySandboxError,
    shopify_cart_reference,
)

SHOP = "synthetic-fixtures.myshopify.com"
TOKEN = "synthetic-cart-123"
CART_ID = f"gid://shopify/Cart/{TOKEN}?key=synthetic-key"
PRODUCT = "gid://shopify/Product/10"
VARIANT = "gid://shopify/ProductVariant/11"
ORDER = "gid://shopify/Order/90"
KEY = "a" * 64
ORIGIN = f"https://{SHOP}"
LINK = f"{ORIGIN}/checkouts/synthetic"
MONEY = {"amount": "8.50", "currencyCode": "USD"}
ZERO = {"amount": "0.00", "currencyCode": "USD"}


def packet():
    now = datetime.now(timezone.utc)
    reference = shopify_cart_reference(SHOP, CART_ID)
    cart = ShoppingCartReviewRequest(
        merchant_name="Synthetic fixtures",
        merchant_cart_id=reference,
        items=[dict(product_id=PRODUCT, title="Fixture", variant=VARIANT, quantity=1,
                    unit_price_minor=850, line_total_minor=850)],
        price=dict(currency="USD", subtotal_minor=850, total_minor=850),
        fulfillment_method="digital", fulfillment_terms="Test download",
        return_terms="Synthetic, no real sale", quoted_at=now - timedelta(minutes=1),
        quote_expires_at=now + timedelta(minutes=30),
    ).model_dump(mode="json")
    preview = dict(
        checkout_binding_id="11111111-1111-4111-8111-111111111111",
        transaction_id="22222222-2222-4222-8222-222222222222",
        verification_id="33333333-3333-4333-8333-333333333333",
        transaction_revision=1, terms_revision=1, terms_sha256="b" * 64,
        cart_sha256=stable_digest(cart), verification_snapshot_sha256="c" * 64,
        provider="shopify", merchant_cart_id=reference, currency="USD", total_minor=850,
        checkout_binding_scope_sha256="d" * 64, expires_at=cart["quote_expires_at"],
    )
    return cart, preview


def fixture_data():
    shop = {"myshopifyDomain": SHOP, "name": "Synthetic fixtures",
            "plan": {"partnerDevelopment": True}}
    cart = {
        "id": CART_ID, "checkoutUrl": LINK,
        "cost": {"totalAmount": MONEY, "subtotalAmount": MONEY},
        "lines": {"pageInfo": {"hasNextPage": False}, "nodes": [
            {"quantity": 1, "sellingPlanAllocation": None, "attributes": [],
             "cost": {"amountPerQuantity": MONEY, "totalAmount": MONEY},
             "merchandise": {"id": VARIANT, "requiresShipping": False, "product": {"id": PRODUCT}}},
        ]},
        "discountCodes": [],
    }
    order = {
        "id": ORDER, "test": True, "cartToken": TOKEN, "cancelledAt": None,
        "confirmed": True, "edited": False,
        "displayFinancialStatus": "PAID", "currentTotalPriceSet": {"presentmentMoney": MONEY},
        "currentShippingPriceSet": {"presentmentMoney": ZERO},
        "currentTotalTaxSet": {"presentmentMoney": ZERO},
        "currentTotalDiscountsSet": {"presentmentMoney": ZERO},
        "currentTotalAdditionalFeesSet": None, "currentTotalDutiesSet": None,
        "totalTipReceivedSet": {"presentmentMoney": ZERO},
        "totalRefundedSet": {"presentmentMoney": ZERO},
        "lineItems": {"pageInfo": {"hasNextPage": False}, "nodes": [{
            "currentQuantity": 1, "quantity": 1, "requiresShipping": False,
            "product": {"id": PRODUCT}, "variant": {"id": VARIANT},
            "originalUnitPriceSet": {"presentmentMoney": MONEY},
            "customAttributes": [], "sellingPlan": None,
        }]},
        "transactions": [{"kind": "SALE", "status": "SUCCESS", "test": True,
                          "processedAt": datetime.now(timezone.utc).isoformat(),
                          "amountSet": {"presentmentMoney": MONEY}}],
    }
    return shop, cart, order


def run_scenario(exercise, change=None):
    approved, preview = packet()
    shop, cart, order = fixture_data()
    state = {"orders": [], "calls": [], "shop": shop, "cart": cart, "order": order}
    if change:
        change(state)

    def handle(request):
        assert request.url.host == SHOP
        body = json.loads(request.content)
        query = body["query"]
        state["calls"].append(query)
        assert query.strip().startswith("query ") and "mutation" not in query
        if "/admin/" in request.url.path:
            assert request.headers["X-Shopify-Access-Token"] == "admin-fixture"
            assert "Shopify-Storefront-Private-Token" not in request.headers
            data = {"shop": shop}
            if "orders(" in query:
                assert body["variables"] == {"filter": f"cart_token:{TOKEN}"}
                data["orders"] = {"nodes": state["orders"], "pageInfo": {"hasNextPage": False}}
            if "order(" in query:
                assert body["variables"] == {"id": ORDER}
                data["order"] = order
        else:
            assert request.headers["Shopify-Storefront-Private-Token"] == "storefront-fixture"
            assert "X-Shopify-Access-Token" not in request.headers
            assert body["variables"] == {"id": CART_ID}
            data = {"cart": cart}
        return httpx.Response(200, headers={"X-Shopify-API-Version": "2026-10"}, json={"data": data})

    async def main():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            adapter = ShopifySandboxCheckoutAdapter(
                client=client, shop_domain=SHOP, cart_access_id=CART_ID,
                approved_cart=approved, preview=preview, idempotency_key=KEY,
                admin_token="admin-fixture", storefront_token="storefront-fixture",
                adapter_revision="e" * 40, allow_sandbox_queries=True,
            )
            await exercise(adapter, preview, state)

    asyncio.run(main())


def test_exact_handoff_replays_without_mutations_and_completes_from_authenticated_test_order():
    async def check(adapter, preview, state):
        assert isinstance(adapter, ShoppingCheckoutProviderAdapter)
        assert "shopping_checkout_create" not in ACTION_SPECS
        assert await adapter.lookup_checkout_receipt(idempotency_key=KEY) is None
        first = await adapter.create_checkout_handoff(preview=preview, idempotency_key=KEY)
        assert first == {"handoff_id": preview["merchant_cart_id"], "handoff_url": LINK}
        assert await adapter.create_checkout_handoff(preview=preview, idempotency_key=KEY) == first
        assert "?key=" not in first["handoff_id"]
        state["orders"] = [state["order"]]
        receipt = await adapter.lookup_checkout_receipt(idempotency_key=KEY)
        assert receipt["provider_order_id"] == ORDER
        assert receipt["status"] == "confirmed" and receipt["total_minor"] == 850
        assert await adapter.lookup_checkout_receipt(provider_order_id=ORDER) == receipt

    run_scenario(check)


@pytest.mark.parametrize("state_change", [
    lambda s: s["shop"]["plan"].update(partnerDevelopment=False),
    lambda s: s["cart"].update(checkoutUrl="https://other-fixture.myshopify.com/checkout"),
    lambda s: s["cart"]["lines"]["nodes"][0].update(quantity=2),
    lambda s: s["cart"]["lines"]["nodes"][0]["merchandise"].update(requiresShipping=True),
    lambda s: s["cart"]["cost"].update(totalAmount={"amount": "8.51", "currencyCode": "USD"}),
])
def test_handoff_refuses_unapproved_store_origin_items_and_price(state_change):
    async def check(adapter, preview, _state):
        with pytest.raises(ShopifySandboxError):
            await adapter.create_checkout_handoff(preview=preview, idempotency_key=KEY)

    run_scenario(check, state_change)


@pytest.mark.parametrize(("field", "value"), [
    ("test", False),
    ("confirmed", False),
    ("edited", True),
    ("cartToken", "other-cart"),
    ("displayFinancialStatus", "PENDING"),
    ("cancelledAt", "2026-12-21T00:00:00Z"),
    ("currentTotalPriceSet", {"presentmentMoney": {"amount": "8.51", "currencyCode": "USD"}}),
    ("transactions", []),
    ("currentTotalAdditionalFeesSet", {"presentmentMoney": MONEY}),
    ("totalRefundedSet", {"presentmentMoney": MONEY}),
])
def test_inexact_or_unpaid_order_never_confirms(field, value):
    async def check(adapter, _preview, state):
        state["order"][field] = value
        state["orders"] = [state["order"]]
        assert await adapter.lookup_checkout_receipt(idempotency_key=KEY) is None

    run_scenario(check)


def test_existing_or_ambiguous_orders_do_not_reopen_the_checkout():
    async def check(adapter, preview, state):
        state["orders"] = [state["order"], {**state["order"], "id": "gid://shopify/Order/91"}]
        assert await adapter.lookup_checkout_receipt(idempotency_key=KEY) is None
        with pytest.raises(ShopifySandboxError, match="already has order evidence"):
            await adapter.create_checkout_handoff(preview=preview, idempotency_key=KEY)
        assert not any("SandboxCart" in query for query in state["calls"])

    run_scenario(check)


def test_sandbox_io_is_disabled_by_default():
    approved, preview = packet()
    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: pytest.fail("No provider request is authorized")
        )) as client:
            with pytest.raises(ShopifySandboxError, match="explicit operator permission"):
                ShopifySandboxCheckoutAdapter(
                    client=client, shop_domain=SHOP, cart_access_id=CART_ID,
                    approved_cart=approved, preview=preview, idempotency_key=KEY,
                    admin_token="admin-fixture", storefront_token="storefront-fixture",
                    adapter_revision="e" * 40,
                )

    asyncio.run(check())


def test_changed_preview_or_key_never_reaches_provider():
    async def check(adapter, preview, state):
        with pytest.raises(ShopifySandboxError):
            await adapter.create_checkout_handoff(preview={**preview, "total_minor": 851}, idempotency_key=KEY)
        with pytest.raises(ShopifySandboxError):
            await adapter.lookup_checkout_receipt(idempotency_key="f" * 64)
        assert not state["calls"]

    run_scenario(check)
