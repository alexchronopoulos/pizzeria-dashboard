from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from .domain import Item, Modifier, Order
from .square_api import SquareAPIError, SquareClient


@dataclass(frozen=True, slots=True)
class ClassificationRules:
    pizza_category_names: tuple[str, ...] = ("pizza", "pizzas")
    hidden_category_names: tuple[str, ...] = (
        "drink",
        "drinks",
        "beverage",
        "beverages",
    )
    pizza_item_keywords: tuple[str, ...] = ("pizza", "pie")
    slice_category_names: tuple[str, ...] = ("slice", "slices")
    slice_item_keywords: tuple[str, ...] = ("slice", "slices")
    hidden_item_keywords: tuple[str, ...] = (
        "drink",
        "beverage",
        "coke",
        "soda",
        "water",
    )
    salad_modifier_keywords: tuple[str, ...] = ("salad",)
    side_modifier_keywords: tuple[str, ...] = ("side",)
    cookie_modifier_keywords: tuple[str, ...] = ("cookie",)
    salad_category_names: tuple[str, ...] = ("salad", "salads")
    salad_item_keywords: tuple[str, ...] = ("salad",)
    side_category_names: tuple[str, ...] = ("side", "sides")
    side_item_keywords: tuple[str, ...] = ("side",)
    dessert_category_names: tuple[str, ...] = ("dessert", "desserts")
    dessert_item_keywords: tuple[str, ...] = ("dessert",)
    merch_category_names: tuple[str, ...] = ("merch", "merchandise")
    merch_item_keywords: tuple[str, ...] = ("merch", "shirt", "hat", "tote")
    cookie_category_names: tuple[str, ...] = ("cookie", "cookies")
    cookie_item_keywords: tuple[str, ...] = ("cookie",)

    @classmethod
    def from_mapping(cls, values: Mapping[str, object]) -> "ClassificationRules":
        return cls(
            pizza_category_names=_csv(
                values.get("SQUARE_PIZZA_CATEGORY_NAMES"), ("Pizza", "Pizzas")
            ),
            hidden_category_names=_csv(
                values.get("SQUARE_HIDDEN_CATEGORY_NAMES"),
                ("Drink", "Drinks", "Beverage", "Beverages"),
            ),
            pizza_item_keywords=_csv(
                values.get("SQUARE_PIZZA_ITEM_KEYWORDS"), ("pizza", "pie")
            ),
            slice_category_names=_csv(
                values.get("SQUARE_SLICE_CATEGORY_NAMES"), ("Slice", "Slices")
            ),
            slice_item_keywords=_csv(
                values.get("SQUARE_SLICE_ITEM_KEYWORDS"), ("slice", "slices")
            ),
            hidden_item_keywords=_csv(
                values.get("SQUARE_HIDDEN_ITEM_KEYWORDS"),
                ("drink", "beverage", "coke", "soda", "water"),
            ),
            salad_modifier_keywords=_csv(
                values.get("SQUARE_SALAD_MODIFIER_KEYWORDS"), ("salad",)
            ),
            side_modifier_keywords=_csv(
                values.get("SQUARE_SIDE_MODIFIER_KEYWORDS"), ("side",)
            ),
            cookie_modifier_keywords=_csv(
                values.get("SQUARE_COOKIE_MODIFIER_KEYWORDS"), ("cookie",)
            ),
            salad_category_names=_csv(
                values.get("SQUARE_SALAD_CATEGORY_NAMES"), ("Salad", "Salads")
            ),
            salad_item_keywords=_csv(
                values.get("SQUARE_SALAD_ITEM_KEYWORDS"), ("salad",)
            ),
            side_category_names=_csv(
                values.get("SQUARE_SIDE_CATEGORY_NAMES"), ("Side", "Sides")
            ),
            side_item_keywords=_csv(
                values.get("SQUARE_SIDE_ITEM_KEYWORDS"), ("side",)
            ),
            dessert_category_names=_csv(
                values.get("SQUARE_DESSERT_CATEGORY_NAMES"), ("Dessert", "Desserts")
            ),
            dessert_item_keywords=_csv(
                values.get("SQUARE_DESSERT_ITEM_KEYWORDS"), ("dessert",)
            ),
            merch_category_names=_csv(
                values.get("SQUARE_MERCH_CATEGORY_NAMES"), ("Merch", "Merchandise")
            ),
            merch_item_keywords=_csv(
                values.get("SQUARE_MERCH_ITEM_KEYWORDS"), ("merch", "shirt", "hat", "tote")
            ),
            cookie_category_names=_csv(
                values.get("SQUARE_COOKIE_CATEGORY_NAMES"),
                ("Cookie", "Cookies"),
            ),
            cookie_item_keywords=_csv(
                values.get("SQUARE_COOKIE_ITEM_KEYWORDS"), ("cookie",)
            ),
        )

    def classify_item(self, name: str, category_names: Sequence[str]) -> str:
        normalized_categories = tuple(_normalize(value) for value in category_names)
        normalized_name = _normalize(name)

        category_rules = (
            ("drink", self.hidden_category_names),
            ("slice", self.slice_category_names),
            ("pizza", self.pizza_category_names),
            ("salad", self.salad_category_names),
            ("side", self.side_category_names),
            ("merch", self.merch_category_names),
            ("dessert", self.dessert_category_names),
            ("cookie", self.cookie_category_names),
        )

        # Item-name rules resolve ambiguous catalog groupings such as a generic
        # "Desserts" category or a combined "Sides & Desserts" category. A
        # chocolate-chip cookie should remain a cookie even when its reporting
        # category is Desserts, while "Side Ranch" should remain a side.
        name_rules = (
            ("drink", self.hidden_item_keywords),
            ("slice", self.slice_item_keywords),
            ("pizza", self.pizza_item_keywords),
            ("cookie", self.cookie_item_keywords),
            ("salad", self.salad_item_keywords),
            ("side", self.side_item_keywords),
            ("merch", self.merch_item_keywords),
            ("dessert", self.dessert_item_keywords),
        )
        for category, keywords in name_rules:
            if _matches_configured_keyword(normalized_name, keywords):
                return category

        # POS slice items can share reporting categories with whole pies, so the
        # explicit slice category still takes precedence over pizza categories.
        for category, configured_names in category_rules:
            normalized_configured = tuple(_normalize(value) for value in configured_names)
            if _contains_configured_value(normalized_categories, normalized_configured):
                return category

        # Category names frequently include descriptive words, such as
        # "Traditional Pies" or "Seasonal Special Pies". Treat each configured
        # keyword set as category keywords too, so prefixes do not prevent an
        # otherwise obvious kitchen classification.
        keyword_category_rules = (
            ("drink", self.hidden_item_keywords),
            ("slice", self.slice_item_keywords),
            ("pizza", self.pizza_item_keywords),
            ("cookie", self.cookie_item_keywords),
            ("salad", self.salad_item_keywords),
            ("side", self.side_item_keywords),
            ("merch", self.merch_item_keywords),
            ("dessert", self.dessert_item_keywords),
        )
        for category, keywords in keyword_category_rules:
            if any(
                normalized_keyword in category_name
                for category_name in normalized_categories
                for keyword in keywords
                if (normalized_keyword := _normalize(keyword))
            ):
                return category
        return "other"

    def classify_modifier(self, name: str) -> str:
        normalized_name = _normalize(name)
        if any(
            _normalize(keyword) in normalized_name
            for keyword in self.salad_modifier_keywords
        ):
            return "salad"
        if any(
            _normalize(keyword) in normalized_name
            for keyword in self.cookie_modifier_keywords
        ):
            return "cookie"
        if any(
            re.search(rf"\b{re.escape(_normalize(keyword))}\b", normalized_name)
            for keyword in self.side_modifier_keywords
            if _normalize(keyword)
        ):
            return "side"
        return "topping"


