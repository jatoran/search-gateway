"""
Lemmy adapter for Search Gateway.

Access to federated link aggregator communities (Reddit alternative).
No API key required.
"""

from typing import Any, Dict, List, Optional
import logging

from gateway.models.models import SearchRequestModel, SearchResult
from gateway.adapters.base import NoAuthAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class LemmyAdapter(NoAuthAdapter):
    """
    Lemmy adapter for federated community search.
    
    Supports:
    - search:social - Search posts, communities, users
    - fetch:community - Get community posts
    - fetch:post - Get post with comments
    
    No API key required.
    Default instance: lemmy.ml (can be configured)
    """
    
    name = "lemmy"
    user_agent = "SearchGateway/1.0"
    
    def __init__(
        self, 
        instance_url: str = "https://lemmy.ml",
        config: Optional[AdapterConfig] = None,
    ):
        super().__init__(config or AdapterConfig(name=self.name, timeout=15.0))
        self.base_url = f"{instance_url.rstrip('/')}/api/v3"
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:social", "fetch:community", "fetch:post"],
            "filters_supported": ["community", "type", "sort", "time"],
            "options_supported": ["max_results", "page"],
        }
    
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Search posts and communities.
        
        Args:
            req: Search request with query
            
        Returns:
            List of SearchResult with post/community info
        """
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 50)
        
        params = {
            "q": req.query,
            "type_": "Posts",  # Posts, Comments, Communities, Users, All
            "limit": max_results,
            "sort": "TopAll",
        }
        
        # Apply filters
        if req.filters:
            if hasattr(req.filters, 'community') and req.filters.community:
                params["community_name"] = req.filters.community
            if hasattr(req.filters, 'type') and req.filters.type:
                params["type_"] = req.filters.type
            if hasattr(req.filters, 'sort') and req.filters.sort:
                params["sort"] = req.filters.sort
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/search",
            params=params,
            headers=self._default_headers(),
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Lemmy search failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        return self._parse_posts(data.get("posts", []))
    
    async def fetch_community(
        self,
        community_name: str,
        sort: str = "Hot",
        limit: int = 25,
    ) -> List[SearchResult]:
        """
        Fetch posts from a community.
        
        Args:
            community_name: Community name (e.g., "python")
            sort: Hot, New, Old, TopDay, TopWeek, TopMonth, TopYear, TopAll
            limit: Number of posts
            
        Returns:
            List of SearchResult with post info
        """
        params = {
            "community_name": community_name,
            "sort": sort,
            "limit": min(limit, 50),
        }
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/post/list",
            params=params,
            headers=self._default_headers(),
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Lemmy community fetch failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        return self._parse_posts(data.get("posts", []))
    
    async def fetch_post(self, post_id: int) -> Dict[str, Any]:
        """
        Fetch a post with comments.
        
        Args:
            post_id: Post ID
            
        Returns:
            Post data with comments
        """
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/post",
            params={"id": post_id},
            headers=self._default_headers(),
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Lemmy post fetch failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        return {
            "post": data.get("post_view", {}).get("post", {}),
            "community": data.get("post_view", {}).get("community", {}),
            "comments": data.get("comments", []),
        }
    
    async def list_communities(self, sort: str = "TopAll", limit: int = 25) -> List[Dict[str, Any]]:
        """
        List communities.
        
        Args:
            sort: Hot, New, Old, TopDay, etc.
            limit: Number of communities
            
        Returns:
            List of community info dicts
        """
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/community/list",
            params={"sort": sort, "limit": min(limit, 50)},
            headers=self._default_headers(),
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"Lemmy communities failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        return data.get("communities", [])
    
    def _parse_posts(self, posts: List[Dict[str, Any]]) -> List[SearchResult]:
        """Parse Lemmy post objects into SearchResult list."""
        items = []
        for post_view in posts:
            post = post_view.get("post", {})
            community = post_view.get("community", {})
            creator = post_view.get("creator", {})
            counts = post_view.get("counts", {})
            
            # Build snippet
            snippet = post.get("body", "")[:500] if post.get("body") else ""
            if not snippet and post.get("url"):
                snippet = f"Link: {post.get('url')}"
            
            items.append(
                SearchResult(
                    url=post.get("ap_id", f"https://lemmy.ml/post/{post.get('id')}"),
                    title=post.get("name"),
                    snippet=snippet,
                    result_type="post",
                    source="Lemmy",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "lemmy-agpl"},
                    provider_meta={
                        "id": post.get("id"),
                        "community": community.get("name"),
                        "community_title": community.get("title"),
                        "creator": creator.get("name"),
                        "score": counts.get("score"),
                        "upvotes": counts.get("upvotes"),
                        "downvotes": counts.get("downvotes"),
                        "comments": counts.get("comments"),
                        "url": post.get("url"),
                        "thumbnail_url": post.get("thumbnail_url"),
                        "published": post.get("published"),
                        "raw": post_view,
                    },
                )
            )
        
        return items
