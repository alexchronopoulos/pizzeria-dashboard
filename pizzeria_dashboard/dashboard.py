from __future__ import annotations

import hashlib
import json
import re
import threading
from collections import Counter
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Mapping
from zoneinfo import ZoneInfo
from uuid import uuid4

from flask import (
    Blueprint,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from .database import (
    claim_slice_inventory,
    mark_slice_inventory_sent,
    pending_slice_inventory,
    queue_slice_inventory,
    load_slice_bake_counts,
    change_pickup_mark,
    delete_order_slot_assignment,
    has_orders_for_date,
    load_app_metadata,
    load_arrival_patterns,
    load_board_content_revision,
    load_customer_history_for_order,
    load_customer_history_sync_info,
    load_customer_summaries_for_orders,
    load_vip_customer_keys,
    load_latest_service_state_before,
    load_manual_payment_matches_for_date,
    load_order_slot_assignment_overrides,
    load_order_for_date,
    load_order_internal_note,
    load_order_internal_notes_for_date,
    load_order_ready_states,
    load_pickup_marks,
    load_orders_for_date,
    load_pie_production_states,
    load_prep_timing_completions,
    load_prep_assignees,
    load_prep_recipes,
    load_prep_tasks_for_date,
    load_service_state_payload,
    load_service_notes_for_date,
    load_square_customer_profiles,
    load_sync_info,
    merge_orders_for_date,
    prune_pie_production_states,
    reorder_prep_tasks,
    remove_order_from_dashboard,
    reschedule_cached_order,
    save_app_metadata,
    save_manual_order,
    save_order_internal_note,
    save_order_ready_state,
    save_order_slot_assignment,
    save_prep_assignee,
    save_prep_recipe,
    save_prep_task,
    save_prep_timing_completion,
    save_pie_refire,
    save_service_note,
    save_square_customer_profiles,
    save_vip_customer,
    delete_prep_assignee,
    delete_prep_recipe,
    delete_prep_task,
    delete_vip_customers,
    set_square_customer_group_membership,
    touch_board_content_revision,
    update_prep_recipe,
    update_prep_task,
    update_pie_production_state,
)
from .domain import (
    Item,
    Order,
    PickupWindow,
    ServiceBoard,
    build_service_board,
    parse_ticket_pickup_time,
    production_display_name,
    sort_pickup_orders,
)
from .customer_history import build_customer_visit_summary
from .customer_history_sync import sync_customer_history
from .pickup_tracking import ON_TIME_MINUTES, PICKUP_EVENTS
from .service_config import (
    configuration_from_form,
    load_configuration,
    save_configuration,
)
from .service_state import (
    build_inventory_summary,
    carryover_state,
    load_state,
    save_state,
    state_from_form,
    state_from_payload,
)
from .square_api import SquareAPIError, SquareClient, SquareError, SquareSettings
from .sync_service import configured_order_source, sync_orders_for_date, sync_sample_orders

blueprint = Blueprint("dashboard", __name__)

AUTO_REFRESH_ENABLED_KEY = "square_auto_refresh_enabled"
AUTO_REFRESH_SECONDS_KEY = "square_auto_refresh_seconds"
AUTO_REFRESH_INTERVALS = (10, 15, 30, 60, 120, 300)
SQUARE_VIP_GROUP_ID_KEY = "square_vip_group_id"
DEFAULT_SQUARE_VIP_GROUP_NAME = "Pizzeria Mari VIP"
MANUAL_ITEM_CATEGORIES = {
    "pizza",
    "salad",
    "side",
    "dessert",
    "merch",
    "drink",
    "other",
}


def _now() -> datetime:
    timezone = ZoneInfo(current_app.config["SERVICE_TIMEZONE"])
    return datetime.now(timezone)


def _local_service_time(value: datetime) -> datetime:
    """Normalize a timestamp to timezone-neutral local service wall time."""
    if value.tzinfo is None:
        return value
    timezone = ZoneInfo(current_app.config["SERVICE_TIMEZONE"])
    return value.astimezone(timezone).replace(tzinfo=None)


def _vip_name_key(order: Order) -> str | None:
    if order.is_walk_in:
        return None
    name = " ".join(str(order.customer_name or "").split()).casefold()
    if not name or name in {"guest", "walk-in", "walk in"}:
        return None
    return f"name:{name}"


def _vip_keys_for_order(order: Order, customer_summary=None) -> tuple[str, ...]:
    keys: list[str] = []
    if customer_summary is not None and getattr(customer_summary, "customer_id", None):
        keys.append(f"square:{customer_summary.customer_id}")
    name_key = _vip_name_key(order)
    if name_key:
        keys.append(name_key)
    return tuple(dict.fromkeys(keys))


def _vip_order_ids(
    orders: tuple[Order, ...],
    customer_summaries: Mapping[str, object],
    vip_keys: set[str],
    *,
    customer_profiles: Mapping[str, object] | None = None,
    square_vip_group_id: str | None = None,
) -> set[str]:
    result: set[str] = set()
    for order in orders:
        summary = customer_summaries.get(order.square_order_id or order.order_id)
        customer_id = getattr(summary, "customer_id", None)
        profile = (
            customer_profiles.get(customer_id)
            if customer_profiles and customer_id
            else None
        )
        square_vip = bool(
            square_vip_group_id
            and profile is not None
            and square_vip_group_id in getattr(profile, "group_ids", ())
        )
        local_vip = any(
            key in vip_keys for key in _vip_keys_for_order(order, summary)
        )
        if square_vip or (
            local_vip and not (square_vip_group_id and profile is not None)
        ):
            result.add(order.order_id)
    return result


def _customer_notes_for_orders(
    orders: tuple[Order, ...],
    customer_summaries: Mapping[str, object],
    customer_profiles: Mapping[str, object],
) -> dict[str, str]:
    notes: dict[str, str] = {}
    for order in orders:
        summary = customer_summaries.get(order.square_order_id or order.order_id)
        customer_id = getattr(summary, "customer_id", None)
        profile = customer_profiles.get(customer_id) if customer_id else None
        note = str(getattr(profile, "note", "") or "").strip()
        if note:
            notes[order.order_id] = note
    return notes


def _ensure_square_vip_group(client: SquareClient, database_path: Path) -> str:
    stored_group_id = str(
        load_app_metadata(database_path, SQUARE_VIP_GROUP_ID_KEY) or ""
    ).strip()
    if stored_group_id:
        return stored_group_id

    group_name = str(
        current_app.config.get(
            "SQUARE_VIP_GROUP_NAME", DEFAULT_SQUARE_VIP_GROUP_NAME
        )
    ).strip() or DEFAULT_SQUARE_VIP_GROUP_NAME
    group = next(
        (
            candidate
            for candidate in client.list_customer_groups()
            if str(candidate.get("name", "")).strip().casefold()
            == group_name.casefold()
        ),
        None,
    )
    if group is None:
        group = client.create_customer_group(group_name)
    group_id = str(group.get("id", "")).strip()
    if not group_id:
        raise SquareAPIError("Square did not return a usable VIP group ID.")

    legacy_square_customer_ids = tuple(
        key.removeprefix("square:")
        for key in sorted(load_vip_customer_keys(database_path))
        if key.startswith("square:") and key.removeprefix("square:")
    )
    legacy_profiles = load_square_customer_profiles(
        database_path, legacy_square_customer_ids
    )
    for legacy_customer_id in legacy_square_customer_ids:
        cached_profile = legacy_profiles.get(legacy_customer_id)
        square_write_customer_id = (
            cached_profile.canonical_customer_id
            if cached_profile is not None
            else legacy_customer_id
        )
        client.add_group_to_customer(square_write_customer_id, group_id)
        set_square_customer_group_membership(
            database_path,
            legacy_customer_id,
            group_id,
            member=True,
        )
    save_app_metadata(database_path, SQUARE_VIP_GROUP_ID_KEY, group_id)
    return group_id


def _database_path() -> Path:
    return Path(current_app.config["DATABASE_PATH"])


def _parse_service_date(value: str | None, fallback: date | None = None) -> date:
    try:
        return date.fromisoformat(value or "")
    except ValueError:
        return fallback or _now().date()


def _requested_service_date() -> date:
    return _parse_service_date(request.args.get("date"), _now().date())


def _order_source() -> str:
    return configured_order_source(current_app.config)


def _raw_square_order_is_unpaid_open(raw_order: Mapping[str, object]) -> bool:
    """Return whether Square currently shows an OPEN order with no tenders."""
    if str(raw_order.get("state", "")).upper() != "OPEN":
        return False
    raw_tenders = raw_order.get("tenders", [])
    if not isinstance(raw_tenders, list):
        return True
    return not any(isinstance(value, Mapping) for value in raw_tenders)


def _raw_square_order_payment_ids(raw_order: Mapping[str, object]) -> tuple[str, ...]:
    """Return unique Payment IDs attached to the Square order's tenders."""
    raw_tenders = raw_order.get("tenders", [])
    if not isinstance(raw_tenders, list):
        return ()
    return tuple(
        dict.fromkeys(
            payment_id
            for tender in raw_tenders
            if isinstance(tender, Mapping)
            and (payment_id := str(tender.get("payment_id") or "").strip())
        )
    )


def _raw_square_order_reference_id(raw_order: Mapping[str, object]) -> str | None:
    value = str(raw_order.get("reference_id") or "").strip()
    return value or None


def _ensure_cached_orders(service_date: date, source: str) -> None:
    database_path = _database_path()
    if (
        source == "sample"
        and current_app.config.get("AUTO_SEED_SAMPLE_DATA", True)
        and not has_orders_for_date(database_path, service_date)
    ):
        sync_sample_orders(database_path, service_date)


def _production_pie_keys(service_date: date, orders: tuple[Order, ...]) -> tuple[str, ...]:
    """Return one persistent production-state key for every physical pizza.

    Keep the historical line-item key for the first unit so existing single-pie
    timer state survives upgrades; additional quantity units receive a suffix.
    """
    keys: list[str] = []
    for order in orders:
        order_key = order.square_order_id or order.order_id
        # The template numbers only card-visible items. Using the broader
        # production-item sequence here caused a salad/side/merch line before a
        # pizza to make cleanup delete that pizza's active timer on refresh.
        for index, item in enumerate(order.card_items):
            if item.category != "pizza":
                continue
            item_key = item.catalog_object_id or item.name
            base_key = f"{service_date.isoformat()}|{order_key}|{item_key}|{index}"
            for unit_index in range(item.quantity):
                keys.append(base_key if unit_index == 0 else f"{base_key}|{unit_index}")
    return tuple(keys)


def _order_prep_buffer_minutes() -> int:
    return max(int(current_app.config.get("ORDER_PREP_BUFFER_MINUTES", 20)), 0)


def _pickup_windows_after_prep_buffer(
    service: ServiceBoard, selected_date: date, now: datetime
) -> tuple[PickupWindow, ...]:
    """Return service windows that are still far enough away to accept an order."""
    windows = tuple(service.windows)
    if selected_date != now.date():
        return windows

    cutoff = now.replace(tzinfo=None) + timedelta(
        minutes=_order_prep_buffer_minutes()
    )
    return tuple(window for window in windows if window.pickup_at >= cutoff)


def _available_pickup_windows(
    service: ServiceBoard, selected_date: date, now: datetime
) -> tuple[PickupWindow, ...]:
    """Return pickup windows still usable for walk-in pizza capacity.

    The production team needs a full preparation window before pickup. Historical
    dates retain their old availability display for review; future dates have no
    elapsed slots, while today's list closes each slot before the prep cutoff.
    """
    return tuple(
        window
        for window in _pickup_windows_after_prep_buffer(service, selected_date, now)
        if service.open_capacity(window) > 0
    )


def _online_order_reserve(
    orders: tuple[Order, ...],
    *,
    configured_reserve: int,
    configured_pickup_times: tuple[datetime, ...] | None = None,
    now: datetime | None = None,
    pickup_time_overrides: Mapping[str, datetime | None] | None = None,
) -> int:
    """Return the time-aware online pizza allocation that remains available.

    The saved input remains one fixed daily total. When configured pickup times
    and the current time are supplied, that total is apportioned as evenly as
    possible across configured slots and each slot's share expires only after its
    pickup time passes. Active online pizzas in unelapsed slots consume the live
    allocation; walk-ins and dashboard-only manual orders never do. Custom slots
    therefore cannot create additional online reserve.
    """
    reserve_total = max(int(configured_reserve), 0)
    remaining_allocation = reserve_total
    current_wall_time: datetime | None = None
    if configured_pickup_times is not None and now is not None:
        current_wall_time = _local_service_time(now)
        slots = tuple(
            sorted(
                dict.fromkeys(
                    _local_service_time(pickup_at)
                    for pickup_at in configured_pickup_times
                )
            )
        )
        if not slots:
            remaining_allocation = 0
        else:
            per_slot, extra_slots = divmod(reserve_total, len(slots))
            remaining_allocation = sum(
                per_slot + (1 if index < extra_slots else 0)
                for index, pickup_at in enumerate(slots)
                if pickup_at >= current_wall_time
            )

    overrides = pickup_time_overrides or {}

    def belongs_to_unelapsed_service(order: Order) -> bool:
        if current_wall_time is None:
            return True
        override = overrides.get(order.order_id)
        effective_pickup_at = override if override is not None else order.pickup_at
        return _local_service_time(effective_pickup_at) >= current_wall_time

    active_online_pizzas = sum(
        order.pizza_units
        for order in orders
        if order.pizza_units > 0
        and order.requires_preparation
        and not order.is_walk_in
        and not order.is_manual
        and not order.released
        and order.fulfillment_state != "COMPLETED"
        and belongs_to_unelapsed_service(order)
    )
    return max(remaining_allocation - active_online_pizzas, 0)


def _prep_timing_rows(service: ServiceBoard, extra_items: tuple[str, ...] = ()) -> tuple[dict[str, object], ...]:
    """Group scheduled finishing work by pickup time."""
    grouped: dict[tuple[int, str], dict[str, object]] = {}
    extra_names = {" ".join(name.casefold().split()) for name in extra_items}

    def add(name: str, pickup_at: datetime | None, quantity: int, *, rank: int) -> None:
        if quantity <= 0:
            return
        key = (rank, name.casefold())
        row = grouped.setdefault(key, {"name": name, "counts": {}})
        counts = row["counts"]
        if isinstance(counts, dict):
            counts[pickup_at] = int(counts.get(pickup_at, 0)) + quantity

    def add_order(order: Order, pickup_at: datetime | None) -> None:
        if not order.requires_preparation or order.is_paid is False:
            return
        for salad_name, quantity in order.salad_summary:
            add(salad_name, pickup_at, quantity, rank=0)
        for item in order.production_items:
            item_name = " ".join(item.display_name.casefold().split())
            if item.category == "pizza" and item_name == "industrie pie":
                add(item.display_name, pickup_at, item.quantity, rank=1)
            elif not item.is_salad and item_name in extra_names:
                add(item.display_name, pickup_at, item.quantity, rank=3)
            for modifier in item.modifiers:
                if not modifier.is_removal and re.search(r"\bprosciutto\b", modifier.display_name, re.IGNORECASE):
                    add("Prosciutto", pickup_at, modifier.quantity * item.quantity, rank=2)

    for window in service.windows:
        for order in window.orders:
            add_order(order, window.pickup_at)

    rows: list[dict[str, object]] = []
    for key in sorted(grouped):
        row = grouped[key]
        counts = row["counts"]
        entries = tuple(
            {
                "pickup_at": pickup_at,
                "quantity": quantity,
            }
            for pickup_at, quantity in sorted(
                counts.items(),
                key=lambda entry: (entry[0] is None, entry[0] or datetime.max),
            )
        )
        rows.append({"name": row["name"], "entries": entries})
    return tuple(rows)


def _prep_timing_matrix_rows(
    columns: tuple[dict[str, object], ...],
    completed_keys: frozenset[str] = frozenset(),
) -> tuple[dict[str, object], ...]:
    """Align every prep item against one shared chronological time axis."""
    counts_by_column: list[dict[datetime, int]] = []
    pickup_times: set[datetime] = set()
    for column in columns:
        counts: dict[datetime, int] = {}
        entries = column.get("entries", ())
        if isinstance(entries, tuple):
            for entry in entries:
                if not isinstance(entry, Mapping):
                    continue
                pickup_at = entry.get("pickup_at")
                # Unscheduled orders remain in their normal dashboard lane and
                # deliberately do not appear in the at-a-glance timing matrix.
                if not isinstance(pickup_at, datetime):
                    continue
                quantity = max(int(entry.get("quantity", 0)), 0)
                if quantity:
                    counts[pickup_at] = quantity
                    pickup_times.add(pickup_at)
        counts_by_column.append(counts)

    rows: list[dict[str, object]] = []
    for pickup_at in sorted(pickup_times):
        cells: list[dict[str, object]] = []
        for column, counts in zip(columns, counts_by_column, strict=True):
            quantity = counts.get(pickup_at, 0)
            name = str(column.get("name", ""))
            cell_key = ""
            if quantity:
                key_source = (
                    f"{name.casefold().strip()}\x1f{pickup_at.isoformat()}\x1f{quantity}"
                )
                cell_key = hashlib.sha256(key_source.encode("utf-8")).hexdigest()
            cells.append(
                {
                    "name": name,
                    "quantity": quantity,
                    "key": cell_key,
                    "completed": bool(cell_key and cell_key in completed_keys),
                }
            )
        rows.append({"pickup_at": pickup_at, "cells": tuple(cells)})
    return tuple(rows)


def _auto_refresh_preferences() -> tuple[bool, int]:
    database_path = _database_path()
    configured_seconds = int(current_app.config.get("SQUARE_AUTO_REFRESH_SECONDS", 10))
    if configured_seconds not in AUTO_REFRESH_INTERVALS:
        configured_seconds = 10
    stored_enabled = load_app_metadata(database_path, AUTO_REFRESH_ENABLED_KEY)
    stored_seconds = load_app_metadata(database_path, AUTO_REFRESH_SECONDS_KEY)
    enabled = stored_enabled != "false"
    try:
        seconds = int(stored_seconds) if stored_seconds is not None else configured_seconds
    except ValueError:
        seconds = configured_seconds
    if seconds not in AUTO_REFRESH_INTERVALS:
        seconds = configured_seconds
    return enabled, seconds


@blueprint.get("/")
def index() -> str:
    selected_date = _requested_service_date()
    now = _now()
    try:
        source = _order_source()
    except SquareError as exc:
        source = "configuration-error"
        flash(str(exc), "error")
    _ensure_cached_orders(selected_date, source)

    database_path = _database_path()
    boxed_inventory_revision = load_app_metadata(database_path, f"boxed_inventory_revision:{selected_date}") or ""
    orders = load_orders_for_date(database_path, selected_date)
    manual_payment_matches = load_manual_payment_matches_for_date(
        database_path, selected_date
    )
    prune_pie_production_states(
        database_path, selected_date, _production_pie_keys(selected_date, orders)
    )
    internal_notes = load_order_internal_notes_for_date(database_path, selected_date)
    service_notes = load_service_notes_for_date(database_path, selected_date)
    prep_tasks = load_prep_tasks_for_date(database_path, selected_date)
    prep_recipe_count = len(load_prep_recipes(database_path))
    pie_states = load_pie_production_states(database_path, selected_date)
    ready_states = load_order_ready_states(database_path, selected_date)
    board_content_revision = load_board_content_revision(database_path, selected_date)
    service_configuration = load_configuration(database_path)
    pickup_overrides = load_order_slot_assignment_overrides(
        database_path, selected_date
    )
    configured_pickup_times = service_configuration.pickup_times(selected_date)
    service = build_service_board(
        selected_date,
        orders,
        pizza_capacity_per_window=int(
            current_app.config["PIZZA_CAPACITY_PER_WINDOW"]
        ),
        pickup_times=configured_pickup_times,
        pickup_time_overrides=pickup_overrides,
    )
    inventory_salad_types = tuple(
        dict.fromkeys((*service_configuration.salad_types, *service.salad_counts.keys()))
    )
    inventory_side_types = tuple(
        dict.fromkeys((*service_configuration.side_types, *service.side_counts.keys()))
    )
    saved_state_payload = load_service_state_payload(database_path, selected_date)
    if saved_state_payload is not None:
        inventory_state = state_from_payload(
            saved_state_payload,
            inventory_salad_types,
            inventory_side_types,
            service_configuration.online_order_reserve,
        )
    else:
        previous_saved_state = load_latest_service_state_before(
            database_path, selected_date
        )
        if previous_saved_state is None:
            inventory_state = load_state(
                database_path,
                selected_date,
                inventory_salad_types,
                inventory_side_types,
                service_configuration.online_order_reserve,
            )
        else:
            previous_date, previous_payload = previous_saved_state
            previous_state = state_from_payload(
                previous_payload,
                service_configuration.salad_types,
                service_configuration.side_types,
                service_configuration.online_order_reserve,
            )
            inventory_state = carryover_state(
                previous_state,
                load_orders_for_date(database_path, previous_date),
                service_configuration.salad_types,
                service_configuration.side_types,
                service_configuration.online_order_reserve,
            )
        # Freeze the inherited opening inventory once the service date actually
        # arrives. This gives the next service day a reliable carryover source
        # even when today's inherited counts need no manual adjustment.
        if selected_date == now.date():
            save_state(database_path, selected_date, inventory_state)
    current_service_time = now.replace(tzinfo=None)
    if selected_date >= now.date():
        online_order_dough_reserve = _online_order_reserve(
            orders,
            configured_reserve=inventory_state.online_order_reserve,
            configured_pickup_times=tuple(configured_pickup_times),
            now=now,
            pickup_time_overrides=pickup_overrides,
        )
    else:
        online_order_dough_reserve = 0
    inventory = build_inventory_summary(
        service,
        inventory_state,
        inventory_salad_types,
        inventory_side_types,
        orders=orders,
        open_slot_dough_reserve=online_order_dough_reserve,
    )
    sync_info = load_sync_info(database_path, selected_date)
    # Customer visit reporting covers every cached online order for the selected
    # date, including orders that contain only non-production items. The kitchen
    # board still filters those orders out of ``service.all_orders``.
    history_keys = {order.order_id: order.square_order_id or order.order_id for order in orders}
    trend_keys: dict[str, str | None] = dict(history_keys)
    for order in orders:
        if order.is_manual:
            match = manual_payment_matches.get(order.order_id)
            trend_keys[order.order_id] = match.square_order_id if match else None
    customer_summaries = load_customer_summaries_for_orders(
        database_path, set(history_keys.values()) | {key for key in trend_keys.values() if key},
    )
    first_timer_ids = {
        order_id for order_id, key in trend_keys.items()
        if key and (summary := customer_summaries.get(key)) and summary.order_count == 1
    }
    customer_ids = tuple(
        dict.fromkeys(
            str(summary.customer_id)
            for summary in customer_summaries.values()
            if getattr(summary, "customer_id", None)
        )
    )
    customer_profiles = load_square_customer_profiles(
        database_path, customer_ids
    )
    trend_customers = {}
    for order_id, key in trend_keys.items():
        if key and (summary := customer_summaries.get(key)):
            profile = customer_profiles.get(summary.customer_id)
            trend_customers[order_id] = profile.canonical_customer_id if profile else summary.customer_id
    patterns = load_arrival_patterns(database_path, selected_date, trend_customers.values())
    pickup_marks = _pickup_mark_views(database_path, selected_date)
    arrival_counts = Counter(
        marks["arrived"]["status"] for order in service.all_orders
        if (marks := pickup_marks.get(order.order_id)) and "arrived" in marks
    )
    square_vip_group_id = load_app_metadata(
        database_path, SQUARE_VIP_GROUP_ID_KEY
    )
    vip_customer_keys = load_vip_customer_keys(database_path)
    vip_order_ids = _vip_order_ids(
        orders,
        customer_summaries,
        vip_customer_keys,
        customer_profiles=customer_profiles,
        square_vip_group_id=square_vip_group_id,
    )
    customer_notes = _customer_notes_for_orders(
        orders, customer_summaries, customer_profiles
    )
    customer_visit_summary = build_customer_visit_summary(
        orders, customer_summaries, vip_order_ids
    )
    customer_history_info = load_customer_history_sync_info(database_path)
    auto_refresh_preference, auto_sync_seconds = _auto_refresh_preferences()
    square_refresh_controls_visible = (
        source == "square"
        and bool(str(current_app.config.get("SQUARE_ACCESS_TOKEN", "")).strip())
    )
    incremental_sync_available = (
        square_refresh_controls_visible
        and selected_date >= now.date()
    )
    auto_sync_available = (
        square_refresh_controls_visible
        and selected_date >= now.date()
    )
    prep_timing_columns = _prep_timing_rows(service, service_configuration.prep_timing_items)
    prep_marks = load_prep_timing_completions(database_path, selected_date)
    prep_timing_rows = _prep_timing_matrix_rows(
        prep_timing_columns,
        prep_marks,
    )

    return render_template(
        "dashboard.html",
        service=service,
        refire_pie_keys={key.removeprefix("refire-pie:") for key in prep_marks if key.startswith("refire-pie:")},
        inventory=inventory,
        selected_date=selected_date,
        previous_service_date=selected_date - timedelta(days=1),
        next_service_date=selected_date + timedelta(days=1),
        today=now.date(),
        sync_info=sync_info,
        order_source=source,
        service_configuration=service_configuration,
        selected_day_hours=service_configuration.hours_for_date(selected_date),
        current_service_time=current_service_time,
        order_prep_buffer_minutes=_order_prep_buffer_minutes(),
        square_configured=bool(
            str(current_app.config.get("SQUARE_ACCESS_TOKEN", "")).strip()
        ),
        service_timezone=ZoneInfo(current_app.config["SERVICE_TIMEZONE"]),
        last_synced=(
            sync_info.synced_at.astimezone(
                ZoneInfo(current_app.config["SERVICE_TIMEZONE"])
            )
            if sync_info
            else None
        ),
        square_refresh_controls_visible=square_refresh_controls_visible,
        incremental_sync_available=incremental_sync_available,
        auto_sync_available=auto_sync_available,
        auto_sync_enabled=auto_sync_available and auto_refresh_preference,
        auto_sync_seconds=auto_sync_seconds,
        customer_summaries=customer_summaries,
        prep_orders_by_slot={
            window.pickup_at: sort_pickup_orders(window.orders, first_timer_ids)
            for window in service.windows
        },
        customer_notes=customer_notes,
        vip_order_ids=vip_order_ids,
        customer_visit_summary=customer_visit_summary,
        pickup_marks=pickup_marks,
        arrival_counts=arrival_counts,
        on_time_minutes=ON_TIME_MINUTES,
        arrival_patterns={oid: patterns[cid] for oid, cid in trend_customers.items() if cid in patterns},
        prep_timing_columns=prep_timing_columns,
        prep_timing_rows=prep_timing_rows,
        customer_history_info=customer_history_info,
        internal_notes=internal_notes,
        service_notes=service_notes,
        service_notes_latest_id=(service_notes[-1].note_id if service_notes else 0),
        prep_open_task_count=sum(1 for prep_task in prep_tasks if not prep_task.completed),
        prep_recipe_count=prep_recipe_count,
        pie_states=pie_states,
        boxed_orders={
            order_id: boxed_at.astimezone(
                ZoneInfo(current_app.config["SERVICE_TIMEZONE"])
            )
            for order_id, boxed_at in ready_states.items()
        },
        board_content_revision=board_content_revision,
        boxed_inventory_revision=boxed_inventory_revision,
        slice_bake_counts=load_slice_bake_counts(database_path, selected_date),
        slice_bakes=[
            (key, name, pie_states.get(key))
            for name in _slice_menu_cache().get("names", [])
            for key in (_catalog_slice_key(selected_date, name),)
        ] if selected_date >= now.date() else [
            (key, key.split("|", 3)[3], state)
            for key, state in sorted(pie_states.items())
            if key.startswith(f"{selected_date.isoformat()}|slice-bake|") and key.count("|") >= 3
        ],
        online_order_reserve=inventory_state.online_order_reserve,
        pickup_overrides=pickup_overrides,
        original_pickup_times={
            order.order_id: _local_service_time(order.pickup_at)
            for order in orders
        },
        manual_payment_matches=manual_payment_matches,
        manual_order_default_date=(
            selected_date if selected_date >= now.date() else now.date()
        ),
    )


@blueprint.post("/manual-order")
def create_manual_order():
    """Create a dashboard-only verbal order without touching Square."""
    customer_name = str(request.form.get("customer_name", "")).strip()
    if not customer_name:
        flash("Enter a customer name for the manual order.", "error")
        return redirect(url_for("dashboard.index", date=_requested_service_date().isoformat()), code=303)
    if len(customer_name) > 120:
        flash("Customer name must be 120 characters or fewer.", "error")
        return redirect(url_for("dashboard.index", date=_requested_service_date().isoformat()), code=303)

    raw_date = str(request.form.get("pickup_date", "")).strip()
    raw_time = str(request.form.get("pickup_time", "")).strip()
    try:
        pickup_date = date.fromisoformat(raw_date)
        pickup_at = datetime.fromisoformat(f"{raw_date}T{raw_time}")
    except ValueError:
        flash("Enter a valid pickup date and time.", "error")
        return redirect(url_for("dashboard.index", date=_requested_service_date().isoformat()), code=303)

    now = _now()
    current_service_time = now.replace(tzinfo=None)
    if pickup_date < now.date() or pickup_at < current_service_time:
        flash("Manual orders must use a pickup time that has not passed.", "error")
        return redirect(url_for("dashboard.index", date=max(pickup_date, now.date()).isoformat()), code=303)

    item_names = request.form.getlist("item_name")
    item_quantities = request.form.getlist("item_quantity")
    item_categories = request.form.getlist("item_category")
    if not (len(item_names) == len(item_quantities) == len(item_categories)):
        flash("The manual order item rows were incomplete. Please try again.", "error")
        return redirect(url_for("dashboard.index", date=pickup_date.isoformat()), code=303)

    items: list[Item] = []
    for raw_name, raw_quantity, raw_category in zip(
        item_names, item_quantities, item_categories
    ):
        name = str(raw_name).strip()
        if not name:
            continue
        if len(name) > 160:
            flash("Manual item names must be 160 characters or fewer.", "error")
            return redirect(url_for("dashboard.index", date=pickup_date.isoformat()), code=303)
        category = str(raw_category).strip().lower()
        if category not in MANUAL_ITEM_CATEGORIES:
            flash(f"Choose a valid item type for {name}.", "error")
            return redirect(url_for("dashboard.index", date=pickup_date.isoformat()), code=303)
        try:
            quantity = int(raw_quantity)
        except (TypeError, ValueError):
            quantity = 0
        if quantity < 1 or quantity > 50:
            flash(f"Quantity for {name} must be between 1 and 50.", "error")
            return redirect(url_for("dashboard.index", date=pickup_date.isoformat()), code=303)
        items.append(Item(name=name, quantity=quantity, category=category))

    if not items:
        flash("Add at least one item to the manual order.", "error")
        return redirect(url_for("dashboard.index", date=pickup_date.isoformat()), code=303)

    order = Order(
        order_id=f"manual-{uuid4().hex}",
        customer_name=customer_name,
        pickup_at=pickup_at,
        items=tuple(items),
        source_created_at=now,
        creation_product="MANUAL_DASHBOARD",
    )
    database_path = _database_path()
    save_manual_order(database_path, pickup_date, order)
    match_token = load_manual_payment_matches_for_date(
        database_path, pickup_date
    )[order.order_id].match_token
    flash(
        (
            f"Added manual order for {order.display_customer_name} at "
            f"{pickup_at.strftime('%-I:%M %p')}. Use Square Ticket Name "
            f"“{match_token}” when payment is collected."
        ),
        "success",
    )
    return redirect(url_for("dashboard.index", date=pickup_date.isoformat()), code=303)


def _effective_walk_in_assignment(
    order: Order,
    selected_date: date,
    pickup_slots: tuple[datetime, ...],
    overrides: Mapping[str, datetime | None],
) -> tuple[datetime | None, str | None]:
    if order.order_id in overrides:
        assigned = overrides[order.order_id]
        return assigned, "manual" if assigned is not None else "manual-unscheduled"

    parsed = parse_ticket_pickup_time(
        order.ticket_name or order.customer_name,
        selected_date,
        pickup_slots,
        reference_at=(
            order.source_closed_at or order.source_created_at or order.pickup_at
        ),
    )
    return parsed, "ticket-name" if parsed is not None else None


@blueprint.get("/order-details")
def order_details():
    selected_date = _parse_service_date(request.args.get("date"))
    order_id = str(request.args.get("order_id", "")).strip()
    if not order_id:
        return render_template("_order_details.html", order=None, error="No cached order ID was supplied."), 400

    # Direct modal requests can arrive before the main board has been opened.
    # First check the existing local/cache data so opening an already-present
    # manual order never seeds unrelated sample orders for that date. Only if
    # the requested order is absent do we initialize disposable sample data,
    # matching index() behavior. Square-backed dates are never fetched here;
    # they continue to use whatever has already been cached by an explicit sync.
    try:
        source = _order_source()
    except SquareError:
        source = "configuration-error"

    database_path = _database_path()
    order = load_order_for_date(database_path, selected_date, order_id)
    if order is None:
        _ensure_cached_orders(selected_date, source)
        order = load_order_for_date(database_path, selected_date, order_id)
    if order is None:
        return render_template("_order_details.html", order=None, error="This order is no longer present in the selected date cache."), 404

    configuration = load_configuration(_database_path())
    pickup_slots = configuration.pickup_times(selected_date)
    current_service_time = _now().replace(tzinfo=None)
    selectable_pickup_slots = (
        tuple(slot for slot in pickup_slots if slot >= current_service_time)
        if selected_date == current_service_time.date()
        else pickup_slots
    )
    assignment_overrides = load_order_slot_assignment_overrides(_database_path(), selected_date)
    # Older disposable cache rows may predate the explicit is_walk_in field. A
    # completed fulfillment-free order with a Ticket Name is still a walk-in and
    # should retain its pickup editor after a software update.
    is_walk_in = order.is_walk_in or bool(
        order.ticket_name
        and order.source_closed_at
        and order.fulfillment_uid is None
    )
    is_manual = order.is_manual
    manual_payment_match = (
        load_manual_payment_matches_for_date(database_path, selected_date).get(
            order.order_id
        )
        if is_manual
        else None
    )
    assigned_pickup_at, assignment_source = _effective_walk_in_assignment(
        order, selected_date, pickup_slots, assignment_overrides
    )
    original_pickup_at = _local_service_time(order.pickup_at)
    scheduled_pickup_override = (
        assignment_overrides.get(order.order_id)
        if not is_walk_in and order.order_id in assignment_overrides
        else None
    )
    effective_pickup_at = (
        scheduled_pickup_override or original_pickup_at
        if not is_walk_in
        else assigned_pickup_at
    )
    service = build_service_board(
        selected_date,
        load_orders_for_date(database_path, selected_date),
        pizza_capacity_per_window=int(
            current_app.config["PIZZA_CAPACITY_PER_WINDOW"]
        ),
        pickup_times=pickup_slots,
        pickup_time_overrides=assignment_overrides,
    )
    pickup_slot_loads = {
        window.pickup_at: window.pizza_units for window in service.windows
    }
    order_window = next(
        (
            window
            for window in service.windows
            if any(candidate.order_id == order.order_id for candidate in window.orders)
        ),
        None,
    )
    release_candidate = bool(
        order_window
        and not is_manual
        and service.is_release_candidate(order, order_window)
    )
    capacity_released = bool(
        order.released or order.fulfillment_state == "COMPLETED"
    )
    can_release_capacity = bool(
        release_candidate
        and order.square_order_id
        and order.square_version is not None
        and order.fulfillment_uid
        and not is_walk_in
        and not capacity_released
        and order.is_paid is not False
    )
    capacity_release_pickup_at = order_window.pickup_at if order_window else None
    timezone = ZoneInfo(current_app.config["SERVICE_TIMEZONE"])
    event_at = order.source_closed_at or order.source_created_at or order.pickup_at
    if event_at.tzinfo is not None:
        event_at = event_at.astimezone(timezone)
    modal_customer_name = (
        order.display_customer_name
        if is_walk_in
        else (str(order.customer_name or "").strip() or "Guest")
    )
    can_remove_unpaid_order = bool(
        not is_walk_in
        and order.square_order_id
        and order.square_order_state == "OPEN"
        and order.is_paid is False
        and not order.payment_ids
    )
    debug_order_id = order.square_order_id or order.order_id
    debug_reference_id = order.reference_id
    debug_payment_ids = order.payment_ids

    # Order details are also the debugging view. Older cache documents predate
    # reference/payment identifiers, so retrieve the current Square document when
    # those values are missing. Reuse the same lookup for unpaid-order eligibility
    # rather than making a second API request.
    live_order: Mapping[str, object] | None = None
    needs_live_square_order = bool(
        order.square_order_id
        and source == "square"
        and (
            order.reference_id is None
            or not order.payment_ids
            or (
                not is_walk_in
                and (order.square_order_state is None or order.is_paid is None)
            )
        )
    )
    if needs_live_square_order:
        square_client = SquareClient(
            SquareSettings.from_mapping(current_app.config)
        )
        retrieve_order = getattr(square_client, "retrieve_order", None)
        if callable(retrieve_order):
            try:
                live_order = retrieve_order(order.square_order_id)
            except SquareError:
                pass

    if live_order is not None:
        debug_reference_id = (
            _raw_square_order_reference_id(live_order) or debug_reference_id
        )
        live_payment_ids = _raw_square_order_payment_ids(live_order)
        if live_payment_ids:
            debug_payment_ids = live_payment_ids
            can_remove_unpaid_order = False
        if (
            not is_walk_in
            and (order.square_order_state is None or order.is_paid is None)
        ):
            can_remove_unpaid_order = _raw_square_order_is_unpaid_open(live_order)

    order_summary = load_customer_summaries_for_orders(
        database_path, (order.square_order_id or order.order_id,)
    ).get(order.square_order_id or order.order_id)
    square_customer_id = (
        str(order_summary.customer_id)
        if order_summary is not None and getattr(order_summary, "customer_id", None)
        else None
    )
    square_customer_profile = (
        load_square_customer_profiles(database_path, (square_customer_id,)).get(
            square_customer_id
        )
        if square_customer_id
        else None
    )
    square_customer_available = bool(
        square_customer_id
        and source == "square"
        and str(current_app.config.get("SQUARE_ACCESS_TOKEN", "")).strip()
    )
    customer_profile_error: str | None = None
    if square_customer_available and square_customer_profile is None:
        try:
            live_customer = SquareClient(
                SquareSettings.from_mapping(current_app.config)
            ).retrieve_customer(square_customer_id)
        except SquareError:
            customer_profile_error = (
                "Square customer details are temporarily unavailable. Refresh and try again."
            )
        else:
            cached_customer = dict(live_customer)
            cached_customer["_requested_customer_id"] = square_customer_id
            save_square_customer_profiles(database_path, (cached_customer,))
            square_customer_profile = load_square_customer_profiles(
                database_path, (square_customer_id,)
            ).get(square_customer_id)
    vip_keys = _vip_keys_for_order(order, order_summary)
    saved_vip_keys = load_vip_customer_keys(database_path)
    square_vip_group_id = load_app_metadata(
        database_path, SQUARE_VIP_GROUP_ID_KEY
    )
    square_vip_is_authoritative = bool(
        square_vip_group_id and square_customer_profile is not None
    )
    is_vip = bool(
        square_vip_is_authoritative
        and square_vip_group_id in square_customer_profile.group_ids
    ) or bool(
        not square_vip_is_authoritative
        and any(key in saved_vip_keys for key in vip_keys)
    )

    return render_template(
        "_order_details.html",
        order=order,
        modal_customer_name=modal_customer_name,
        is_walk_in=is_walk_in,
        is_manual=is_manual,
        manual_payment_match=manual_payment_match,
        assigned_pickup_at=assigned_pickup_at,
        assignment_source=assignment_source,
        original_pickup_at=original_pickup_at,
        scheduled_pickup_override=scheduled_pickup_override,
        effective_pickup_at=effective_pickup_at,
        pickup_slot_loads=pickup_slot_loads,
        pizza_capacity_per_window=service.pizza_capacity_per_window,
        pickup_slots=selectable_pickup_slots,
        configured_pickup_slots=pickup_slots,
        current_service_time=current_service_time,
        selected_date=selected_date,
        today=_now().date(),
        event_at=event_at,
        internal_note=load_order_internal_note(
            database_path, selected_date, order_id
        ),
        can_remove_unpaid_order=can_remove_unpaid_order,
        release_candidate=release_candidate,
        capacity_released=capacity_released,
        can_release_capacity=can_release_capacity,
        capacity_release_pickup_at=capacity_release_pickup_at,
        debug_order_id=debug_order_id,
        debug_reference_id=debug_reference_id,
        debug_payment_ids=debug_payment_ids,
        is_vip=is_vip,
        can_toggle_vip=bool(vip_keys),
        vip_is_square_backed=square_customer_available,
        customer_note=(
            square_customer_profile.note if square_customer_profile else ""
        ),
        can_edit_customer_note=bool(
            square_customer_available and square_customer_profile is not None
        ),
        customer_profile_error=customer_profile_error,
    )


@blueprint.post("/order-vip")
def update_order_vip():
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400
    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    order_id = str(payload.get("order_id", "")).strip()
    if not order_id:
        return jsonify(ok=False, error="No cached order ID was supplied."), 400

    database_path = _database_path()
    order = load_order_for_date(database_path, selected_date, order_id)
    if order is None:
        return jsonify(ok=False, error="The cached order no longer exists."), 404
    if order.is_walk_in:
        return jsonify(ok=False, error="Walk-in orders cannot be linked reliably to a VIP customer."), 400

    summary = load_customer_summaries_for_orders(
        database_path, (order.square_order_id or order.order_id,)
    ).get(order.square_order_id or order.order_id)
    keys = _vip_keys_for_order(order, summary)
    if not keys:
        return jsonify(ok=False, error="This order does not have a usable customer identity."), 400

    vip = bool(payload.get("vip"))
    customer_id = (
        str(summary.customer_id)
        if summary is not None and getattr(summary, "customer_id", None)
        else None
    )
    try:
        source = _order_source()
    except SquareError:
        source = "configuration-error"
    square_backed = bool(
        customer_id
        and source == "square"
        and str(current_app.config.get("SQUARE_ACCESS_TOKEN", "")).strip()
    )
    storage = "dashboard"
    if square_backed:
        cached_profile = load_square_customer_profiles(
            database_path, (customer_id,)
        ).get(customer_id)
        square_write_customer_id = (
            cached_profile.canonical_customer_id
            if cached_profile is not None
            else customer_id
        )
        try:
            client = SquareClient(SquareSettings.from_mapping(current_app.config))
            group_id = _ensure_square_vip_group(client, database_path)
            if vip:
                client.add_group_to_customer(square_write_customer_id, group_id)
            else:
                client.remove_group_from_customer(square_write_customer_id, group_id)
        except SquareError as exc:
            return jsonify(
                ok=False,
                error=f"Square VIP status could not be saved: {exc}",
            ), 502
        set_square_customer_group_membership(
            database_path,
            customer_id,
            group_id,
            member=vip,
        )
        storage = "square"

    if vip:
        preferred_key = f"square:{customer_id}" if customer_id else keys[0]
        save_vip_customer(
            database_path,
            preferred_key,
            order.display_customer_name,
            vip=True,
        )
    else:
        delete_vip_customers(database_path, keys)
    revision = touch_board_content_revision(database_path, selected_date)
    return jsonify(
        ok=True,
        vip=vip,
        storage=storage,
        board_content_revision=revision,
    )


def _prep_task_json(task) -> dict[str, object]:
    return {
        "id": task.task_id,
        "task": task.task,
        "assignee": task.assignee or "",
        "completed": bool(task.completed),
        "sort_order": task.sort_order,
        "updated_at": task.updated_at.isoformat(),
    }


def _prep_recipe_json(recipe) -> dict[str, object]:
    return {
        "id": recipe.recipe_id,
        "name": recipe.name,
        "body": recipe.body,
        "updated_at": recipe.updated_at.isoformat(),
    }


@blueprint.post("/prep-timing-completion")
def update_prep_timing_completion():
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400
    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    cell_key = str(payload.get("cell_key", "")).strip().lower()
    if len(cell_key) != 64 or any(
        character not in "0123456789abcdef" for character in cell_key
    ):
        return jsonify(ok=False, error="The à la minute time slot is invalid."), 400
    if not isinstance(payload.get("completed"), bool):
        return jsonify(ok=False, error="The completed value must be true or false."), 400

    save_prep_timing_completion(
        _database_path(),
        selected_date,
        cell_key,
        completed=bool(payload["completed"]),
    )
    return jsonify(_live_production_payload(selected_date))


@blueprint.post("/pie-refire")
def update_pie_refire():
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400
    try:
        selected = date.fromisoformat(payload.get("service_date", ""))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="A valid service date is required."), 400
    order_id, pie_key, enabled = payload.get("order_id"), payload.get("pie_key"), payload.get("refire")
    if (selected < _now().date() or not isinstance(order_id, str)
        or not isinstance(pie_key, str) or not isinstance(enabled, bool)):
        return jsonify(ok=False, error="Refire requires a pie on an editable service date."), 400
    path = _database_path()
    order = load_order_for_date(path, selected, order_id)
    if (order is None or order.is_paid is False or not order.requires_preparation
        or pie_key not in _production_pie_keys(selected, (order,))):
        return jsonify(ok=False, error="This pie is not eligible for refire."), 409
    save_pie_refire(path, selected, pie_key, enabled=enabled)
    return jsonify(refire=enabled, **_live_production_payload(selected))


