"""The log lane: query the log store the collector feeds.

The platform keeps **two independent lanes**:

* traces live in Postgres (``platform_data.trace_records``);
* logs live in Loki, filled by a collector that tails the container
  output.

Neither store depends on the other. If the log store is unreachable the
traces are still there and the console still works; the log view says
"the log store is unreachable" instead of taking the platform down with
it. That separation is the whole point of a second lane.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class LogStoreError(RuntimeError):
    """The log store could not be reached or refused the query."""


@dataclass(frozen=True)
class LogLine:
    """One line of the log lane."""

    ts: str
    level: str
    logger: str
    message: str
    trace_id: str | None = None
    tenant: str | None = None
    event: str | None = None
    fields: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        payload = {
            "ts": self.ts,
            "level": self.level,
            "logger": self.logger,
            "message": self.message,
            "trace_id": self.trace_id,
            "tenant": self.tenant,
            "event": self.event,
        }
        payload.update(self.fields)
        return payload


def build_query(
    *,
    service: str | None = None,
    level: str | None = None,
    keyword: str | None = None,
    trace_id: str | None = None,
    tenant: str | None = None,
) -> str:
    """Build a LogQL query out of the filters the console offers.

    An empty query means "everything"; the console sends the filters
    instead of a raw LogQL expression, so a user cannot accidentally ask
    for something expensive.
    """
    matchers: list[str] = []
    if service:
        matchers.append(f'service="{service}"')
    if level:
        matchers.append(f'level="{level}"')
    if trace_id:
        matchers.append(f'trace_id="{trace_id}"')
    if tenant:
        matchers.append(f'tenant="{tenant}"')
    selector = "{" + ",".join(matchers) + "}" if matchers else "{}"
    if keyword:
        selector += ' |= "' + keyword.replace('"', '\\"') + '"'
    return selector


class LogStore:
    """A thin client for the log store's query API."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._client = client

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(base_url=self.base_url, timeout=self.timeout)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def query(
        self,
        *,
        query: str,
        since: datetime | None = None,
        limit: int = 100,
    ) -> list[LogLine]:
        """Return the lines that match the query, newest first."""
        start = since or (datetime.now(UTC) - timedelta(hours=1))
        params = {
            "query": query or "{}",
            "start": str(int(start.timestamp() * 1_000_000_000)),
            "end": str(int(time.time() * 1_000_000_000)),
            "limit": str(max(1, min(limit, 1000))),
            "direction": "backward",
        }
        try:
            response = await self._http().get("/loki/api/v1/query_range", params=params)
        except httpx.HTTPError as exc:
            raise LogStoreError(f"the log store is unreachable: {exc}") from exc

        if response.status_code >= 400:
            raise LogStoreError(f"the log store answered {response.status_code}: {response.text[:200]}")

        try:
            payload = response.json()
        except ValueError as exc:
            raise LogStoreError("the log store answered with something that is not JSON") from exc

        return parse_lines(payload)


def parse_lines(payload: dict[str, Any]) -> list[LogLine]:
    """Turn the log store's answer into lines."""
    streams = ((payload.get("data") or {}).get("result")) or []
    lines: list[LogLine] = []

    for stream in streams:
        labels = stream.get("stream") or {}
        for entry in stream.get("values") or []:
            if not isinstance(entry, list) or len(entry) < 2:
                continue
            timestamp, raw = entry[0], entry[1]
            lines.append(_line(str(timestamp), str(raw), labels))

    lines.sort(key=lambda line: line.ts, reverse=True)
    return lines


def _line(timestamp: str, raw: str, labels: dict[str, Any]) -> LogLine:
    """One line: the JSON object the platform wrote, or the raw text."""
    fields: dict[str, Any] = {}
    message = raw
    level = str(labels.get("level") or "")
    logger_name = str(labels.get("logger") or "")

    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None

    trace_id = labels.get("trace_id")
    tenant = labels.get("tenant")
    name = labels.get("event")

    if isinstance(parsed, dict):
        message = str(parsed.get("msg") or parsed.get("message") or raw)
        level = str(parsed.get("level") or level)
        logger_name = str(parsed.get("logger") or logger_name)
        trace_id = trace_id or parsed.get("trace_id")
        tenant = tenant or parsed.get("tenant")
        name = name or parsed.get("event")
        known = {"ts", "level", "logger", "msg", "message", "service", "trace_id", "tenant", "event"}
        fields = {key: value for key, value in parsed.items() if key not in known}

    return LogLine(
        ts=timestamp,
        level=level,
        logger=logger_name,
        message=message,
        trace_id=trace_id,
        tenant=tenant,
        event=name,
        fields=fields,
    )
