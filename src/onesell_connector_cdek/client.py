"""Prepaid shipments for the CDEK sandbox. Durable dispatch decisions belong to Core."""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx

from ._base import (
    _FIELDS,
    _INVALID,
    _MODES,
    CdekError,
    QuoteClient,
    _json,
    _positive,
    _validate_packages,
)


def _identifier(value: object, code: str = "cdek_invalid_identifier") -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", value):
        raise CdekError(code)
    return value


def _uuid(value: object) -> str:
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", value)
        or not UUID(value).int
    ):
        raise CdekError("cdek_invalid_identifier")
    return value


def _text(value: object, size: int) -> str:
    if not isinstance(value, str) or not value.isprintable() or not 1 <= len(value.strip()) <= size:
        raise CdekError("cdek_invalid_shipment")
    return value.strip()


def _route(
    city: int, point: str | None, address: str | None, warehouse: bool, origin: bool
) -> dict:
    if not _positive(city):
        raise CdekError("cdek_invalid_city")
    if warehouse and address is None:
        return {"shipment_point" if origin else "delivery_point": _identifier(point)}
    if not warehouse and point is None:
        return {
            "from_location" if origin else "to_location": {
                "code": city,
                "address": _text(address, 255),
            }
        }
    raise CdekError("cdek_invalid_shipment")


def _contents(packages: list[dict]) -> list[dict]:
    error = "cdek_invalid_packages"
    if not isinstance(packages, list) or not 1 <= len(packages) <= 100:
        raise CdekError(error)
    parcels = []
    for index, package in enumerate(packages, 1):
        if not isinstance(package, dict) or set(package) != _FIELDS | {"items"}:
            raise CdekError(error)
        (dimensions,) = _validate_packages([{k: package[k] for k in _FIELDS}])
        items = package["items"]
        if not isinstance(items, list) or not 1 <= len(items) <= 100:
            raise CdekError(error)
        contents = []
        weight = 0
        for item in items:
            if (
                not isinstance(item, dict)
                or set(item) != {"ware_key", "name", "cost", "amount", "weight"}
                or not _positive(item["amount"])
                or not _positive(item["weight"])
                or not isinstance(item["cost"], str)
                or not re.fullmatch(r"[0-9]{1,10}\.[0-9]{2}", item["cost"])
                or Decimal(item["cost"]) <= 0
            ):
                raise CdekError(error)
            weight += item["amount"] * item["weight"]
            if weight > package["weight"]:
                raise CdekError(error)
            contents.append(
                {
                    "name": _text(item["name"], 255),
                    "ware_key": _text(item["ware_key"], 50),
                    "payment": {"value": 0},
                    "amount": item["amount"],
                    "weight": item["weight"],
                    "cost": float(item["cost"]),
                }
            )
        parcels.append({**dimensions, "number": str(index), "items": contents})
    return parcels


def _entity(data: Any) -> dict:
    if not isinstance(data, dict):
        raise CdekError(_INVALID)
    requests = data.get("requests", [])
    if not isinstance(requests, list):
        raise CdekError(_INVALID)
    for record in requests:
        if not isinstance(record, dict):
            raise CdekError(_INVALID)
        if record.get("state") == "INVALID" or record.get("errors"):
            raise CdekError("cdek_request_rejected")
    entity = data.get("entity")
    if not isinstance(entity, dict):
        raise CdekError(_INVALID)
    return entity


def _status(history: Any) -> str:
    if not isinstance(history, list) or not history:
        raise CdekError(_INVALID)
    latest = None
    status = ""
    for entry in history:
        if not isinstance(entry, dict):
            raise CdekError(_INVALID)
        code = entry.get("code")
        if not isinstance(code, str) or not re.fullmatch(r"[A-Z][A-Z_]{1,79}", code):
            raise CdekError(_INVALID)
        if len(history) == 1:
            return code
        raw_date = entry.get("date_time")
        if not isinstance(raw_date, str):
            raise CdekError(_INVALID)
        try:
            when = datetime.fromisoformat(raw_date)
        except ValueError:
            raise CdekError(_INVALID) from None
        if not when.tzinfo:
            raise CdekError(_INVALID)
        if latest is None or when >= latest:
            latest, status = when, code
    return status


def _snapshot(
    number: str,
    shipment_id: str | None = None,
    status: str = "UNKNOWN",
    tracking: str | None = None,
) -> dict:
    return {
        "order_number": number,
        "shipment_id": shipment_id,
        "cdek_number": tracking,
        "status": status,
    }


def _lookup(client: httpx.Client, number: str, shipment_id: str | None) -> dict:
    if shipment_id is None:
        data = _json(client, "GET", "orders", params={"im_number": number})
    else:
        data = _json(client, "GET", f"orders/{shipment_id}")
    if data is None:
        return _snapshot(number, shipment_id)
    entity = _entity(data)
    actual = _uuid(entity.get("uuid"))
    if (
        entity.get("number") != number
        or (shipment_id is not None and actual != shipment_id)
        or entity.get("is_return", False) is not False
    ):
        raise CdekError("cdek_shipment_mismatch")
    tracking = entity.get("cdek_number")
    if tracking is not None and (
        not isinstance(tracking, str) or not re.fullmatch(r"[0-9]{1,32}", tracking)
    ):
        raise CdekError(_INVALID)
    status = _status(entity["statuses"]) if entity.get("statuses") else "PENDING"
    return _snapshot(number, actual, status, tracking)


