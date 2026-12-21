"""Read-only Shopify development-store adapter. Not registered or deployed."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

import httpx

from .action_registry import stable_digest
from .errors import CoworkerError
from .hosted_transaction_handoff import (
    HostedTransactionHandoffError,
    build_hosted_transaction_handoff,
)
from .shopping_cart_schemas import ShoppingCartReviewRequest
from .shopping_checkout_contract import ShoppingCheckoutPreview, validate_checkout_receipt


_API_VERSION = "2026-10"
_STORE_DOMAIN = r"[a-z0-9][a-z0-9-]{0,61}\.myshopify\.com"
_CART_ID = r"gid://shopify/Cart/([A-Za-z0-9_-]{1,180})\?key=[A-Za-z0-9_-]{1,180}"
_ORDER_ID = r"gid://shopify/Order/[1-9][0-9]{0,20}"
_SHOP = "query SandboxShop { shop { name myshopifyDomain plan { partnerDevelopment } } }"
_CART = """
query SandboxCart($id: ID!) {
  cart(id: $id) {
    id checkoutUrl
    discountCodes { applicable }
    cost { totalAmount { amount currencyCode } subtotalAmount { amount currencyCode } }
    lines(first: 2) {
      pageInfo { hasNextPage }
      nodes {
        quantity attributes { key } sellingPlanAllocation { sellingPlan { id } }
        cost { amountPerQuantity { amount currencyCode } totalAmount { amount currencyCode } }
        merchandise { ... on ProductVariant { id requiresShipping product { id } } }
      }
    }
  }
}
"""
_ORDER_FIELDS = """
  id test cartToken confirmed edited cancelledAt displayFinancialStatus
  currentTotalPriceSet { presentmentMoney { amount currencyCode } }
  currentShippingPriceSet { presentmentMoney { amount currencyCode } }
  currentTotalTaxSet { presentmentMoney { amount currencyCode } }
  currentTotalDiscountsSet { presentmentMoney { amount currencyCode } }
  currentTotalAdditionalFeesSet { presentmentMoney { amount currencyCode } }
  currentTotalDutiesSet { presentmentMoney { amount currencyCode } }
  totalTipReceivedSet { presentmentMoney { amount currencyCode } }
  totalRefundedSet { presentmentMoney { amount currencyCode } }
  lineItems(first: 2) {
    pageInfo { hasNextPage }
    nodes {
      currentQuantity quantity requiresShipping customAttributes { key } sellingPlan { name }
      product { id } variant { id }
      originalUnitPriceSet { presentmentMoney { amount currencyCode } }
    }
  }
  transactions(first: 2) {
    status kind test processedAt amountSet { presentmentMoney { amount currencyCode } }
  }
"""
_ORDERS = """
query SandboxOrders($filter: String!) {
  orders(first: 2, query: $filter) { pageInfo { hasNextPage } nodes { %s } }
}
""" % _ORDER_FIELDS
_ORDER = "query SandboxOrder($id: ID!) { order(id: $id) { %s } }" % _ORDER_FIELDS


class ShopifySandboxError(RuntimeError):
    """Non-sensitive failure detail, with no request, credentials or checkout URL."""


def _cart_token(shop_domain: str, cart_access_id: str) -> str:
    if not re.fullmatch(_STORE_DOMAIN, shop_domain):
        raise ShopifySandboxError("A canonical Shopify development store domain is required.")
    match = re.fullmatch(_CART_ID, cart_access_id)
    if not match:
        raise ShopifySandboxError("A brokered Shopify cart access ID is required.")
    return match[1]


def shopify_cart_reference(shop_domain: str, cart_access_id: str) -> str:
    """Create a review-safe reference; never put Shopify's cart access ID in a preview."""
    token = _cart_token(shop_domain, cart_access_id)
    return stable_digest({"provider": "shopify", "shop": shop_domain, "cart_token": token})


def _mapping(value: Any) -> dict:
    if not isinstance(value, dict):
        raise ShopifySandboxError("Unexpected Shopify response shape.")
    return value


