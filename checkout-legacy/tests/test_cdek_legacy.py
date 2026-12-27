from decimal import Decimal
from importlib.metadata import entry_points
from uuid import UUID
import json

import httpx
from pydantic import ValidationError
import pytest


def adapter():
    point, = entry_points(group="onesell.checkout.legacy.shipping.v1", name="cdek")
    assert point.dist.version == "0.1.0.dev4"
    return point.load()()


FORM = {
    "expected_version": None,
    "settings": {
        "origin_city_code": 270, "tariff_code": 136, "shipment_point": "NSK1",
        "cities": [{"code": 44, "name": "Москва"}],
        "packages": {"offer-1": {"weight": 250, "length": 15, "width": 20, "height": 15}},
    },
    "credentials": {"client_id": "fixture-only", "client_secret": "fixture-only"},
}
ID = "50000000-0000-4000-8000-000000000001"
LABEL_ID = "50000000-0000-4000-8000-000000000002"


def test_historical_seller_form_quote_pickup_and_saved_dispatch_envelope():
    bridge = adapter()
    draft = bridge.parse_write(FORM)
    assert bridge.public_settings(draft.settings) == FORM["settings"]
    assert bridge.offer_ids(draft.settings) == ("offer-1",)
    assert "fixture-only" not in repr(draft)
    assert bridge.manifest()["native_version"] == "0.2.1"

    def provider(request):
        assert request.url.host == "api.edu.cdek.ru"
        if request.url.path == "/v2/oauth/token":
            return httpx.Response(200, json={"access_token": "fixture-only"})
        if request.url.path == "/v2/calculator/tariff":
            body = json.loads(request.content)
            assert body["tariff_code"] == 136 and body["to_location"] == {"code": 44}
            return httpx.Response(200, json={"currency":"RUB", "total_sum": 345.5, "period_min": 1, "period_max": 2})
        assert request.url.path == "/v2/deliverypoints"
        return httpx.Response(200, json=[
            {"code": "MSK1", "type": "PVZ", "location":{"city_code":44,"address":"Fixture point"}},
        ])

    client = bridge.make_client(draft.settings, draft.credentials, transport=httpx.MockTransport(provider))
    assert bridge.check(client, draft.settings) == "verified"
    boxes = bridge.packages(draft.settings, {"offer-1": Decimal(2)})
    quote = bridge.quote(client, draft.settings, 44, boxes)
    assert quote.model_dump() == {"fee":"345.50", "currency":"RUB", "min_days":1, "max_days":2,
                                  "points":[{"code":"MSK1", "address":"Fixture point"}]}
    dispatch = bridge.format_dispatch(draft.settings, {"offer-1": Decimal(2)}, {"offer-1": "Fixture item"},
                                      {"name":"Fixture Recipient", "phone":"+70000000000", "address":None},
                                      profile_fingerprint="bound-profile")
    assert dispatch["profile_hash"] == "bound-profile" and dispatch["shipment_point"] == "NSK1"
    assert [box["item_weight"] for box in dispatch["packages"]] == [250, 250]
    with pytest.raises(ValidationError):
        bridge.parse_write({**FORM, "settings":dict(FORM["settings"], tariff_code=137, shipment_point=None)})


def test_historical_status_tracking_and_verified_label_read():
    bridge = adapter()
    draft = bridge.parse_write(FORM)
    calls = []

    def provider(request):
        calls.append((request.method, request.url.path))
        assert request.url.host == "api.edu.cdek.ru"
        if request.url.path == "/v2/oauth/token":
            return httpx.Response(200, json={"access_token": "fixture-only"})
        if request.url.path == "/v2/orders/" + ID:
            return httpx.Response(200, json={"entity": {
                "uuid": ID, "number": "original-dispatch", "cdek_number": "123456789",
                "statuses": [{"code": "CREATED"}],
            }})
        if request.url.path == "/v2/print/barcodes/" + LABEL_ID:
            return httpx.Response(200, json={"entity":{
                "uuid": LABEL_ID, "orders":[{"order_uuid":ID}], "statuses":[{"code":"READY"}],
            }})
        assert request.url.path == "/v2/print/barcodes/" + LABEL_ID + ".pdf"
        return httpx.Response(200, headers={"Content-Type": "application/pdf"}, content=b"%PDF-1.4\n%%EOF")

    client = bridge.make_client(draft.settings, draft.credentials, transport=httpx.MockTransport(provider))
    response = client.fetch_shipment(order_number="original-dispatch", shipment_id=ID)
    observed = bridge.observe_shipment(response, "original-dispatch")
    assert (observed.stage, observed.shipment_id, observed.tracking_number) == ("CREATED", UUID(ID), "123456789")
    assert bridge.can_cancel(observed.stage, observed.shipment_id)
    assert bridge.is_terminal("DELIVERED") and not bridge.stage_advances("DELIVERED", "CREATED")
    assert bridge.stage_advances("PENDING", "CREATED") and not bridge.stage_advances("CREATED", "UNKNOWN")
    with pytest.raises(ValueError, match="shipment_mismatch"):
        bridge.observe_shipment(response, "foreign-dispatch")
    assert client.fetch_label(order_number="original-dispatch", shipment_id=ID, label_id=LABEL_ID).startswith(b"%PDF-")
    assert [method for method, path in calls if path != "/v2/oauth/token"] == ["GET", "GET", "GET", "GET"]