@blueprint.get("/prep-list")
def prep_list_data():
    selected_date = _parse_service_date(request.args.get("date"))
    database_path = _database_path()
    tasks = load_prep_tasks_for_date(database_path, selected_date)
    return jsonify(
        ok=True,
        service_date=selected_date.isoformat(),
        tasks=[_prep_task_json(task) for task in tasks],
        assignees=list(load_prep_assignees(database_path)),
        board_content_revision=load_board_content_revision(database_path, selected_date),
    )


@blueprint.post("/prep-list/reorder")
def reorder_prep_list():
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400
    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    raw_task_ids = payload.get("task_ids")
    if not isinstance(raw_task_ids, list) or not all(
        isinstance(task_id, int) and not isinstance(task_id, bool) for task_id in raw_task_ids
    ):
        return jsonify(ok=False, error="Prep task order must be a list of task IDs."), 400
    database_path = _database_path()
    try:
        tasks = reorder_prep_tasks(database_path, selected_date, raw_task_ids)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    return jsonify(
        ok=True,
        tasks=[_prep_task_json(task) for task in tasks],
        board_content_revision=load_board_content_revision(database_path, selected_date),
    )


@blueprint.post("/prep-task")
def add_prep_task():
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400
    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    raw_task = payload.get("task", "")
    if not isinstance(raw_task, str):
        return jsonify(ok=False, error="The prep task must be text."), 400
    task_text = " ".join(raw_task.replace("\r", " ").replace("\n", " ").split()).strip()
    if not task_text:
        return jsonify(ok=False, error="Enter a prep task before adding it."), 400
    if len(task_text) > 300:
        return jsonify(ok=False, error="Prep tasks are limited to 300 characters."), 400
    raw_assignee = payload.get("assignee", "")
    if raw_assignee is not None and not isinstance(raw_assignee, str):
        return jsonify(ok=False, error="The assignee must be text."), 400
    assignee = " ".join(str(raw_assignee or "").split()).strip()
    if len(assignee) > 80:
        return jsonify(ok=False, error="Assignee names are limited to 80 characters."), 400
    database_path = _database_path()
    saved = save_prep_task(database_path, selected_date, task_text, assignee=assignee or None)
    return jsonify(
        ok=True,
        task=_prep_task_json(saved),
        board_content_revision=load_board_content_revision(database_path, selected_date),
    )


