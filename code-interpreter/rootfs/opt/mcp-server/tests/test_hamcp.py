import asyncio
import json
import contextlib

import httpx
import pytest
from mcp import types

import hamcp
from hamcp import HaToolError, HaUnavailable, HomeAssistant


def text(*parts):
    return [types.TextContent(type="text", text=p) for p in parts]


def test_unwrap_prefers_structured_then_json_then_text():
    assert hamcp.unwrap(types.CallToolResult(content=text("{}"), structuredContent={"a": 1})) == {"a": 1}
    assert hamcp.unwrap(types.CallToolResult(content=text('{"b": [1]}'))) == {"b": [1]}
    assert hamcp.unwrap(types.CallToolResult(content=text("plain words"))) == "plain words"
    with pytest.raises(HaToolError, match="no device"):
        hamcp.unwrap(types.CallToolResult(content=text("no device"), isError=True))


def test_describe_treats_undeclared_as_writing_and_destructive():
    bare = types.Tool(name="x__y", inputSchema={"type": "object"})
    ro = types.Tool(name="a__b", inputSchema={}, annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False))
    assert hamcp.describe(bare)["read_only"] is False and hamcp.describe(bare)["destructive"] is True
    assert hamcp.describe(ro)["read_only"] is True and hamcp.describe(ro)["destructive"] is False


USERS = [
    {"id": "owner", "is_active": True, "system_generated": False, "group_ids": ["system-admin"]},
    {"id": "supervisor", "is_active": True, "system_generated": True, "group_ids": ["system-admin"]},
    {"id": "kid", "is_active": True, "system_generated": False, "group_ids": ["system-users"]},
    {"id": "gone", "is_active": False, "system_generated": False, "group_ids": ["system-admin"]},
]


class Clock:
    t = 0.0

    def __call__(self):
        return self.t


def ha_with(users=USERS, fail=False):
    ha = HomeAssistant(token="t", clock=Clock())
    ha.fetches = 0

    async def fetch():
        ha.fetches += 1
        if fail:
            raise HaUnavailable("down")
        return users

    ha._fetch_users = fetch
    return ha


@pytest.mark.parametrize("user,admin", [("owner", True), ("supervisor", False), ("kid", False),
                                        ("gone", False), ("stranger", False), (None, False)])
def test_only_active_human_admins_are_admins(user, admin):
    assert asyncio.run(ha_with().is_admin(user)) is admin


USERS_NAMED = USERS + [
    {"id": "u-bob", "username": "bob", "name": "Bob", "is_active": True, "system_generated": False, "group_ids": []},
    {"id": "u-bob2", "username": "robert", "name": "Bob", "is_active": True, "system_generated": False, "group_ids": []},
    {"id": "u-ann", "username": "ann", "name": "Ann Lee", "is_active": True, "system_generated": False, "group_ids": []},
    {"id": "u-old", "username": "old", "name": "Old", "is_active": False, "system_generated": False, "group_ids": []},
]


@pytest.mark.parametrize("who,uid", [("ann", "u-ann"), ("ANN LEE", "u-ann"), ("u-ann", "u-ann"), ("robert", "u-bob2"),
                                     ("u-bob", "u-bob"), ("kid", "kid")])
def test_find_user_by_username_name_or_id(who, uid):
    assert asyncio.run(ha_with(USERS_NAMED).find_user(who)) == uid


@pytest.mark.parametrize("who,why", [("Bob", "2 Home Assistant users"), ("old", "no active"), ("supervisor", "no active"),
                                     ("", "no active"), ("nobody", "no active")])
def test_find_user_refuses_ambiguous_inactive_and_system_users(who, why):
    with pytest.raises(LookupError, match=why):
        asyncio.run(ha_with(USERS_NAMED).find_user(who))


def test_find_user_when_home_assistant_is_down():
    with pytest.raises(HaUnavailable):
        asyncio.run(ha_with(fail=True).find_user("ann"))


def test_user_lookup_is_cached_and_failure_means_not_admin():
    ha = ha_with()

    async def go():
        await ha.is_admin("owner")
        await ha.is_admin("kid")
        ha.clock.t = hamcp.CACHE_S + 1
        await ha.is_admin("owner")

    asyncio.run(go())
    assert ha.fetches == 2
    assert asyncio.run(ha_with(fail=True).is_admin("owner")) is False


