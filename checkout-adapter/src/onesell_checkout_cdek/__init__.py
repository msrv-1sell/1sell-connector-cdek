"""Checkout adapter for the fixed CDEK sandbox, using the existing native client."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
import json
import re
from uuid import UUID

from onesell_connector_cdek._base import CdekError
from onesell_connector_cdek.client import CdekClient


_DESCRIPTOR = {
    "contract": "checkout-adapter/v1", "kind": "shipping", "adapter_id": "cdek",
    "adapter_version": "0.3.0.dev4", "title": "CDEK", "mode": "test",
    "capabilities": ["shipping.quote", "shipping.create", "shipping.lookup", "shipping.parcels",
                     "shipping.eta", "shipping.split", "shipping.tracking", "shipping.cancel-async", "shipping.label-async"],
    "countries": ["RU"], "currencies": ["RUB"],
    "methods": [{"id": "pickup-point", "title": "Pickup point", "delivery_mode": "pickup_point"},
                {"id": "door", "title": "Door", "delivery_mode": "door"}],
    "fields": [
        {"id": "origin-city", "title": "Origin city code", "type": "integer", "required": True},
        {"id": "origin-locality", "title": "Origin locality", "type": "text", "required": True},
        {"id": "origin-mode", "title": "Origin type", "type": "select", "required": True,
         "values": ["point", "door"]},
        {"id": "origin-location", "title": "Origin address or pickup code", "type": "text", "required": True},
        {"id": "destination-cities", "title": "Locality-to-city-code map (JSON)", "type": "text", "required": True},
        {"id": "volume-divisor", "title": "Volumetric divisor (cubic centimeters per kilogram)",
         "type": "integer", "required": True},
        {"id": "client-id", "title": "Sandbox client ID", "type": "secret", "required": True},
        {"id": "client-secret", "title": "Sandbox client secret", "type": "secret", "required": True},
    ],
}
_TARIFFS = {("point", "pickup-point"): 136, ("point", "door"): 137,
            ("door", "pickup-point"): 138, ("door", "door"): 139}
_STATUSES = {
    "PENDING": "pending", "ACCEPTED": "created", "CREATED": "created",
    "RECEIVED_AT_SHIPMENT_WAREHOUSE": "in_transit", "SENT_TO_TRANSIT_CITY": "in_transit",
    "ACCEPTED_AT_TRANSIT_WAREHOUSE": "in_transit", "SENT_TO_RECIPIENT_CITY": "in_transit",
    "ACCEPTED_AT_RECIPIENT_CITY_WAREHOUSE": "in_transit", "ACCEPTED_AT_PICK_UP_POINT": "in_transit",
    "TAKEN_BY_COURIER": "in_transit", "DELIVERED": "delivered", "NOT_DELIVERED": "failed",
    "INVALID": "failed", "REMOVED": "cancelled", "DELETED": "cancelled", "CANCELED": "cancelled",
}
_REFERENCE = re.compile(r"[A-Za-z0-9_-]{1,50}")
_QUOTE = re.compile(r"c2:([0-9]{10}):([a-f0-9]{64})")


def _positive(value):
    return type(value) is int and 0 < value <= 2_147_483_647


def _text(value):
    return isinstance(value, str) and 1 <= len(value.strip()) <= 255 and value.isprintable()


def _locality(value):
    if not _text(value):
        raise ValueError("shipping_locality_invalid")
    return " ".join(value.split()).casefold()


def _cities(document):
    def pairs_to_cities(entries):
        result = {}
        for label, code in entries:
            name = _locality(label)
            if name in result or not _positive(code):
                raise ValueError("shipping_profile_invalid")
            result[name] = code
        return result

    if not isinstance(document, str) or not 1 <= len(document) <= 512:
        raise ValueError("shipping_profile_invalid")
    try:
        values = json.loads(document, object_pairs_hook=pairs_to_cities)
    except (ValueError, RecursionError):
        raise ValueError("shipping_profile_invalid") from None
    if not isinstance(values, dict) or not values:
        raise ValueError("shipping_profile_invalid")
    return values


def _result(value, parcel_ids=()):
    status = _STATUSES.get(value["status"], "unknown")
    if status in {"created", "in_transit", "delivered"} and not value["shipment_id"]:
        status = "unknown"
    return {"status": status, "external_id": value["shipment_id"], "tracking_number": value["cdek_number"],
            "parcel_ids": list(parcel_ids)}


def _unknown():
    return {"status": "unknown", "external_id": None}


def _quote_digest(context, dispatch, method, deadline):
    key = context["secrets"]["client-secret"].encode("utf-8")
    binding = [context["tenant_id"], context["profile_id"], context["profile_version"], method, deadline, dispatch]
    data = json.dumps(binding, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    return hmac.new(key, b"cdek-checkout-quote-v2\0" + data, sha256).hexdigest()


def _reference(request):
    sender = request.get("sender_ref", request.get("shipment_operation_id", request.get("operation_id")))
    if not isinstance(sender, str) or not _REFERENCE.fullmatch(sender):
        raise ValueError("shipment_identifier_invalid")
    return {"order_number": sender, "shipment_id": request.get("external_id")}


def _packages(dispatch, divisor):
    parcels = dispatch.get("parcels")
    if not isinstance(parcels, list) or not 1 <= len(parcels) <= 100:
        raise ValueError("shipping_parcels_invalid")
    packages, masses = {}, []
    for parcel in parcels:
        if not isinstance(parcel, dict):
            raise ValueError("shipping_parcels_invalid")
        identity, sizes, gross = (parcel.get(k) for k in ("parcel_id", "outer_mm", "gross_g"))
        if (not isinstance(identity, str) or not _REFERENCE.fullmatch(identity) or identity in packages
                or not isinstance(sizes, dict) or set(sizes) != {"length", "width", "height"}
                or not all(_positive(value) for value in sizes.values()) or not _positive(gross)):
            raise ValueError("shipping_parcels_invalid")
        rounded_cm = {key: (value + 9) // 10 for key, value in sizes.items()}
        volume_g = (rounded_cm["length"] * rounded_cm["width"] * rounded_cm["height"] * 1000 + divisor - 1) // divisor
        packages[identity] = {**rounded_cm, "weight": gross}
        masses.append({"parcel_id": identity, "gross_g": gross, "volumetric_g": volume_g,
                       "chargeable_g": max(gross, volume_g)})
    return packages, masses


def _shipment_packages(dispatch, sizes, selection, items):
    if (not isinstance(selection, list) or not selection or not all(isinstance(item, str) for item in selection)
            or len(set(selection)) != len(selection) or not set(selection) <= sizes.keys()
            or not isinstance(items, dict)):
        raise ValueError("shipping_items_snapshot_required")
    boxes = []
    for parcel in dispatch["parcels"]:
        if parcel["parcel_id"] not in selection:
            continue
        lines = []
        contents = parcel.get("contents")
        if not isinstance(contents, list) or not contents:
            raise ValueError("shipping_items_snapshot_required")
        for line in contents:
            identity = line.get("line_id") if isinstance(line, dict) else None
            if not isinstance(identity, str) or identity not in items or not isinstance(items[identity], dict):
                raise ValueError("shipping_items_snapshot_required")
            product = items[identity]
            lines.append({"ware_key": identity, "name": product.get("title"), "cost": product.get("unit_price"),
                          "weight": product.get("weight_g"), "amount": line.get("quantity")})
        boxes.append({**sizes[parcel["parcel_id"]], "items": lines})
    return boxes


class CdekCheckout:
    def __init__(self, *, transport=None):
        self._transport = transport

    def manifest(self):
        return deepcopy(_DESCRIPTOR)

    def _client(self, context):
        settings, secrets = context.get("settings", {}), context.get("secrets", {})
        origin, mode, location, divisor = (settings.get(k) for k in ("origin-city", "origin-mode", "origin-location", "volume-divisor"))
        if (context.get("country") != "RU" or context.get("currency") != "RUB"
                or not _positive(origin) or not _positive(divisor) or mode not in ("point", "door")
                or not _text(location) or (mode == "point" and not _REFERENCE.fullmatch(location))):
            raise ValueError("shipping_profile_invalid")
        _locality(settings.get("origin-locality"))
        _cities(settings.get("destination-cities"))
        client = CdekClient(secrets.get("client-id"), secrets.get("client-secret"), transport=self._transport)
        return client, origin, mode, location, divisor

    def check(self, context):
        try:
            client, *_ = self._client(context)
        except (ValueError, TypeError):
            return "rejected"
        try:
            with client._session():
                return "verified"
        except CdekError as error:
            return "rejected" if str(error) == "cdek_auth_error" else "unavailable"

    @staticmethod
    def _route(context, request, mode):
        dispatch, method = request.get("dispatch"), request.get("method_id")
        if not isinstance(dispatch, dict) or not isinstance(method, str) or (mode, method) not in _TARIFFS:
            raise ValueError("shipping_route_invalid")
        origin, destination = dispatch.get("origin"), dispatch.get("destination")
        settings = context["settings"]
        if (not isinstance(origin, dict) or not isinstance(destination, dict)
                or _locality(origin.get("locality")) != _locality(settings.get("origin-locality"))):
            raise ValueError("shipping_route_invalid")
        code = _cities(settings["destination-cities"]).get(_locality(destination.get("locality")))
        if code is None or method == "door" and not _text(destination.get("address")):
            raise ValueError("shipping_route_invalid")
        return dispatch, method, code, _TARIFFS[mode, method]

    def quote_shipping(self, context, request):
        client, origin, mode, _, divisor = self._client(context)
        dispatch, method, city, tariff = self._route(context, request, mode)
        if request.get("currency") != "RUB":
            raise ValueError("shipping_currency_invalid")
        packages, masses = _packages(dispatch, divisor)
        try:
            quote = client.quote(origin_city_code=origin, destination_city_code=city, tariff_code=tariff,
                                 packages=list(packages.values()))
        except CdekError:
            raise ValueError("shipping_quote_unavailable") from None
        if len(quote["points"]) > 100:
            raise ValueError("shipping_pickup_directory_required")
        expires = datetime.now(timezone.utc) + timedelta(minutes=5)
        deadline = int(expires.timestamp())
        digest = _quote_digest(context, dispatch, method, deadline)
        return {"quote_ref": f"c2:{deadline}:{digest}", "amount": quote["fee"], "currency": "RUB",
                "expires_at": expires.isoformat(timespec="microseconds").replace("+00:00", "Z"),
                "eta": {"min_days": quote["min_days"], "max_days": quote["max_days"]}, "masses": masses,
                "points": [{"id": p["code"], "label": p["address"][:128], "address": p["address"]} for p in quote["points"]]}

    def create_shipment(self, context, request):
        terms = _reference(request)
        if terms["shipment_id"] is not None:
            return self.lookup_shipment(context, request)
        client, origin, mode, location, divisor = self._client(context)
        dispatch, method, city, tariff = self._route(context, request, mode)
        token = request.get("quote_ref")
        match = _QUOTE.fullmatch(token) if isinstance(token, str) else None
        if not match or not hmac.compare_digest(_quote_digest(context, dispatch, method, int(match[1])), match[2]):
            raise ValueError("shipping_quote_invalid")
        # Core checks quote expiry before accepting the order. The immutable accepted quote
        # can still be dispatched later for its paid order and original profile.
        sizes, _ = _packages(dispatch, divisor)
        parcel_ids = request.get("parcel_ids")
        boxes = _shipment_packages(dispatch, sizes, parcel_ids, request.get("items"))
        recipient = request.get("recipient")
        if not isinstance(recipient, dict):
            raise ValueError("shipping_recipient_invalid")
        if method == "door" and recipient.get("address") != dispatch["destination"]["address"]:
            raise ValueError("shipping_recipient_invalid")
        try:
            value = client.create_shipment(
                order_number=terms["order_number"], tariff_code=tariff, origin_city_code=origin,
                destination_city_code=city, recipient_name=recipient.get("name"),
                recipient_phone=recipient.get("phone"), packages=boxes,
                shipment_point=location if mode == "point" else None,
                origin_address=location if mode == "door" else None,
                delivery_point=request.get("pickup_point_id") if method == "pickup-point" else None,
                destination_address=recipient.get("address") if method == "door" else None,
            )
        except CdekError:
            return _unknown()
        return _result(value, parcel_ids)

    def lookup_shipment(self, context, request):
        client, *_ = self._client(context)
        try:
            return _result(client.fetch_shipment(**_reference(request)), request.get("parcel_ids", ()))
        except CdekError:
            return _unknown()

    def cancel_shipment(self, context, request):
        """Legacy or reserved cancellation. An unclaimed repeat reads the existing shipment."""
        if request.get("first_cancel") is not True:
            return self.lookup_shipment(context, request)
        terms = _reference(request)
        if not terms["shipment_id"]:
            return _unknown()
        client, *_ = self._client(context)
        try:
            return _result(client.cancel_shipment(**terms), request.get("parcel_ids", ()))
        except CdekError:
            return _unknown()

    def request_label(self, context, request):
        """Start the asynchronous label job after the caller reserves the write."""
        terms = _reference(request)
        if not terms["shipment_id"] or request.get("first_label") is not True:
            raise ValueError("shipping_label_claim_required")
        client, *_ = self._client(context)
        return {"status": "pending", "label_id": client.request_label(**terms)}

    @staticmethod
    def _action(request):
        action = request["action"]
        identity, shipment = (str(UUID(request[key])) for key in ("operation_id", "shipment_operation_id"))
        if action not in {"cancel", "label"} or request["operation_id"] != identity or request["shipment_operation_id"] != shipment:
            raise ValueError("shipping_action_invalid")
        external = str(UUID(request["external_id"]))
        if external != request["external_id"]:
            raise ValueError("shipping_action_invalid")
        return identity, action, {"order_number": shipment, "shipment_id": external}

    @staticmethod
    def _cancel_state(order):
        if order["status"] in {"REMOVED", "DELETED", "CANCELED"}:
            return "succeeded"
        if order["status"] == "CANCEL_PENDING":
            return "pending"
        return "unknown"

    def start_shipment_action(self, context, request):
        identity, action, terms = self._action(request)
        if request.get("action_ref") is not None:
            raise ValueError("shipping_action_invalid")
        result = {"operation_id": identity, "status": "unknown"}
        client, *_ = self._client(context)
        try:
            if action == "label":
                label = client.request_label(**terms)
                return {**result, "status": "pending", "action_ref": label}
            return {**result, "status": self._cancel_state(client.cancel_shipment(**terms))}
        except CdekError as error:
            if str(error) == "cdek_not_cancellable":
                return {**result, "status": "failed"}
            return result

    def lookup_shipment_action(self, context, request):
        identity, action, terms = self._action(request)
        label = request.get("action_ref")
        result = {"operation_id": identity, "status": "unknown"}
        client, *_ = self._client(context)
        try:
            if action == "cancel":
                if label is not None:
                    raise ValueError("shipping_action_invalid")
                return {**result, "status": self._cancel_state(client.fetch_shipment(**terms))}
            if label is None:
                return result
            data = client.fetch_label(**terms, label_id=label)
            return {**result, "status": "pending" if data is None else "succeeded", "action_ref": label}
        except CdekError:
            return result

    def label(self, context, request):
        """This read-only call requires the carrier's persisted print job ID."""
        terms = _reference(request)
        label_id = request.get("action_ref", request.get("label_id"))
        if not terms["shipment_id"] or not isinstance(label_id, str):
            raise ValueError("shipping_label_unavailable")
        client, *_ = self._client(context)
        data = client.fetch_label(**terms, label_id=label_id)
        if data is None:
            return {"status": "pending", "label_id": label_id}
        return {"status": "ready", "content_type": "application/pdf", "content": data}


def factory():
    return CdekCheckout()
