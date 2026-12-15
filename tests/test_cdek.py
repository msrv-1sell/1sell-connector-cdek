import json
from urllib.parse import parse_qs

import httpx
import pytest

from onesell_connector_cdek import CdekClient, CdekError

BOX = {"weight": 500, "length": 22, "width": 19, "height": 8}
QUOTE = {
    "origin_city_code": 270,
    "destination_city_code": 44,
    "tariff_code": 136,
    "packages": [BOX, BOX],
}
RATE = {
    "currency": "RUB",
    "total_sum": 312.4,
    "delivery_sum": 300,
    "period_min": 2,
    "period_max": 4,
}
POINT = {
    "code": "EX1",
    "type": "PVZ",
    "is_handout": True,
    "location": {"city_code": 44, "address": "Sample 1"},
}
AUTH = {"access_token": "mock-access", "token_type": "Bearer", "expires_in": 60}


def client(handler):
    return CdekClient("synthetic", "example+only", transport=httpx.MockTransport(handler))


def quote(*responses):
    queue = iter(responses)
    return client(lambda r: httpx.Response(200, json=next(queue))).quote(**QUOTE)


@pytest.mark.parametrize("tariff", [136, 138])
def test_contract(tariff):
    requests = []

    def handler(request):
        requests.append(request)
        assert request.url.scheme == "https"
        assert request.url.host == "api.edu.cdek.ru"
        assert 0 < request.extensions["timeout"]["read"] <= 3
        assert "example" not in str(request.url)
        if request.url.path == "/v2/oauth/token":
            assert request.method == "POST"
            assert "authorization" not in request.headers
            assert parse_qs(request.content.decode()) == {
                "grant_type": ["client_credentials"],
                "client_id": ["synthetic"],
                "client_secret": ["example+only"],
            }
            return httpx.Response(200, json=AUTH)
        assert request.headers["authorization"] == "Bearer mock-access"
        if request.url.path == "/v2/calculator/tariff":
            assert request.method == "POST"
            assert json.loads(request.content) == {
                "type": 1,
                "from_location": {"code": 270},
                "to_location": {"code": 44},
                "tariff_code": tariff,
                "packages": [BOX, BOX],
            }
            return httpx.Response(200, json=RATE)
        assert request.url.path == "/v2/deliverypoints" and request.method == "GET"
        assert dict(request.url.params) == {"type": "PVZ", "city_code": "44", "is_handout": "true"}
        return httpx.Response(
            200,
            json=[
                dict(POINT, code="EX2", weight_max=1),
                POINT,
                POINT,
                dict(POINT, code="OFF", is_active=False),
                dict(POINT, code="SMALL", weight_max=0.9),
                dict(POINT, code="LARGE", weight_min=1),
                dict(POINT, code="RECEIVE", is_handout=False),
                dict(POINT, code="LOCKER", type="POSTAMAT"),
                dict(POINT, location={"city_code": 1, "address": "Other"}),
            ],
        )

    assert client(handler).quote(**dict(QUOTE, tariff_code=tariff)) == {
        "fee": "312.40",
        "currency": "RUB",
        "min_days": 2,
        "max_days": 4,
        "points": [{"code": "EX1", "address": "Sample 1"}, {"code": "EX2", "address": "Sample 1"}],
    }
    assert len(requests) == 3


@pytest.mark.parametrize(
    "changes",
    [
        {"origin_city_code": True},
        {"destination_city_code": 0},
        {"tariff_code": 999},
        {"packages": []},
        {"packages": [BOX] * 101},
        {"packages": [dict(BOX, email="excluded")]},
        {"packages": [dict(BOX, width=1.5)]},
        {"packages": [dict(BOX, weight=-1)]},
        {"packages": [dict(BOX, height=False)]},
        {"packages": [{"weight": 100}]},
    ],
)
def test_validate_before_network(changes):
    with pytest.raises(CdekError, match="^cdek_invalid_"):
        client(lambda _: pytest.fail("unexpected request")).quote(**{**QUOTE, **changes})


@pytest.mark.parametrize(
    "rate",
    [
        dict(RATE, total_sum=0),
        dict(RATE, total_sum=10**10),
        dict(RATE, total_sum=3.123),
        dict(RATE, total_sum=True),
        dict(RATE, period_min=-1),
        dict(RATE, period_min=5),
        dict(RATE, period_max="4"),
        dict(RATE, currency="USD"),
        dict(RATE, tariff_code=137),
        dict(RATE, delivery_mode=3),
        dict(RATE, errors=[{"message": "sensitive"}]),
        [],
    ],
)
def test_invalid_quote(rate):
    with pytest.raises(CdekError, match="^cdek_(invalid_response|provider_error)$"):
        quote(AUTH, rate)


@pytest.mark.parametrize(
    "auth", [{}, [], dict(AUTH, expires_in=0), dict(AUTH, access_token="x\ny")]
)
def test_reject_invalid_token(auth):
    with pytest.raises(CdekError, match="^cdek_auth_error$"):
        quote(auth)


def test_no_usable_offices_or_conflicting_codes():
    with pytest.raises(CdekError, match="^cdek_no_points$"):
        quote(AUTH, RATE, [dict(POINT, is_handout=1), dict(POINT, active=False)])
    with pytest.raises(CdekError, match="^cdek_invalid_response$"):
        quote(AUTH, RATE, [POINT, dict(POINT, location={"city_code": 44, "address": "Sample 2"})])


@pytest.mark.parametrize("status", [200, 302, 401, 429, 500, 503, None])
def test_fail_closed_without_leaking_or_repeating_auth(status):
    calls = []

    def handler(request):
        calls.append(request)
        if status is None:
            raise httpx.ReadTimeout("sensitive", request=request)
        return httpx.Response(
            status, text="sensitive", headers={"location": "https://invalid.example"}
        )

    with pytest.raises(CdekError, match=r"^cdek_\w+$") as exc:
        client(handler).quote(**QUOTE)
    assert "sensitive" not in repr(exc.value)
    assert exc.value.__context__ is None
    assert len(calls) == 1


def test_single_retry_on_transient_lookup_errors():
    sequence = iter([AUTH, 503, RATE, None, [POINT]])
    calls = []

    def handler(request):
        calls.append(request)
        result = next(sequence)
        if result is None:
            raise httpx.ReadTimeout("sensitive")
        return (
            httpx.Response(result) if isinstance(result, int) else httpx.Response(200, json=result)
        )

    assert client(handler).quote(**QUOTE)["fee"] == "312.40"
    assert calls[1].content == calls[2].content
    assert calls[3].url == calls[4].url


def test_retries_are_bounded():
    sequence = iter([200, 502, 502])
    with pytest.raises(CdekError, match="^cdek_http_error$"):
        client(lambda _: httpx.Response(next(sequence), json=AUTH)).quote(**QUOTE)


@pytest.mark.parametrize("status", [400, 422])
def test_unavailable_rate_not_retried(status):
    responses = iter([httpx.Response(200, json=AUTH), httpx.Response(status, text="sensitive")])
    with pytest.raises(CdekError, match="^cdek_no_tariff$"):
        client(lambda _: next(responses)).quote(**QUOTE)


def test_limited_response_body():
    with pytest.raises(CdekError, match="^cdek_invalid_response$"):
        client(lambda _: httpx.Response(200, content=b" " * (8 * 1024 * 1024 + 1))).quote(**QUOTE)
