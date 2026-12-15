import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from onesell_connector_cdek import CdekClient, CdekError

ORDER = "50000000-0000-4000-8000-000000000001"
LABEL = "50000000-0000-4000-8000-000000000002"
OTHER = "50000000-0000-4000-8000-000000000003"
NUMBER = "tenant_a_opaque"
POINTS = {"shipment_point": "TEST1", "delivery_point": "TEST2"}
DOORS = {"origin_address": "Sample 1", "destination_address": "Sample 2"}
ITEM = {"name": "Synthetic", "ware_key": "SKU-1", "cost": "735.35", "weight": 200, "amount": 2}
BOX = {"weight": 500, "length": 10, "width": 20, "height": 30}
ARGS = {
    "order_number": NUMBER,
    "origin_city_code": 10,
    "destination_city_code": 20,
    "recipient_name": "Example",
    "recipient_phone": "+70000000000",
    "packages": [{**BOX, "items": [ITEM]}],
}
KNOWN = {"order_number": NUMBER, "shipment_id": ORDER}
CREATED = {"entity": {"uuid": ORDER}, "requests": [{"state": "ACCEPTED"}]}
PDF = b"%PDF-1.4\nsample\n%%EOF"


def shipment(status="CREATED", **changes):
    return {
        "entity": {
            "uuid": ORDER,
            "number": NUMBER,
            "cdek_number": "123456789",
            "statuses": [{"code": status}],
            **changes,
        }
    }


def label(state="READY", **changes):
    return {
        "entity": {
            "uuid": LABEL,
            "orders": [{"order_uuid": ORDER}],
            "statuses": [{"code": state}],
            "url": "https://other.invalid/private",
            **changes,
        }
    }


def provider(*steps):
    calls = []
    replies = iter(steps)

    def handle(request):
        assert request.url.host == "api.edu.cdek.ru" and request.url.scheme == "https"
        if request.url.path == "/v2/oauth/token":
            return httpx.Response(200, json={"access_token": "synthetic"})
        assert request.headers["authorization"] == "Bearer synthetic"
        calls.append(request)
        value = next(replies)
        if value is None:
            raise httpx.ReadTimeout("sensitive", request=request)
        if isinstance(value, httpx.Response):
            return value
        return httpx.Response(200 if request.method == "GET" else 202, json=value)

    return CdekClient("synthetic", "example", transport=httpx.MockTransport(handle)), calls


@pytest.mark.parametrize("rate", [137, 139])
def test_courier_rate_skips_pvz(rate):
    api, calls = provider(
        {"delivery_sum": 120, "currency": "RUB", "period_min": 1, "period_max": 1}
    )
    assert api.quote(
        origin_city_code=10, destination_city_code=20, tariff_code=rate, packages=[BOX]
    ) == {"fee": "120.00", "currency": "RUB", "min_days": 1, "max_days": 1, "points": []}
    assert [r.url.path for r in calls] == ["/v2/calculator/tariff"]


@pytest.mark.parametrize(
    "rate,route",
    [
        (136, POINTS),
        (137, {"shipment_point": "TEST1", "destination_address": "Sample 2"}),
        (138, {"origin_address": "Sample 1", "delivery_point": "TEST2"}),
        (139, DOORS),
    ],
)
def test_prepaid_creation(rate, route):
    api, calls = provider(CREATED, shipment())
    assert api.create_shipment(**ARGS, tariff_code=rate, **route) == {
        **KNOWN,
        "cdek_number": None,
        "status": "PENDING",
    }
    request = calls[0]
    assert request.method == "POST" and request.url.path == "/v2/orders"
    body = json.loads(request.content)
    assert body["number"] == NUMBER and body["tariff_code"] == rate and body["type"] == 1
    assert body["recipient"]["phones"] == [{"number": ARGS["recipient_phone"]}]
    assert body["packages"] == [
        {**BOX, "number": "1", "items": [{**ITEM, "payment": {"value": 0}, "cost": 735.35}]}
    ]
    assert ("shipment_point" in body) == ("shipment_point" in route)
    assert ("delivery_point" in body) == ("delivery_point" in route)
    if "origin_address" in route:
        assert body["from_location"] == {"code": 10, "address": "Sample 1"}
    if "destination_address" in route:
        assert body["to_location"] == {"code": 20, "address": "Sample 2"}
    assert api.fetch_shipment(**KNOWN) == {**KNOWN, "status": "CREATED", "cdek_number": "123456789"}


@pytest.mark.parametrize(
    "response", [None, httpx.Response(503), httpx.Response(200, text="invalid")]
)
def test_uncertain_dispatch_only_reads_by_reference(response):
    api, calls = provider(response, httpx.Response(404), shipment(), shipment("DELIVERED"))
    result = api.create_shipment(**ARGS, tariff_code=136, **POINTS)
    assert result == {
        "order_number": NUMBER,
        "shipment_id": None,
        "cdek_number": None,
        "status": "UNKNOWN",
    }
    assert api.create_shipment(**ARGS, tariff_code=136, **POINTS)["shipment_id"] == ORDER
    assert api.fetch_shipment(**KNOWN)["status"] == "DELIVERED"
    assert [r.method for r in calls] == ["POST", "GET", "GET", "GET"]
    for r in calls[1:3]:
        assert dict(r.url.params) == {"im_number": NUMBER}
    assert calls[-1].url.path == "/v2/orders/" + ORDER