@blueprint.post("/prep-task/<int:task_id>")
def edit_prep_task(task_id: int):
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400
    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    kwargs: dict[str, object] = {}
    if "task" in payload:
        raw_task = payload.get("task")
        if not isinstance(raw_task, str):
            return jsonify(ok=False, error="The prep task must be text."), 400
        task_text = " ".join(raw_task.replace("\r", " ").replace("\n", " ").split()).strip()
        if not task_text:
            return jsonify(ok=False, error="Prep tasks cannot be blank."), 400
        if len(task_text) > 300:
            return jsonify(ok=False, error="Prep tasks are limited to 300 characters."), 400
        kwargs["task"] = task_text
    if "assignee" in payload:
        raw_assignee = payload.get("assignee")
        if raw_assignee is not None and not isinstance(raw_assignee, str):
            return jsonify(ok=False, error="The assignee must be text."), 400
        assignee = " ".join(str(raw_assignee or "").split()).strip()
        if len(assignee) > 80:
            return jsonify(ok=False, error="Assignee names are limited to 80 characters."), 400
        kwargs["assignee"] = assignee or None
    if "completed" in payload:
        if not isinstance(payload.get("completed"), bool):
            return jsonify(ok=False, error="The completed value must be true or false."), 400
        kwargs["completed"] = bool(payload.get("completed"))
    if not kwargs:
        return jsonify(ok=False, error="No prep task changes were supplied."), 400
    database_path = _database_path()
    try:
        saved = update_prep_task(database_path, selected_date, task_id, **kwargs)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    if saved is None:
        return jsonify(ok=False, error="That prep task no longer exists."), 404
    return jsonify(
        ok=True,
        task=_prep_task_json(saved),
        board_content_revision=load_board_content_revision(database_path, selected_date),
    )


