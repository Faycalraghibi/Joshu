"""Web search providers: Brave, Tavily, Exa, SearXNG and choosing one."""

import httpx
import pytest

from joshu.core.config import get_config_manager
from joshu.tools import web_search
from joshu.tools.web_search import resolve_provider, search_web

KEYS = ["BRAVE_SEARCH_API_KEY", "BRAVE_API_KEY", "TAVILY_API_KEY", "EXA_API_KEY", "SEARXNG_URL"]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in KEYS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def http(monkeypatch):
    """Record requests and answer them with `reply` (a status and a JSON body)."""
    calls = []
    reply = {"status": 200, "json": {}}

    def respond(method):
        def send(url, **kwargs):
            calls.append({"method": method, "url": url, **kwargs})
            request = httpx.Request(method, url)
            return httpx.Response(reply["status"], json=reply["json"], request=request)

        return send

    monkeypatch.setattr(httpx, "get", respond("GET"))
    monkeypatch.setattr(httpx, "post", respond("POST"))
    return calls, reply


def test_auto_picks_duckduckgo_without_keys():
    assert resolve_provider("auto") == "duckduckgo"


def test_auto_prefers_searxng_then_keyed_apis(monkeypatch):
    monkeypatch.setenv("EXA_API_KEY", "e")
    assert resolve_provider("auto") == "exa"
    monkeypatch.setenv("BRAVE_API_KEY", "b")
    assert resolve_provider("auto") == "brave"
    monkeypatch.setenv("SEARXNG_URL", "http://localhost:8888")
    assert resolve_provider("auto") == "searxng"


def test_setting_picks_the_provider(monkeypatch):
    assert get_config_manager().set("web_search_provider", "tavily")
    assert resolve_provider() == "tavily"
    with pytest.raises(ValueError, match="Unknown web_search_provider"):
        resolve_provider("bing")


def test_brave(monkeypatch, http):
    calls, reply = http
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "brave-key")
    reply["json"] = {
        "web": {"results": [{"title": "T", "url": "https://a", "description": "about a"}]}
    }

    result = search_web("joshu", max_results=30, provider="brave")

    assert result["success"] and result["provider"] == "brave"
    assert result["results"] == [{"title": "T", "url": "https://a", "snippet": "about a"}]
    assert calls[0]["url"] == "https://api.search.brave.com/res/v1/web/search"
    assert calls[0]["params"] == {"q": "joshu", "count": 20}
    assert calls[0]["headers"]["X-Subscription-Token"] == "brave-key"


def test_tavily(monkeypatch, http):
    calls, reply = http
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-k")
    reply["json"] = {"results": [{"title": "T", "url": "https://t", "content": "c" * 900}]}

    result = search_web("q", max_results=3, provider="tavily")

    assert calls[0]["method"] == "POST" and calls[0]["url"] == "https://api.tavily.com/search"
    assert calls[0]["json"] == {"query": "q", "max_results": 3}
    assert calls[0]["headers"]["Authorization"] == "Bearer tvly-k"
    assert len(result["results"][0]["snippet"]) == web_search.SNIPPET_CHARS


def test_exa_uses_highlights(monkeypatch, http):
    calls, reply = http
    monkeypatch.setenv("EXA_API_KEY", "exa-k")
    reply["json"] = {"results": [{"title": "T", "url": "https://e", "highlights": ["one", "two"]}]}

    result = search_web("q", provider="exa")

    assert calls[0]["headers"]["x-api-key"] == "exa-k"
    assert calls[0]["json"]["contents"] == {"highlights": True}
    assert result["results"][0]["snippet"] == "one … two"


def test_searxng(monkeypatch, http):
    calls, reply = http
    assert get_config_manager().set("searxng_url", "http://search.local/")
    reply["json"] = {
        "results": [{"title": f"R{i}", "url": f"https://{i}", "content": "x"} for i in range(9)]
    }

    result = search_web("q", max_results=2, provider="searxng")

    assert calls[0]["url"] == "http://search.local/search"
    assert calls[0]["params"] == {"q": "q", "format": "json"}
    assert [r["title"] for r in result["results"]] == ["R0", "R1"]


def test_searxng_without_json_enabled(monkeypatch, http):
    _, reply = http
    monkeypatch.setenv("SEARXNG_URL", "http://search.local")
    reply["status"] = 403

    result = search_web("q", provider="searxng")

    assert not result["success"] and "search.formats" in result["error"]


def test_missing_key_and_http_errors(monkeypatch, http):
    _, reply = http
    assert "TAVILY_API_KEY" in search_web("q", provider="tavily")["error"]

    monkeypatch.setenv("TAVILY_API_KEY", "k")
    reply["status"] = 401
    reply["json"] = {"detail": "bad key"}
    result = search_web("q", provider="tavily")

    assert not result["success"] and "HTTP 401" in result["error"]


def test_empty_query_is_refused_before_any_request(monkeypatch, http):
    calls, _ = http
    monkeypatch.setenv("BRAVE_API_KEY", "b")

    assert not search_web("  ", provider="brave")["success"]
    assert calls == []
