from __future__ import annotations

import json
import socket
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Mapping, Sequence
from uuid import uuid4
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


DEFAULT_SQUARE_API_VERSION = "2026-07-15"


class SquareError(RuntimeError):
    """Base exception for Square integration failures."""


class SquareConfigurationError(SquareError):
    """Raised when required Square settings are missing or invalid."""


class SquareAPIError(SquareError):
    """Raised when Square returns an error response."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        errors: Sequence[Mapping[str, object]] = (),
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.errors = tuple(errors)


Requester = Callable[
    [str, str, Mapping[str, str], Mapping[str, object] | None, float],
    Mapping[str, object],
]


@dataclass(frozen=True, slots=True)
class SquareSettings:
    access_token: str
    location_id: str | None
    environment: str = "production"
    api_version: str = DEFAULT_SQUARE_API_VERSION
    timeout_seconds: float = 20.0
    order_lookback_days: int = 60

    @classmethod
    def from_mapping(cls, values: Mapping[str, object]) -> "SquareSettings":
        environment = str(values.get("SQUARE_ENVIRONMENT", "production")).lower()
        if environment not in {"production", "sandbox"}:
            raise SquareConfigurationError(
                "SQUARE_ENVIRONMENT must be 'production' or 'sandbox'."
            )

        try:
            timeout_seconds = float(values.get("SQUARE_TIMEOUT_SECONDS", 20))
            lookback_days = int(values.get("SQUARE_ORDER_LOOKBACK_DAYS", 60))
        except (TypeError, ValueError) as exc:
            raise SquareConfigurationError(
                "Square timeout and lookback settings must be numeric."
            ) from exc

        return cls(
            access_token=str(values.get("SQUARE_ACCESS_TOKEN", "")).strip(),
            location_id=(
                str(values.get("SQUARE_LOCATION_ID", "")).strip() or None
            ),
            environment=environment,
            api_version=str(
                values.get("SQUARE_API_VERSION", DEFAULT_SQUARE_API_VERSION)
            ).strip()
            or DEFAULT_SQUARE_API_VERSION,
            timeout_seconds=max(timeout_seconds, 1.0),
            order_lookback_days=max(lookback_days, 1),
        )

    @property
    def base_url(self) -> str:
        if self.environment == "sandbox":
            return "https://connect.squareupsandbox.com"
        return "https://connect.squareup.com"

    def require_access_token(self) -> None:
        if not self.access_token:
            raise SquareConfigurationError(
                "SQUARE_ACCESS_TOKEN is not configured. Copy .env.example to .env "
                "and add a Square personal access token."
            )


class SquareClient:
    def __init__(
        self,
        settings: SquareSettings,
        *,
        requester: Requester | None = None,
    ) -> None:
        self.settings = settings
        self.settings.require_access_token()
        self._requester = requester or self._stdlib_request

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.settings.access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Square-Version": self.settings.api_version,
            "User-Agent": "pizzeria-mari-dashboard/0.4.1",
        }

    def _request(
        self,
        method: str,
        path: str,
        payload: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        return self._requester(
            method,
            f"{self.settings.base_url}{path}",
            self._headers(),
            payload,
            self.settings.timeout_seconds,
        )

    @staticmethod
    def _stdlib_request(
        method: str,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, object] | None,
        timeout: float,
    ) -> Mapping[str, object]:
        body = None
        if payload is not None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        request = Request(url, data=body, headers=dict(headers), method=method)

        try:
            with urlopen(request, timeout=timeout) as response:
                raw = response.read()
        except HTTPError as exc:
            raw = exc.read()
            decoded = _decode_json(raw)
            errors = _extract_errors(decoded)
            message = _format_square_errors(errors) or f"Square returned HTTP {exc.code}."
            raise SquareAPIError(
                message,
                status_code=exc.code,
                errors=errors,
            ) from exc
        except (URLError, TimeoutError, socket.timeout) as exc:
            reason = getattr(exc, "reason", exc)
            raise SquareAPIError(f"Unable to reach Square: {reason}") from exc

        decoded = _decode_json(raw)
        errors = _extract_errors(decoded)
        if errors:
            raise SquareAPIError(_format_square_errors(errors), errors=errors)
        return decoded

    def list_locations(self) -> tuple[Mapping[str, object], ...]:
        response = self._request("GET", "/v2/locations")
        raw_locations = response.get("locations", [])
        if not isinstance(raw_locations, list):
            return ()
        return tuple(
            location for location in raw_locations if isinstance(location, Mapping)
        )

    def resolve_location(self) -> Mapping[str, object]:
        locations = self.list_locations()
        if self.settings.location_id:
            for location in locations:
                if str(location.get("id", "")) == self.settings.location_id:
                    return location
            raise SquareConfigurationError(
                "SQUARE_LOCATION_ID does not match a location returned by Square. "
                "Run 'uv run pizzeria-square-check' to list valid IDs."
            )

        active_locations = tuple(
            location
            for location in locations
            if str(location.get("status", "ACTIVE")) == "ACTIVE"
        )
        if len(active_locations) == 1:
            return active_locations[0]
        if not active_locations:
            raise SquareConfigurationError("Square returned no active locations.")

        options = ", ".join(
            f"{location.get('name', 'Unnamed')} ({location.get('id', 'unknown')})"
            for location in active_locations
        )
        raise SquareConfigurationError(
            "More than one active Square location is available. Set "
            f"SQUARE_LOCATION_ID in .env. Locations: {options}"
        )

    def retrieve_order(self, order_id: str) -> Mapping[str, object]:
        """Retrieve the complete current Square order document."""
        response = self._request("GET", f"/v2/orders/{quote(order_id, safe='')}")
        order = response.get("order")
        if not isinstance(order, Mapping):
            raise SquareAPIError("Square did not return an order document.")
        return order

    def advance_pickup(self, order_id, *, reference_id, fulfillment_uid, expected_at,
                       expected_location_id, target):
        """Advance one paid online pickup. Never overwrite a reschedule or regress a state."""
        stages = ("PROPOSED", "RESERVED", "PREPARED", "COMPLETED")
        # Match board sync's single-active-location fallback. Neither cached
        # data nor the order being changed can choose the merchant location.
        location = self.settings.location_id or self.resolve_location().get("id")
        if not location or location != expected_location_id:
            raise SquareAPIError(
                "Pickup location does not match the dashboard. Check SQUARE_LOCATION_ID "
                "and run a full Square refresh."
            )
        current = self.retrieve_order(order_id)
        try:
            pickup, = current["fulfillments"]
            details = pickup["pickup_details"]
            state = pickup["state"]
            if (current["location_id"] != location or current["id"] != order_id
                    or not reference_id.startswith("PMOC-") or current["reference_id"] != reference_id
                    or not fulfillment_uid or pickup["uid"] != fulfillment_uid
                    or pickup["type"] != "PICKUP" or details["schedule_type"] != "SCHEDULED"
                    or datetime.fromisoformat(details["pickup_at"]) != expected_at
                    or state not in stages or target not in stages[1:]
                    or type(current["version"]) is not int
                    or current.get("returns") or current.get("net_amount_due_money", {}).get("amount", 0)):
                raise SquareAPIError("Pickup details changed. Refresh the board and verify in Square.")
            if current["state"] == state == "COMPLETED" and target == "COMPLETED":
                return current
            if current["state"] != "OPEN":
                raise SquareAPIError("This order is no longer open in Square.")
            total = current["total_money"]
            paid = 0
            seen = set()
            for tender in current["tenders"]:
                pid = tender.get("payment_id") or tender["id"]
                if not pid or pid in seen:
                    raise SquareAPIError("Check the payment in Square.")
                seen.add(pid)
                payment = self.get_payment(pid)
                amount = payment.get("total_money") or payment["amount_money"]
                if (payment["id"] != pid or payment["order_id"] != order_id
                        or payment["location_id"] != location or payment["status"] != "COMPLETED"
                        or payment.get("refund_ids") or payment.get("refunded_money", {}).get("amount", 0)
                        or amount["currency"] != "USD" or amount["amount"] <= 0):
                    raise SquareAPIError("Check the payment in Square.")
                paid += amount["amount"]
            if total["currency"] != "USD" or not 0 < total["amount"] <= paid:
                raise SquareAPIError("Order is not fully paid.")
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise SquareAPIError("Cannot verify this pickup. Refresh and check Square.") from exc

        if stages.index(state) >= stages.index(target):
            return current
        update = {"version": current["version"],
                  "fulfillments": [{"uid": fulfillment_uid, "state": target}]}
        if target == "COMPLETED":
            update["state"] = "COMPLETED"
        response = self._request("PUT", f"/v2/orders/{quote(order_id, safe='')}",
                                 {"idempotency_key": str(uuid4()), "order": update})
        result = response.get("order") or {}
        if (result.get("id") != order_id or result.get("state") != update.get("state", "OPEN")
                or not any(f.get("uid") == fulfillment_uid and f.get("state") == target
                           for f in result.get("fulfillments", []))):
            raise SquareAPIError("Square did not confirm the change. Refresh before retrying.")
        return result

    def complete_order(
        self,
        order_id: str,
        *,
        fulfillment_uid: str | None,
    ) -> Mapping[str, object]:
        """Complete one pickup fulfillment and the order when possible.

        Square requires the latest order version for updates. The dashboard
        retrieves the order immediately before writing so a stale cached version
        cannot overwrite a newer change made in Square.
        """
        current = self.retrieve_order(order_id)
        order_state = str(current.get("state", "")).upper()
        if order_state == "COMPLETED":
            return current
        if order_state != "OPEN":
            raise SquareAPIError(
                f"Square order {order_id} is {order_state or 'not open'} and cannot be completed."
            )

        raw_version = current.get("version")
        try:
            version = int(raw_version)
        except (TypeError, ValueError) as exc:
            raise SquareAPIError(
                "Square did not provide an order version. Orders without a version "
                "cannot be updated through the Orders API."
            ) from exc

        raw_fulfillments = current.get("fulfillments", [])
        fulfillments = (
            [value for value in raw_fulfillments if isinstance(value, Mapping)]
            if isinstance(raw_fulfillments, list)
            else []
        )
        terminal_states = {"COMPLETED", "CANCELED", "FAILED"}
        fulfillment_updates: list[dict[str, str]] = []
        target_found = fulfillment_uid is None and not fulfillments
        all_terminal_after_update = True

        for fulfillment in fulfillments:
            uid = str(fulfillment.get("uid", "")).strip()
            state = str(fulfillment.get("state", "PROPOSED")).upper()
            is_target = bool(fulfillment_uid and uid == fulfillment_uid)
            if is_target:
                target_found = True
                if state not in terminal_states:
                    fulfillment_updates.append({"uid": uid, "state": "COMPLETED"})
                state = "COMPLETED"
            if state not in terminal_states:
                all_terminal_after_update = False

        if fulfillment_uid and not target_found:
            raise SquareAPIError(
                "The pickup fulfillment is no longer present on the Square order. "
                "Refresh the dashboard and try again."
            )
        if fulfillments and not fulfillment_uid:
            raise SquareAPIError(
                "The cached order does not identify which fulfillment should be completed. "
                "Run a full refresh and try again."
            )

        sparse_order: dict[str, object] = {"version": version}
        if fulfillment_updates:
            sparse_order["fulfillments"] = fulfillment_updates
        if all_terminal_after_update:
            sparse_order["state"] = "COMPLETED"

        if len(sparse_order) == 1:
            raise SquareAPIError(
                "This fulfillment is already terminal, but another fulfillment is still open."
            )

        response = self._request(
            "PUT",
            f"/v2/orders/{quote(order_id, safe='')}",
            {
                "idempotency_key": str(uuid4()),
                "order": sparse_order,
            },
        )
        updated = response.get("order")
        if not isinstance(updated, Mapping):
            raise SquareAPIError("Square did not return the updated order document.")
        return updated

    def update_pickup_time(
        self,
        order_id: str,
        *,
        fulfillment_uid: str,
        pickup_at: datetime,
    ) -> Mapping[str, object]:
        """Update one existing Square pickup fulfillment's scheduled time.

        The current order is retrieved immediately before the sparse update so
        the request always uses Square's latest version. ``pickup_at`` must be
        timezone-aware because Square expects an RFC 3339 timestamp that
        represents one unambiguous instant.
        """
        if pickup_at.tzinfo is None or pickup_at.utcoffset() is None:
            raise SquareAPIError(
                "The Square pickup time must include the service timezone."
            )

        current = self.retrieve_order(order_id)
        order_state = str(current.get("state", "")).upper()
        if order_state != "OPEN":
            raise SquareAPIError(
                f"Square order {order_id} is {order_state or 'not open'} and its pickup time cannot be changed."
            )

        raw_version = current.get("version")
        try:
            version = int(raw_version)
        except (TypeError, ValueError) as exc:
            raise SquareAPIError(
                "Square did not provide an order version. Orders without a version "
                "cannot be updated through the Orders API."
            ) from exc

        raw_fulfillments = current.get("fulfillments", [])
        fulfillments = (
            [value for value in raw_fulfillments if isinstance(value, Mapping)]
            if isinstance(raw_fulfillments, list)
            else []
        )
        target: Mapping[str, object] | None = None
        for fulfillment in fulfillments:
            if str(fulfillment.get("uid", "")).strip() == fulfillment_uid:
                target = fulfillment
                break
        if target is None:
            raise SquareAPIError(
                "The pickup fulfillment is no longer present on the Square order. "
                "Refresh the dashboard and try again."
            )
        if str(target.get("type", "")).upper() != "PICKUP":
            raise SquareAPIError(
                "The selected Square fulfillment is not a pickup fulfillment."
            )
        fulfillment_state = str(target.get("state", "PROPOSED")).upper()
        if fulfillment_state in {"COMPLETED", "CANCELED", "FAILED"}:
            raise SquareAPIError(
                f"The Square pickup fulfillment is {fulfillment_state.lower()} and its time cannot be changed."
            )

        response = self._request(
            "PUT",
            f"/v2/orders/{quote(order_id, safe='')}",
            {
                "idempotency_key": str(uuid4()),
                "order": {
                    "version": version,
                    "fulfillments": [
                        {
                            "uid": fulfillment_uid,
                            "pickup_details": {
                                "pickup_at": pickup_at.isoformat(timespec="seconds")
                            },
                        }
                    ],
                },
            },
        )
        updated = response.get("order")
        if not isinstance(updated, Mapping):
            raise SquareAPIError("Square did not return the updated order document.")
        return updated

    def cancel_unpaid_order(self, order_id: str) -> Mapping[str, object]:
        """Cancel an OPEN order only when Square shows no processed tenders.

        This is intentionally stricter than a generic cancel action. The dashboard
        uses it only for abandoned/API-only orders that never completed payment.
        Square requires every fulfillment on a canceled order to be canceled too,
        so all active fulfillments are canceled in the same sparse update.
        """
        current = self.retrieve_order(order_id)
        order_state = str(current.get("state", "")).upper()
        if order_state == "CANCELED":
            return current
        if order_state != "OPEN":
            raise SquareAPIError(
                f"Square order {order_id} is {order_state or 'not open'} and cannot be removed as unpaid."
            )

        raw_tenders = current.get("tenders", [])
        tenders = (
            [value for value in raw_tenders if isinstance(value, Mapping)]
            if isinstance(raw_tenders, list)
            else []
        )
        if tenders:
            raise SquareAPIError(
                "Square shows a processed payment for this order. It was not canceled."
            )

        raw_version = current.get("version")
        try:
            version = int(raw_version)
        except (TypeError, ValueError) as exc:
            raise SquareAPIError(
                "Square did not provide an order version. Orders without a version cannot be canceled through the Orders API."
            ) from exc

        raw_fulfillments = current.get("fulfillments", [])
        fulfillments = (
            [value for value in raw_fulfillments if isinstance(value, Mapping)]
            if isinstance(raw_fulfillments, list)
            else []
        )
        fulfillment_updates: list[dict[str, str]] = []
        for fulfillment in fulfillments:
            uid = str(fulfillment.get("uid", "")).strip()
            state = str(fulfillment.get("state", "PROPOSED")).upper()
            if state == "CANCELED":
                continue
            if state in {"COMPLETED", "FAILED"}:
                raise SquareAPIError(
                    "This order has a fulfillment that is already terminal and cannot be safely canceled as an abandoned unpaid order."
                )
            if not uid:
                raise SquareAPIError(
                    "Square returned a fulfillment without a UID. Refresh the dashboard and try again."
                )
            fulfillment_updates.append({"uid": uid, "state": "CANCELED"})

        sparse_order: dict[str, object] = {
            "version": version,
            "state": "CANCELED",
        }
        if fulfillment_updates:
            sparse_order["fulfillments"] = fulfillment_updates

        response = self._request(
            "PUT",
            f"/v2/orders/{quote(order_id, safe='')}",
            {
                "idempotency_key": str(uuid4()),
                "order": sparse_order,
            },
        )
        updated = response.get("order")
        if not isinstance(updated, Mapping):
            raise SquareAPIError("Square did not return the canceled order document.")
        if str(updated.get("state", "")).upper() != "CANCELED":
            raise SquareAPIError(
                "Square did not confirm that the order was canceled. Refresh the dashboard before trying again."
            )
        return updated

    def batch_retrieve_orders(
        self,
        order_ids: Sequence[str],
        *,
        location_id: str | None = None,
    ) -> tuple[Mapping[str, object], ...]:
        """Retrieve complete order documents in batches of up to 100."""
        unique_ids = tuple(dict.fromkeys(value for value in order_ids if value))
        if not unique_ids:
            return ()

        orders: list[Mapping[str, object]] = []
        for offset in range(0, len(unique_ids), 100):
            payload: dict[str, object] = {
                "order_ids": list(unique_ids[offset : offset + 100])
            }
            if location_id:
                payload["location_id"] = location_id
            response = self._request("POST", "/v2/orders/batch-retrieve", payload)
            raw_orders = response.get("orders", [])
            if isinstance(raw_orders, list):
                orders.extend(
                    order for order in raw_orders if isinstance(order, Mapping)
                )
        return tuple(orders)

    def get_payment(self, payment_id: str) -> Mapping[str, object]:
        """Retrieve one payment associated with an order tender."""
        response = self._request(
            "GET", f"/v2/payments/{quote(payment_id, safe='')}"
        )
        payment = response.get("payment")
        if not isinstance(payment, Mapping):
            raise SquareAPIError("Square did not return a payment document.")
        return payment

    def retrieve_customer(self, customer_id: str) -> Mapping[str, object]:
        """Retrieve the latest Square customer profile for a safe write."""
        response = self._request(
            "GET", f"/v2/customers/{quote(customer_id, safe='')}"
        )
        customer = response.get("customer")
        if not isinstance(customer, Mapping):
            raise SquareAPIError("Square did not return a customer profile.")
        return customer

    def batch_retrieve_customers(
        self,
        customer_ids: Sequence[str],
    ) -> tuple[Mapping[str, object], ...]:
        """Retrieve customer notes and group memberships in batches of 100."""
        unique_ids = tuple(dict.fromkeys(value for value in customer_ids if value))
        if not unique_ids:
            return ()

        customers: list[Mapping[str, object]] = []
        for offset in range(0, len(unique_ids), 100):
            response = self._request(
                "POST",
                "/v2/customers/bulk-retrieve",
                {"customer_ids": list(unique_ids[offset : offset + 100])},
            )
            raw_responses = response.get("responses", {})
            if not isinstance(raw_responses, Mapping):
                continue
            for requested_customer_id, item in raw_responses.items():
                if not isinstance(item, Mapping):
                    continue
                customer = item.get("customer")
                if isinstance(customer, Mapping):
                    cached_customer = dict(customer)
                    cached_customer["_requested_customer_id"] = str(
                        requested_customer_id
                    )
                    customers.append(cached_customer)
        return tuple(customers)

    def update_customer_note(
        self,
        customer_id: str,
        note: str,
        *,
        version: int | None,
    ) -> Mapping[str, object]:
        """Sparse-update only a customer's plain-text note."""
        payload: dict[str, object] = {"note": note if note else None}
        if version is not None:
            payload["version"] = version
        response = self._request(
            "PUT",
            f"/v2/customers/{quote(customer_id, safe='')}",
            payload,
        )
        customer = response.get("customer")
        if not isinstance(customer, Mapping):
            raise SquareAPIError("Square did not return the updated customer profile.")
        return customer

    def list_customer_groups(self) -> tuple[Mapping[str, object], ...]:
        """Return every explicit Square customer group."""
        groups: list[Mapping[str, object]] = []
        cursor: str | None = None
        while True:
            path = "/v2/customers/groups"
            if cursor:
                path = f"{path}?{urlencode({'cursor': cursor})}"
            response = self._request("GET", path)
            raw_groups = response.get("groups", [])
            if isinstance(raw_groups, list):
                groups.extend(
                    group for group in raw_groups if isinstance(group, Mapping)
                )
            next_cursor = response.get("cursor")
            cursor = str(next_cursor) if next_cursor else None
            if not cursor:
                break
        return tuple(groups)

    def create_customer_group(self, name: str) -> Mapping[str, object]:
        response = self._request(
            "POST",
            "/v2/customers/groups",
            {
                "idempotency_key": str(uuid4()),
                "group": {"name": name},
            },
        )
        group = response.get("group")
        if not isinstance(group, Mapping):
            raise SquareAPIError("Square did not return the created customer group.")
        return group

    def add_group_to_customer(self, customer_id: str, group_id: str) -> None:
        self._request(
            "PUT",
            (
                f"/v2/customers/{quote(customer_id, safe='')}"
                f"/groups/{quote(group_id, safe='')}"
            ),
        )

    def remove_group_from_customer(self, customer_id: str, group_id: str) -> None:
        self._request(
            "DELETE",
            (
                f"/v2/customers/{quote(customer_id, safe='')}"
                f"/groups/{quote(group_id, safe='')}"
            ),
        )

    def _search_orders(
        self,
        *,
        location_id: str,
        query: Mapping[str, object],
    ) -> tuple[Mapping[str, object], ...]:
        base_payload: dict[str, object] = {
            "location_ids": [location_id],
            "query": dict(query),
            "limit": 1000,
            "return_entries": False,
        }

        orders: list[Mapping[str, object]] = []
        cursor: str | None = None
        while True:
            payload = dict(base_payload)
            if cursor:
                payload["cursor"] = cursor
            response = self._request("POST", "/v2/orders/search", payload)
            raw_orders = response.get("orders", [])
            if isinstance(raw_orders, list):
                orders.extend(
                    order for order in raw_orders if isinstance(order, Mapping)
                )
            next_cursor = response.get("cursor")
            cursor = str(next_cursor) if next_cursor else None
            if not cursor:
                break
        return tuple(orders)

    def search_orders_for_service_date(
        self,
        *,
        location_id: str,
        created_start_at: str,
        created_end_at: str,
    ) -> tuple[Mapping[str, object], ...]:
        return self._search_orders(
            location_id=location_id,
            query={
                "filter": {
                    "state_filter": {"states": ["OPEN", "COMPLETED"]},
                    "date_time_filter": {
                        "created_at": {
                            "start_at": created_start_at,
                            "end_at": created_end_at,
                        }
                    },
                },
                "sort": {"sort_field": "CREATED_AT", "sort_order": "ASC"},
            },
        )

    def search_orders_updated_since(
        self,
        *,
        location_id: str,
        updated_start_at: str,
        updated_end_at: str,
    ) -> tuple[Mapping[str, object], ...]:
        """Return all orders changed in a narrow time window.

        State filtering is intentionally omitted. Incremental refreshes need to
        see canceled or otherwise ineligible orders so stale cached rows can be
        removed from the production board.
        """
        return self._search_orders(
            location_id=location_id,
            query={
                "filter": {
                    "date_time_filter": {
                        "updated_at": {
                            "start_at": updated_start_at,
                            "end_at": updated_end_at,
                        }
                    }
                },
                "sort": {"sort_field": "UPDATED_AT", "sort_order": "ASC"},
            },
        )

    def search_pickup_orders(
        self,
        *,
        location_id: str,
        created_start_at: str,
        created_end_at: str,
    ) -> tuple[Mapping[str, object], ...]:
        """Backward-compatible alias for the broader service-date search."""
        return self.search_orders_for_service_date(
            location_id=location_id,
            created_start_at=created_start_at,
            created_end_at=created_end_at,
        )


    def list_payments(
        self,
        *,
        location_id: str,
        begin_time: str | None = None,
        end_time: str | None = None,
        updated_at_begin_time: str | None = None,
        updated_at_end_time: str | None = None,
    ) -> tuple[Mapping[str, object], ...]:
        """List payments for customer-history and receipt association.

        Full history builds use the payment ``created_at`` range. Incremental
        history updates use the ``updated_at`` range so a customer profile that
        Square associates asynchronously can be picked up later.
        """
        payments: list[Mapping[str, object]] = []
        cursor: str | None = None
        while True:
            query: dict[str, object] = {
                "location_id": location_id,
                "sort_order": "ASC",
                "limit": 100,
            }
            if updated_at_begin_time or updated_at_end_time:
                if updated_at_begin_time:
                    query["updated_at_begin_time"] = updated_at_begin_time
                if updated_at_end_time:
                    query["updated_at_end_time"] = updated_at_end_time
                query["sort_field"] = "UPDATED_AT"
            else:
                if begin_time:
                    query["begin_time"] = begin_time
                if end_time:
                    query["end_time"] = end_time
            if cursor:
                query["cursor"] = cursor
            response = self._request(
                "GET",
                f"/v2/payments?{urlencode(query)}",
            )
            raw_payments = response.get("payments", [])
            if isinstance(raw_payments, list):
                payments.extend(
                    payment for payment in raw_payments if isinstance(payment, Mapping)
                )
            next_cursor = response.get("cursor")
            cursor = str(next_cursor) if next_cursor else None
            if not cursor:
                break
        return tuple(payments)


    def adjust_slice_inventory(self, change: Mapping[str, object]) -> None:
        delta = int(change["delta"])
        adjustment = {
            "catalog_object_id": change["variation_id"],
            "from_state": "NONE" if delta > 0 else "IN_STOCK",
            "to_state": "IN_STOCK" if delta > 0 else "WASTE",
            "quantity": str(abs(delta)),
            "occurred_at": change["occurred_at"],
        }
        if self.settings.api_version >= "2026-07-15":
            adjustment["from_location_id"] = change["location_id"]
            adjustment["to_location_id"] = change["location_id"]
        else:
            adjustment["location_id"] = change["location_id"]
        self._request("POST", "/v2/inventory/changes/batch-create", {
            "idempotency_key": change["id"],
            "changes": [{"type": "ADJUSTMENT", "adjustment": adjustment}],
        })

    def list_catalog_items_and_categories(self) -> tuple[Mapping[str, object], ...]:
        objects = []
        query = {"types": "ITEM,CATEGORY"}
        while True:
            response = self._request("GET", f"/v2/catalog/list?{urlencode(query)}")
            objects.extend(obj for obj in response.get("objects", []) if isinstance(obj, Mapping))
            cursor = response.get("cursor")
            if not cursor:
                return tuple(objects)
            query["cursor"] = str(cursor)

    def batch_retrieve_catalog_objects(
        self,
        object_ids: Sequence[str],
        *,
        include_related_objects: bool = False,
    ) -> tuple[Mapping[str, object], ...]:
        unique_ids = tuple(dict.fromkeys(value for value in object_ids if value))
        if not unique_ids:
            return ()

        objects: list[Mapping[str, object]] = []
        for offset in range(0, len(unique_ids), 1000):
            chunk = unique_ids[offset : offset + 1000]
            response = self._request(
                "POST",
                "/v2/catalog/batch-retrieve",
                {
                    "object_ids": list(chunk),
                    "include_related_objects": include_related_objects,
                },
            )
            for key in ("objects", "related_objects"):
                raw_objects = response.get(key, [])
                if isinstance(raw_objects, list):
                    objects.extend(
                        value for value in raw_objects if isinstance(value, Mapping)
                    )
        return tuple(objects)


def _decode_json(raw: bytes) -> Mapping[str, object]:
    if not raw:
        return {}
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SquareAPIError("Square returned a response that was not valid JSON.") from exc
    if not isinstance(decoded, Mapping):
        raise SquareAPIError("Square returned an unexpected JSON response.")
    return decoded


def _extract_errors(payload: Mapping[str, object]) -> tuple[Mapping[str, object], ...]:
    raw_errors = payload.get("errors", [])
    if not isinstance(raw_errors, list):
        return ()
    return tuple(error for error in raw_errors if isinstance(error, Mapping))


def _format_square_errors(errors: Sequence[Mapping[str, object]]) -> str:
    messages: list[str] = []
    for error in errors:
        detail = str(error.get("detail", "")).strip()
        code = str(error.get("code", "")).strip()
        category = str(error.get("category", "")).strip()
        if detail:
            messages.append(detail)
        elif code:
            messages.append(code)
        elif category:
            messages.append(category)
    return "; ".join(messages)
