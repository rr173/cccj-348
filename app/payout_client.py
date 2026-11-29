"""HTTP client for the separate simulated payout party.

Only the standard library is used so the two services can run as plain
``uvicorn`` processes with no extra runtime.  Every transport problem (timeout,
connection refused, malformed reply) is turned into a typed
:class:`GatewayTransportError` instead of bubbling up as an IO error, so the
service layer can implement one explicit rule: *an unknown outcome keeps the
payout order pending and its quota occupied*.

Tests inject a fake gateway implementing the same two methods, so no real
socket is needed for the unit/integration suite.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class GatewayTransportError(RuntimeError):
    """The payout party did not give us a parseable response."""


@dataclass
class GatewayResult:
    # One of: succeeded / failed / accepted / not_found / conflict
    status: str
    http_status: int
    payload: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


class PayoutGateway:
    def __init__(self, base_url: str, timeout: float = 3.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _call(self, method: str, path: str, body: dict | None = None) -> GatewayResult:
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = Request(self.base_url + path, data=data, headers=headers,
                          method=method)
        try:
            with urlopen(request, timeout=self.timeout) as response:  # noqa: S310
                raw = response.read().decode()
                payload = json.loads(raw)
                return GatewayResult(
                    status=self._classify(payload.get("status")),
                    http_status=response.status,
                    payload=payload,
                )
        except HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode())
            except (ValueError, UnicodeDecodeError):
                payload = {}
            if exc.code == 404:
                return GatewayResult("not_found", exc.code, payload,
                                     payload.get("error", {}).get("message"))
            if exc.code == 409:
                return GatewayResult("conflict", exc.code, payload,
                                     payload.get("error", {}).get("message"))
            return GatewayResult("transport_error", exc.code, payload,
                                 f"HTTP {exc.code}")
        except (URLError, TimeoutError, OSError, ValueError) as exc:
            raise GatewayTransportError(str(exc)) from exc

    @staticmethod
    def _classify(remote_status: Any) -> str:
        if remote_status in {"accepted", "succeeded", "failed"}:
            return remote_status
        return "transport_error"

    def submit(self, order_no: str, station_id: str, amount: int,
               simulate: str | None = None) -> GatewayResult:
        body: dict[str, Any] = {"order_no": order_no, "station_id": station_id,
                                "amount": amount}
        if simulate is not None:
            body["simulate"] = simulate
        return self._call("POST", "/orders", body)

    def query(self, order_no: str) -> GatewayResult:
        return self._call("GET", f"/orders/{order_no}")