def test_tools_are_cached_per_api_and_unknown_apis_refused():
    ha = HomeAssistant(token="t", clock=Clock())
    opened = []

    class Session:
        async def list_tools(self):
            return types.ListToolsResult(tools=[types.Tool(name="intent__HassTurnOn", inputSchema={})])

    @contextlib.asynccontextmanager
    async def session(api, timeout_s):
        opened.append(api)
        yield Session()

    ha._session = session

    async def go():
        a = await ha.tools("assist")
        await ha.tools("assist")
        ha.clock.t = hamcp.CACHE_S + 1
        await ha.tools("assist")
        return a

    assert asyncio.run(go())[0]["name"] == "intent__HassTurnOn"
    assert opened == ["assist", "assist"]
    with pytest.raises(ValueError):  # not an API id at all; which ids a cell may use is plugins.py's call
        asyncio.run(ha.tools("../config"))


def test_why_names_the_missing_integration_and_token_problems():
    def status(code):
        req = httpx.Request("POST", "http://supervisor/core/api/mcp/assist")
        return httpx.HTTPStatusError("x", request=req, response=httpx.Response(code, request=req))

    assert "Model Context Protocol Server integration" in HomeAssistant._why(status(404))
    assert "refused the app's token (401)" in HomeAssistant._why(ExceptionGroup("g", [status(401)]))
    assert "unreachable" in HomeAssistant._why(OSError("no route"))


def test_no_token_is_unavailable_not_a_crash():
    with pytest.raises(HaUnavailable, match="outside Home Assistant"):
        asyncio.run(HomeAssistant(token="").tools("assist"))


def test_generate_data_posts_to_ai_task_and_returns_the_data(monkeypatch):
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        seen["auth"] = request.headers["authorization"]
        return httpx.Response(200, json={"service_response": {"conversation_id": "c", "data": {"save": False}}})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    ha = HomeAssistant(token="t", base="http://supervisor/core")
    out = asyncio.run(ha.generate_data("task", "do it", {"save": {"selector": {"boolean": {}}}}))
    assert out == {"save": False}
    assert seen["url"] == "http://supervisor/core/api/services/ai_task/generate_data?return_response"
    assert "entity_id" not in seen["body"] and seen["auth"] == "Bearer t"
    asyncio.run(ha.generate_data("task", "do it", {}, entity_id="ai_task.claude_ai_task"))
    assert seen["body"]["entity_id"] == "ai_task.claude_ai_task"


def test_plugin_results_are_taken_out_of_home_assistants_envelope():
    rows = [{"title": "x"}]
    assert hamcp.unwrap_plugin({"content": [{"type": "text", "text": json.dumps(rows)}]}) == rows
    assert hamcp.unwrap_plugin({"content": [{"type": "text", "text": "plain"}]}) == "plain"
    assert hamcp.unwrap_plugin({"content": [], "structuredContent": {"a": 1}}) == {"a": 1}
    image = {"content": [{"type": "image", "data": "..."}]}
    assert hamcp.unwrap_plugin(image) == image["content"]
    assert hamcp.unwrap_plugin({"content": [1], "other": 2}) == {"content": [1], "other": 2}  # not an envelope
    with pytest.raises(HaToolError, match="Fact not found"):
        hamcp.unwrap_plugin({"content": [{"type": "text", "text": "Fact not found: x"}], "isError": True})


def test_results_are_unwrapped_for_plugin_apis_and_enriched_for_assist():
    envelope = types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps({"content": [
        {"type": "text", "text": "[1, 2]"}]}))])
    assert hamcp._value("wardrowbe__X", "wardrowbe__get_latest_outfit", envelope) == [1, 2]
    assert hamcp._value("assist", "intent__HassTurnOn", envelope) == {"content": [{"type": "text", "text": "[1, 2]"}]}


@pytest.mark.parametrize("api,ok", [("assist", True), ("homeassistant", True), ("mcp-01KYW9YR29S3RJZ0RH6RVWCWRT", True),
                                    ("wardrowbe__01KXR8H9T6QN4SRQCEQWRFBQ7W", True), ("", False), ("mcp-../x", False),
                                    ("a/b", False), ("a b", False), ("x" * 101, False)])
def test_api_ids_are_checked_for_shape(api, ok):
    # Which APIs a cell may reach is plugins.py's decision; this only keeps the URL path sane.
    if ok:
        hamcp.check_api(api)
    else:
        with pytest.raises(ValueError):
            hamcp.check_api(api)


