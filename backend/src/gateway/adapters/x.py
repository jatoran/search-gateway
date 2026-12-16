"""The ``x`` provider: recent posts of X accounts, free first, with a capped paid backstop.

Operations (``/v1/search``, ``query`` = the account or post):

* ``fetch:profile``  an account's newest original posts (``options.since_id`` returns only newer ones,
  ``options.max_results`` caps the count). x.com's logged-out page answers with about five originals plus
  the pinned post; it never has replies or reposts.
* ``fetch:tweet``    one post and the replies x.com shows with it (``id``, ``handle/id`` or a post URL).

Routing
    1. x.com's logged-out page (``x_web``), unless that path is suspended after structural failures on
       several different accounts (``WebHealth``).
    2. The official X API (``x_api``) when the page could not be read, inside the daily budget
       (``x_store``): $0.10/day by default across every caller of the gateway. When the budget cannot cover
       the stand-in call the request is answered 429 ``x_api_daily_budget_exhausted``.
    A page read that shows the account itself is the answer (``account_not_found``, ``account_protected``,
    ``account_unavailable``) ends the request without spending anything; those errors do not count as
    provider failures.

Gaps (``since_id`` only)
    When every non-pinned post on the page is newer than ``since_id`` and the page is full, posts may have
    been published between ``since_id`` and the page's oldest post. The API fills that range
    (``until_id`` = oldest page post) when the budget allows; otherwise the oldest returned post carries
    ``gap_before: true``. The same flag marks an API page that came back full, and a ``max_results`` cut.

Never an empty timeline by mistake: a readable account whose page holds no posts is a page failure and
goes to the API; only the API answering "no posts" (or ``since_id`` filtering) returns ``[]``.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Dict, List, Optional, Tuple

from gateway.adapters.base import AdapterConfig, BaseAdapter
from gateway.adapters.x_api import TIMELINE_PAGE, ApiCallError, ApiResourceError, XApiClient
from gateway.adapters.x_common import (
    POST_ID_RE,
    Post,
    XAccountNotFound,
    XAccountProtected,
    XAccountUnavailable,
    XApiBudgetExhausted,
    XBadQuery,
    XError,
    XPostNotFound,
    XUnavailable,
    normalize_handle,
    parse_post_query,
    post_to_result,
)
from gateway.adapters.x_store import BudgetRefused, XStore
from gateway.adapters.x_web import PageRead, XWebClient
from gateway.models.models import SearchRequestModel, SearchResult
from gateway.util.quota import quota_context

logger = logging.getLogger(__name__)

FULL_WEB_PAGE = 4            # non-pinned posts at which x.com's page may be hiding older ones
BUDGET_RETRY_AFTER_CAP = 900 # the free page may be back long before the budget resets


def _log(level: int, msg: str, **fields: Any) -> None:
    ctx = quota_context.get()
    base = {"component": "x"}
    if ctx is not None:
        base.update(request_id=ctx.request_id, client_id=ctx.client_id)
    logger.log(level, msg, extra={"extra_fields": {**base, **fields}})


class WebHealth:
    """Suspends the logged-out page path after structural failures on several different pages, so a format
    change or a block stops costing one wasted request per call; the path is retried after a cool-down
    that grows while failures continue."""

    def __init__(self) -> None:
        self.threshold = int(os.environ.get("X_WEB_SUSPEND_AFTER_PAGES", "3"))
        self.window = float(os.environ.get("X_WEB_FAILURE_WINDOW_SEC", "600"))
        self.ladder = (300, 900, 1800, 3600)
        self.failures: Dict[str, Tuple[float, str]] = {}
        self.suspended_until = 0.0
        self.level = 0
        self.last_ok_at: Optional[float] = None
        self.last_failure: Optional[Dict[str, Any]] = None

    def allow(self) -> bool:
        return time.time() >= self.suspended_until

    def record_ok(self) -> None:
        was_suspended = self.level > 0
        self.failures.clear()
        self.suspended_until = 0.0
        self.level = 0
        self.last_ok_at = time.time()
        if was_suspended:
            _log(logging.WARNING, "x web path recovered")

    def record_failure(self, key: str, kind: str, detail: Optional[str]) -> None:
        now = time.time()
        self.last_failure = {"at": now, "page": key, "kind": kind, "detail": detail}
        self.failures[key] = (now, kind)
        for k in [k for k, (ts, _) in self.failures.items() if now - ts > self.window]:
            self.failures.pop(k, None)
        if len(self.failures) >= self.threshold and now >= self.suspended_until:
            cool = self.ladder[min(self.level, len(self.ladder) - 1)]
            self.suspended_until = now + cool
            self.level += 1
            _log(logging.ERROR, "x web path suspended: structural failures on several pages",
                 pages=sorted(self.failures), kinds=sorted({k for _, k in self.failures.values()}),
                 cooldown_sec=cool, suspension_count=self.level)

    def snapshot(self) -> Dict[str, Any]:
        now = time.time()
        return {"suspended": now < self.suspended_until,
                "suspended_for_sec": max(0, round(self.suspended_until - now)),
                "level": self.level,
                "recent_failures": {k: {"kind": kind, "age_sec": round(now - ts)} for k, (ts, kind) in self.failures.items()},
                "last_ok_age_sec": None if self.last_ok_at is None else round(now - self.last_ok_at),
                "last_failure": self.last_failure}


class XAdapter(BaseAdapter):
    name = "x"

    def __init__(self, provider_cfg: Optional[Dict[str, Any]] = None):
        super().__init__(AdapterConfig(name=self.name, timeout=20.0))
        api_cfg = (provider_cfg or {}).get("x_api") or {}
        budget = os.environ.get("X_API_DAILY_BUDGET_USD") or api_cfg.get("daily_budget_usd", 0.10)
        self.store = XStore(budget_usd=float(budget),
                            post_usd=float(api_cfg.get("post_read_usd", 0.005)),
                            user_usd=float(api_cfg.get("user_read_usd", 0.010)))
        self.api = XApiClient(os.environ.get(str(api_cfg.get("bearer_env") or "X_API_BEARER_TOKEN")))
        # The registry stamps the VPN proxy onto self.config after construction, so read it late.
        self.web = XWebClient(lambda: self.config.proxy)
        self.web_health = WebHealth()
        self.counters: Dict[str, int] = {}

    def capabilities(self) -> Dict[str, Any]:
        return {"ops": ["fetch:profile", "fetch:tweet"], "filters_supported": [],
                "options_supported": ["max_results", "since_id"]}

    def _count(self, key: str) -> None:
        self.counters[key] = self.counters.get(key, 0) + 1

    # -------------------------------------------------------------- entry point
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        op = (req.operation or "fetch:profile").lower()
        opts = req.options
        started = time.perf_counter()
        if op == "fetch:profile":
            handle = normalize_handle(req.query)
            since_id = getattr(opts, "since_id", None) if opts else None
            max_results = opts.max_results if opts and opts.max_results else None
            posts, backend = await self.fetch_profile(handle, since_id=since_id, max_results=max_results)
            results = [post_to_result(p) for p in posts]
            _log(logging.INFO, "x profile served", handle=handle, backend=backend, posts=len(results),
                 since_id=since_id, newest_id=posts[0].id if posts else None,
                 gap_before=any(p.gap_before for p in posts), ms=int((time.perf_counter() - started) * 1000))
            return results
        if op == "fetch:tweet":
            handle_hint, post_id = parse_post_query(req.query)
            focal, replies, backend = await self.fetch_post(post_id, handle_hint)
            results = [post_to_result(focal)] + [post_to_result(r, parent_id=post_id) for r in replies]
            _log(logging.INFO, "x post served", post_id=post_id, backend=backend, replies=len(replies),
                 ms=int((time.perf_counter() - started) * 1000))
            return results
        raise XBadQuery(f"operation {op} is not supported by the x provider (fetch:profile, fetch:tweet)")

    # -------------------------------------------------------------- profile
    async def fetch_profile(self, handle: str, *, since_id: Optional[str] = None,
                            max_results: Optional[int] = None) -> Tuple[List[Post], str]:
        if since_id is not None and not POST_ID_RE.match(str(since_id)):
            raise XBadQuery("since_id must be a post id (digits)", since_id=str(since_id)[:40])
        page: Optional[PageRead] = None
        web_failure: Optional[str] = None
        if self.web_health.allow():
            page = await self.web.profile(handle)
            self._log_page("profile", handle, page)
            if page.user:
                self.store.remember_user(page.user, "web")
            if page.ok:
                self.web_health.record_ok()
            elif page.kind == "not_found":
                self.web_health.record_ok()
                self._count("account_not_found")
                raise XAccountNotFound(handle, "web")
            elif page.kind == "protected":
                self.web_health.record_ok()
                self._count("account_protected")
                raise XAccountProtected(handle, "web")
            elif page.kind == "unavailable":
                self.web_health.record_ok()
                self._count("account_unavailable")
                raise XAccountUnavailable(handle, page.reason or "unavailable", "web")
            else:
                web_failure = page.kind
                self.web_health.record_failure(f"profile:{handle.lower()}", page.kind, page.reason)
        else:
            web_failure = "web_suspended"

        if page is not None and page.ok:
            self._count("profile_web")
            posts = await self._from_web(handle, page, since_id)
            return self._limit(posts, max_results, since_id), "web"

        self._count("profile_api")
        posts = await self._from_api(handle, since_id, web_failure, page.user if page else None)
        return self._limit(posts, max_results, since_id), "api"

    async def _from_web(self, handle: str, page: PageRead, since_id: Optional[str]) -> List[Post]:
        posts = list(page.posts)
        if since_id is None:
            return posts
        floor = int(since_id)
        newer = [p for p in posts if int(p.id) > floor]
        timeline = [p for p in posts if not p.is_pinned]
        if len(timeline) < FULL_WEB_PAGE or min(int(p.id) for p in timeline) <= floor:
            return newer
        oldest = min(timeline, key=lambda p: p.sort_key)
        _log(logging.INFO, "x page may hide posts after since_id; filling from the API", handle=handle,
             since_id=since_id, oldest_page_id=oldest.id)
        try:
            extra, full = await self._api_timeline(handle, page.user, since_id=since_id, until_id=oldest.id,
                                                   reason="gap", web_failure=None)
        except (XApiBudgetExhausted, XError) as exc:
            # The page itself was fine: answer with it and say where posts may be missing.
            oldest.gap_before = True
            self._count("gap_unfilled")
            _log(logging.WARNING, "x gap left unfilled", handle=handle, since_id=since_id,
                 reason=getattr(exc, "public_detail", {}).get("code"))
            return newer
        self._count("gap_filled")
        seen = {p.id for p in newer}
        merged = newer + [p for p in extra if p.id not in seen]
        if full and extra:
            min(extra, key=lambda p: p.sort_key).gap_before = True
        return merged

    async def _from_api(self, handle: str, since_id: Optional[str], web_failure: Optional[str],
                        page_user: Optional[Dict[str, Any]]) -> List[Post]:
        posts, full = await self._api_timeline(handle, page_user, since_id=since_id, until_id=None,
                                               reason="web_failed", web_failure=web_failure)
        if since_id and full and posts:
            oldest = min(posts, key=lambda p: p.sort_key)
            if int(oldest.id) > int(since_id):
                oldest.gap_before = True
        return posts

    @staticmethod
    def _limit(posts: List[Post], max_results: Optional[int], since_id: Optional[str]) -> List[Post]:
        posts = sorted(posts, key=lambda p: p.sort_key, reverse=True)
        if max_results and len(posts) > max_results:
            posts = posts[:max_results]
            if since_id:
                posts[-1].gap_before = True
        return posts

    # -------------------------------------------------------------- the API backstop
    def _ctx(self) -> Tuple[str, str]:
        ctx = quota_context.get()
        return (ctx.request_id, ctx.client_id) if ctx is not None else ("", "")

    def _charge(self, usd: float) -> None:
        ctx = quota_context.get()
        if ctx is not None and usd:
            ctx.costs[self.name] = ctx.costs.get(self.name, 0.0) + usd

    def _require_api(self, web_failure: Optional[str], **detail: Any) -> None:
        if not self.api.configured:
            raise XUnavailable("x.com's logged-out page failed and no X API token is configured",
                               web_failure=web_failure, **detail)

    def _budget_error(self, refused: BudgetRefused, web_failure: Optional[str], handle: Optional[str]):
        retry_after = min(BUDGET_RETRY_AFTER_CAP, max(1, int(refused.resets_at_epoch - time.time())))
        self._count("api_budget_refused")
        return XApiBudgetExhausted(needed_usd=refused.needed_usd, spent_usd=refused.spent_usd,
                                   budget_usd=refused.budget_usd, resets_at=refused.resets_at,
                                   retry_after=retry_after, web_failure=web_failure, handle=handle)

    def _resource_error(self, err: ApiResourceError, *, handle: Optional[str] = None,
                        post_id: Optional[str] = None):
        if post_id is not None:
            return XPostNotFound(post_id, "api", reason=err.kind)
        assert handle is not None
        if err.kind == "protected":
            return XAccountProtected(handle, "api")
        if err.kind == "suspended":
            return XAccountUnavailable(handle, "suspended", "api")
        return XAccountNotFound(handle, "api")

    async def _resolve_user(self, handle: str, page_user: Optional[Dict[str, Any]],
                            web_failure: Optional[str]) -> Dict[str, Any]:
        known = page_user if page_user and page_user.get("id") else self.store.user(handle)
        if known:
            return known
        request_id, client_id = self._ctx()
        try:
            res = self.store.reserve("users/by/username", users=1, handle=handle, reason="resolve_user",
                                     request_id=request_id, client_id=client_id)
        except BudgetRefused as refused:
            raise self._budget_error(refused, web_failure, handle)
        try:
            user = await self.api.user_by_username(handle)
        except ApiResourceError as err:
            self.store.settle(res, http_status=200, error=f"{err.kind}: {err.message}")
            raise self._resource_error(err, handle=handle)
        except ApiCallError as err:
            self.store.settle(res, http_status=err.http_status, error=str(err))
            raise XUnavailable("x.com's logged-out page failed and the X API refused the account lookup",
                               web_failure=web_failure, api_error=err.code, handle=handle)
        self._charge(self.store.settle(res, http_status=200, user_ids=[user["id"]]))
        self.store.remember_user(user, "api")
        return user

    async def _api_timeline(self, handle: str, page_user: Optional[Dict[str, Any]], *, since_id: Optional[str],
                            until_id: Optional[str], reason: str, web_failure: Optional[str]) -> Tuple[List[Post], bool]:
        """One budgeted timeline page: (posts, page came back full)."""
        self._require_api(web_failure, handle=handle)
        user = await self._resolve_user(handle, page_user, web_failure)
        if user.get("protected"):
            raise XAccountProtected(handle, "x.db")
        request_id, client_id = self._ctx()
        try:
            res = self.store.reserve("users/tweets", max_posts=TIMELINE_PAGE, min_posts=TIMELINE_PAGE, handle=handle,
                                     reason=reason, request_id=request_id, client_id=client_id)
        except BudgetRefused as refused:
            raise self._budget_error(refused, web_failure, handle)
        author = {"id": user["id"], "handle": user.get("handle") or handle, "name": user.get("name")}
        try:
            page = await self.api.timeline(user["id"], author, since_id=since_id, until_id=until_id,
                                           max_results=res.posts)
        except ApiResourceError as err:
            self.store.settle(res, http_status=200, error=f"{err.kind}: {err.message}")
            raise self._resource_error(err, handle=handle)
        except ApiCallError as err:
            self.store.settle(res, http_status=err.http_status, error=str(err))
            self._count("api_error")
            raise XUnavailable("x.com's logged-out page failed and the X API could not stand in"
                               if reason == "web_failed" else "the X API could not fill the gap",
                               web_failure=web_failure, api_error=err.code, handle=handle)
        self._charge(self.store.settle(res, http_status=page.http_status, post_ids=[p.id for p in page.posts]))
        self._count("api_timeline_calls")
        return page.posts, page.result_count >= res.posts

    # -------------------------------------------------------------- single post
    async def fetch_post(self, post_id: str, handle_hint: Optional[str]) -> Tuple[Post, List[Post], str]:
        page: Optional[PageRead] = None
        web_failure: Optional[str] = None
        if self.web_health.allow():
            page = await self.web.status(post_id, handle_hint)
            self._log_page("status", post_id, page)
            if page.ok and page.focal is not None:
                self.web_health.record_ok()
                self._count("post_web")
                return page.focal, page.posts, "web"
            if page.kind == "post_missing":
                self.web_health.record_ok()
                web_failure = "post_missing"
            else:
                web_failure = page.kind
                self.web_health.record_failure(f"status:{post_id}", page.kind, page.reason)
        else:
            web_failure = "web_suspended"
        if not self.api.configured:
            if web_failure == "post_missing":
                raise XPostNotFound(post_id, "web")
            self._require_api(web_failure, post_id=post_id)
        request_id, client_id = self._ctx()
        try:
            res = self.store.reserve("tweets/:id", max_posts=1, min_posts=1, reason="post_" + str(web_failure),
                                     request_id=request_id, client_id=client_id)
        except BudgetRefused as refused:
            if web_failure == "post_missing":
                raise XPostNotFound(post_id, "web")
            raise self._budget_error(refused, web_failure, handle_hint)
        known = self.store.user(handle_hint) if handle_hint else None
        author = known or {"handle": handle_hint}
        try:
            post = await self.api.post(post_id, author)
        except ApiResourceError as err:
            self.store.settle(res, http_status=200, error=f"{err.kind}: {err.message}")
            raise self._resource_error(err, post_id=post_id)
        except ApiCallError as err:
            self.store.settle(res, http_status=err.http_status, error=str(err))
            raise XUnavailable("x.com's logged-out page failed and the X API could not stand in",
                               web_failure=web_failure, api_error=err.code, post_id=post_id)
        self._charge(self.store.settle(res, http_status=200, post_ids=[post.id]))
        if not post.handle and post.author_id:
            owner = self.store.user_by_id(post.author_id)
            if owner:
                post.handle, post.name = owner["handle"], owner.get("name")
        self._count("post_api")
        return post, [], "api"

    # -------------------------------------------------------------- observability
    def _log_page(self, what: str, key: str, page: PageRead) -> None:
        level = logging.INFO if page.ok or not page.structural else logging.WARNING
        _log(level, "x page read", page=what, key=key, kind=page.kind, http_status=page.http_status,
             egress=page.egress, bytes=page.n_bytes, ms=page.elapsed_ms, posts=len(page.posts),
             pinned=sum(1 for p in page.posts if p.is_pinned), newest_id=page.posts[0].id if page.posts else None,
             detail=page.reason)

    def health(self) -> Dict[str, Any]:
        return {
            "web": {**self.web_health.snapshot(), "egress_order": self.web.egress_order,
                    "min_interval_sec": self.web.min_interval, "reuse_sec": self.web.reuse_sec,
                    "proxy_configured": bool(self.config.proxy), "stats": self.web.stats},
            "api": {"configured": self.api.configured, "last_ok_age_sec":
                    None if self.api.last_ok_at is None else round(time.time() - self.api.last_ok_at),
                    "last_error": self.api.last_error, "budget": self.store.snapshot()},
            "accounts_known": self.store.users_known(),
            "counters": dict(self.counters),
        }

    async def close(self) -> None:
        await self.web.close()
        await self.api.close()
        await super().close()
