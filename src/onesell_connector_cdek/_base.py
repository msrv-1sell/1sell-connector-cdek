from __future__ import annotations

import json
import re
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from threading import Lock
from typing import Any

import httpx

_API = "https://api.edu.cdek.ru/v2/"
_MODES = {136: 4, 137: 3, 138: 2, 139: 1}
_FIELDS = {"weight", "length", "width", "height"}
_INVALID = "cdek_invalid_response"


class CdekError(ValueError):
    """Stable error code, without provider payloads or credentials."""


def _positive(value: object) -> bool:
    return type(value) is int and 0 < value <= 2_147_483_647


def _validate_packages(packages: list[dict]) -> list[dict]:
    if not isinstance(packages, list) or not 1 <= len(packages) <= 100:
        raise CdekError("cdek_invalid_packages")
    result = []
    for package in packages:
        if (
            not isinstance(package, dict)
            or set(package) != _FIELDS
            or not all(_positive(v) for v in package.values())
        ):
            raise CdekError("cdek_invalid_packages")
        result.append(dict(package))
    return result


def _json(client: httpx.Client, method: str, path: str, **kwargs: Any) -> Any:
    # Only the read-only calculator and office list may be repeated.
    retries = int(method == "GET" or path == "calculator/tariff")
    for attempt in range(retries + 1):
        try:
            with client.stream(method, path, **kwargs) as response:
                if (
                    attempt < retries
                    and response.status_code in {502, 503, 504}
                    and "retry-after" not in response.headers
                ):
                    continue
                if response.status_code in {401, 403}:
                    raise CdekError("cdek_auth_error")
                if path == "calculator/tariff" and response.status_code in {400, 422}:
                    raise CdekError("cdek_no_tariff")
                if method == "GET" and path.startswith("orders") and response.status_code == 404:
                    return None
                if response.status_code not in ({200, 201, 202} if method != "GET" else {200}):
                    raise CdekError("cdek_http_error")
                data = bytearray()
                for chunk in response.iter_bytes():
                    if len(data) + len(chunk) > 8 * 1024 * 1024:
                        raise CdekError(_INVALID)
                    data.extend(chunk)
                if method == "GET" and path.endswith(".pdf"):
                    if (
                        response.headers.get("content-type", "").split(";")[0].lower()
                        != "application/pdf"
                        or not data.startswith(b"%PDF-")
                        or not data.rstrip().endswith(b"%%EOF")
                    ):
                        raise CdekError(_INVALID)
                    return bytes(data)
        except (httpx.NetworkError, httpx.TimeoutException):
            if attempt < retries:
                continue
        except (httpx.HTTPError, httpx.InvalidURL):
            pass
        else:
            try:
                payload = json.loads(data, parse_float=Decimal)
            except (ValueError, RecursionError, InvalidOperation):
                pass
            else:
                if isinstance(payload, dict) and (payload.get("errors") or payload.get("error")):
                    raise CdekError("cdek_provider_error")
                return payload
            raise CdekError(_INVALID)
        raise CdekError("cdek_transport_error")


def _terms(data: Any, tariff: int) -> dict:
    if (
        not isinstance(data, dict)
        or data.get("currency") != "RUB"
        or type(data.get("tariff_code", tariff)) is not int
        or type(data.get("delivery_mode", _MODES[tariff])) is not int
        or data.get("tariff_code", tariff) != tariff
        or data.get("delivery_mode", _MODES[tariff]) != _MODES[tariff]
    ):
        raise CdekError(_INVALID)
    fee = data.get("total_sum", data.get("delivery_sum"))
    low = data.get("period_min")
    high = data.get("period_max")
    if (
        type(fee) not in (int, Decimal)
        or not 0 < fee < 10**10
        or type(low) is not int
        or type(high) is not int
        or not 0 <= low <= high <= 365
        or Decimal(f"{fee:.2f}") != fee
    ):
        raise CdekError(_INVALID)
    return {"fee": f"{fee:.2f}", "currency": "RUB", "min_days": low, "max_days": high}


