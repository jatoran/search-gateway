from typing import Any, Dict, List, Optional
import logging

import httpx
from bs4 import BeautifulSoup  # lightweight sanitization; optional

from gateway.models.models import ExtractRequestModel, ExtractResult
from gateway.security.url_validator import validate_url
from gateway.security.resource_limits import DEFAULT_LIMITS
from gateway.util.page_detector import detect_page_type, PageType
from gateway.util.extraction import get_extractor, TRAFILATURA_AVAILABLE
import urllib.parse
import urllib.robotparser

logger = logging.getLogger(__name__)


class ProviderError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


# Special error codes for fallback triggering
ERROR_JS_RENDERING_REQUIRED = 460
ERROR_BOT_BLOCKED = 461


class HeadlessAdapter:
    name = "headless"

    def __init__(self):
        self._client: Optional[httpx.AsyncClient] = None
        self._proxy_client: Optional[httpx.AsyncClient] = None
        self._client_timeout = DEFAULT_LIMITS.request_timeout_default
        self._proxy_url: Optional[str] = None      # set by ProviderRegistry
        self._use_proxy_default = False            # set by ProviderRegistry
        self._extractor = None

    @property
    def client(self) -> httpx.AsyncClient:
        """httpx client, routed through the egress/VPN proxy when selected."""
        from gateway.adapters.base import resolve_proxy
        proxy = resolve_proxy(self._proxy_url, self._use_proxy_default)
        if proxy:
            if self._proxy_client is None:
                self._proxy_client = httpx.AsyncClient(timeout=self._client_timeout, proxy=proxy)
            return self._proxy_client
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._client_timeout)
        return self._client

    @property
    def extractor(self):
        """Lazy-load extractor to avoid import issues."""
        if self._extractor is None:
            self._extractor = get_extractor()
        return self._extractor

    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["extract:web", "extract:article"],
            "filters_supported": [],
            "options_supported": ["render", "timeout_ms", "format", "respect_robots", "include_images"],
        }

    async def extract(self, req: ExtractRequestModel) -> List[ExtractResult]:
        out: List[ExtractResult] = []
        
        # Enforce URL limit
        urls = req.urls[:DEFAULT_LIMITS.max_urls_per_extract]
        if len(req.urls) > DEFAULT_LIMITS.max_urls_per_extract:
            logger.warning(f"URL limit exceeded: {len(req.urls)} > {DEFAULT_LIMITS.max_urls_per_extract}")
        
        # Determine render mode and output format
        render_mode = "auto"
        output_format = "text"  # text, markdown, html
        include_images = False
        
        try:
            if req.options:
                if req.options.render:
                    render_mode = req.options.render.lower()
                if hasattr(req.options, 'format') and req.options.format:
                    output_format = req.options.format.lower()
                if hasattr(req.options, 'include_images') and req.options.include_images:
                    include_images = True
        except Exception:
            pass
        
        for url in urls:
            # SSRF Protection: Validate URL before fetching
            validation = validate_url(url)
            if not validation.valid:
                logger.warning(f"URL blocked by SSRF protection: {url} - {validation.reason}")
                out.append(
                    ExtractResult(
                        url=url,
                        title="",
                        content=f"URL blocked: {validation.reason}",
                        content_type="error",
                        rights={"cache_ok": False, "display_ok": False},
                        provider_meta={"error": "ssrf_blocked", "reason": validation.reason},
                    )
                )
                continue
            
            # respect_robots option (default True)
            respect_robots = True
            try:
                if req.options and req.options.respect_robots is not None:
                    respect_robots = bool(req.options.respect_robots)
            except Exception:
                pass
            
            # robots.txt check (best-effort)
            if respect_robots:
                try:
                    rp = urllib.robotparser.RobotFileParser()
                    parsed = urllib.parse.urlparse(url)
                    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
                    robots = await self.client.get(robots_url, headers={"User-Agent": "SearchGateway/1.0"})
                    if robots.status_code == 200:
                        rp.parse(robots.text.splitlines())
                        if not rp.can_fetch("SearchGateway/1.0", url):
                            raise ProviderError(403, "robots_disallow")
                except Exception:
                    pass
            
            # per-request timeout with limits
            timeout = DEFAULT_LIMITS.effective_timeout(
                req.options.timeout_ms if req.options else None
            )
            
            try:
                r = await self.client.get(url, headers={"User-Agent": "SearchGateway/1.0"}, timeout=timeout)
                
                # Page type detection (when render="auto")
                if render_mode == "auto":
                    detection = detect_page_type(r.text, r.status_code)
                    
                    if detection.page_type == PageType.BLOCKED:
                        logger.info(f"Page blocked for {url}: {detection.signals}")
                        raise ProviderError(ERROR_BOT_BLOCKED, f"bot_blocked:{detection.recommendation}")
                    
                    if detection.page_type == PageType.JS_HEAVY:
                        logger.info(f"JS-heavy page detected for {url}: {detection.signals}")
                        raise ProviderError(ERROR_JS_RENDERING_REQUIRED, "js_rendering_required")
                
                if r.status_code >= 400:
                    raise ProviderError(r.status_code, f"headless fetch error: {r.text}")
                
                raw_html = r.text
                
                # Use enhanced extraction when available
                if TRAFILATURA_AVAILABLE and output_format in ("text", "markdown"):
                    extraction = self.extractor.extract_article(
                        raw_html,
                        url=url,
                        include_images=include_images,
                        output_format=output_format,
                    )
                    
                    title = extraction.title
                    content = extraction.content_markdown if output_format == "markdown" else extraction.content
                    lang = extraction.language or self.extractor.detect_language(content[:500]) if content else None
                    pub_date = extraction.date or self.extractor.extract_date(raw_html, url)
                    
                    content_type = "text/markdown" if output_format == "markdown" else "text/plain"
                    
                    out.append(
                        ExtractResult(
                            url=url,
                            title=title,
                            content=content,
                            content_type=content_type,
                            language=lang,
                            fetched_at=None,
                            unsafe_html_removed=True,
                            rights={"cache_ok": False, "display_ok": True, "tos_version": "headless-1.0"},
                            provider_meta={
                                "author": extraction.author,
                                "date": pub_date,
                                "description": extraction.description,
                                "extractor": extraction.extractor,
                                "raw": {"status": r.status_code, "headers": dict(r.headers)},
                            },
                        )
                    )
                else:
                    # Fallback to basic BeautifulSoup extraction
                    title = None
                    try:
                        soup = BeautifulSoup(raw_html, "html.parser")
                        title_tag = soup.find("title")
                        title = title_tag.text.strip() if title_tag else None
                        lang = None
                        try:
                            if soup and soup.html and soup.html.has_attr("lang"):
                                lang = (soup.html.get("lang") or "").split("-")[0].lower() or None
                        except Exception:
                            lang = None
                        for s in soup(["script", "style"]):
                            s.extract()
                        content = soup.get_text("\n").strip()
                        unsafe_removed = True
                    except Exception:
                        content = raw_html
                        unsafe_removed = False
                        lang = None
                    
                    # Post-extraction content quality check (when render="auto")
                    if render_mode == "auto" and len(content) < 100:
                        logger.info(f"Thin content ({len(content)} chars) for {url}, suggesting JS render")
                        raise ProviderError(ERROR_JS_RENDERING_REQUIRED, "thin_content_js_suggested")
                    
                    out.append(
                        ExtractResult(
                            url=url,
                            title=title,
                            content=content,
                            content_type="text/plain",
                            language=lang,
                            fetched_at=None,
                            unsafe_html_removed=unsafe_removed,
                            rights={"cache_ok": False, "display_ok": True, "tos_version": "headless-1.0"},
                            provider_meta={"raw": {"status": r.status_code, "headers": dict(r.headers)}},
                        )
                    )
                    
            except ProviderError:
                raise
            except Exception as e:
                logger.error(f"Fetch error for {url}: {e}")
                raise ProviderError(500, f"fetch_error: {e}")
        
        return out