@dataclass(frozen=True, slots=True)
class CatalogItemInfo:
    catalog_object_id: str
    item_name: str | None = None
    variation_name: str | None = None
    category_names: tuple[str, ...] = ()
    kitchen_name: str | None = None


@dataclass(frozen=True, slots=True)
class CatalogModifierInfo:
    catalog_object_id: str
    name: str | None = None
    kitchen_name: str | None = None


@dataclass(frozen=True, slots=True)
class SquareOrderPull:
    orders: tuple[Order, ...]
    candidates_scanned: int
    candidate_square_order_ids: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def service_date_search_range(
    service_date: date,
    timezone_name: str,
    lookback_days: int,
) -> tuple[str, str]:
    timezone = ZoneInfo(timezone_name)
    local_start = datetime.combine(
        service_date - timedelta(days=max(lookback_days, 1)),
        time.min,
        tzinfo=timezone,
    )
    local_end = datetime.combine(
        service_date + timedelta(days=1),
        time.min,
        tzinfo=timezone,
    )
    return _rfc3339_utc(local_start), _rfc3339_utc(local_end)


def _raw_order_matches_service_date(
    raw_order: Mapping[str, object],
    *,
    service_date: date,
    timezone: ZoneInfo,
) -> bool:
    """Return whether a raw Square order can appear on this service board.

    Full refreshes search a long creation window so preorders are included. Do
    this inexpensive date/fulfillment pass before catalog enrichment so orders
    for unrelated service dates do not trigger extra Catalog or RetrieveOrder
    traffic.
    """
    if str(raw_order.get("state", "")).upper() not in {"OPEN", "COMPLETED"}:
        return False

    has_pickup_time = False
    has_blocking_fulfillment = False
    for fulfillment in _mapping_list(raw_order.get("fulfillments")):
        fulfillment_type = str(fulfillment.get("type", "")).upper()
        if fulfillment_type != "PICKUP":
            # Square POS can represent a For Here sale as IN_STORE. Treat it as
            # an unscheduled counter order; delivery/shipment remain off-board.
            if fulfillment_type != "IN_STORE":
                has_blocking_fulfillment = True
            continue
        if str(fulfillment.get("state", "")) in {"CANCELED", "FAILED"}:
            has_blocking_fulfillment = True
            continue
        pickup_details = fulfillment.get("pickup_details")
        if not isinstance(pickup_details, Mapping):
            continue
        pickup_at = _parse_square_datetime(pickup_details.get("pickup_at"))
        if pickup_at is None:
            continue
        has_pickup_time = True
        if pickup_at.astimezone(timezone).date() == service_date:
            return True

    if has_pickup_time or has_blocking_fulfillment:
        return False
    return (
        _walk_in_event_at(
            raw_order,
            service_date=service_date,
            timezone=timezone,
        )
        is not None
    )


