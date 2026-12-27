"""Old CDEK tariff, dispatch and tracking rules, independent of Core SQL."""
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
import re
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, StrictInt, StringConstraints, model_validator


from .forms import DOOR_TARIFFS


_CANCELED = frozenset({"REMOVED", "DELETED"})
TERMINAL_STAGES = _CANCELED | {"DELIVERED"}
STAGES = TERMINAL_STAGES | {
    "UNKNOWN", "PENDING", "ACCEPTED", "CREATED", "CANCEL_PENDING",
    "RECEIVED_AT_SENDER_WAREHOUSE", "READY_FOR_SHIPMENT_IN_SENDER_CITY",
    "RETURNED_TO_SENDER_CITY_WAREHOUSE", "TAKEN_BY_TRANSPORTER_FROM_SENDER_CITY",
    "SENT_TO_TRANSIT_CITY", "ACCEPTED_IN_TRANSIT_CITY", "ACCEPTED_AT_TRANSIT_WAREHOUSE",
    "RETURNED_TO_TRANSIT_WAREHOUSE", "READY_FOR_SHIPMENT_IN_TRANSIT_CITY",
    "TAKEN_BY_TRANSPORTER_FROM_TRANSIT_CITY", "SENT_TO_RECIPIENT_CITY",
    "ARRIVED_AT_RECIPIENT_CITY", "ACCEPTED_AT_RECIPIENT_CITY_WAREHOUSE", "ACCEPTED_AT_PICK_UP_POINT",
    "TAKEN_BY_COURIER", "RETURNED_TO_RECIPIENT_CITY_WAREHOUSE", "NOT_DELIVERED",
}
_CANCELLABLE = {"CREATED", "ACCEPTED"}
_POINT = r"^[a-zA-Z0-9_-]{1,64}$"
_COURIER_DISPLAY = "Курьерская доставка"


class PickupPoint(BaseModel):
    code: Annotated[str, StringConstraints(pattern=_POINT)]
    address: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]


class CarrierQuote(BaseModel):
    fee: Annotated[str, StringConstraints(pattern=r"^[0-9]{1,10}\.[0-9]{2}$")]
    currency: Literal["RUB"]
    min_days: Annotated[StrictInt, Field(ge=0, le=365)]
    max_days: Annotated[StrictInt, Field(ge=0, le=365)]
    points: list[PickupPoint]

    @model_validator(mode="after")
    def consistent_estimate(self):
        if self.min_days > self.max_days or len({point.code for point in self.points}) != len(self.points):
            raise ValueError("Invalid estimate")
        return self


@dataclass(frozen=True)
class ShipmentObservation:
    stage: str
    shipment_id: UUID | None
    tracking_number: str | None


def quote_snapshot(result, settings):
    quote = CarrierQuote.model_validate(result)
    if bool(quote.points) == (settings.delivery_mode == "door"):
        raise ValueError("shipping_provider_unavailable")
    return quote


def packages(settings, quantities):
    if (not quantities or any(type(qty) not in (int, Decimal) or not 1 <= qty <= 100
                              or qty != int(qty) or offer not in settings.packages
                              for offer, qty in quantities.items())
            or sum(quantities.values()) > 100):
        raise ValueError("shipping_packages_unavailable")
    return [settings.packages[offer].model_dump()
            for offer, qty in sorted(quantities.items()) for _ in range(int(qty))]


def format_dispatch(settings, quantities, names, recipient, *, profile_fingerprint):
    """Build the old private dispatch envelope without database or crypto access."""
    parcels = packages(settings, quantities)
    name, phone, address = (recipient.get(key) for key in ("name", "phone", "address"))
    if not isinstance(phone, str) or not re.fullmatch(r"\+[1-9][0-9]{7,14}", phone):
        raise ValueError("invalid_dispatch")
    if settings.delivery_mode == "door":
        address = _name(address)
    elif address is not None:
        raise ValueError("invalid_dispatch")
    offer_ids = [offer for offer, qty in sorted(quantities.items()) for _ in range(int(qty))]
    for offer, box in zip(offer_ids, parcels, strict=True):
        if offer not in names or len(offer) > 64:
            raise ValueError("invalid_dispatch")
        box.update(offer_id=offer, name=_name(names[offer]), item_weight=box["weight"])
    return {
        "recipient_name": _name(name), "recipient_phone": phone, "destination_address": address,
        "origin_city_code": settings.origin_city_code, "shipment_point": settings.shipment_point,
        "origin_address": settings.origin_address, "profile_hash": profile_fingerprint, "packages": parcels,
    }


def _name(value):
    if not isinstance(value, str) or not value.isprintable() or not 1 <= len(value.strip()) <= 255:
        raise ValueError("invalid_dispatch")
    return value.strip()


def is_terminal(stage):
    return isinstance(stage, str) and stage in TERMINAL_STAGES


def stage_advances(current, observed):
    if not isinstance(observed, str) or observed not in STAGES:
        raise ValueError("shipment_status_invalid")
    return observed != "UNKNOWN" and not is_terminal(current) and (
        current in ("UNKNOWN", "PENDING") or observed != "PENDING"
    )


def cancellation_complete(stage):
    return isinstance(stage, str) and stage in _CANCELED


def can_cancel(stage, shipment_id):
    return isinstance(stage, str) and stage in _CANCELLABLE and bool(shipment_id)


def can_label(stage, shipment_id, tracking_number, *, cancel_requested):
    return bool(shipment_id and tracking_number and not cancel_requested and not is_terminal(stage))


