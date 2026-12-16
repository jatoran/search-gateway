"""Python client for the search gateway's v2 API (docs/design/08_V2_CLIENT_LIBRARY.md)."""
from ._version import __version__
from .aclient import AsyncSearchGateway
from .client import SearchGateway
from .errors import (AuthError, BudgetExceeded, GatewayError, InvalidRequest, JobTimeout, NotFound, RateLimited,
                     ServerError, TransportError, UnanswerableQuery)

__all__ = [
    "__version__", "SearchGateway", "AsyncSearchGateway", "GatewayError", "TransportError", "AuthError",
    "InvalidRequest", "NotFound", "UnanswerableQuery", "RateLimited", "BudgetExceeded", "ServerError", "JobTimeout",
]
