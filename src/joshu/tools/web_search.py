"""
Web search tools for Joshu Assistant.

Providers (the `web_search_provider` setting):
    duckduckgo  no key (the ddgs package)
    brave       BRAVE_SEARCH_API_KEY (or BRAVE_API_KEY)
    tavily      TAVILY_API_KEY
    exa         EXA_API_KEY
    searxng     your instance: `searxng_url` or SEARXNG_URL (JSON format enabled)
    auto        SearXNG when its URL is set, else the first of Brave, Tavily
                and Exa with a key, else DuckDuckGo
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

try:
    from ddgs import DDGS

    DDGS_AVAILABLE = True
except ImportError:
    try:  # the package's name before version 9
        from duckduckgo_search import DDGS  # type: ignore[no-redef]

        DDGS_AVAILABLE = True
    except ImportError:
        DDGS = None
        DDGS_AVAILABLE = False
        logger.debug("Web search unavailable: install it with `pip install ddgs`")


PROVIDERS = ("duckduckgo", "brave", "tavily", "exa", "searxng")
KEY_VARIABLES = {
    "brave": ("BRAVE_SEARCH_API_KEY", "BRAVE_API_KEY"),
    "tavily": ("TAVILY_API_KEY",),
    "exa": ("EXA_API_KEY",),
}
SNIPPET_CHARS = 500


def _key(provider: str) -> Optional[str]:
    for name in KEY_VARIABLES.get(provider, ()):
        value = os.getenv(name)
        if value:
            return value
    return None


def _searxng_url() -> str:
    from joshu.core.config import get_config_manager

    configured = str(get_config_manager().get("searxng_url", "") or "")
    return (configured or os.getenv("SEARXNG_URL", "")).rstrip("/")


def resolve_provider(setting: Optional[str] = None) -> str:
    """The provider to use for `setting` (default: the web_search_provider setting)."""
    if setting is None:
        from joshu.core.config import get_config_manager

        setting = str(get_config_manager().get("web_search_provider", "auto") or "auto")
    setting = setting.strip().lower()
    if setting != "auto":
        if setting not in PROVIDERS:
            raise ValueError(
                f"Unknown web_search_provider '{setting}' (use auto or {', '.join(PROVIDERS)})"
            )
        return setting
    if _searxng_url():
        return "searxng"
    for provider in ("brave", "tavily", "exa"):
        if _key(provider):
            return provider
    return "duckduckgo"


def _failure(query: str, provider: str, error: str) -> Dict[str, Any]:
    return {"success": False, "query": query, "results": [], "provider": provider, "error": error}


def _api_search(provider: str, query: str, max_results: int, timeout: int) -> Dict[str, Any]:
    """Brave, Tavily, Exa or SearXNG over HTTP."""
    import httpx

    if provider == "searxng":
        base = _searxng_url()
        if not base:
            return _failure(query, provider, "Set searxng_url (or SEARXNG_URL) to your instance")
    else:
        key = _key(provider)
        if not key:
            needed = " or ".join(KEY_VARIABLES[provider])
            return _failure(query, provider, f"{provider} needs an API key: set {needed}")

    try:
        if provider == "brave":
            response = httpx.get(
                "https://api.search.brave.com/res/v1/web/search",
                params={"q": query, "count": min(max_results, 20)},
                headers={"Accept": "application/json", "X-Subscription-Token": key or ""},
                timeout=timeout,
            )
        elif provider == "tavily":
            response = httpx.post(
                "https://api.tavily.com/search",
                json={"query": query, "max_results": min(max_results, 20)},
                headers={"Authorization": f"Bearer {key}"},
                timeout=timeout,
            )
        elif provider == "exa":
            response = httpx.post(
                "https://api.exa.ai/search",
                json={
                    "query": query,
                    "numResults": min(max_results, 100),
                    "contents": {"highlights": True},
                },
                headers={"x-api-key": key or ""},
                timeout=timeout,
            )
        else:
            response = httpx.get(
                f"{base}/search", params={"q": query, "format": "json"}, timeout=timeout
            )
    except httpx.HTTPError as e:
        return _failure(query, provider, f"Web search failed ({provider}): {e}")

    if response.status_code == 403 and provider == "searxng":
        return _failure(
            query, provider, "SearXNG refused JSON: add json to search.formats in settings.yml"
        )
    if response.status_code >= 400:
        return _failure(
            query,
            provider,
            f"Web search failed ({provider}): HTTP {response.status_code} {response.text[:200]}",
        )
    try:
        data = response.json()
    except ValueError:
        return _failure(query, provider, f"Web search failed ({provider}): not JSON")

    items, snippet_of = _result_items(provider, data)
    results = [
        {
            "title": str(item.get("title") or "No title"),
            "url": str(item.get("url") or ""),
            "snippet": snippet_of(item)[:SNIPPET_CHARS] or "No description available",
        }
        for item in items[:max_results]
        if isinstance(item, dict)
    ]
    return {
        "success": True,
        "query": query,
        "results": results,
        "provider": provider,
        "error": None,
    }


def _result_items(provider: str, data: Any) -> Tuple[List[Any], Any]:
    """The result list in a provider's response, and how to get a snippet from one."""
    if not isinstance(data, dict):
        return [], lambda item: ""
    if provider == "brave":
        items = (data.get("web") or {}).get("results") or []
        return items, lambda item: str(item.get("description") or "")
    if provider == "exa":

        def exa_snippet(item: Dict[str, Any]) -> str:
            highlights = item.get("highlights") or []
            if highlights:
                return " … ".join(str(h) for h in highlights)
            return str(item.get("summary") or item.get("text") or "")

        return data.get("results") or [], exa_snippet
    # tavily and searxng: results with title, url, content
    return data.get("results") or [], lambda item: str(item.get("content") or "")