def _linked(client: httpx.Client, order_number: str, shipment_id: str) -> dict:
    result = _lookup(client, _identifier(order_number), _uuid(shipment_id))
    if result["status"] in {"UNKNOWN", "PENDING", "INVALID"}:
        raise CdekError("cdek_shipment_unverified")
    return result


class CdekClient(QuoteClient):
    """Use one client per profile. Never use a fresh client to redispatch a reserved order."""

    def create_shipment(
        self,
        *,
        order_number: str,
        tariff_code: int,
        origin_city_code: int,
        destination_city_code: int,
        recipient_name: str,
        recipient_phone: str,
        packages: list[dict],
        shipment_point: str | None = None,
        origin_address: str | None = None,
        delivery_point: str | None = None,
        destination_address: str | None = None,
    ) -> dict:
        _identifier(order_number)
        if not _positive(tariff_code) or tariff_code not in _MODES:
            raise CdekError("cdek_invalid_tariff")
        if not isinstance(recipient_phone, str) or not re.fullmatch(
            r"\+[1-9][0-9]{7,14}", recipient_phone
        ):
            raise CdekError("cdek_invalid_shipment")
        body = {
            "number": order_number,
            "type": 1,
            "tariff_code": tariff_code,
            "recipient": {
                "name": _text(recipient_name, 255),
                "phones": [{"number": recipient_phone}],
            },
            **_route(
                origin_city_code, shipment_point, origin_address, tariff_code in (136, 137), True
            ),
            **_route(
                destination_city_code,
                delivery_point,
                destination_address,
                tariff_code in (136, 138),
                False,
            ),
            "packages": _contents(packages),
        }
        with self._session() as client:
            # This guard covers concurrent calls on this instance. Cross-process safety
            # requires a durable, atomic claim before the caller enters this method.
            with self._lock:
                first = order_number not in self._submitted
                self._submitted.add(order_number)
            if not first:
                return _lookup(client, order_number, None)
            try:
                result = _json(client, "POST", "orders", json=body)
            except CdekError as exc:
                if str(exc) not in {"cdek_http_error", "cdek_transport_error", _INVALID}:
                    raise
                return _lookup(client, order_number, None)
            entity = _entity(result)
            if entity.get("number", order_number) != order_number:
                raise CdekError("cdek_shipment_mismatch")
            return _snapshot(order_number, _uuid(entity.get("uuid")), "PENDING")

    def fetch_shipment(self, *, order_number: str, shipment_id: str | None = None) -> dict:
        _identifier(order_number)
        if shipment_id is not None:
            _uuid(shipment_id)
        with self._session() as client:
            return _lookup(client, order_number, shipment_id)

    def cancel_shipment(self, *, order_number: str, shipment_id: str) -> dict:
        _identifier(order_number)
        _uuid(shipment_id)
        with self._session() as client:
            result = _linked(client, order_number, shipment_id)
            if result["status"] in {"REMOVED", "DELETED"}:
                return result
            if result["status"] not in {"CREATED", "ACCEPTED"}:
                raise CdekError("cdek_not_cancellable")
            with self._lock:
                first = shipment_id not in self._cancelling
                self._cancelling.add(shipment_id)
            if first:
                try:
                    data = _json(client, "DELETE", f"orders/{shipment_id}")
                except CdekError as exc:
                    if str(exc) not in {"cdek_http_error", "cdek_transport_error", _INVALID}:
                        raise
                    return _lookup(client, order_number, shipment_id)
                if _entity(data).get("uuid") != shipment_id:
                    raise CdekError("cdek_shipment_mismatch")
            return {**result, "status": "CANCEL_PENDING"}

    def request_label(self, *, order_number: str, shipment_id: str) -> str:
        _identifier(order_number)
        _uuid(shipment_id)
        with self._session() as client:
            result = _linked(client, order_number, shipment_id)
            if result["status"] in {"REMOVED", "DELETED"} or not result["cdek_number"]:
                raise CdekError("cdek_label_unavailable")
            data = _json(
                client,
                "POST",
                "print/barcodes",
                json={
                    "orders": [{"order_uuid": shipment_id}],
                    "copy_count": 1,
                    "format": "A4",
                },
            )
            return _uuid(_entity(data).get("uuid"))

    def fetch_label(self, *, order_number: str, shipment_id: str, label_id: str) -> bytes | None:
        _identifier(order_number)
        _uuid(shipment_id)
        _uuid(label_id)
        with self._session() as client:
            result = _linked(client, order_number, shipment_id)
            if result["status"] in {"REMOVED", "DELETED"} or not result["cdek_number"]:
                raise CdekError("cdek_label_unavailable")
            path = f"print/barcodes/{label_id}"
            entity = _entity(_json(client, "GET", path))
            orders = entity.get("orders")
            if (
                entity.get("uuid") != label_id
                or not isinstance(orders, list)
                or len(orders) != 1
                or not isinstance(orders[0], dict)
                or orders[0].get("order_uuid") != shipment_id
            ):
                raise CdekError("cdek_label_mismatch")
            status = _status(entity.get("statuses"))
            if status in {"ACCEPTED", "PROCESSING"}:
                return None
            if status != "READY":
                raise CdekError("cdek_label_unavailable")
            # Never follow the provider-supplied URL.
            return _json(client, "GET", path + ".pdf")