@blueprint.delete("/prep-task/<int:task_id>")
def remove_prep_task(task_id: int):
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400
    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    database_path = _database_path()
    if not delete_prep_task(database_path, selected_date, task_id):
        return jsonify(ok=False, error="That prep task no longer exists."), 404
    return jsonify(
        ok=True,
        board_content_revision=load_board_content_revision(database_path, selected_date),
    )


@blueprint.post("/prep-assignee")
def add_prep_assignee():
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400
    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    raw_name = payload.get("name", "")
    if not isinstance(raw_name, str):
        return jsonify(ok=False, error="The team member name must be text."), 400
    name = " ".join(raw_name.split()).strip()
    if not name:
        return jsonify(ok=False, error="Enter a team member name."), 400
    if len(name) > 80:
        return jsonify(ok=False, error="Team member names are limited to 80 characters."), 400
    database_path = _database_path()
    saved_name = save_prep_assignee(database_path, name, service_date=selected_date)
    return jsonify(
        ok=True,
        name=saved_name,
        board_content_revision=load_board_content_revision(database_path, selected_date),
    )


@blueprint.delete("/prep-assignee")
def remove_prep_assignee():
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400
    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    raw_name = payload.get("name", "")
    if not isinstance(raw_name, str):
        return jsonify(ok=False, error="The team member name must be text."), 400
    database_path = _database_path()
    if not delete_prep_assignee(database_path, raw_name, service_date=selected_date):
        return jsonify(ok=False, error="That team member is no longer in the picker."), 404
    return jsonify(
        ok=True,
        board_content_revision=load_board_content_revision(database_path, selected_date),
    )