def pull_square_orders_for_date(
    client: SquareClient,
    *,
    service_date: date,
    timezone_name: str,
    location_id: str,
    lookback_days: int,
    rules: ClassificationRules,
    updated_start_at: str | None = None,
    updated_end_at: str | None = None,
) -> SquareOrderPull:
    full_start_at, full_end_at = service_date_search_range(
        service_date, timezone_name, lookback_days
    )
    if updated_start_at and updated_end_at:
        search_orders = getattr(client, "search_orders_updated_since", None)
        if not callable(search_orders):
            raise SquareAPIError(
                "This Square client does not support incremental order refreshes."
            )
        raw_orders = search_orders(
            location_id=location_id,
            updated_start_at=updated_start_at,
            updated_end_at=updated_end_at,
        )
    else:
        search_orders = getattr(client, "search_orders_for_service_date", None)
        if not callable(search_orders):
            search_orders = client.search_pickup_orders
        raw_orders = search_orders(
            location_id=location_id,
            created_start_at=full_start_at,
            created_end_at=full_end_at,
        )

    warnings: list[str] = []
    all_raw_orders = tuple(raw_orders)
    timezone = ZoneInfo(timezone_name)
    raw_orders = tuple(
        raw_order
        for raw_order in all_raw_orders
        if _raw_order_matches_service_date(
            raw_order,
            service_date=service_date,
            timezone=timezone,
        )
    )

    # SearchOrders can omit ticket_name for completed counter orders even though
    # RetrieveOrder returns it. Enrich only likely walk-ins that are missing the
    # field so Ticket Names such as "Sam 7:45" can drive automatic placement.
    # Use Square's batch endpoint rather than one network request per walk-in.
    missing_ticket_ids = tuple(
        order_id
        for raw_order in raw_orders
        if str(raw_order.get("state", "")).upper() == "COMPLETED"
        and not str(raw_order.get("ticket_name", "")).strip()
        and not any(
            isinstance(fulfillment.get("pickup_details"), Mapping)
            and bool(
                str(
                    fulfillment["pickup_details"].get("pickup_at", "")
                ).strip()
            )
            for fulfillment in _mapping_list(raw_order.get("fulfillments"))
            if str(fulfillment.get("type", "")) == "PICKUP"
        )
        and (order_id := _optional_string(raw_order.get("id")))
    )
    batch_retrieve_orders = getattr(client, "batch_retrieve_orders", None)
    retrieve_order = getattr(client, "retrieve_order", None)
    if missing_ticket_ids and callable(batch_retrieve_orders):
        try:
            retrieved = batch_retrieve_orders(
                missing_ticket_ids,
                location_id=location_id,
            )
            retrieved_by_id = {
                order_id: order
                for order in retrieved
                if (order_id := _optional_string(order.get("id")))
            }
            raw_orders = tuple(
                retrieved_by_id.get(_optional_string(order.get("id")) or "", order)
                for order in raw_orders
            )
        except SquareAPIError as exc:
            warnings.append(
                "Could not batch-retrieve complete walk-in orders; Ticket Name "
                f"parsing may be unavailable. Square said: {exc}"
            )
    elif missing_ticket_ids and callable(retrieve_order):
        enriched_orders: list[Mapping[str, object]] = []
        for raw_order in raw_orders:
            order_id = _optional_string(raw_order.get("id"))
            if order_id in missing_ticket_ids:
                try:
                    raw_order = retrieve_order(order_id)
                except SquareAPIError as exc:
                    warnings.append(
                        f"Could not retrieve full walk-in order {order_id}; "
                        f"Ticket Name parsing may be unavailable. Square said: {exc}"
                    )
            enriched_orders.append(raw_order)
        raw_orders = tuple(enriched_orders)

    try:
        catalog_index = build_catalog_index(client, raw_orders)
        modifier_index = build_modifier_index(client, raw_orders)
    except SquareAPIError as exc:
        catalog_index = {}
        modifier_index = {}
        warnings.append(
            "Catalog details could not be loaded, so item names were used to "
            f"classify pizzas and drinks. Square said: {exc}"
        )

    completed_pmoc_order_ids = _completed_pmoc_order_ids(
        client,
        raw_orders,
        location_id=location_id,
        fallback_begin_time=full_start_at,
        fallback_end_time=full_end_at,
        warnings=warnings,
    )
    orders = convert_square_orders(
        raw_orders,
        service_date=service_date,
        timezone_name=timezone_name,
        catalog_index=catalog_index,
        modifier_index=modifier_index,
        paid_order_ids=completed_pmoc_order_ids,
        rules=rules,
    )
    candidate_ids = tuple(
        dict.fromkeys(
            order_id
            for raw_order in all_raw_orders
            if (order_id := _optional_string(raw_order.get("id")))
        )
    )
    return SquareOrderPull(
        orders=orders,
        candidates_scanned=len(all_raw_orders),
        candidate_square_order_ids=candidate_ids,
        warnings=tuple(warnings),
    )


