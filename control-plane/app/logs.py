"""Structured logs: one JSON object per line, on stdout.

The platform keeps **two independent lanes** for observability:

* traces live in Postgres (``platform_data.trace_records``) and answer
  "what happened in this run";
* logs live in Loki and answer "what did this process say".

Neither lane depends on the other. If Loki is down the traces are still
there; if the trace store is down the logs are still there. That is the
point: a broken observability backend must not become a broken platform.

The log format is one JSON object per line so a collector can tail the
container output without understanding anything about the application
(the collector in ``deploy/`` pushes the lines to Loki as they appear).

Every line carries the trace id when there is one, so a log line and a
trace can be tied together -- but the trace id is just another field,
not a dependency: a line without a trace id is perfectly valid.
"""

from __future__ import annotations

import contextvars
import json
import logging
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Iterator

SERVICE = "platform-control-plane"

# The fields that carry the context of the current operation. They are set
# per request and per run, so every line says which tenant and which trace
# it belongs to without the call sites having to repeat themselves.
_trace_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("trace_id", default=None)
_tenant: contextvars.ContextVar[str | None] = contextvars.ContextVar("tenant", default=None)
_agent: contextvars.ContextVar[str | None] = contextvars.ContextVar("agent", default=None)
_run_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("run_id", default=None)

# Fields that are never written into a log line.
_RESERVED = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
    }
)


class JsonFormatter(logging.Formatter):
    """Render a record as one JSON object."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
            "service": SERVICE,
        }

        context = {
            "trace_id": _trace_id.get(),
            "tenant": _tenant.get(),
            "agent": _agent.get(),
            "run_id": _run_id.get(),
        }
        payload.update({key: value for key, value in context.items() if value})

        for key, value in record.__dict__.items():
            if key in _RESERVED or key.startswith("_"):
                continue
            payload[key] = _plain(value)

        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)

        return json.dumps(payload, ensure_ascii=False, default=str)


def _plain(value: Any) -> Any:
    """Keep the payload JSON friendly."""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_plain(item) for item in value]
    return str(value)


def configure_logging(level: str = "info") -> None:
    """Send every log record to stdout as JSON.

    Uvicorn installs its own handlers on its loggers and turns
    ``propagate`` off, so the access log would stay plain text while the
    rest of the application writes JSON. The collector reads one format
    from the whole stream, so the uvicorn loggers are taken over too.
    """
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)
    root.setLevel(level.upper())

    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers = [handler]
        logger.propagate = False
        logger.setLevel(level.upper())


def set_context(**fields: str | None) -> None:
    """Set the context without a reset.

    A dependency resolves the tenant after the middleware has started, so
    it cannot use the context manager: the value has to stay until the
    request is over. Each request runs in its own task, so the value does
    not leak into the next one.
    """
    variables = {
        "trace_id": _trace_id,
        "tenant": _tenant,
        "agent": _agent,
        "run_id": _run_id,
    }
    for key, value in fields.items():
        variable = variables.get(key)
        if variable is not None and value is not None:
            variable.set(value)


@contextmanager
def log_context(**fields: str | None) -> Iterator[None]:
    """Attach context to every line written inside the block."""
    tokens = []
    variables = {
        "trace_id": _trace_id,
        "tenant": _tenant,
        "agent": _agent,
        "run_id": _run_id,
    }
    try:
        for key, value in fields.items():
            variable = variables.get(key)
            if variable is None or value is None:
                continue
            tokens.append((variable, variable.set(value)))
        yield
    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)


def current_trace_id() -> str | None:
    """The trace id of the operation in progress, if any."""
    return _trace_id.get()


def event(logger: logging.Logger, name: str, /, level: int = logging.INFO, **fields: Any) -> None:
    """Write one named domain event.

    The name is a stable identifier (``run.claimed``, ``channel.replied``),
    so a log query can find the events without matching on the message text.
    """
    logger.log(level, name, extra={"event": name, **fields})