def _nodes(value: Any) -> list:
    connection = _mapping(value)
    if (
        _mapping(connection.get("pageInfo")).get("hasNextPage") is not False
        or not isinstance(connection.get("nodes"), list)
    ):
        raise ShopifySandboxError("Incomplete Shopify result.")
    return connection["nodes"]


def _usd_matches(value: Any, minor: int) -> bool:
    if not isinstance(value, dict) or value.get("currencyCode") != "USD":
        return False
    amount = value.get("amount")
    if not isinstance(amount, str) or not re.fullmatch(r"[0-9]{1,17}(?:\.[0-9]{1,2})?", amount):
        return False
    whole, _, fraction = amount.partition(".")
    return int(whole) * 100 + int(fraction.ljust(2, "0")) == minor


def _presentment_matches(value: Any, minor: int) -> bool:
    return isinstance(value, dict) and _usd_matches(value.get("presentmentMoney"), minor)


class ShopifySandboxCheckoutAdapter:
    """One pre-existing, approved USD digital cart; only authenticated queries."""

    provider_name = "shopify"
    action_kind = "shopping_checkout_create"
    contract_version = 1
    credential_scopes = frozenset({
        "read_orders", "unauthenticated_read_checkouts", "unauthenticated_read_product_listings",
    })
    supports_idempotency = True  # Re-read the same cart; no create or retry side effects.
    supports_lookup_by_idempotency_key = True
    supports_lookup_by_provider_order_id = True
    payment_mode = "merchant_hosted_user_present"
    receives_payment_instrument = False
    implementation_test_only = True
    implementation_test_environment = "staging"

    def __init__(
        self,
        *,
        client: httpx.AsyncClient,
        shop_domain: str,
        cart_access_id: str,
        approved_cart: dict,
        preview: dict,
        idempotency_key: str,
        admin_token: str,
        storefront_token: str,
        adapter_revision: str,
        allow_sandbox_queries: bool = False,
    ) -> None:
        if allow_sandbox_queries is not True:
            raise ShopifySandboxError("Shopify sandbox queries need explicit operator permission.")
        if (
            not re.fullmatch(r"[0-9a-f]{64}", idempotency_key)
            or not re.fullmatch(r"[0-9a-f]{40}", adapter_revision)
            or not admin_token.strip()
            or not storefront_token.strip()
        ):
            raise ShopifySandboxError("Shopify sandbox binding or brokered credentials are missing.")
        self._cart_token = _cart_token(shop_domain, cart_access_id)
        try:
            self._preview = ShoppingCheckoutPreview.model_validate(preview)
            self._cart = ShoppingCartReviewRequest.model_validate(approved_cart)
        except ValueError:
            raise ShopifySandboxError("Invalid reviewed Shopify checkout binding.") from None
        price = self._cart.price
        if (
            self._preview.provider != self.provider_name
            or self._preview.merchant_cart_id != shopify_cart_reference(shop_domain, cart_access_id)
            or self._cart.merchant_cart_id != self._preview.merchant_cart_id
            or self._preview.cart_sha256 != stable_digest(self._cart.model_dump(mode="json"))
            or self._preview.currency != "USD"
            or price.currency != "USD"
            or price.total_minor != self._preview.total_minor
            or price.total_minor <= 0
            or any((price.tax_minor, price.fees_minor, price.shipping_minor, price.discount_minor))
            or self._cart.fulfillment_method != "digital"
            or len(self._cart.items) != 1
            or not self._cart.items[0].variant
            or self._preview.expires_at > self._cart.quote_expires_at
        ):
            raise ShopifySandboxError("Expected one approved USD digital cart with no extras.")
        self._item = self._cart.items[0]
        self._client = client
        self._shop = shop_domain
        self._cart_access_id = cart_access_id
        self._admin_token = admin_token
        self._storefront_token = storefront_token
        self._key = idempotency_key
        self._handoff_url: str | None = None
        self.adapter_revision = adapter_revision
        self.checkout_origin = f"https://{shop_domain}"
        self.implementation_test_origin = self.checkout_origin

    async def _query(self, query: str, *, admin: bool, variables: dict) -> dict:
        prefix = "/admin" if admin else ""
        header = (
            {"X-Shopify-Access-Token": self._admin_token}
            if admin else {"Shopify-Storefront-Private-Token": self._storefront_token}
        )
        try:
            response = await self._client.post(
                f"https://{self._shop}{prefix}/api/{_API_VERSION}/graphql.json",
                headers=header,
                json={"query": query, "variables": variables},
                follow_redirects=False,
                timeout=15,
            )
            response.raise_for_status()
            if response.headers.get("X-Shopify-API-Version") != _API_VERSION:
                raise ShopifySandboxError("Shopify API revision did not match the pinned contract.")
            body = _mapping(response.json())
        except (httpx.HTTPError, ValueError):
            raise ShopifySandboxError("Shopify sandbox query failed.") from None
        if body.get("errors"):
            raise ShopifySandboxError("Shopify sandbox query did not return clean evidence.")
        return _mapping(body.get("data"))

    async def _require_development_store(self) -> None:
        data = await self._query(_SHOP, admin=True, variables={})
        shop = _mapping(data.get("shop"))
        if (
            shop.get("myshopifyDomain") != self._shop
            or shop.get("name") != self._cart.merchant_name
            or _mapping(shop.get("plan")).get("partnerDevelopment") is not True
        ):
            raise ShopifySandboxError("Shopify did not verify the approved development store.")

    async def _orders_for_cart(self) -> list:
        data = await self._query(
            _ORDERS, admin=True, variables={"filter": f"cart_token:{self._cart_token}"},
        )
        return _nodes(data.get("orders"))

    def _matches_cart(self, cart: dict) -> bool:
        lines = _nodes(cart.get("lines"))
        if len(lines) != 1:
            return False
        line = _mapping(lines[0])
        merchandise = _mapping(line.get("merchandise"))
        cost = _mapping(cart.get("cost"))
        line_cost = _mapping(line.get("cost"))
        return (
            cart.get("id") == self._cart_access_id
            and cart.get("discountCodes") == []
            and _usd_matches(cost.get("totalAmount"), self._preview.total_minor)
            and _usd_matches(cost.get("subtotalAmount"), self._preview.total_minor)
            and merchandise.get("id") == self._item.variant
            and _mapping(merchandise.get("product")).get("id") == self._item.product_id
            and merchandise.get("requiresShipping") is False
            and type(line.get("quantity")) is int
            and line["quantity"] == self._item.quantity
            and line.get("attributes") == []
            and "sellingPlanAllocation" in line and line["sellingPlanAllocation"] is None
            and _usd_matches(line_cost.get("amountPerQuantity"), self._item.unit_price_minor)
            and _usd_matches(line_cost.get("totalAmount"), self._item.line_total_minor)
        )

    async def create_checkout_handoff(self, *, preview: dict, idempotency_key: str) -> dict:
        try:
            same_preview = ShoppingCheckoutPreview.model_validate(preview) == self._preview
        except ValueError:
            same_preview = False
        now = datetime.now(timezone.utc)
        if not same_preview or idempotency_key != self._key or self._preview.expires_at <= now:
            raise ShopifySandboxError("Shopify handoff does not match the current approved binding.")
        await self._require_development_store()
        if await self._orders_for_cart():
            raise ShopifySandboxError("Shopify cart already has order evidence; do not reopen checkout.")
        data = await self._query(_CART, admin=False, variables={"id": self._cart_access_id})
        cart = _mapping(data.get("cart"))
        if not self._matches_cart(cart):
            raise ShopifySandboxError("Shopify cart no longer matches the approved terms.")
        url = cart.get("checkoutUrl")
        try:
            handoff = build_hosted_transaction_handoff(
                self._preview.model_dump(mode="json"),
                handoff_id=self._preview.merchant_cart_id,
                handoff_url=url,
                reviewed_handoff_origin=self.checkout_origin,
            )
        except HostedTransactionHandoffError:
            raise ShopifySandboxError("Shopify checkout URL does not match the reviewed handoff.") from None
        if self._handoff_url is not None and self._handoff_url != url:
            raise ShopifySandboxError("Shopify returned a changed checkout link; review the cart again.")
        self._handoff_url = url
        return {"handoff_id": handoff["handoff_id"], "handoff_url": url}

    def _paid_test_receipt(self, order: dict) -> dict | None:
        order_id = order.get("id")
        if (
            not isinstance(order_id, str)
            or not re.fullmatch(_ORDER_ID, order_id)
            or order.get("cartToken") != self._cart_token
            or order.get("test") is not True
            or order.get("confirmed") is not True
            or order.get("edited") is not False
            or "cancelledAt" not in order or order["cancelledAt"] is not None
            or order.get("displayFinancialStatus") != "PAID"
            or not _presentment_matches(order.get("currentTotalPriceSet"), self._preview.total_minor)
            or not all(_presentment_matches(order.get(field), 0) for field in (
                "currentShippingPriceSet", "currentTotalTaxSet", "currentTotalDiscountsSet",
                "totalTipReceivedSet", "totalRefundedSet",
            ))
            or any(field not in order or (
                order[field] is not None and not _presentment_matches(order[field], 0)
            ) for field in ("currentTotalAdditionalFeesSet", "currentTotalDutiesSet"))
        ):
            return None
        items = _nodes(order.get("lineItems"))
        transactions = order.get("transactions")
        if len(items) != 1 or not isinstance(transactions, list) or len(transactions) != 1:
            return None
        item = _mapping(items[0])
        payment = _mapping(transactions[0])
        if (
            item.get("requiresShipping") is not False
            or item.get("customAttributes") != []
            or "sellingPlan" not in item or item["sellingPlan"] is not None
            or _mapping(item.get("product")).get("id") != self._item.product_id
            or _mapping(item.get("variant")).get("id") != self._item.variant
            or any(type(item.get(key)) is not int or item[key] != self._item.quantity
                   for key in ("quantity", "currentQuantity"))
            or not _presentment_matches(item.get("originalUnitPriceSet"), self._item.unit_price_minor)
            or payment.get("kind") != "SALE"
            or payment.get("status") != "SUCCESS"
            or payment.get("test") is not True
            or not _presentment_matches(payment.get("amountSet"), self._preview.total_minor)
        ):
            return None
        timestamp = payment.get("processedAt")
        try:
            if not isinstance(timestamp, str):
                return None
            confirmed_at = datetime.fromisoformat(timestamp)
            if (
                confirmed_at.tzinfo is None
                or confirmed_at <= self._cart.quoted_at
                or confirmed_at > datetime.now(timezone.utc)
            ):
                return None
            receipt = {
                "provider": self.provider_name, "provider_order_id": order_id,
                "merchant_cart_id": self._preview.merchant_cart_id,
                "currency": "USD", "total_minor": self._preview.total_minor,
                "status": "confirmed", "confirmed_at": confirmed_at.isoformat(),
            }
            validate_checkout_receipt(self._preview.model_dump(mode="json"), receipt)
            return receipt
        except (ValueError, CoworkerError):
            return None

    async def lookup_checkout_receipt(
        self, *, idempotency_key: str | None = None, provider_order_id: str | None = None,
    ) -> dict | None:
        if (
            (idempotency_key is None) == (provider_order_id is None)
            or (idempotency_key is not None and idempotency_key != self._key)
            or (provider_order_id is not None and not re.fullmatch(_ORDER_ID, provider_order_id))
        ):
            raise ShopifySandboxError("Shopify lookup must use one approved receipt reference.")
        await self._require_development_store()
        if provider_order_id is not None:
            data = await self._query(_ORDER, admin=True, variables={"id": provider_order_id})
            order = data.get("order")
            if not isinstance(order, dict) or order.get("id") != provider_order_id:
                return None
        else:
            orders = await self._orders_for_cart()
            if len(orders) != 1:
                return None
            order = _mapping(orders[0])
        return self._paid_test_receipt(order)