def build_receipt_number_index(
    payments: Iterable[Mapping[str, object]],
) -> dict[str, str]:
    """Map both Square order IDs and payment IDs to receipt numbers."""
    index: dict[str, str] = {}
    for payment in payments:
        receipt_number = _optional_string(payment.get("receipt_number"))
        if not receipt_number:
            continue
        for value in (payment.get("order_id"), payment.get("id")):
            key = _optional_string(value)
            if key and key not in index:
                index[key] = receipt_number
    return index


def build_paid_order_id_set(
    payments: Iterable[Mapping[str, object]],
) -> set[str]:
    """Return order IDs with a successful or approved Square payment."""
    paid: set[str] = set()
    for payment in payments:
        status = str(payment.get("status", "COMPLETED")).upper()
        if status not in {"APPROVED", "COMPLETED"}:
            continue
        order_id = _optional_string(payment.get("order_id"))
        if order_id:
            paid.add(order_id)
    return paid


def build_payment_product_index(
    payments: Iterable[Mapping[str, object]],
) -> dict[str, str]:
    """Map order IDs to the Square product that accepted their payment."""
    index: dict[str, str] = {}
    for payment in payments:
        order_id = _optional_string(payment.get("order_id"))
        application_details = payment.get("application_details")
        if not order_id or not isinstance(application_details, Mapping):
            continue
        product = _optional_string(application_details.get("square_product"))
        if product and order_id not in index:
            index[order_id] = product.upper()
    return index


def _payment_ids_for_order(raw_order: Mapping[str, object]) -> tuple[str, ...]:
    """Return unique Square Payment IDs attached to an Order's tenders."""
    return tuple(
        dict.fromkeys(
            payment_id
            for tender in _mapping_list(raw_order.get("tenders"))
            if (payment_id := _optional_string(tender.get("payment_id")))
        )
    )


def _completed_pmoc_order_ids(
    client: SquareClient,
    raw_orders: Iterable[Mapping[str, object]],
    *,
    location_id: str,
    fallback_begin_time: str,
    fallback_end_time: str,
    warnings: list[str],
) -> set[str]:
    """Return PMOC order IDs with a bulk-verified COMPLETED payment.

    Custom ordering portal orders can contain a tender whose associated payment
    later fails or is canceled. For these orders, neither a tender nor Square's
    OPEN order state proves payment. Missing, pending, unknown, and temporarily
    unverifiable payment states intentionally remain outside the paid set. One
    bounded ListPayments request replaces one blocking request per PMOC order.
    """
    pmoc_payment_ids: dict[str, set[str]] = {}
    created_times: list[datetime] = []
    missing_created_time = False
    for raw_order in raw_orders:
        reference_id = _optional_string(raw_order.get("reference_id"))
        if not reference_id or not reference_id.upper().startswith("PMOC-"):
            continue
        order_id = _optional_string(raw_order.get("id"))
        if not order_id:
            continue
        pmoc_payment_ids[order_id] = set(_payment_ids_for_order(raw_order))
        created_at = _parse_square_datetime(raw_order.get("created_at"))
        if created_at is None:
            missing_created_time = True
        else:
            created_times.append(created_at)

    if not pmoc_payment_ids:
        return set()

    list_payments = getattr(client, "list_payments", None)
    if not callable(list_payments):
        warnings.append(
            "Could not verify a completed Square payment for "
            f"{len(pmoc_payment_ids)} PMOC order(s); they were marked "
            "Unpaid — Do Not Prepare."
        )
        return set()

    if created_times and not missing_created_time:
        begin_time = _rfc3339_utc(min(created_times) - timedelta(minutes=5))
        end_time = _rfc3339_utc(max(created_times) + timedelta(days=1))
    else:
        begin_time = fallback_begin_time
        end_time = fallback_end_time

    try:
        payments = list_payments(
            location_id=location_id,
            begin_time=begin_time,
            end_time=end_time,
        )
    except SquareAPIError:
        warnings.append(
            "Could not verify a completed Square payment for "
            f"{len(pmoc_payment_ids)} PMOC order(s); they were marked "
            "Unpaid — Do Not Prepare."
        )
        return set()

    payment_owner_by_id = {
        payment_id: order_id
        for order_id, payment_ids in pmoc_payment_ids.items()
        for payment_id in payment_ids
    }
    completed: set[str] = set()
    for payment in payments:
        if str(payment.get("status", "")).strip().upper() != "COMPLETED":
            continue
        linked_order_id = _optional_string(payment.get("order_id"))
        if linked_order_id in pmoc_payment_ids:
            completed.add(linked_order_id)
        payment_id = _optional_string(payment.get("id"))
        if payment_id and payment_id in payment_owner_by_id:
            completed.add(payment_owner_by_id[payment_id])
    return completed


def _receipt_number_for_order(
    raw_order: Mapping[str, object],
    square_order_id: str,
    receipt_index: Mapping[str, str],
) -> str | None:
    direct = receipt_index.get(square_order_id)
    if direct:
        return direct
    for tender in _mapping_list(raw_order.get("tenders")):
        for value in (tender.get("payment_id"), tender.get("id")):
            payment_id = _optional_string(value)
            if payment_id and payment_id in receipt_index:
                return receipt_index[payment_id]
    return None