def observe_shipment(result, sender_ref):
    if not isinstance(result, dict) or result.get("order_number") != sender_ref:
        raise ValueError("shipment_mismatch")
    stage, tracking, identity = (result.get(key) for key in ("status", "cdek_number", "shipment_id"))
    if not isinstance(stage, str) or stage not in STAGES:
        raise ValueError("shipment_status_invalid")
    if tracking is not None and (not isinstance(tracking, str) or not re.fullmatch(r"[0-9]{1,32}", tracking)):
        raise ValueError("shipment_mismatch")
    if identity is None:
        if stage != "UNKNOWN" or tracking is not None:
            raise ValueError("shipment_mismatch")
        parsed = None
    else:
        if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", identity):
            raise ValueError("shipment_mismatch")
        parsed = UUID(identity)
        if not parsed.int:
            raise ValueError("shipment_mismatch")
    return ShipmentObservation(stage, parsed, tracking)


def pickup_selection(estimate, settings, pickup_point):
    if settings.delivery_mode == "door":
        if pickup_point is not None:
            raise ValueError("shipping_pickup_point_unexpected")
        return {"address": {"display": _COURIER_DISPLAY}}
    point = next((point for point in estimate["points"] if point["code"] == pickup_point), None)
    if point is None:
        raise ValueError("shipping_pickup_point_invalid")
    return {"pickup_point_code": point["code"], "address": {"display": point["address"]}}


def project_order_shipping(snapshot):
    """Project the historical seller view from the stored carrier snapshot."""
    if not isinstance(snapshot, dict) or snapshot.get("method") != "carrier":
        return None
    projection = {key: snapshot.get(key) for key in ("method", "fee", "provider", "pickup_point_code")}
    address = snapshot.get("address")
    display = address.get("display") if isinstance(address, dict) else None
    if snapshot.get("tariff_code") in DOOR_TARIFFS:
        projection["pickup_point_code"] = None
        display = _COURIER_DISPLAY
    if not display or projection["fee"] is None or projection["provider"] is None:
        return None
    return {**projection, "address": {"display": display}}


def _require(condition):
    if not condition:
        raise ValueError("shipment_snapshot_invalid")


def _positive(value):
    _require(type(value) is int and 0 < value <= 2_147_483_647)
    return value


def _point(value):
    _require(isinstance(value, str) and re.fullmatch(_POINT, value))
    return value


def prepare_order(shipping, dispatch, order_lines, order_total):
    """Translate the verified historical order snapshot to native request data.

    The caller must lock the old order and ledger, open its private dispatch
    envelope, and supply product lines from the same authorized tenant.
    """
    _require(isinstance(shipping, dict) and shipping.get("provider") == "cdek"
             and shipping.get("method") == "carrier" and shipping.get("currency") == "RUB")
    if not isinstance(dispatch, dict):
        raise ValueError("shipment_snapshot_missing")
    fingerprint, phone = dispatch.get("profile_hash"), dispatch.get("recipient_phone")
    _require(isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", fingerprint))
    _require(isinstance(phone, str) and re.fullmatch(r"\+[1-9][0-9]{7,14}", phone))
    fee, tariff = shipping.get("fee"), shipping.get("tariff_code")
    _require(isinstance(fee, str) and re.fullmatch(r"[0-9]{1,10}\.[0-9]{2}", fee))
    _require(type(tariff) is int and tariff in {136, 137, 138, 139})
    expense = {
        "tariff_code": tariff, "origin_city_code": _positive(dispatch.get("origin_city_code")),
        "destination_city_code": _positive(shipping.get("city_code")),
    }
    request = {**expense, "recipient_name": _name(dispatch.get("recipient_name")), "recipient_phone": phone}
    if tariff in {136, 137}:
        request["shipment_point"] = _point(dispatch.get("shipment_point"))
    else:
        request["origin_address"] = _name(dispatch.get("origin_address"))
    if tariff in {136, 138}:
        request["delivery_point"] = _point(shipping.get("pickup_point_code"))
    else:
        _require(not shipping.get("pickup_point_code"))
        request["destination_address"] = _name(dispatch.get("destination_address"))

    prices = {}
    expected = Counter()
    for offer, qty, price in order_lines:
        _require(type(qty) in (int, Decimal) and 0 < qty <= 100 and qty == int(qty)
                 and isinstance(price, Decimal) and price.is_finite() and price > 0)
        _require(prices.setdefault(offer, price) == price)
        expected[offer] += int(qty)
    parcels = dispatch.get("packages")
    _require(isinstance(parcels, list) and 1 <= len(parcels) <= 100)
    _require(isinstance(order_total, Decimal) and order_total.is_finite())
    request["packages"] = []
    expense.update(fee=fee, currency="RUB", total=f"{order_total:.2f}", packages=[])
    total = Decimal(fee)
    for parcel in parcels:
        _require(isinstance(parcel, dict))
        offer = _name(parcel.get("offer_id"))
        _require(len(offer) <= 64 and expected[offer] > 0)
        expected[offer] -= 1
        total += prices[offer]
        dimensions = {k: _positive(parcel.get(k)) for k in ("length", "width", "height", "weight")}
        grams = _positive(parcel.get("item_weight"))
        _require(grams <= dimensions["weight"])
        cost = f"{prices[offer]:.2f}"
        expense["packages"].append({**dimensions, "item_weight": grams, "cost": cost})
        ware_key = offer if len(offer) <= 50 else "id_" + sha256(offer.encode()).hexdigest()[:46]
        request["packages"].append({
            **dimensions, "items":[{
                "ware_key": ware_key, "name": _name(parcel.get("name")),
                "weight": grams, "amount": 1, "cost": cost,
            }],
        })
    _require(not any(expected.values()) and total == order_total)
    return fingerprint, expense, request