@blueprint.get("/recipes")
def recipe_library_data():
    recipes = load_prep_recipes(_database_path())
    return jsonify(ok=True, recipes=[_prep_recipe_json(recipe) for recipe in recipes])


@blueprint.post("/recipe")
def add_prep_recipe():
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400
    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    raw_name = payload.get("name", "")
    raw_body = payload.get("body", "")
    if not isinstance(raw_name, str) or not isinstance(raw_body, str):
        return jsonify(ok=False, error="Recipe name and text must be text."), 400
    name = " ".join(raw_name.split()).strip()
    body = raw_body.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not name or not body:
        return jsonify(ok=False, error="Enter both a recipe name and recipe text."), 400
    if len(name) > 120:
        return jsonify(ok=False, error="Recipe names are limited to 120 characters."), 400
    if len(body) > 20_000:
        return jsonify(ok=False, error="Recipes are limited to 20,000 characters."), 400
    database_path = _database_path()
    saved = save_prep_recipe(database_path, name, body)
    revision = touch_board_content_revision(database_path, selected_date)
    return jsonify(ok=True, recipe=_prep_recipe_json(saved), board_content_revision=revision)


@blueprint.post("/recipe/<int:recipe_id>")
def edit_prep_recipe(recipe_id: int):
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400
    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    raw_name = payload.get("name", "")
    raw_body = payload.get("body", "")
    if not isinstance(raw_name, str) or not isinstance(raw_body, str):
        return jsonify(ok=False, error="Recipe name and text must be text."), 400
    name = " ".join(raw_name.split()).strip()
    body = raw_body.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not name or not body:
        return jsonify(ok=False, error="Enter both a recipe name and recipe text."), 400
    if len(name) > 120:
        return jsonify(ok=False, error="Recipe names are limited to 120 characters."), 400
    if len(body) > 20_000:
        return jsonify(ok=False, error="Recipes are limited to 20,000 characters."), 400
    database_path = _database_path()
    try:
        saved = update_prep_recipe(database_path, recipe_id, name, body)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    if saved is None:
        return jsonify(ok=False, error="That recipe no longer exists."), 404
    revision = touch_board_content_revision(database_path, selected_date)
    return jsonify(ok=True, recipe=_prep_recipe_json(saved), board_content_revision=revision)


@blueprint.delete("/recipe/<int:recipe_id>")
def remove_prep_recipe(recipe_id: int):
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400
    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    database_path = _database_path()
    if not delete_prep_recipe(database_path, recipe_id):
        return jsonify(ok=False, error="That recipe no longer exists."), 404
    revision = touch_board_content_revision(database_path, selected_date)
    return jsonify(ok=True, board_content_revision=revision)


@blueprint.post("/service-note")
def add_service_note():
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400

    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    raw_note = payload.get("note", "")
    if raw_note is None:
        raw_note = ""
    if not isinstance(raw_note, str):
        return jsonify(ok=False, error="The service note must be text."), 400
    normalized = raw_note.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return jsonify(ok=False, error="Enter a service note before adding it."), 400
    if len(normalized) > 2000:
        return jsonify(ok=False, error="Service notes are limited to 2,000 characters."), 400

    database_path = _database_path()
    saved = save_service_note(database_path, selected_date, normalized)
    timezone = ZoneInfo(current_app.config["SERVICE_TIMEZONE"])
    local_created_at = saved.created_at.astimezone(timezone)
    return jsonify(
        ok=True,
        note={
            "id": saved.note_id,
            "text": saved.note,
            "created_at": local_created_at.isoformat(),
            "created_label": local_created_at.strftime("%a %-I:%M %p"),
        },
        board_content_revision=load_board_content_revision(
            database_path, selected_date
        ),
    )


@blueprint.post("/order-note")
def update_order_internal_note():
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400

    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    order_id = str(payload.get("order_id", "")).strip()
    if not order_id:
        return jsonify(ok=False, error="No cached order ID was supplied."), 400

    # Validate the submitted value before looking up the order so malformed or
    # oversized notes consistently return 400 rather than being masked by a
    # missing/stale cache row.
    raw_note = payload.get("note", "")
    if raw_note is None:
        raw_note = ""
    if not isinstance(raw_note, str):
        return jsonify(ok=False, error="The note must be text."), 400
    normalized_note = raw_note.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(normalized_note) > 2000:
        return jsonify(ok=False, error="Staff notes are limited to 2,000 characters."), 400

    try:
        source = _order_source()
    except SquareError:
        source = "configuration-error"
    _ensure_cached_orders(selected_date, source)

    database_path = _database_path()
    if load_order_for_date(database_path, selected_date, order_id) is None:
        return jsonify(ok=False, error="The cached order no longer exists."), 404

    saved_note = save_order_internal_note(
        database_path, selected_date, order_id, normalized_note
    )
    return jsonify(
        ok=True,
        note=saved_note,
        board_content_revision=load_board_content_revision(
            database_path, selected_date
        ),
    )