def test_old_pvz_and_authorized_shipment_snapshot_translate_without_a_network_call():
    bridge = adapter()
    draft = bridge.parse_write(FORM)
    point = {"code": "MSK1", "address": "Fixture pickup"}
    assert bridge.pickup_selection({"points":[point]}, draft.settings, "MSK1") == {
        "pickup_point_code": "MSK1", "address": {"display":"Fixture pickup"},
    }
    with pytest.raises(ValueError, match="shipping_pickup_point_invalid"):
        bridge.pickup_selection({"points":[point]}, draft.settings, "unlisted")
    dispatch = bridge.format_dispatch(
        draft.settings, {"offer-1":Decimal(1)}, {"offer-1":"Fixture item"},
        {"name":"Fixture Recipient", "phone":"+70000000000", "address":None}, profile_fingerprint="a"*64,
    )
    old_row = {"provider":"cdek", "method":"carrier", "tariff_code":136, "fee":"345.50", "currency":"RUB",
               "city_code":44, "pickup_point_code":"MSK1"}
    lines = [("offer-1", Decimal(1), Decimal("1250.50"))]
    fingerprint, expense, request = bridge.prepare_order(old_row, dispatch, lines, Decimal("1596.00"))
    assert fingerprint == "a"*64 and expense["total"] == "1596.00"
    assert (request["shipment_point"], request["delivery_point"], request["tariff_code"]) == ("NSK1", "MSK1", 136)
    assert request["packages"][0]["items"][0]["cost"] == "1250.50"
    with pytest.raises(ValueError, match="shipment_snapshot_invalid"):
        bridge.prepare_order(old_row, dispatch, lines, Decimal("1.00"))
    operator = bridge.parse_operator_settings(dict(FORM["settings"], client_id_ref="CDEK_FIXED_ID",
                                                    client_secret_ref="CDEK_FIXED_KEY"))
    assert bridge.public_settings(operator) == FORM["settings"]


def test_saved_shipment_label_policy_before_and_after_read():
    bridge = adapter()
    assert bridge.can_label("CREATED", "shipment-id", "123", cancel_requested=False)
    assert not bridge.can_label("CREATED", "shipment-id", None, cancel_requested=False)
    assert not bridge.can_label("CREATED", None, "123", cancel_requested=False)
    assert not bridge.can_label("CREATED", "shipment-id", "123", cancel_requested=True)
    assert not bridge.can_label("DELIVERED", "shipment-id", "123", cancel_requested=False)


def test_only_completed_carrier_cancellation_is_idempotently_terminal():
    bridge = adapter()
    assert bridge.cancellation_complete("REMOVED")
    assert bridge.cancellation_complete("DELETED")
    assert not any(bridge.cancellation_complete(stage) for stage in (
        "DELIVERED", "CANCEL_PENDING", "CREATED", "UNKNOWN", None,
    ))


def test_historical_shipping_projection_uses_saved_tariff_and_never_projects_private_data():
    bridge = adapter()
    old_pickup = {
        "method": "carrier", "tariff_code": 136, "fee": "0.00", "provider": "cdek",
        "pickup_point_code": "TEST001", "address": {"display": "Test pickup", "secret": "address-note"},
        "dispatch": "private", "city_code": 44,
    }
    assert bridge.project_order_shipping(old_pickup) == {
        "method": "carrier", "fee": "0.00", "provider": "cdek", "pickup_point_code": "TEST001",
        "address": {"display": "Test pickup"},
    }
    for tariff in (137, 139):
        assert bridge.project_order_shipping({**old_pickup, "tariff_code": tariff, "address": None}) == {
            "method": "carrier", "fee": "0.00", "provider": "cdek", "pickup_point_code": None,
            "address": {"display": "Курьерская доставка"},
        }
    assert bridge.project_order_shipping({**old_pickup, "address": None}) is None
    assert bridge.project_order_shipping({**old_pickup, "method": "pickup"}) is None
    assert bridge.project_order_shipping({**old_pickup, "fee": None}) is None