def build_catalog_index(
    client: SquareClient,
    raw_orders: Iterable[Mapping[str, object]],
) -> dict[str, CatalogItemInfo]:
    variation_ids = tuple(
        dict.fromkeys(
            catalog_id
            for raw_order in raw_orders
            for line_item in _mapping_list(raw_order.get("line_items"))
            if (catalog_id := _optional_string(line_item.get("catalog_object_id")))
        )
    )
    if not variation_ids:
        return {}

    first_pass = client.batch_retrieve_catalog_objects(
        variation_ids, include_related_objects=True
    )
    objects_by_id = {
        str(value.get("id")): value
        for value in first_pass
        if value.get("id") is not None
    }

    parent_item_ids: set[str] = set()
    for variation_id in variation_ids:
        value = objects_by_id.get(variation_id)
        if not value:
            continue
        if value.get("type") == "ITEM_VARIATION":
            data = value.get("item_variation_data")
            if isinstance(data, Mapping) and data.get("item_id"):
                parent_item_ids.add(str(data["item_id"]))
        elif value.get("type") == "ITEM":
            parent_item_ids.add(variation_id)

    missing_parent_ids = tuple(
        parent_id for parent_id in parent_item_ids if parent_id not in objects_by_id
    )
    if missing_parent_ids:
        for value in client.batch_retrieve_catalog_objects(missing_parent_ids):
            if value.get("id") is not None:
                objects_by_id[str(value["id"])] = value

    category_ids: set[str] = set()
    for parent_id in parent_item_ids:
        parent = objects_by_id.get(parent_id)
        if not parent:
            continue
        item_data = parent.get("item_data")
        if not isinstance(item_data, Mapping):
            continue
        for category in _mapping_list(item_data.get("categories")):
            if category.get("id"):
                category_ids.add(str(category["id"]))
        if item_data.get("category_id"):
            category_ids.add(str(item_data["category_id"]))
        reporting_category = item_data.get("reporting_category")
        if isinstance(reporting_category, Mapping) and reporting_category.get("id"):
            category_ids.add(str(reporting_category["id"]))

    category_names: dict[str, str] = {}
    if category_ids:
        for value in client.batch_retrieve_catalog_objects(tuple(category_ids)):
            if value.get("type") != "CATEGORY" or value.get("id") is None:
                continue
            data = value.get("category_data")
            if isinstance(data, Mapping) and data.get("name"):
                category_names[str(value["id"])] = str(data["name"])

    index: dict[str, CatalogItemInfo] = {}
    for variation_id in variation_ids:
        value = objects_by_id.get(variation_id)
        if not value:
            continue

        parent: Mapping[str, object] | None = None
        variation_name: str | None = None
        if value.get("type") == "ITEM_VARIATION":
            variation_data = value.get("item_variation_data")
            if isinstance(variation_data, Mapping):
                variation_name = _optional_string(variation_data.get("name"))
                parent_id = _optional_string(variation_data.get("item_id"))
                parent = objects_by_id.get(parent_id or "")
        elif value.get("type") == "ITEM":
            parent = value

        item_name: str | None = None
        item_categories: list[str] = []
        if parent:
            item_data = parent.get("item_data")
            if isinstance(item_data, Mapping):
                item_name = _optional_string(item_data.get("name"))
                kitchen_name = _optional_string(item_data.get("kitchen_name"))
                for category in _mapping_list(item_data.get("categories")):
                    category_id = _optional_string(category.get("id"))
                    if category_id and category_id in category_names:
                        item_categories.append(category_names[category_id])
                legacy_category_id = _optional_string(item_data.get("category_id"))
                if (
                    legacy_category_id
                    and legacy_category_id in category_names
                    and category_names[legacy_category_id] not in item_categories
                ):
                    item_categories.append(category_names[legacy_category_id])

                reporting_category = item_data.get("reporting_category")
                if isinstance(reporting_category, Mapping):
                    reporting_category_id = _optional_string(
                        reporting_category.get("id")
                    )
                    if (
                        reporting_category_id
                        and reporting_category_id in category_names
                        and category_names[reporting_category_id]
                        not in item_categories
                    ):
                        item_categories.append(category_names[reporting_category_id])
            else:
                kitchen_name = None
        else:
            kitchen_name = None

        index[variation_id] = CatalogItemInfo(
            catalog_object_id=variation_id,
            item_name=item_name,
            kitchen_name=kitchen_name,
            variation_name=variation_name,
            category_names=tuple(item_categories),
        )
    return index


def build_modifier_index(
    client: SquareClient,
    raw_orders: Iterable[Mapping[str, object]],
) -> dict[str, CatalogModifierInfo]:
    modifier_ids = tuple(
        dict.fromkeys(
            catalog_id
            for raw_order in raw_orders
            for line_item in _mapping_list(raw_order.get("line_items"))
            for modifier in _mapping_list(line_item.get("modifiers"))
            if (catalog_id := _optional_string(modifier.get("catalog_object_id")))
        )
    )
    if not modifier_ids:
        return {}

    index: dict[str, CatalogModifierInfo] = {}
    for value in client.batch_retrieve_catalog_objects(modifier_ids):
        if value.get("type") != "MODIFIER" or value.get("id") is None:
            continue
        modifier_data = value.get("modifier_data")
        if not isinstance(modifier_data, Mapping):
            continue
        catalog_object_id = str(value["id"])
        index[catalog_object_id] = CatalogModifierInfo(
            catalog_object_id=catalog_object_id,
            name=_optional_string(modifier_data.get("name")),
            kitchen_name=_optional_string(modifier_data.get("kitchen_name")),
        )
    return index