@blueprint.post("/customer-note")
def update_square_customer_note():
    """Persist a reusable customer note in Square's Customer Directory."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400

    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    order_id = str(payload.get("order_id", "")).strip()
    if not order_id:
        return jsonify(ok=False, error="No cached order ID was supplied."), 400
    raw_note = payload.get("note", "")
    if raw_note is None:
        raw_note = ""
    if not isinstance(raw_note, str):
        return jsonify(ok=False, error="The note must be text."), 400
    normalized_note = raw_note.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(normalized_note) > 2000:
        return jsonify(
            ok=False,
            error="Persistent customer notes are limited to 2,000 characters.",
        ), 400

    try:
        source = _order_source()
    except SquareError as exc:
        return jsonify(ok=False, error=str(exc)), 502
    if source != "square":
        return jsonify(
            ok=False,
            error="Persistent customer notes require the Square order source.",
        ), 400

    database_path = _database_path()
    order = load_order_for_date(database_path, selected_date, order_id)
    if order is None:
        return jsonify(ok=False, error="The cached order no longer exists."), 404
    summary = load_customer_summaries_for_orders(
        database_path, (order.square_order_id or order.order_id,)
    ).get(order.square_order_id or order.order_id)
    customer_id = (
        str(summary.customer_id)
        if summary is not None and getattr(summary, "customer_id", None)
        else ""
    )
    if not customer_id:
        return jsonify(
            ok=False,
            error="This order is not linked to a reliable Square customer profile.",
        ), 400

    try:
        client = SquareClient(SquareSettings.from_mapping(current_app.config))
        current_customer = client.retrieve_customer(customer_id)
        canonical_customer_id = str(
            current_customer.get("id", customer_id)
        ).strip() or customer_id
        raw_version = current_customer.get("version")
        try:
            version = int(raw_version) if raw_version is not None else None
        except (TypeError, ValueError):
            version = None
        updated_customer = client.update_customer_note(
            canonical_customer_id,
            normalized_note,
            version=version,
        )
    except SquareError as exc:
        return jsonify(
            ok=False,
            error=f"Square customer note could not be saved: {exc}",
        ), 502

    cached_customer = dict(updated_customer)
    cached_customer["_requested_customer_id"] = customer_id
    save_square_customer_profiles(database_path, (cached_customer,))
    revision = touch_board_content_revision(database_path, selected_date)
    return jsonify(
        ok=True,
        note=normalized_note,
        storage="square",
        board_content_revision=revision,
    )


@blueprint.post("/scheduled-pickup-time")
def update_scheduled_pickup_time():
    """Reschedule an order locally and in Square when it is Square-backed."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400

    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    order_id = str(payload.get("order_id", "")).strip()
    if not order_id:
        return jsonify(ok=False, error="No cached order ID was supplied."), 400

    try:
        source = _order_source()
    except SquareError:
        source = "configuration-error"
    _ensure_cached_orders(selected_date, source)

    database_path = _database_path()
    order = load_order_for_date(database_path, selected_date, order_id)
    if order is None:
        return jsonify(ok=False, error="The cached order no longer exists."), 404
    is_walk_in = order.is_walk_in or bool(
        order.ticket_name
        and order.source_closed_at
        and order.fulfillment_uid is None
    )
    if is_walk_in:
        return jsonify(
            ok=False,
            error="Use the walk-in pickup editor for this order.",
        ), 400

    raw_pickup_at = str(payload.get("pickup_at", "")).strip()
    if not raw_pickup_at:
        return jsonify(ok=False, error="Choose a pickup date and time."), 400
    try:
        pickup_at = datetime.fromisoformat(raw_pickup_at)
    except ValueError:
        return jsonify(ok=False, error="The pickup date or time is invalid."), 400
    if pickup_at.tzinfo is not None:
        pickup_at = _local_service_time(pickup_at)

    service_timezone = ZoneInfo(current_app.config["SERVICE_TIMEZONE"])
    square_pickup_at = pickup_at.replace(tzinfo=service_timezone)
    # Reject nonexistent local wall times during the spring DST transition.
    if (
        square_pickup_at.astimezone(UTC)
        .astimezone(service_timezone)
        .replace(tzinfo=None)
        != pickup_at
    ):
        return jsonify(
            ok=False,
            error="That local time does not exist because of daylight saving time.",
        ), 400

    current_service_time = _now().replace(tzinfo=None)
    if pickup_at < current_service_time:
        return jsonify(ok=False, error="Choose a pickup time that has not passed."), 400

    square_updated = False
    updated_raw: Mapping[str, object] | None = None
    if order.square_order_id:
        if not order.fulfillment_uid:
            return jsonify(
                ok=False,
                error=(
                    "This order does not identify a pickup fulfillment. Run a full "
                    "refresh and try again."
                ),
            ), 400
        try:
            client = SquareClient(SquareSettings.from_mapping(current_app.config))
            updated_raw = client.update_pickup_time(
                order.square_order_id,
                fulfillment_uid=order.fulfillment_uid,
                pickup_at=square_pickup_at,
            )
            square_updated = True
        except SquareAPIError as exc:
            return jsonify(ok=False, error=str(exc)), 409
        except SquareError as exc:
            return jsonify(ok=False, error=str(exc)), 502

    raw_version = updated_raw.get("version") if updated_raw is not None else None
    try:
        square_version = int(raw_version)
    except (TypeError, ValueError):
        square_version = order.square_version
    fulfillment_state = (
        _updated_fulfillment_state(updated_raw, order.fulfillment_uid)
        if updated_raw is not None
        else order.fulfillment_state
    ) or order.fulfillment_state
    square_order_state = (
        str(updated_raw.get("state", "")).upper() or order.square_order_state
        if updated_raw is not None
        else order.square_order_state
    )
    updated_order = replace(
        order,
        pickup_at=(square_pickup_at if order.square_order_id else pickup_at),
        square_version=square_version,
        fulfillment_state=fulfillment_state,
        square_order_state=square_order_state,
        source_updated_at=(_now() if square_updated else order.source_updated_at),
    )
    destination_date = pickup_at.date()
    try:
        reschedule_cached_order(
            database_path,
            selected_date,
            destination_date,
            updated_order,
        )
    except ValueError:
        return jsonify(
            ok=False,
            error="The cached order no longer exists. Refresh the dashboard and try again.",
        ), 404

    return jsonify(
        ok=True,
        square_updated=square_updated,
        pickup_at=pickup_at.isoformat(),
        service_date=destination_date.isoformat(),
        dashboard_url=url_for(
            "dashboard.index", date=destination_date.isoformat()
        ),
        board_content_revision=load_board_content_revision(
            database_path, destination_date
        ),
    )


def _pie_state_payload(state) -> dict[str, object]:
    return {
        "timer_status": state.timer_status,
        "timer_remaining_ms": state.timer_remaining_ms,
        "timer_end_at_ms": state.timer_end_at_ms,
        "oven_position": state.oven_position,
        "updated_at": state.updated_at.isoformat(),
    }


def _pickup_mark_views(database_path: Path, selected_date: date) -> dict[str, dict[str, dict[str, str]]]:
    zone = ZoneInfo(current_app.config["SERVICE_TIMEZONE"])
    return {
        order_id: {kind: mark.view(selected_date, zone) for kind, mark in marks.items()}
        for order_id, marks in load_pickup_marks(database_path, selected_date).items()
    }


def _live_production_payload(selected_date: date) -> dict[str, object]:
    database_path = _database_path()
    timezone = ZoneInfo(current_app.config["SERVICE_TIMEZONE"])
    return {
        "ok": True,
        "server_now_ms": int(datetime.now(UTC).timestamp() * 1000),
        "pickup_marks": _pickup_mark_views(database_path, selected_date),
        "pies": {
            pie_key: _pie_state_payload(state)
            for pie_key, state in load_pie_production_states(
                database_path, selected_date
            ).items()
        },
        "boxed_orders": {
            order_id: boxed_at.astimezone(timezone).isoformat()
            for order_id, boxed_at in load_order_ready_states(
                database_path, selected_date
            ).items()
        },
        "slice_bake_counts": load_slice_bake_counts(database_path, selected_date),
        "prep_timing_completions": sorted(
            load_prep_timing_completions(database_path, selected_date)
        ),
        "board_content_revision": load_board_content_revision(
            database_path, selected_date
        ),
        "boxed_inventory_revision": load_app_metadata(database_path, f"boxed_inventory_revision:{selected_date}") or "",
    }


def _slice_pie_name(name: str) -> str:
    return " ".join(re.sub(r"\bslices?\b", "", name, flags=re.IGNORECASE).split()).strip(" -–—")


def _round_slice_items(objects):
    category_ids = {
        obj["id"] for obj in objects
        if obj.get("type") == "CATEGORY" and obj.get("id")
        and str((obj.get("category_data") or {}).get("name", "")).strip().casefold() == "round slices"
    }
    for obj in objects:
        if obj.get("type") != "ITEM" or obj.get("is_deleted"):
            continue
        item = obj.get("item_data") or {}
        categories = {entry.get("id") for entry in item.get("categories") or []}
        categories.add(item.get("category_id"))
        if not item.get("is_archived") and category_ids & categories:
            name = _slice_pie_name(str(item.get("name") or ""))
            if 0 < len(name) <= 100:
                yield name, obj, item


def _round_slice_names(objects) -> list[str]:
    names = {}
    for name, _, _ in _round_slice_items(objects):
        names.setdefault(name.casefold(), name)
    return [names[key] for key in sorted(names)]


def _round_slice_variations(objects, location: str) -> dict[str, str]:
    def is_available(obj):
        if obj.get("present_at_all_locations", True):
            return location not in (obj.get("absent_at_location_ids") or [])
        return location in (obj.get("present_at_location_ids") or [])

    by_name = {}
    for name, obj, item in _round_slice_items(objects):
        if not is_available(obj):
            continue
        variants = by_name.setdefault(name.casefold(), [])
        for variant in item.get("variations") or []:
            if not variant.get("id") or variant.get("is_deleted") or not is_available(variant):
                continue
            data = variant.get("item_variation_data") or {}
            track = next((override["track_inventory"] for override in data.get("location_overrides") or []
                          if override.get("location_id") == location and "track_inventory" in override),
                         data.get("track_inventory", False))
            variants.append(str(variant["id"]) if track else None)
    return {name: variants[0] for name, variants in by_name.items() if len(variants) == 1 and variants[0]}


def _slice_inventory_target(cache, name: str) -> tuple[str, str, str] | None:
    variation = cache.get("inventory", {}).get(name.casefold())
    location, environment = cache.get("location"), cache.get("environment")
    current_environment = current_app.config.get("SQUARE_ENVIRONMENT", "production").lower()
    configured_location = current_app.config.get("SQUARE_LOCATION_ID")
    if (variation and location and environment == current_environment
        and (not configured_location or location == configured_location)
        and current_app.config.get("SQUARE_ACCESS_TOKEN")):
        return variation, location, environment
    return None


def _catalog_slice_key(selected: date, name: str) -> str:
    return f"{selected.isoformat()}|slice-bake|catalog|{name}"


def _slice_menu_cache() -> dict:
    return json.loads(load_app_metadata(_database_path(), "round_slice_catalog") or "{}")


@blueprint.get("/round-slice-menu")
def round_slice_menu():
    cached = _slice_menu_cache()
    now = _now().timestamp()
    if "inventory" in cached and now < cached.get("retry_at", 0):
        return jsonify(names=cached["names"], error=cached.get("error"),
                       inventory_names=[name for name in cached["names"] if _slice_inventory_target(cached, name)])
    if not str(current_app.config.get("SQUARE_ACCESS_TOKEN") or "").strip():
        return jsonify(names=cached.get("names", []), error="Connect Square to refresh Round Slices.")
    try:
        settings = SquareSettings.from_mapping(current_app.config)
        client = SquareClient(settings)
        objects = client.list_catalog_items_and_categories()
        names = _round_slice_names(objects)
        location = settings.location_id
        if not location and any(item.get("variations") for _, _, item in _round_slice_items(objects)):
            location = str(client.resolve_location()["id"])
        inventory = _round_slice_variations(objects, location) if location else {}
    except SquareError:
        result = dict(cached, inventory=cached.get("inventory", {}), names=cached.get("names", []), retry_at=now + 60,
                      error="Square is unavailable. Showing the last loaded list, if available.")
    else:
        result = dict(names=names, inventory=inventory, location=location, environment=settings.environment, retry_at=now + 300)
    save_app_metadata(_database_path(), "round_slice_catalog", json.dumps(result))
    return jsonify(names=result["names"], error=result.get("error"),
                   inventory_names=[name for name in result["names"] if _slice_inventory_target(result, name)])


@blueprint.post("/slice-inventory")
def update_slice_inventory():
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400
    try:
        settings = SquareSettings.from_mapping(current_app.config)
    except SquareError:
        return jsonify(ok=False, error="Check the dashboard's Square configuration."), 503
    if not settings.access_token:
        return jsonify(ok=False, error="Square is not connected."), 503
    path = _database_path()
    event_id = None
    if "delta" in payload:
        delta, name, request_id = payload["delta"], payload.get("name"), payload.get("request_id")
        try:
            service_date = date.fromisoformat(payload.get("service_date", ""))
        except (TypeError, ValueError):
            return jsonify(ok=False, error="A valid service date is required."), 400
        if (service_date < _now().date() or type(delta) is not int or delta not in (-1, 8)
            or not isinstance(name, str) or not isinstance(request_id, str)
            or not re.fullmatch(r"[0-9a-f]{32}", request_id)):
            return jsonify(ok=False, error="Choose a slice pie on today’s or a future board and a +8 or −1 adjustment."), 400
        target = _slice_inventory_target(_slice_menu_cache(), name)
        if not target:
            return jsonify(ok=False, error="This pie needs one inventory-tracked Square variation at this location."), 409
        event_id = f"manual-{request_id}"
        queue_slice_inventory(path, event_id, target, delta)
    change = claim_slice_inventory(path, settings.environment, event_id)
    if change:
        try:
            SquareClient(replace(settings, timeout_seconds=min(settings.timeout_seconds, 4))).adjust_slice_inventory(change)
        except SquareError:
            current_app.logger.warning("Square slice inventory adjustment pending: %s", change["id"])
        else:
            mark_slice_inventory_sent(path, change["id"])
    return jsonify(ok=True, pending=pending_slice_inventory(path, settings.environment))