def search_web(
    query: str, max_results: int = 5, timeout: int = 10, provider: Optional[str] = None
) -> Dict[str, Any]:
    """
    Search the web with the configured provider (see the module docstring).

    Args:
        query: Search query string
        max_results: Maximum number of results to return (default: 5)
        timeout: Timeout in seconds for the search request (default: 10)

    Returns:
        Dictionary containing:
            - success: bool indicating if search was successful
            - query: the original query
            - results: list of result dictionaries with 'title', 'url', 'snippet'
            - provider: the provider used
            - error: error message if success is False
    """
    try:
        name = resolve_provider(provider)
    except ValueError as e:
        return _failure(query, str(provider), str(e))
    if name != "duckduckgo":
        if not query or not query.strip():
            return _failure(query, name, "Search query cannot be empty")
        return _api_search(name, query, max_results, timeout)

    if not DDGS_AVAILABLE:
        logger.error("DuckDuckGo search library not available")
        return {
            "success": False,
            "query": query,
            "results": [],
            "error": "ddgs library not installed. Install with: pip install ddgs",
        }

    if not query or not query.strip():
        logger.warning("Empty search query provided")
        return {
            "success": False,
            "query": query,
            "results": [],
            "error": "Search query cannot be empty",
        }

    try:
        logger.info(f"Searching web for: {query}")

        ddgs = DDGS()

        raw_results = ddgs.text(
            query,
            max_results=max_results,
        )

        results = []
        for item in raw_results:
            result = {
                "title": item.get("title", "No title"),
                "url": item.get("href", item.get("link", "")),
                "snippet": item.get("body", item.get("description", "No description available")),
            }
            results.append(result)

        logger.info(f"Found {len(results)} results for query: {query}")

        return {"success": True, "query": query, "results": results, "error": None}

    except Exception as e:
        error_msg = f"Web search failed: {str(e)}"
        logger.error(error_msg)
        return {"success": False, "query": query, "results": [], "error": error_msg}


def format_search_results(search_response: Dict[str, Any]) -> str:
    """
    Format search results into a human-readable string.

    Args:
        search_response: Response dictionary from search_web()

    Returns:
        Formatted string representation of search results
    """
    if not search_response.get("success"):
        return f"Search failed: {search_response.get('error', 'Unknown error')}"

    results = search_response.get("results", [])
    if not results:
        return f"No results found for query: {search_response.get('query')}"

    output = [f"Search results for: {search_response.get('query')}\n"]

    for idx, result in enumerate(results, 1):
        output.append(f"{idx}. {result['title']}")
        output.append(f"   URL: {result['url']}")
        output.append(f"   {result['snippet']}\n")

    return "\n".join(output)
