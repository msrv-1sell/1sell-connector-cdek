from copy import deepcopy
import json

import httpx
import pytest

from onesell_checkout_cdek import CdekCheckout


PROFILE = {
    "tenant_id": "alpha", "profile_id": "profile-1", "profile_version": "profile-version-1",
    "country": "RU", "currency": "RUB",
    "settings": {"origin-city": 270, "origin-mode": "point", "origin-locality": "Novosibirsk",
                 "origin-location": "NSK1", "destination-cities": '{"Moscow":44}', "volume-divisor": 5000},
    "secrets": {"client-id": "sandbox", "client-secret": "test_only"},
}
DISPATCH = {
    "origin": {"warehouse_id": "main", "locality": "Novosibirsk"},
    "destination": {"locality": "Moscow", "address": None},
    "parcels": [
        {"parcel_id": "parcel-1", "outer_mm": {"length": 300, "width": 250, "height": 180}, "gross_g": 1300,
         "contents": [{"line_id": "item-1", "quantity": 1}, {"line_id": "item-2", "quantity": 1}]},
        {"parcel_id": "parcel-2", "outer_mm": {"length": 300, "width": 250, "height": 180}, "gross_g": 650,
         "contents": [{"line_id": "item-1", "quantity": 1}]},
    ],
}
ITEMS = {
    "item-1": {"title": "Synthetic item", "unit_price": "9.00", "weight_g": 400},
    "item-2": {"title": "Synthetic item B", "unit_price": "8.00", "weight_g": 650},
}
SHIPMENT_ID = "50000000-0000-4000-8000-000000000001"
LABEL_ID = "50000000-0000-4000-8000-000000000002"


def test_quote_is_bound_to_profile_and_package_contents_before_external_write():
    calls = []

    def provider(request):
        calls.append((request.method, request.url.path))
        assert request.url.host == "api.edu.cdek.ru"
        if request.url.path == "/v2/oauth/token":
            return httpx.Response(200, json={"access_token": "fixture-only"})
        if request.url.path == "/v2/calculator/tariff":
            body = json.loads(request.content)
            assert body["tariff_code"] == 136 and body["to_location"] == {"code": 44}
            assert body["packages"][1] == {"weight": 650, "length": 30, "width": 25, "height": 18}
            return httpx.Response(200, json={"currency": "RUB", "total_sum": 345.5, "period_min": 1, "period_max": 2})
        if request.url.path == "/v2/deliverypoints":
            return httpx.Response(200, json=[
                {"code": "MSK1", "type": "PVZ", "location": {"city_code": 44, "address": "Fixture point"}}
            ])
        if request.method == "POST" and request.url.path == "/v2/orders":
            body = json.loads(request.content)
            assert body["number"] == "sender-1" and body["delivery_point"] == "MSK1"
            parcel, = body["packages"]
            assert parcel["weight"] == 650 and parcel["items"][0]["ware_key"] == "item-1"
            return httpx.Response(202, json={"entity": {"uuid": SHIPMENT_ID}, "requests": [{"state": "ACCEPTED"}]})
        assert request.method == "GET" and request.url.path == "/v2/orders/" + SHIPMENT_ID
        return httpx.Response(200, json={"entity": {
            "uuid": SHIPMENT_ID, "number": "sender-1", "cdek_number": "123456789",
            "statuses": [{"code": "CREATED"}],
        }})

    adapter = CdekCheckout(transport=httpx.MockTransport(provider))
    args = {"currency": "RUB", "method_id": "pickup-point", "dispatch": DISPATCH}
    assert adapter.check(PROFILE) == "verified"
    quote = adapter.quote_shipping(PROFILE, args)
    assert quote["eta"] == {"min_days": 1, "max_days": 2} and quote["points"][0]["address"] == "Fixture point"
    assert quote["masses"] == [
        {"parcel_id": "parcel-1", "gross_g": 1300, "volumetric_g": 2700, "chargeable_g": 2700},
        {"parcel_id": "parcel-2", "gross_g": 650, "volumetric_g": 2700, "chargeable_g": 2700},
    ]
    send = dict(args, quote_ref=quote["quote_ref"], pickup_point_id="MSK1", order_id="order-1",
                sender_ref="sender-1", operation_id="operation-1", items=ITEMS, parcel_ids=["parcel-2"],
                recipient={"name": "Fixture Recipient", "phone": "+70000000000", "address": None})
    before = len(calls)
    with pytest.raises(ValueError, match="shipping_quote_invalid"):
        adapter.create_shipment(dict(PROFILE, profile_version="profile-version-2"), send)
    with pytest.raises(ValueError, match="shipping_items_snapshot_required"):
        adapter.create_shipment(PROFILE, dict(send, items={}))
    changed = deepcopy(send)
    changed["dispatch"]["parcels"][1]["gross_g"] = 651
    with pytest.raises(ValueError, match="shipping_quote_invalid"):
        adapter.create_shipment(PROFILE, changed)
    assert len(calls) == before
    result = adapter.create_shipment(PROFILE, send)
    assert (result["status"], result["external_id"], result["parcel_ids"]) == ("pending", SHIPMENT_ID, ["parcel-2"])
    found = adapter.lookup_shipment(PROFILE, dict(send, external_id=SHIPMENT_ID))
    assert found["status"] == "created" and found["tracking_number"] == "123456789"
    assert sum(method == "POST" and path == "/v2/orders" for method, path in calls) == 1


