"""
GitHub adapter for Search Gateway.

Access to code search, repositories, and issues via GitHub API.
API key optional but recommended for higher rate limits.
"""

from typing import Any, Dict, List, Optional
import logging

from gateway.models.models import SearchRequestModel, SearchResult
from gateway.adapters.base import BaseAdapter, AdapterConfig, ProviderError

logger = logging.getLogger(__name__)


class GitHubAdapter(BaseAdapter):
    """
    GitHub adapter for code and repository search.
    
    Supports:
    - search:code - Search code in repositories
    - search:repo - Search repositories
    - search:issues - Search issues and PRs
    - fetch:repo - Get repository details
    
    API Key: GITHUB_TOKEN (optional, higher rate limits)
    Without token: 10 req/min
    With token: 30 req/min
    """
    
    name = "github"
    base_url = "https://api.github.com"
    
    def __init__(self, token: Optional[str] = None, config: Optional[AdapterConfig] = None):
        super().__init__(config or AdapterConfig(name=self.name, timeout=15.0))
        self.token = token
    
    def capabilities(self) -> Dict[str, Any]:
        return {
            "ops": ["search:code", "search:repo", "search:issues", "fetch:repo"],
            "filters_supported": ["language", "user", "org", "stars_min", "forks_min", "license"],
            "options_supported": ["max_results", "sort", "order"],
        }
    
    def _headers(self) -> Dict[str, str]:
        """Get request headers."""
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers
    
    async def search_code(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Search code in repositories.
        
        Args:
            req: Search request with query
            
        Returns:
            List of SearchResult with code matches
        """
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 100)
        
        # Build query with filters
        query = req.query
        if req.filters:
            if hasattr(req.filters, 'language') and req.filters.language:
                query += f" language:{req.filters.language}"
            if hasattr(req.filters, 'user') and req.filters.user:
                query += f" user:{req.filters.user}"
            if hasattr(req.filters, 'org') and req.filters.org:
                query += f" org:{req.filters.org}"
        
        params = {
            "q": query,
            "per_page": max_results,
        }
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/search/code",
            params=params,
            headers=self._headers(),
        )
        
        if response.status_code == 403:
            raise ProviderError(
                status_code=403,
                message="GitHub rate limit exceeded or token required",
                provider=self.name
            )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"GitHub code search failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        items = []
        
        for item in data.get("items", []):
            repo = item.get("repository", {})
            items.append(
                SearchResult(
                    url=item.get("html_url"),
                    title=f"{repo.get('full_name')}/{item.get('name')}",
                    snippet=f"Path: {item.get('path')}",
                    result_type="code",
                    source="GitHub",
                    rights={"cache_ok": False, "display_ok": True, "tos_version": "github-2025"},
                    provider_meta={
                        "path": item.get("path"),
                        "sha": item.get("sha"),
                        "repo": repo.get("full_name"),
                        "repo_url": repo.get("html_url"),
                        "raw": item,
                    },
                )
            )
        
        return items
    
    async def search_repos(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Search repositories.
        
        Args:
            req: Search request with query
            
        Returns:
            List of SearchResult with repo info
        """
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 100)
        
        # Build query with filters
        query = req.query
        if req.filters:
            if hasattr(req.filters, 'language') and req.filters.language:
                query += f" language:{req.filters.language}"
            if hasattr(req.filters, 'stars_min') and req.filters.stars_min:
                query += f" stars:>={req.filters.stars_min}"
            if hasattr(req.filters, 'forks_min') and req.filters.forks_min:
                query += f" forks:>={req.filters.forks_min}"
            if hasattr(req.filters, 'license') and req.filters.license:
                query += f" license:{req.filters.license}"
        
        params = {
            "q": query,
            "per_page": max_results,
            "sort": "stars",
            "order": "desc",
        }
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/search/repositories",
            params=params,
            headers=self._headers(),
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"GitHub repo search failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        items = []
        
        for repo in data.get("items", []):
            items.append(
                SearchResult(
                    url=repo.get("html_url"),
                    title=repo.get("full_name"),
                    snippet=repo.get("description") or "",
                    result_type="repo",
                    source="GitHub",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "github-2025"},
                    provider_meta={
                        "stars": repo.get("stargazers_count"),
                        "forks": repo.get("forks_count"),
                        "language": repo.get("language"),
                        "license": repo.get("license", {}).get("spdx_id") if repo.get("license") else None,
                        "topics": repo.get("topics", []),
                        "updated_at": repo.get("updated_at"),
                        "raw": repo,
                    },
                )
            )
        
        return items
    
    async def search(self, req: SearchRequestModel) -> List[SearchResult]:
        """Default search - searches repositories."""
        return await self.search_repos(req)
    
    async def search_issues(self, req: SearchRequestModel) -> List[SearchResult]:
        """
        Search issues and pull requests.
        
        Args:
            req: Search request with query
            
        Returns:
            List of SearchResult with issue info
        """
        max_results = 10
        if req.options and req.options.max_results:
            max_results = min(req.options.max_results, 100)
        
        params = {
            "q": req.query,
            "per_page": max_results,
        }
        
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/search/issues",
            params=params,
            headers=self._headers(),
        )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"GitHub issues search failed: {response.text[:500]}",
                provider=self.name
            )
        
        data = response.json()
        items = []
        
        for issue in data.get("items", []):
            is_pr = "pull_request" in issue
            items.append(
                SearchResult(
                    url=issue.get("html_url"),
                    title=issue.get("title"),
                    snippet=issue.get("body", "")[:500] if issue.get("body") else "",
                    result_type="issue" if not is_pr else "pull_request",
                    source="GitHub",
                    rights={"cache_ok": True, "display_ok": True, "tos_version": "github-2025"},
                    provider_meta={
                        "number": issue.get("number"),
                        "state": issue.get("state"),
                        "is_pr": is_pr,
                        "user": issue.get("user", {}).get("login"),
                        "labels": [l.get("name") for l in issue.get("labels", [])],
                        "comments": issue.get("comments"),
                        "created_at": issue.get("created_at"),
                        "raw": issue,
                    },
                )
            )
        
        return items
    
    async def fetch_repo(self, owner: str, repo: str) -> Dict[str, Any]:
        """
        Fetch repository details.
        
        Args:
            owner: Repository owner
            repo: Repository name
            
        Returns:
            Repository data dict
        """
        response = await self._request_with_retry(
            "GET",
            f"{self.base_url}/repos/{owner}/{repo}",
            headers=self._headers(),
        )
        
        if response.status_code == 404:
            raise ProviderError(
                status_code=404,
                message=f"Repository not found: {owner}/{repo}",
                provider=self.name
            )
        
        if response.status_code >= 400:
            raise ProviderError(
                status_code=response.status_code,
                message=f"GitHub repo fetch failed: {response.text[:500]}",
                provider=self.name
            )
        
        return response.json()