def convert_square_orders(
    raw_orders: Iterable[Mapping[str, object]],
    *,
    service_date: date,
    timezone_name: str,
    catalog_index: Mapping[str, CatalogItemInfo],
    modifier_index: Mapping[str, CatalogModifierInfo] | None = None,
    receipt_numbers_by_order_id: Mapping[str, str] | None = None,
    paid_order_ids: set[str] | None = None,
    payment_products_by_order_id: Mapping[str, str] | None = None,
    rules: ClassificationRules,
) -> tuple[Order, ...]:
    timezone = ZoneInfo(timezone_name)
    modifier_index = modifier_index or {}
    receipt_numbers_by_order_id = receipt_numbers_by_order_id or {}
    paid_order_ids = paid_order_ids or set()
    payment_products_by_order_id = payment_products_by_order_id or {}
    converted: list[Order] = []

    for raw_order in raw_orders:
        order_state = str(raw_order.get("state", "")).upper()
        if order_state not in {"OPEN", "COMPLETED"}:
            continue
        square_order_id = _optional_string(raw_order.get("id"))
        if not square_order_id:
            continue
        reference_id = _optional_string(raw_order.get("reference_id"))
        is_pmoc_order = bool(
            reference_id and reference_id.upper().startswith("PMOC-")
        )
        is_paid = (
            square_order_id in paid_order_ids
            if is_pmoc_order
            else order_state == "COMPLETED"
            or bool(_mapping_list(raw_order.get("tenders")))
        )

        raw_fulfillments = _mapping_list(raw_order.get("fulfillments"))
        matching_fulfillments: list[tuple[Mapping[str, object], datetime]] = []
        has_pickup_time = False
        has_blocking_fulfillment = False
        for fulfillment in raw_fulfillments:
            fulfillment_type = str(fulfillment.get("type", "")).upper()
            if fulfillment_type != "PICKUP":
                if fulfillment_type != "IN_STORE":
                    has_blocking_fulfillment = True
                continue
            state = str(fulfillment.get("state", ""))
            if state in {"CANCELED", "FAILED"}:
                has_blocking_fulfillment = True
                continue
            pickup_details = fulfillment.get("pickup_details")
            if not isinstance(pickup_details, Mapping):
                continue
            pickup_at = _parse_square_datetime(pickup_details.get("pickup_at"))
            if pickup_at is None:
                continue
            has_pickup_time = True
            local_pickup_at = pickup_at.astimezone(timezone)
            if local_pickup_at.date() == service_date:
                matching_fulfillments.append((fulfillment, local_pickup_at))

        source_created_at = _parse_square_datetime(
            raw_order.get("created_at"), timezone=timezone
        )
        source_closed_at = _parse_square_datetime(
            raw_order.get("closed_at"), timezone=timezone
        )
        creation_product = _creation_product(raw_order)
        ticket_name = _optional_string(raw_order.get("ticket_name"))
        order_note = _optional_string(raw_order.get("note"))
        payment_ids = _payment_ids_for_order(raw_order)

        for fulfillment, pickup_at in matching_fulfillments:
            uid = _optional_string(fulfillment.get("uid"))
            cache_id = (
                square_order_id
                if len(matching_fulfillments) == 1
                else f"{square_order_id}:{uid or pickup_at.isoformat()}"
            )
            items = _convert_line_items(
                raw_order,
                fulfillment,
                catalog_index=catalog_index,
                modifier_index=modifier_index,
                rules=rules,
            )
            pickup_details = fulfillment.get("pickup_details")
            recipient = (
                pickup_details.get("recipient")
                if isinstance(pickup_details, Mapping)
                else None
            )
            customer_name = "Guest"
            if isinstance(recipient, Mapping) and recipient.get("display_name"):
                customer_name = str(recipient["display_name"])

            fulfillment_state = _optional_string(fulfillment.get("state"))
            note = _fulfillment_note(fulfillment) or order_note
            metadata = fulfillment.get("metadata")
            if is_pmoc_order and isinstance(metadata, Mapping):
                if metadata.get("pm_review_v1") not in (None, "done"):
                    note = "CHECK REFUND AND ITEMS BEFORE PREPARING. " + (note or "")
                elif _portal_removals(raw_order):
                    note = "Customer removed items. Prepare only the items shown. " + (note or "")
            # Square can return completed pickup records created by POS or other
            # workflows that have no recipient name. They are not useful on the
            # production board and otherwise appear as mysterious "Guest" orders.
            # Keep active nameless orders, and keep named completed orders because
            # the dashboard intentionally uses completed fulfillments to represent
            # capacity that was manually released.
            if customer_name == "Guest" and fulfillment_state == "COMPLETED":
                continue
            converted.append(
                Order(
                    order_id=cache_id,
                    customer_name=customer_name,
                    pickup_at=pickup_at,
                    items=items,
                    receipt_number=_receipt_number_for_order(
                        raw_order, square_order_id, receipt_numbers_by_order_id
                    ),
                    released=fulfillment_state == "COMPLETED",
                    square_order_id=square_order_id,
                    square_version=_optional_int(raw_order.get("version")),
                    location_id=_optional_string(raw_order.get("location_id")),
                    fulfillment_uid=uid,
                    fulfillment_state=fulfillment_state,
                    source_updated_at=_parse_square_datetime(
                        raw_order.get("updated_at"), timezone=timezone
                    ),
                    source_created_at=source_created_at,
                    source_closed_at=source_closed_at,
                    creation_product=creation_product,
                    ticket_name=ticket_name,
                    note=note,
                    square_order_state=order_state,
                    is_paid=is_paid,
                    reference_id=reference_id,
                    payment_ids=payment_ids,
                )
            )

        # Any order with a real pickup timestamp belongs to the scheduled
        # fulfillment path, even when that pickup is for another service date.
        # A completed order whose pickup fulfillment exists but has no pickup_at
        # is intentionally treated as unscheduled so it can be assigned locally.
        if matching_fulfillments or has_pickup_time:
            continue

        walk_in_at = _walk_in_event_at(
            raw_order,
            service_date=service_date,
            timezone=timezone,
        )
        receipt_number = _receipt_number_for_order(
            raw_order, square_order_id, receipt_numbers_by_order_id
        )
        if walk_in_at is None or has_blocking_fulfillment:
            continue

        items = _convert_line_items(
            raw_order,
            None,
            catalog_index=catalog_index,
            modifier_index=modifier_index,
            rules=rules,
        )
        converted.append(
            Order(
                order_id=square_order_id,
                customer_name=ticket_name or "Walk-in",
                pickup_at=walk_in_at,
                items=items,
                receipt_number=receipt_number,
                released=False,
                square_order_id=square_order_id,
                square_version=_optional_int(raw_order.get("version")),
                location_id=_optional_string(raw_order.get("location_id")),
                fulfillment_uid=None,
                fulfillment_state=None,
                source_updated_at=_parse_square_datetime(
                    raw_order.get("updated_at"), timezone=timezone
                ),
                is_walk_in=True,
                source_created_at=source_created_at,
                source_closed_at=source_closed_at,
                creation_product=creation_product,
                ticket_name=ticket_name,
                note=_first_fulfillment_note(raw_fulfillments) or order_note,
                square_order_state=order_state,
                is_paid=is_paid,
                reference_id=reference_id,
                payment_ids=payment_ids,
            )
        )

    return tuple(sorted(converted, key=lambda order: (order.pickup_at, order.order_id)))