def test_mcp_servers_lists_the_mcp_client_entries(monkeypatch):
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        return httpx.Response(200, json=[
            {"entry_id": "A", "domain": "mcp", "title": "Memory", "state": "loaded", "source": "user"},
            {"entry_id": "B", "domain": "mcp_server", "title": "Assist", "state": "loaded"}])

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    out = asyncio.run(HomeAssistant(token="t").mcp_servers())
    assert out == [{"entry_id": "A", "title": "Memory", "state": "loaded"}]
    assert seen["url"] == "http://supervisor/core/api/config/config_entries/entry?domain=mcp"


def test_reload_own_entries_reloads_only_the_apps_discovered_entries(monkeypatch):
    posted = []

    def handler(request):
        if request.url.path == "/addons/self/info":
            return httpx.Response(200, json={"data": {"name": "Code Interpreter"}})
        if request.method == "POST":
            posted.append(request.url.path)
            return httpx.Response(200, json={"require_restart": False})
        return httpx.Response(200, json=[
            {"entry_id": "A", "domain": "mcp", "title": "Code Interpreter", "source": "hassio"},
            {"entry_id": "B", "domain": "mcp", "title": "Code Interpreter", "source": "user"},
            {"entry_id": "C", "domain": "mcp", "title": "Memory", "source": "hassio"}])

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    assert asyncio.run(HomeAssistant(token="t").reload_own_entries()) == ["A"]
    assert posted == ["/core/api/config/config_entries/entry/A/reload"]


def test_reload_own_entries_reports_a_refused_reload(monkeypatch):
    def handler(request):
        if request.url.path == "/addons/self/info":
            return httpx.Response(200, json={"data": {"name": "CI"}})
        if request.method == "POST":
            return httpx.Response(401)
        return httpx.Response(200, json=[{"entry_id": "A", "domain": "mcp", "title": "CI", "source": "hassio"}])

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    with pytest.raises(HaUnavailable, match="401"):
        asyncio.run(HomeAssistant(token="t").reload_own_entries())


def test_generate_data_network_errors_are_unavailable(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("connection refused", request=request)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    with pytest.raises(HaUnavailable, match="ConnectError"):
        asyncio.run(HomeAssistant(token="t").generate_data("task", "do it", {}))


LIVE = (
    "Live Context: An overview of the areas and the devices in this smart home:\n"
    "- names: TV light, Ambient\n"
    "  domain: light\n"
    "  state: 'on'\n"
    "  areas: Living room\n"
    "  attributes:\n"
    "    brightness: '13'\n"
    "- names: Kitchen\n"
    "  domain: light\n"
    "  state: 'off'\n"
    "- names: Purifier filter\n"
    "  domain: sensor\n"
    "  state: '94'\n"
)


def test_live_context_gets_parsed_entities_beside_the_text():
    v = hamcp.enrich(hamcp.LIVE_CONTEXT, {"result": LIVE})
    assert v["result"] == LIVE  # the text stays
    assert [e["names"] for e in v["entities"] if e["domain"] == "light" and e["state"] == "on"] == ["TV light, Ambient"]
    assert v["entities"][0]["attributes"] == {"brightness": "13"}
    assert all(isinstance(e["state"], str) for e in v["entities"])  # 'on' stays a string, not True


@pytest.mark.parametrize("name,value", [
    ("llm__GetDateTime", {"date": "2026-11-27"}),
    (hamcp.LIVE_CONTEXT, {"result": "No entities are exposed."}),
    (hamcp.LIVE_CONTEXT, {"result": "Live Context:\n- [unbalanced"}),
    (hamcp.LIVE_CONTEXT, "plain text"),
])
def test_anything_else_is_left_as_it_was(name, value):
    assert hamcp.enrich(name, value) == value


def test_a_tool_that_refuses_its_arguments_is_a_tool_error_not_unreachable():
    from mcp.shared.exceptions import McpError
    from mcp.types import ErrorData

    from hamcp import CallPool

    class Session:
        async def call_tool(self, name, args, read_timeout_seconds=None):
            raise McpError(ErrorData(code=-32602, message="'range'"))

    ha = HomeAssistant(token="t")

    @contextlib.asynccontextmanager
    async def session(api, timeout_s):
        yield Session()

    ha._session = session

    async def run():
        pool = CallPool(ha)
        with pytest.raises(HaToolError, match="kr__forecast rejected the call: 'range'"):
            await pool.call("mcp-K1", "kr__forecast", {}, 5)
        assert "mcp-K1" in pool._open  # Home Assistant answered: the session stays open
        await pool.close()
        with pytest.raises(HaToolError, match="rejected the call"):
            await ha.call("mcp-K1", "kr__forecast", {}, 5)

    asyncio.run(run())