@blueprint.get("/live-production-state")
def live_production_state():
    selected_date = _parse_service_date(request.args.get("date"))
    return jsonify(_live_production_payload(selected_date))


def _staged(order):
    return (current_app.config["SQUARE_PICKUP_STAGES_ENABLED"] and order.is_pmoc_order
            and not order.is_manual and not order.is_walk_in)


def _advance(selected, order, target):
    if selected != _now().date():
        raise SquareAPIError("Square pickup updates are only available on today's service date.")
    if (order.pickup_at.date() != selected or not order.square_order_id
            or not order.fulfillment_uid or not order.location_id):
        raise SquareAPIError("Cached pickup details are incomplete or stale. Run a full Square refresh.")
    if order.is_paid is not True or not order.requires_preparation:
        raise SquareAPIError("Payment is not confirmed. Refresh and check the payment in Square.")
    settings = SquareSettings.from_mapping(current_app.config)
    return SquareClient(settings).advance_pickup(
        order.square_order_id, reference_id=order.reference_id,
        fulfillment_uid=order.fulfillment_uid, expected_at=order.pickup_at,
        expected_location_id=order.location_id, target=target,
    )


_timer_slots = threading.BoundedSemaphore(3)


def _start_square_prep(selected, pie_key):
    """Best effort only: a Square outage must never hold up the oven timer."""
    if selected != _now().date() or not _timer_slots.acquire(blocking=False):
        return
    app = current_app._get_current_object()

    def advance():
        try:
            with app.app_context():
                order = load_order_for_date(_database_path(), selected, pie_key.split("|", 2)[1])
                if (order and _staged(order) and order.fulfillment_state == "PROPOSED"
                        and pie_key in _production_pie_keys(selected, (order,))):
                    _advance(selected, order, "RESERVED")
        except Exception:
            app.logger.warning("Could not confirm prep in Square. Local timer unchanged.")
        finally:
            _timer_slots.release()

    try:
        threading.Thread(target=advance, daemon=True).start()
    except RuntimeError:
        _timer_slots.release()
        app.logger.warning("Could not start Square prep sync.")


@blueprint.post("/pie-production-state")
def update_shared_pie_state():
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400
    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    pie_key = str(payload.get("pie_key", "")).strip()
    if not pie_key or len(pie_key) > 500:
        return jsonify(ok=False, error="A valid pie key is required."), 400
    if not pie_key.startswith(f"{selected_date.isoformat()}|"):
        return jsonify(ok=False, error="The pie key is for another service date."), 400
    inventory_target = None
    if pie_key.startswith(f"{selected_date.isoformat()}|slice-bake|"):
        if selected_date < _now().date():
            return jsonify(ok=False, error="Past slice pie boards are read-only."), 409
        if pie_key not in {_catalog_slice_key(selected_date, name) for name in _slice_menu_cache().get("names", [])}:
            return jsonify(ok=False, error="That pie is not in Round Slices."), 400
        inventory_target = _slice_inventory_target(_slice_menu_cache(), pie_key.split("|", 3)[3])
    action = str(payload.get("timer_action", "")).strip().lower() or None
    try:
        duration_ms = int(payload.get("duration_ms", 480_000))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="The timer duration is invalid."), 400
    kwargs: dict[str, object] = {
        "timer_action": action,
        "duration_ms": duration_ms,
        "slice_inventory_target": inventory_target,
    }
    if "oven_position" in payload:
        raw_position = payload.get("oven_position")
        kwargs["oven_position"] = (
            str(raw_position).strip() if raw_position not in (None, "") else None
        )
    try:
        update_pie_production_state(
            _database_path(), selected_date, pie_key, **kwargs
        )
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    if action == "start" and current_app.config["SQUARE_PICKUP_STAGES_ENABLED"]:
        _start_square_prep(selected_date, pie_key)
    return jsonify(_live_production_payload(selected_date))


@blueprint.post("/order-pickup-event")
def update_order_pickup_event():
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400
    try:
        selected = date.fromisoformat(payload.get("service_date", ""))
    except (ValueError, TypeError):
        return jsonify(ok=False, error="A valid service date is required."), 400
    now = _now()
    if selected < now.date():
        return jsonify(ok=False, error="Past service dates are read-only."), 409
    order_id, event = payload.get("order_id"), payload.get("event")
    undo = payload.get("undo_recorded_at")
    if not isinstance(order_id, str) or not order_id.strip() or event not in PICKUP_EVENTS:
        return jsonify(ok=False, error="Choose an order and a valid pickup event."), 400
    if "undo_recorded_at" in payload and (not isinstance(undo, str) or not undo or len(undo) > 64):
        return jsonify(ok=False, error="Undo requires the recorded timestamp."), 400
    path = _database_path()
    revision = load_board_content_revision(path, selected)
    order = load_order_for_date(path, selected, order_id)
    if order is None:
        return jsonify(ok=False, error="The order is no longer on this board."), 404
    if order.is_paid is False or not order.requires_preparation:
        return jsonify(ok=False, error="Unpaid orders cannot be marked arrived or picked up."), 400

    # Resolve precisely the slot shown on the board, including custom overrides,
    # Ticket Name assignments, and walk-ins deliberately left unscheduled.
    board = build_service_board(
        selected, (order,), pickup_times=load_configuration(path).pickup_times(selected),
        pickup_time_overrides=load_order_slot_assignment_overrides(path, selected),
    )
    if not board.all_orders:
        return jsonify(ok=False, error="The order is not on the production board."), 404
    zone = ZoneInfo(current_app.config["SERVICE_TIMEZONE"])
    promised = next((w.pickup_at.replace(tzinfo=zone) for w in board.windows if w.orders), None)
    if event == "picked_up" and _staged(order):
        if undo:
            return jsonify(ok=False, error="A Square pickup cannot be undone here."), 409
        try:
            _advance(selected, order, "COMPLETED")
        except SquareError as exc:
            return jsonify(ok=False, error=f"Check pickup in Square: {exc}"), 502
    try:
        marks = change_pickup_mark(
            path, selected, order_id, event, now=now, scheduled_at=promised,
            square_order_id=None if order.is_manual else (order.square_order_id or order_id),
            board_revision=revision, undo_recorded_at=undo,
        )
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 409
    return jsonify(ok=True, marks={kind: mark.view(selected, zone) for kind, mark in marks.items()})


@blueprint.post("/order-ready")
def update_order_ready():
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400
    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    order_id = str(payload.get("order_id", "")).strip()
    if not order_id:
        return jsonify(ok=False, error="No cached order ID was supplied."), 400
    database_path = _database_path()
    order = load_order_for_date(database_path, selected_date, order_id)
    if order is None:
        return jsonify(ok=False, error="The cached order no longer exists."), 404
    boxed = bool(payload.get("boxed"))
    square_updated = False
    square_already_completed = False

    if boxed and _staged(order):
        try:
            _advance(selected_date, order, "PREPARED")
            square_updated = True
        except SquareError as exc:
            return jsonify(ok=False, error=f"Check readiness in Square: {exc}"), 502
    elif boxed:
        if order.is_paid is False or not order.requires_preparation:
            return jsonify(
                ok=False,
                error="Unpaid orders cannot be marked boxed or completed in Square.",
            ), 400

        is_walk_in = order.is_walk_in or bool(
            order.ticket_name
            and order.source_closed_at
            and order.fulfillment_uid is None
        )
        square_already_completed = bool(
            is_walk_in
            or order.released
            or order.fulfillment_state == "COMPLETED"
            or order.square_order_state == "COMPLETED"
        )
        if order.square_order_id and not order.is_manual and not square_already_completed:
            if order.square_version is None:
                return jsonify(
                    ok=False,
                    error=(
                        "Square did not provide an order version, so this order cannot be "
                        "updated through the Orders API."
                    ),
                ), 400
            if not order.fulfillment_uid:
                return jsonify(
                    ok=False,
                    error=(
                        "This order does not identify a pickup fulfillment. Run a full "
                        "refresh and try again."
                    ),
                ), 400
            try:
                _complete_square_order_and_cache(
                    database_path, selected_date, order, boxed_completion=True
                )
                square_updated = True
            except SquareError as exc:
                return jsonify(
                    ok=False,
                    error=f"Square could not complete the order: {exc}",
                ), 502

    boxed_at = save_order_ready_state(
        database_path, selected_date, order_id, boxed=boxed
    )
    timezone = ZoneInfo(current_app.config["SERVICE_TIMEZONE"])
    return jsonify(
        ok=True,
        boxed_at=(boxed_at.astimezone(timezone).isoformat() if boxed_at else None),
        square_updated=square_updated,
        square_already_completed=square_already_completed,
    )


@blueprint.get("/customer-history")
def customer_history_details():
    selected_date = _parse_service_date(request.args.get("date"))
    order_id = str(request.args.get("order_id", "")).strip()
    if not order_id:
        return render_template(
            "_customer_history.html",
            history=None,
            error="No cached order ID was supplied.",
        ), 400

    order = load_order_for_date(_database_path(), selected_date, order_id)
    if order is None:
        return render_template(
            "_customer_history.html",
            history=None,
            error="This order is no longer present in the selected date cache.",
        ), 404

    square_order_id = order.square_order_id or order.order_id
    history = load_customer_history_for_order(_database_path(), square_order_id)
    return render_template(
        "_customer_history.html",
        history=history,
        selected_order_id=square_order_id,
        service_timezone=ZoneInfo(current_app.config["SERVICE_TIMEZONE"]),
        error=None,
    )


@blueprint.post("/customer-history/rebuild")
def rebuild_customer_history():
    try:
        result = sync_customer_history(
            _database_path(),
            current_app.config,
            full=True,
            force=True,
        )
    except SquareError as exc:
        flash(f"Customer history rebuild failed: {exc}", "error")
    else:
        if result is not None:
            flash(
                f"Built customer history from {result.info.order_count} linked orders.",
                "success",
            )
            for warning in result.warnings:
                flash(warning, "warning")
    selected_date = _parse_service_date(request.form.get("service_date"))
    return redirect(url_for("dashboard.index", date=selected_date.isoformat()), code=303)


@blueprint.post("/inventory")
def update_inventory():
    selected_date = _parse_service_date(request.form.get("service_date"))
    configured = load_configuration(_database_path())
    submitted_salads = tuple(request.form.getlist("salad_name"))
    submitted_sides = tuple(request.form.getlist("side_name"))
    salad_types = submitted_salads or configured.salad_types
    side_types = submitted_sides or configured.side_types
    save_state(
        _database_path(),
        selected_date,
        state_from_form(
            request.form,
            salad_types,
            side_types,
            configured.online_order_reserve,
        ),
    )
    flash("Service counts saved.", "success")
    return redirect(url_for("dashboard.index", date=selected_date.isoformat()), code=303)


@blueprint.get("/prep-timing-catalog")
def prep_timing_catalog():
    groups = {"seasonal special pies": {}, "salads": {}}
    try:
        client = SquareClient(SquareSettings.from_mapping(current_app.config))
        objects = client.list_catalog_items_and_categories()
    except SquareError:
        return jsonify(ok=False, error="Couldn’t load Square prep items. Saved selections are still available."), 503
    categories = {
        str(obj["id"]): str((obj.get("category_data") or {}).get("name", "")).strip().casefold()
        for obj in objects if obj.get("type") == "CATEGORY" and obj.get("id")
    }
    for obj in objects:
        if obj.get("type") != "ITEM" or obj.get("is_deleted"):
            continue
        item = obj.get("item_data") or {}
        if item.get("is_archived"):
            continue
        name = " ".join(production_display_name(str(item.get("kitchen_name") or item.get("name") or "")).split())
        if not name:
            continue
        category_ids = {entry.get("id") for entry in item.get("categories") or []}
        category_ids.add(item.get("category_id"))
        category_ids.add((item.get("reporting_category") or {}).get("id"))
        for category_id in category_ids:
            category = categories.get(str(category_id))
            if category in groups:
                groups[category][name.casefold()] = name
    return jsonify(ok=True, groups=[
        {"name": label, "items": sorted(groups[label.casefold()].values(), key=str.casefold)}
        for label in ("Seasonal Special Pies", "Salads")
    ])