def convert_square_order_items(
    raw_order: Mapping[str, object],
    *,
    catalog_index: Mapping[str, CatalogItemInfo],
    modifier_index: Mapping[str, CatalogModifierInfo] | None = None,
    rules: ClassificationRules,
) -> tuple[Item, ...]:
    """Convert all Square line items for history and reporting views.

    Unlike the production-order adapter, this helper is not tied to a service
    date or fulfillment. The existing classification rules still hide drinks
    and individual slices from downstream kitchen/history views.
    """
    return _convert_line_items(
        raw_order,
        None,
        catalog_index=catalog_index,
        modifier_index=modifier_index or {},
        rules=rules,
    )


def _portal_removals(raw_order: Mapping[str, object]) -> set[str]:
    """Private Square fulfillment metadata; never interpret buyer notes as commands."""
    if not str(raw_order.get("reference_id", "")).startswith("PMOC-"):
        return set()
    pickups = _mapping_list(raw_order.get("fulfillments"))
    if len(pickups) != 1 or pickups[0].get("type") != "PICKUP":
        return set()
    metadata = pickups[0].get("metadata")
    if not isinstance(metadata, Mapping) or "pm_removed_v1" not in metadata:
        return set()
    try:
        removed = json.loads(str(metadata["pm_removed_v1"]))
    except ValueError:
        return set()
    if not isinstance(removed, list) or not all(isinstance(uid, str) and uid for uid in removed):
        return set()
    return set(removed)