def test_parallel_calls_share_dispatch_claim():
    api, calls = provider(*[shipment() for _ in range(10)])
    with ThreadPoolExecutor(5) as pool:
        results = list(
            pool.map(lambda _: api.create_shipment(**ARGS, tariff_code=136, **POINTS), range(10))
        )
    assert all(r["shipment_id"] == ORDER for r in results)
    assert sum(r.method == "POST" for r in calls) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"recipient_phone": "a\nb"},
        {"recipient_name": " "},
        {"destination_address": "unexpected"},
        {"delivery_point": None},
        {"tariff_code": 100},
        {"order_number": "../other"},
        {"packages": [{**BOX, "items": [{**ITEM, "payment": {"value": 10}}]}]},
        {"packages": [{**BOX, "items": [{**ITEM, "cost": "99.999"}]}]},
        {"packages": [{**BOX, "items": [{**ITEM, "amount": 3}]}]},
    ],
)
def test_invalid_shipment_input(change):
    api, calls = provider()
    with pytest.raises(CdekError):
        api.create_shipment(**{**ARGS, **POINTS, "tariff_code": 136, **change})
    assert not calls


def test_rejected_operation_does_not_expose_details():
    api, calls = provider(
        {"requests": [{"state": "INVALID", "errors": [{"message": "sensitive"}]}]}
    )
    with pytest.raises(CdekError, match="^cdek_request_rejected$"):
        api.create_shipment(**ARGS, tariff_code=136, **POINTS)
    assert len(calls) == 1


@pytest.mark.parametrize("change", [{"uuid": OTHER}, {"number": "other"}, {"is_return": True}])
@pytest.mark.parametrize("method", ["fetch_shipment", "cancel_shipment", "request_label"])
def test_mismatched_shipment_blocks_followup(change, method):
    api, calls = provider(shipment(**change))
    with pytest.raises(CdekError, match="^cdek_shipment_mismatch$"):
        getattr(api, method)(**KNOWN)
    assert [r.method for r in calls] == ["GET"]


def test_cancel_is_async_and_repeated_call_only_reads():
    api, calls = provider(shipment(), CREATED, shipment(), shipment("REMOVED"))
    assert api.cancel_shipment(**KNOWN)["status"] == "CANCEL_PENDING"
    assert api.cancel_shipment(**KNOWN)["status"] == "CANCEL_PENDING"
    assert api.cancel_shipment(**KNOWN)["status"] == "REMOVED"
    assert [r.method for r in calls] == ["GET", "DELETE", "GET", "GET"]
    assert calls[1].url.path == "/v2/orders/" + ORDER


def test_cancel_timeout_resolved_via_read():
    api, calls = provider(shipment(), None, shipment("REMOVED"))
    assert api.cancel_shipment(**KNOWN)["status"] == "REMOVED"
    assert [r.method for r in calls] == ["GET", "DELETE", "GET"]


def test_latest_status_controls_cancellation():
    api, calls = provider(
        shipment(
            statuses=[
                {"code": "DELIVERED", "date_time": "2026-01-03T10:00:00+03:00"},
                {"code": "CREATED", "date_time": "2026-01-03T11:00:00+07:00"},
            ]
        )
    )
    with pytest.raises(CdekError, match="cdek_not_cancellable"):
        api.cancel_shipment(**KNOWN)
    assert len(calls) == 1


def test_label_is_linked_and_pdf_is_fetched_from_fixed_host():
    api, calls = provider(
        shipment(),
        {"entity": {"uuid": LABEL}},
        shipment(),
        label("PROCESSING"),
        shipment(),
        label(),
        httpx.Response(200, content=PDF, headers={"content-type": "application/pdf"}),
    )
    assert api.request_label(**KNOWN) == LABEL
    assert json.loads(calls[1].content) == {
        "orders": [{"order_uuid": ORDER}],
        "format": "A4",
        "copy_count": 1,
    }
    assert api.fetch_label(**KNOWN, label_id=LABEL) is None
    assert api.fetch_label(**KNOWN, label_id=LABEL) == PDF
    assert calls[-1].url.path == f"/v2/print/barcodes/{LABEL}.pdf"
    assert sum(r.method == "POST" for r in calls) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"uuid": OTHER},
        {"orders": []},
        {"orders": [{"order_uuid": OTHER}]},
        {"orders": [{"order_uuid": ORDER}, {"order_uuid": OTHER}]},
    ],
)
def test_cross_order_or_multi_order_label_never_downloaded(change):
    api, calls = provider(shipment(), label(**change))
    with pytest.raises(CdekError, match="cdek_label_mismatch"):
        api.fetch_label(**KNOWN, label_id=LABEL)
    assert len(calls) == 2


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="sensitive", headers={"content-type": "application/pdf"}),
        httpx.Response(302, headers={"location": "https://other.invalid/"}),
        httpx.Response(200, content=PDF, headers={"content-type": "text/html"}),
    ],
)
def test_invalid_pdf(response):
    api, calls = provider(shipment(), label(), response)
    with pytest.raises(CdekError):
        api.fetch_label(**KNOWN, label_id=LABEL)
    assert len(calls) == 3