@blueprint.post("/settings")
def update_settings():
    selected_date = _parse_service_date(request.form.get("service_date"))
    current_configuration = load_configuration(_database_path())
    configuration = configuration_from_form(request.form, current_configuration)
    if "prep_timing_items_present" in request.form:
        items = {}
        for value in request.form.getlist("prep_timing_item"):
            name = " ".join(value.split())
            if 0 < len(name) <= 200:
                items.setdefault(name.casefold(), name)
        configuration = replace(configuration, prep_timing_items=tuple(items.values()))
    save_configuration(_database_path(), configuration)
    flash("Service setup saved.", "success")
    return redirect(url_for("dashboard.index", date=selected_date.isoformat()), code=303)


def _updated_fulfillment_state(
    raw_order: Mapping[str, object], fulfillment_uid: str | None
) -> str | None:
    raw_fulfillments = raw_order.get("fulfillments", [])
    if not isinstance(raw_fulfillments, list):
        return None
    for fulfillment in raw_fulfillments:
        if not isinstance(fulfillment, Mapping):
            continue
        uid = str(fulfillment.get("uid", "")).strip()
        if fulfillment_uid and uid != fulfillment_uid:
            continue
        state = str(fulfillment.get("state", "")).strip().upper()
        if state:
            return state
    return None


def _complete_square_order_and_cache(
    database_path: Path,
    selected_date: date,
    order: Order,
    *,
    boxed_completion: bool = False,
) -> tuple[Mapping[str, object], str | None]:
    """Complete a Square pickup and immediately persist its latest state."""
    client = SquareClient(SquareSettings.from_mapping(current_app.config))
    updated_raw = client.complete_order(
        str(order.square_order_id), fulfillment_uid=order.fulfillment_uid
    )

    fulfillment_state = _updated_fulfillment_state(
        updated_raw, order.fulfillment_uid
    ) or order.fulfillment_state
    order_state = str(updated_raw.get("state", "")).upper() or None
    raw_version = updated_raw.get("version")
    try:
        square_version = int(raw_version)
    except (TypeError, ValueError):
        square_version = order.square_version

    updated_order = replace(
        order,
        released=(
            fulfillment_state == "COMPLETED"
            or order_state == "COMPLETED"
        ),
        square_version=square_version,
        fulfillment_state=fulfillment_state,
        square_order_state=order_state or order.square_order_state,
        source_updated_at=_now(),
    )
    merge_orders_for_date(
        database_path,
        selected_date,
        (updated_order,),
        candidate_square_order_ids=(str(order.square_order_id),),
        source="square",
        synced_at=datetime.now(UTC),
        boxed_completion=boxed_completion,
    )
    return updated_raw, fulfillment_state


@blueprint.post("/order-complete")
def complete_square_order():
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400

    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    order_id = str(payload.get("order_id", "")).strip()
    if not order_id:
        return jsonify(ok=False, error="No cached order ID was supplied."), 400

    order = load_order_for_date(_database_path(), selected_date, order_id)
    if order is None:
        return jsonify(ok=False, error="The cached order no longer exists."), 404
    if order.is_walk_in:
        return jsonify(ok=False, error="Walk-in orders are already completed in Square."), 400
    if _staged(order):
        return jsonify(ok=False, error="Use Mark Picked Up when the customer collects this order."), 409
    if order.released or order.fulfillment_state == "COMPLETED":
        return jsonify(ok=True, already_completed=True)
    if not order.square_order_id:
        return jsonify(ok=False, error="This order is not linked to Square."), 400
    if order.square_version is None:
        return jsonify(
            ok=False,
            error=(
                "Square did not provide an order version, so this order cannot be "
                "updated through the Orders API."
            ),
        ), 400
    if not order.fulfillment_uid:
        return jsonify(
            ok=False,
            error="This order does not identify a pickup fulfillment. Run a full refresh and try again.",
        ), 400

    try:
        updated_raw, fulfillment_state = _complete_square_order_and_cache(
            _database_path(), selected_date, order
        )
    except SquareError as exc:
        return jsonify(ok=False, error=str(exc)), 502

    return jsonify(
        ok=True,
        already_completed=False,
        order_state=str(updated_raw.get("state", "")).upper() or None,
        fulfillment_state=fulfillment_state,
    )


@blueprint.post("/order-remove-unpaid")
def remove_unpaid_square_order():
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400

    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    order_id = str(payload.get("order_id", "")).strip()
    if not order_id:
        return jsonify(ok=False, error="No cached order ID was supplied."), 400

    database_path = _database_path()
    order = load_order_for_date(database_path, selected_date, order_id)
    if order is None:
        return jsonify(ok=False, error="The cached order no longer exists."), 404
    if order.is_walk_in:
        return jsonify(ok=False, error="Walk-in orders cannot be removed with this action."), 400
    if not order.square_order_id:
        return jsonify(ok=False, error="This order is not linked to Square."), 400

    try:
        client = SquareClient(SquareSettings.from_mapping(current_app.config))
        updated_raw = client.cancel_unpaid_order(order.square_order_id)
    except SquareAPIError as exc:
        return jsonify(ok=False, error=str(exc)), 409
    except SquareError as exc:
        return jsonify(ok=False, error=str(exc)), 502

    merge_result = merge_orders_for_date(
        database_path,
        selected_date,
        (),
        candidate_square_order_ids=(order.square_order_id,),
        source="square",
        synced_at=datetime.now(UTC),
    )
    return jsonify(
        ok=True,
        order_state=str(updated_raw.get("state", "")).upper() or "CANCELED",
        removed_count=merge_result.removed_count,
        board_content_revision=load_board_content_revision(
            database_path, selected_date
        ),
    )


@blueprint.post("/order-remove-local")
def remove_local_dashboard_order():
    """Remove an order from this dashboard only; never mutate Square."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400

    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    order_id = str(payload.get("order_id", "")).strip()
    if not order_id:
        return jsonify(ok=False, error="No cached order ID was supplied."), 400

    database_path = _database_path()
    order = load_order_for_date(database_path, selected_date, order_id)
    if order is None:
        return jsonify(ok=False, error="The order is no longer present on this dashboard."), 404

    removal_type = remove_order_from_dashboard(
        database_path, selected_date, order_id
    )
    if removal_type is None:
        return jsonify(ok=False, error="The order is no longer present on this dashboard."), 404

    return jsonify(
        ok=True,
        removal_type=removal_type,
        square_unchanged=True,
        board_content_revision=load_board_content_revision(
            database_path, selected_date
        ),
    )


@blueprint.post("/walk-in-assignment")
def update_walk_in_assignment():
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400

    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    order_id = str(payload.get("order_id", "")).strip()
    if not order_id:
        return jsonify(ok=False, error="No order ID was supplied."), 400

    order = load_order_for_date(_database_path(), selected_date, order_id)
    if order is None:
        return jsonify(ok=False, error="The cached order no longer exists."), 404
    if not order.is_walk_in:
        return jsonify(ok=False, error="Only walk-in orders can be reassigned."), 400

    raw_pickup_at = str(payload.get("pickup_at", "")).strip()
    pickup_at: datetime | None = None
    if raw_pickup_at:
        try:
            pickup_at = datetime.fromisoformat(raw_pickup_at)
        except ValueError:
            return jsonify(ok=False, error="The pickup time is invalid."), 400
        if pickup_at.date() != selected_date:
            return jsonify(ok=False, error="The pickup time is on another day."), 400
        pickup_at = _local_service_time(pickup_at)
        current_service_time = _now().replace(tzinfo=None)
        if selected_date == current_service_time.date() and pickup_at < current_service_time:
            return jsonify(ok=False, error="Choose a pickup time that has not passed."), 400

    save_order_slot_assignment(
        _database_path(), selected_date, order_id, pickup_at
    )
    return jsonify(
        ok=True,
        board_content_revision=load_board_content_revision(
            _database_path(), selected_date
        ),
    )


def _refresh_customer_history_after_order_sync(*, force: bool = False):
    """Refresh customer tags without making order sync depend on this cache."""
    try:
        return sync_customer_history(
            _database_path(),
            current_app.config,
            full=False,
            force=force,
        )
    except SquareError:
        # Customer history is a secondary, rebuildable feature. A temporary
        # Payments API failure must not stop the production order board.
        return None


@blueprint.post("/sync/quick")
def quick_sync():
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        payload = request.form
    selected_date = _parse_service_date(str(payload.get("service_date", "")))
    client_board_revision = str(payload.get("board_content_revision", ""))
    if selected_date < _now().date():
        return jsonify(
            ok=False,
            error="Refreshes are available only for today or a future service date.",
        ), 400

    try:
        result = sync_orders_for_date(
            _database_path(),
            selected_date,
            current_app.config,
            incremental=True,
            force_full_reconciliation=bool(payload.get("force_reconcile")),
        )
    except SquareError as exc:
        return jsonify(ok=False, error=str(exc)), 502

    history_result = _refresh_customer_history_after_order_sync()
    return jsonify(
        ok=True,
        incremental=result.incremental,
        full_reconciliation=result.full_reconciliation,
        changed_count=result.changed_count,
        removed_count=result.removed_count,
        reconciled_count=result.reconciled_count,
        order_count=result.info.order_count,
        candidates_scanned=result.candidates_scanned or 0,
        synced_at=result.info.synced_at.isoformat(),
        warnings=list(result.warnings),
        customer_history_changed=(
            history_result.changed_count if history_result is not None else 0
        ),
        board_content_revision=(
            current_board_revision := load_board_content_revision(
                _database_path(), selected_date
            )
        ),
        board_content_changed=(current_board_revision != client_board_revision),
    )


@blueprint.post("/auto-refresh-settings")
def update_auto_refresh_settings():
    payload = request.get_json(silent=True)
    if not isinstance(payload, Mapping):
        return jsonify(ok=False, error="Expected a JSON request."), 400

    enabled = bool(payload.get("enabled"))
    try:
        seconds = int(payload.get("seconds", 30))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="Refresh interval must be a number."), 400
    if seconds not in AUTO_REFRESH_INTERVALS:
        return jsonify(
            ok=False,
            error="Choose one of the available refresh intervals.",
        ), 400

    save_app_metadata(
        _database_path(), AUTO_REFRESH_ENABLED_KEY, "true" if enabled else "false"
    )
    save_app_metadata(_database_path(), AUTO_REFRESH_SECONDS_KEY, str(seconds))
    return jsonify(ok=True, enabled=enabled, seconds=seconds)


@blueprint.post("/sync")
def sync():
    selected_date = _parse_service_date(request.form.get("service_date"))
    try:
        result = sync_orders_for_date(
            _database_path(), selected_date, current_app.config
        )
    except SquareError as exc:
        flash(f"Square sync failed: {exc}", "error")
    else:
        history_result = (
            _refresh_customer_history_after_order_sync(force=True)
            if result.info.source == "square"
            else None
        )
        if result.info.source == "square":
            scanned = (
                f" from {result.candidates_scanned} Square order candidates"
                if result.candidates_scanned is not None
                else ""
            )
            location = f" at {result.location_name}" if result.location_name else ""
            flash(
                f"Pulled {result.info.order_count} orders for "
                f"{selected_date.strftime('%B %-d')}{location}{scanned}.",
                "success",
            )
        else:
            flash(
                f"Loaded {result.info.order_count} sample orders for "
                f"{selected_date.strftime('%B %-d')}.",
                "success",
            )
        for warning in result.warnings:
            flash(warning, "warning")
        if history_result is not None:
            for warning in history_result.warnings:
                flash(warning, "warning")
    return redirect(url_for("dashboard.index", date=selected_date.isoformat()), code=303)


@blueprint.get("/healthz")
def healthz() -> tuple[dict[str, str], int]:
    return {"status": "ok"}, 200