def _convert_line_items(
    raw_order: Mapping[str, object],
    fulfillment: Mapping[str, object] | None,
    *,
    catalog_index: Mapping[str, CatalogItemInfo],
    modifier_index: Mapping[str, CatalogModifierInfo],
    rules: ClassificationRules,
) -> tuple[Item, ...]:
    applicable_uids = (
        _fulfillment_line_item_uids(fulfillment) if fulfillment is not None else set()
    )
    items: list[Item] = []
    removed = _portal_removals(raw_order)
    for line_item in _mapping_list(raw_order.get("line_items")):
        line_item_uid = _optional_string(line_item.get("uid"))
        if line_item_uid in removed:
            continue
        if applicable_uids and line_item_uid not in applicable_uids:
            continue

        catalog_object_id = _optional_string(line_item.get("catalog_object_id"))
        catalog_info = catalog_index.get(catalog_object_id or "")
        display_name = (
            (catalog_info.kitchen_name if catalog_info else None)
            or _optional_string(line_item.get("name"))
            or (catalog_info.item_name if catalog_info else None)
            or "Item"
        )
        categories = catalog_info.category_names if catalog_info else ()
        converted_modifiers: list[Modifier] = []
        for modifier in _mapping_list(line_item.get("modifiers")):
            modifier_catalog_id = _optional_string(
                modifier.get("catalog_object_id")
            )
            catalog_modifier = modifier_index.get(modifier_catalog_id or "")
            modifier_name = (
                (catalog_modifier.kitchen_name if catalog_modifier else None)
                or _optional_string(modifier.get("name"))
                or (catalog_modifier.name if catalog_modifier else None)
                or "Modifier"
            )
            converted_modifiers.append(
                Modifier(
                    name=modifier_name,
                    category=rules.classify_modifier(modifier_name),
                    quantity=_quantity(modifier.get("quantity")),
                    catalog_object_id=modifier_catalog_id,
                )
            )
        modifiers = tuple(converted_modifiers)
        items.append(
            Item(
                name=display_name,
                quantity=_quantity(line_item.get("quantity")),
                category=rules.classify_item(display_name, categories),
                modifiers=modifiers,
                catalog_object_id=catalog_object_id,
                variation_name=(
                    catalog_info.variation_name
                    if catalog_info and catalog_info.variation_name
                    else _optional_string(line_item.get("variation_name"))
                ),
                catalog_categories=categories,
            )
        )
    return tuple(items)


def _fulfillment_line_item_uids(
    fulfillment: Mapping[str, object],
) -> set[str]:
    entries = _mapping_list(fulfillment.get("entries"))
    return {
        str(entry["line_item_uid"])
        for entry in entries
        if entry.get("line_item_uid")
    }


def _creation_product(raw_order: Mapping[str, object]) -> str | None:
    creation_source = raw_order.get("creation_source")
    if isinstance(creation_source, Mapping):
        return _optional_string(creation_source.get("product"))
    return None



def _walk_in_event_at(
    raw_order: Mapping[str, object],
    *,
    service_date: date,
    timezone: ZoneInfo,
) -> datetime | None:
    """Return the local event time for an unscheduled completed order.

    Counter orders are not required to expose a useful source label, payment
    association, receipt number, or pickup fulfillment. The operational signal
    is simply that the order is completed, has no actual pickup timestamp, and
    was either created or closed on the selected local service date.

    Prefer ``closed_at`` for display because it is closest to the payment time.
    When it belongs to another day, still accept ``created_at`` if that timestamp
    falls on the selected service date.
    """
    if str(raw_order.get("state", "")).upper() != "COMPLETED":
        return None

    local_closed_at = _parse_square_datetime(
        raw_order.get("closed_at"), timezone=timezone
    )
    if local_closed_at is not None and local_closed_at.date() == service_date:
        return local_closed_at

    local_created_at = _parse_square_datetime(
        raw_order.get("created_at"), timezone=timezone
    )
    if local_created_at is not None and local_created_at.date() == service_date:
        return local_created_at

    return None


def _matches_configured_keyword(value: str, keywords: Sequence[str]) -> bool:
    """Return whether a normalized value contains a configured whole phrase."""
    return any(
        bool(re.search(rf"\b{re.escape(normalized)}\b", value))
        for keyword in keywords
        if (normalized := _normalize(keyword))
    )


def _csv(value: object, default: Sequence[str]) -> tuple[str, ...]:
    if value is None:
        return tuple(default)
    if isinstance(value, (tuple, list)):
        result = tuple(str(item).strip() for item in value if str(item).strip())
        return result or tuple(default)
    result = tuple(part.strip() for part in str(value).split(",") if part.strip())
    return result or tuple(default)


def _normalize(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()


def _contains_configured_value(
    actual_values: Sequence[str], configured_values: Sequence[str]
) -> bool:
    for actual in actual_values:
        for configured in configured_values:
            if configured and (actual == configured or configured in actual):
                return True
    return False


def _mapping_list(value: object) -> tuple[Mapping[str, object], ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, Mapping))


def _fulfillment_note(fulfillment: Mapping[str, object]) -> str | None:
    """Return the customer-facing note attached to a Square fulfillment.

    Square pickup order instructions are stored on
    ``fulfillment.pickup_details.note`` rather than on the top-level Order
    object. Keep support for the other fulfillment detail objects so the
    adapter remains useful if the dashboard later includes those order types.
    """
    for details_key in (
        "pickup_details",
        "in_store_details",
        "delivery_details",
        "shipment_details",
    ):
        details = fulfillment.get(details_key)
        if not isinstance(details, Mapping):
            continue
        note = _optional_string(details.get("note"))
        if note:
            return note
    return None


def _first_fulfillment_note(
    fulfillments: Iterable[Mapping[str, object]],
) -> str | None:
    for fulfillment in fulfillments:
        note = _fulfillment_note(fulfillment)
        if note:
            return note
    return None


def _optional_string(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _optional_int(value: object) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _quantity(value: object) -> int:
    try:
        quantity = Decimal(str(value or "1"))
    except InvalidOperation:
        return 1
    if quantity <= 0:
        return 1
    return max(int(quantity), 1)


def _parse_square_datetime(
    value: object, *, timezone: ZoneInfo | None = None
) -> datetime | None:
    if not value:
        return None
    text = str(value)
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    if timezone is not None:
        return parsed.astimezone(timezone)
    return parsed


def _rfc3339_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