def test_label_read_and_cancellation_never_start_without_separate_claim():
    calls = []

    def provider(request):
        calls.append((request.method, request.url.path))
        assert request.url.host == "api.edu.cdek.ru"
        if request.url.path == "/v2/oauth/token":
            return httpx.Response(200, json={"access_token": "fixture-only"})
        if request.url.path == "/v2/orders/" + SHIPMENT_ID:
            assert request.method == "GET"
            return httpx.Response(200, json={"entity": {
                "uuid": SHIPMENT_ID, "number": "sender-1", "cdek_number": "123456789",
                "statuses": [{"code": "CREATED"}],
            }})
        if request.url.path == "/v2/print/barcodes":
            assert request.method == "POST"
            return httpx.Response(202, json={"entity": {"uuid": LABEL_ID}})
        if request.url.path.endswith(".pdf"):
            return httpx.Response(200, headers={"Content-Type": "application/pdf"}, content=b"%PDF-1.4\n%%EOF")
        assert request.method == "GET" and request.url.path == f"/v2/print/barcodes/{LABEL_ID}"
        return httpx.Response(200, json={"entity": {
            "uuid": LABEL_ID, "orders": [{"order_uuid": SHIPMENT_ID}], "statuses": [{"code": "READY"}],
            "url": "https://foreign.invalid/document",
        }})

    adapter = CdekCheckout(transport=httpx.MockTransport(provider))
    args = {"sender_ref": "sender-1", "external_id": SHIPMENT_ID}
    with pytest.raises(ValueError, match="shipping_label_unavailable"):
        adapter.label(PROFILE, args)
    with pytest.raises(ValueError, match="shipping_label_claim_required"):
        adapter.request_label(PROFILE, args)
    assert not calls
    assert adapter.cancel_shipment(PROFILE, args)["status"] == "created"
    assert adapter.request_label(PROFILE, dict(args, first_label=True)) == {"status": "pending", "label_id": LABEL_ID}
    label = adapter.label(PROFILE, dict(args, label_id=LABEL_ID))
    assert label["status"] == "ready" and label["content"].startswith(b"%PDF-")
    assert [path for method, path in calls if method == "POST" and path != "/v2/oauth/token"] == ["/v2/print/barcodes"]


def test_async_actions_reconcile_without_repeating_a_mutation():
    calls = []
    sender = "51a38999-63c9-4c44-95e3-f3eee8da5414"
    observation = {"status": "CREATED"}
    fault = {"label": False, "cancel": False}

    def provider(request):
        path = request.url.path
        calls.append((request.method, path))
        assert request.url.host == "api.edu.cdek.ru"
        if path == "/v2/oauth/token":
            return httpx.Response(200, json={"access_token": "fixture-only"})
        if path == "/v2/orders/" + SHIPMENT_ID:
            if request.method == "DELETE":
                observation["status"] = "REMOVED"
                if fault["cancel"]:
                    raise httpx.ReadError("synthetic response lost", request=request)
                return httpx.Response(202, json={"entity": {"uuid": SHIPMENT_ID}})
            return httpx.Response(200, json={"entity": {
                "uuid": SHIPMENT_ID, "number": sender, "cdek_number": "123456789",
                "statuses": [{"code": observation["status"]}],
            }})
        if path == "/v2/print/barcodes":
            if fault["label"]:
                raise httpx.ReadError("synthetic response lost", request=request)
            return httpx.Response(202, json={"entity": {"uuid": LABEL_ID}})
        if path.endswith(".pdf"):
            return httpx.Response(200, headers={"Content-Type": "application/pdf"}, content=b"%PDF-1.4\n%%EOF")
        assert request.method == "GET" and path == f"/v2/print/barcodes/{LABEL_ID}"
        return httpx.Response(200, json={"entity": {
            "uuid": LABEL_ID, "orders": [{"order_uuid": SHIPMENT_ID}], "statuses": [{"code": "READY"}],
        }})

    def connected():
        return CdekCheckout(transport=httpx.MockTransport(provider))

    args = {"operation_id": "346a0904-13c1-4391-84e6-591a28324c68", "order_id": "synthetic",
            "shipment_operation_id": sender, "external_id": SHIPMENT_ID}
    label = dict(args, action="label")
    assert connected().lookup_shipment_action(PROFILE, label)["status"] == "unknown"
    fault["label"] = True
    assert connected().start_shipment_action(PROFILE, label)["status"] == "unknown"
    assert connected().lookup_shipment_action(PROFILE, label)["status"] == "unknown"
    assert calls.count(("POST", "/v2/print/barcodes")) == 1

    fault["label"] = False
    label = dict(label, operation_id="35a45432-e512-4cb2-a6af-1aaa647fee51")
    started = connected().start_shipment_action(PROFILE, label)
    assert started == {"operation_id": label["operation_id"], "status": "pending", "action_ref": LABEL_ID}
    stored = dict(label, action_ref=started["action_ref"])
    assert connected().lookup_shipment_action(PROFILE, stored)["status"] == "succeeded"
    assert connected().label(PROFILE, stored)["content"].startswith(b"%PDF-")
    assert calls.count(("POST", "/v2/print/barcodes")) == 2

    fault["cancel"] = True
    cancel = dict(args, action="cancel", operation_id="163c93ab-e4fa-4959-bdc9-28e1e3fd28f8")
    assert connected().start_shipment_action(PROFILE, cancel)["status"] in {"succeeded", "unknown"}
    assert connected().lookup_shipment_action(PROFILE, cancel)["status"] == "succeeded"
    assert calls.count(("DELETE", f"/v2/orders/{SHIPMENT_ID}")) == 1
