from __future__ import annotations

import asyncio
import json
from datetime import datetime

from types import SimpleNamespace

from app.request_metrics import RequestMetricsMiddleware, current_request_id


def test_request_middleware_emits_timezone_aware_timestamp_and_opaque_request_id(caplog):
    observed_request_ids = []

    async def application(scope, receive, send):
        observed_request_ids.append(current_request_id())
        await send({
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"application/json")],
        })
        await send({"type": "http.response.body", "body": b'{"ok":true}'})

    middleware = RequestMetricsMiddleware(application)
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/health",
        "route": SimpleNamespace(path="/api/v1/health"),
        "headers": [],
        "state": {},
    }
    with caplog.at_level("INFO", logger="solenos.http"):
        asyncio.run(middleware(scope, receive, send))

    line = next(record.getMessage() for record in caplog.records if record.getMessage().startswith("solenos_http_request "))
    event = json.loads(line.removeprefix("solenos_http_request "))
    observed = datetime.fromisoformat(event["observed_at"])
    assert observed.tzinfo is not None
    assert event["event"] == "http_request"
    assert event["route"] == "/api/v1/health"
    assert event["request_id"] == scope["state"]["request_id"]
    assert observed_request_ids == [event["request_id"]]
    assert current_request_id() is None
    assert any(
        key.lower() == b"x-request-id" and value == event["request_id"].encode("ascii")
        for key, value in sent[0]["headers"]
    )
    assert "body" not in event
    assert "query_string" not in event