def _points(data: Any, city: int, grams: int) -> list[dict]:
    if not isinstance(data, list):
        raise CdekError(_INVALID)
    addresses = {}
    weight = Decimal(grams) / 1000
    for office in data:
        if not isinstance(office, dict):
            raise CdekError(_INVALID)
        location = office.get("location")
        # Some API versions omit attributes already filtered by deliverypoints.
        if (
            office.get("type") != "PVZ"
            or office.get("is_handout", True) is not True
            or office.get("is_active", True) is not True
            or office.get("active", True) is not True
            or not isinstance(location, dict)
            or type(location.get("city_code")) is not int
            or location.get("city_code") != city
        ):
            continue
        minimum, maximum = office.get("weight_min"), office.get("weight_max")
        if minimum is not None and (
            type(minimum) not in (int, Decimal) or not 0 <= minimum < weight
        ):
            continue
        if maximum is not None and (type(maximum) not in (int, Decimal) or weight > maximum):
            continue
        code = office.get("code")
        address = location.get("address_full") or location.get("address")
        if (
            not isinstance(code, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", code)
            or not isinstance(address, str)
            or not 1 <= len(address.strip()) <= 512
            or not address.isprintable()
        ):
            continue
        if addresses.setdefault(code, address.strip()) != address.strip():
            raise CdekError(_INVALID)
    if not addresses:
        raise CdekError("cdek_no_points")
    return [{"code": key, "address": addresses[key]} for key in sorted(addresses)]


class QuoteClient:
    def __init__(
        self, client_id: str, client_secret: str, *, transport: httpx.BaseTransport | None = None
    ) -> None:
        if not all(
            isinstance(v, str) and re.fullmatch(r"[!-~]{1,512}", v)
            for v in (client_id, client_secret)
        ):
            raise CdekError("cdek_invalid_credentials")
        self._client_id = client_id
        self._client_secret = client_secret
        self._transport = transport
        self._lock = Lock()
        self._submitted: set[str] = set()
        self._cancelling: set[str] = set()

    @contextmanager
    def _session(self):
        with httpx.Client(
            base_url=_API,
            transport=self._transport,
            trust_env=False,
            verify=True,
            follow_redirects=False,
            timeout=3.0,
        ) as client:
            auth = _json(
                client,
                "POST",
                "oauth/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                },
            )
            token = auth.get("access_token") if isinstance(auth, dict) else None
            if (
                not isinstance(token, str)
                or not re.fullmatch(r"[a-zA-Z0-9._~+/-]{1,8192}={0,2}", token)
                or str(auth.get("token_type", "bearer")).lower() != "bearer"
                or not _positive(auth.get("expires_in", 1))
            ):
                raise CdekError("cdek_auth_error")
            client.headers["Authorization"] = "Bearer " + token
            yield client

    def quote(
        self,
        *,
        origin_city_code: int,
        destination_city_code: int,
        tariff_code: int,
        packages: list[dict],
    ) -> dict:
        if not _positive(origin_city_code) or not _positive(destination_city_code):
            raise CdekError("cdek_invalid_city")
        if not _positive(tariff_code) or tariff_code not in _MODES:
            raise CdekError("cdek_invalid_tariff")
        parcels = _validate_packages(packages)
        with self._session() as client:
            estimate = _json(
                client,
                "POST",
                "calculator/tariff",
                json={
                    "type": 1,
                    "tariff_code": tariff_code,
                    "from_location": {"code": origin_city_code},
                    "to_location": {"code": destination_city_code},
                    "packages": parcels,
                },
            )
            terms = _terms(estimate, tariff_code)
            if tariff_code in (137, 139):
                return {**terms, "points": []}
            offices = _json(
                client,
                "GET",
                "deliverypoints",
                params={
                    "city_code": destination_city_code,
                    "type": "PVZ",
                    "is_handout": "true",
                },
            )
            grams = sum(parcel["weight"] for parcel in parcels)
            return {**terms, "points": _points(offices, destination_city_code, grams)}
