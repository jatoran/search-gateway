"""Exceptions raised by the client. Every one carries the gateway's ``request_id`` when the gateway answered, so a
failure can be found in the gateway's logs and usage table."""
from __future__ import annotations

from typing import Any, Optional


class GatewayError(Exception):
    """Base class: the call did not produce a usable response."""

    def __init__(self, message: str, *, status: Optional[int] = None, code: Optional[str] = None,
                 request_id: Optional[str] = None, retry_after: Optional[float] = None, body: Any = None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.request_id = request_id
        self.retry_after = retry_after
        self.body = body

    def __str__(self) -> str:
        parts = [self.message]
        if self.status is not None:
            parts.append(f"status={self.status}")
        if self.code:
            parts.append(f"code={self.code}")
        if self.request_id:
            parts.append(f"request_id={self.request_id}")
        if self.retry_after is not None:
            parts.append(f"retry_after={self.retry_after:g}s")
        return " ".join(parts)


class TransportError(GatewayError):
    """The gateway could not be reached, or the connection failed, on every attempt."""


class AuthError(GatewayError):
    """401 or 403: the client id, API key or signature was rejected."""


class InvalidRequest(GatewayError):
    """A 4xx about this request; sending it again unchanged fails the same way."""


class NotFound(InvalidRequest):
    """404: the job, snapshot or stream does not exist (or belongs to another client)."""


class UnanswerableQuery(InvalidRequest):
    """422 ``unanswerable_query``: the router judged the query not self-contained. Add the missing subject, or pass
    ``force=True``. ``route`` holds the router's verdict."""

    @property
    def route(self) -> Any:
        err = (self.body or {}).get("error") if isinstance(self.body, dict) else None
        return (err or {}).get("route")


class RateLimited(GatewayError):
    """429 that outlasted the retry policy; ``retry_after`` says when to try again, when the gateway knows."""


class BudgetExceeded(RateLimited):
    """429 ``budget_exceeded``: the client's daily USD budget is spent; ``reset_at`` is when it resets."""

    @property
    def reset_at(self) -> Optional[str]:
        return (self.body or {}).get("reset_at") if isinstance(self.body, dict) else None


class ServerError(GatewayError):
    """A 5xx that outlasted the retry policy, or a response that was not valid JSON."""


class JobTimeout(GatewayError):
    """A job did not finish within the time the caller would wait; it keeps running in the gateway. ``job_id``
    picks it up again (``wait_job``, ``job_results``) or stops it (``cancel_job``)."""

    def __init__(self, message: str, *, job_id: str, **kw: Any):
        super().__init__(message, **kw)
        self.job_id = job_id
