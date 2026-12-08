"""Home Assistant's MCP Server, on behalf of the person in the conversation
(SPEC-code-mode §3.5).

The app's SUPERVISOR_TOKEN is an admin token: it would reach every API. So
the app decides what a caller gets: everyone the Assist API ("assist",
bounded by the entities exposed to Assist), admins also the read-only tools
of the Home Assistant API ("homeassistant"). Only these two APIs are used:
the MCP client integration registers an API for each MCP server it reaches,
this app included, so "all APIs" would call back into ourselves.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from datetime import timedelta
from typing import Any

log = logging.getLogger("mcp-server")

BASE = "http://supervisor/core"
ASSIST, ADMIN = "assist", "homeassistant"
APIS = (ASSIST, ADMIN)
CACHE_S = 60.0
ADMIN_GROUP = "system-admin"
# An LLM API id as Home Assistant's MCP Server serves it (/api/mcp/<id>), for
# plugins (SPEC-code-mode §3.12): "mcp-<entry id>" for each MCP server the MCP
# client integration reaches, "<domain>__<entry id>" or the like for other
# integrations' APIs. Which ones a cell may use is decided by plugins.py.
API_ID = re.compile(r"^[A-Za-z0-9_-]{1,100}$")


def check_api(api: str) -> None:
    if api not in APIS and not API_ID.match(api):
        raise ValueError(f"unknown API {api!r}")


class HaUnavailable(RuntimeError):
    """Home Assistant could not be asked (no token, no MCP Server integration, …)."""


class HaToolError(RuntimeError):
    """The tool ran and reported an error."""


def unwrap(result) -> Any:
    """A tool result as a value: structured content, else JSON text, else text."""
    if result.isError:
        text = " ".join(c.text for c in result.content if getattr(c, "type", "") == "text")
        raise HaToolError(text or "the tool reported an error")
    if result.structuredContent is not None:
        return result.structuredContent
    texts = [c.text for c in result.content if getattr(c, "type", "") == "text"]
    if texts and len(texts) == len(result.content):
        joined = "\n".join(texts)
        try:
            return json.loads(joined)
        except ValueError:
            return joined
    return [c.model_dump(mode="json") for c in result.content]


def unwrap_plugin(value: Any) -> Any:
    """Home Assistant's MCP Server hands back a plugin server's whole tool
    result as JSON text ({"content": [...], "structuredContent"?, "isError"?}):
    take the value out of it as unwrap() does. Anything else stays as it was."""
    if not (isinstance(value, dict) and isinstance(value.get("content"), list)
            and set(value) <= {"content", "structuredContent", "isError"}):
        return value
    texts = [c.get("text") for c in value["content"] if isinstance(c, dict) and c.get("type") == "text"]
    if value.get("isError"):
        raise HaToolError(" ".join(t for t in texts if isinstance(t, str)) or "the tool reported an error")
    if value.get("structuredContent") is not None:
        return value["structuredContent"]
    if texts and len(texts) == len(value["content"]) and all(isinstance(t, str) for t in texts):
        joined = "\n".join(texts)
        try:
            return json.loads(joined)
        except ValueError:
            return joined
    return value["content"]


def rejected(name: str, e: Exception) -> Exception:
    """A JSON-RPC error answering a tool call (McpError) means Home Assistant
    answered: the tool refused its arguments or failed. Report it as the
    tool's error, not as Home Assistant being unreachable, so the cell fixes
    the call instead of giving up."""
    from mcp.shared.exceptions import McpError

    if isinstance(e, McpError):
        return HaToolError(f"{name} rejected the call: {e} (see its input_schema with find(\"select:{name}\"))")
    return e


def _value(api: str, name: str, result) -> Any:
    value = unwrap(result)
    return enrich(name, value) if api in APIS else unwrap_plugin(value)


LIVE_CONTEXT = "homeassistant__GetLiveContext"


def enrich(name: str, value: Any) -> Any:
    """GetLiveContext returns {"result": "<header>:\\n<YAML list>"}: add the
    same entities parsed, so cells filter objects instead of matching text.
    The text stays; anything unexpected leaves the value as it was."""
    if name != LIVE_CONTEXT or not isinstance(value, dict) or not isinstance(value.get("result"), str):
        return value
    import yaml

    _, sep, body = value["result"].partition("\n")
    try:
        entities = yaml.safe_load(body) if sep else None
    except yaml.YAMLError:
        return value
    if not isinstance(entities, list) or not all(isinstance(e, dict) for e in entities):
        return value
    return {**value, "entities": entities}


def describe(tool) -> dict:
    a = tool.annotations
    return {
        "name": tool.name,
        "description": tool.description or "",
        "input_schema": tool.inputSchema,
        # Undeclared counts as the least safe case, as in Home Assistant itself.
        "read_only": bool(a and a.readOnlyHint),
        "destructive": not (a and a.destructiveHint is False),
    }


class HomeAssistant:
    def __init__(self, token: str | None = None, base: str = BASE, clock=time.monotonic) -> None:
        self.token = token if token is not None else os.environ.get("SUPERVISOR_TOKEN", "")
        self.base = base
        self.clock = clock
        self._tools: dict[str, tuple[float, list[dict]]] = {}
        self._users: tuple[float, dict[str, dict]] | None = None

    @contextlib.asynccontextmanager
    async def _session(self, api: str, timeout_s: float):
        import httpx
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        if not self.token:
            raise HaUnavailable("no Supervisor token: the app runs outside Home Assistant")
        url = f"{self.base}/api/mcp/{api}"
        # The SDK turns a 404 into "Session terminated": keep the HTTP status to say why.
        statuses: list[int] = []

        async def seen(response: httpx.Response) -> None:
            statuses.append(response.status_code)

        http = httpx.AsyncClient(headers={"Authorization": f"Bearer {self.token}"}, timeout=timeout_s,
                                 event_hooks={"response": [seen]})
        try:
            async with http, streamable_http_client(url=url, http_client=http) as (r, w, _):
                async with ClientSession(r, w, read_timeout_seconds=timedelta(seconds=timeout_s)) as s:
                    await s.initialize()
                    yield s
        except Exception as e:  # httpx errors, anyio groups: one message the cell can act on
            inner = self._first(e)
            if isinstance(inner, HaToolError):  # raised by unwrap() inside the session's task group
                raise inner from None
            failed = next((s for s in reversed(statuses) if s >= 400), None)
            if failed == 404 and api not in APIS:
                raise HaUnavailable(f"Home Assistant has no API {api} (404)") from None
            raise HaUnavailable(self._why(inner, failed)) from None

    @staticmethod
    def _first(e: BaseException) -> BaseException:
        while isinstance(e, BaseExceptionGroup) and e.exceptions:
            e = e.exceptions[0]
        return e

    @staticmethod
    def _why(e: BaseException, status: int | None = None) -> str:
        e = HomeAssistant._first(e)
        status = getattr(getattr(e, "response", None), "status_code", None) or status
        if status == 404:
            return "Home Assistant has no MCP Server: add the Model Context Protocol Server integration"
        if status in (401, 403):
            return f"Home Assistant refused the app's token ({status})"
        return f"Home Assistant MCP Server unreachable: {type(e).__name__}: {e}"

    async def tools(self, api: str) -> list[dict]:
        check_api(api)
        hit = self._tools.get(api)
        if hit and self.clock() - hit[0] < CACHE_S:
            return hit[1]
        async with self._session(api, 15) as s:
            listed = [describe(t) for t in (await s.list_tools()).tools]
        self._tools[api] = (self.clock(), listed)
        return listed

    async def call(self, api: str, name: str, args: dict, timeout_s: float) -> Any:
        check_api(api)
        async with self._session(api, timeout_s) as s:
            try:
                result = await s.call_tool(name, args, read_timeout_seconds=timedelta(seconds=timeout_s))
            except Exception as e:  # noqa: BLE001 - anything else goes on to _session as before
                raise rejected(name, e) from None
            return _value(api, name, result)

    async def _action(self, action: str, body: dict, timeout_s: float, response: bool = False):
        """Call a Home Assistant action ("domain/service") over REST."""
        import httpx

        if not self.token:
            raise HaUnavailable("no Supervisor token")
        url = f"{self.base}/api/services/{action}" + ("?return_response" if response else "")
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as http:
                r = await http.post(url, headers={"Authorization": f"Bearer {self.token}"}, json=body)
        except httpx.HTTPError as e:  # Home Assistant restarting, the model too slow, …
            raise HaUnavailable(f"{action.replace('/', '.')}: {type(e).__name__}: {e}") from None
        if r.status_code != 200:
            raise HaUnavailable(f"{action.replace('/', '.')} failed ({r.status_code}): {r.text[:200]}")
        return r.json()

    async def generate_data(self, task_name: str, instructions: str, structure: dict,
                            entity_id: str | None = None, timeout_s: float = 120) -> dict:
        """ai_task.generate_data; entity_id None = Home Assistant's preferred AI Task entity."""
        body = {"task_name": task_name, "instructions": instructions, "structure": structure}
        if entity_id:
            body["entity_id"] = entity_id
        out = await self._action("ai_task/generate_data", body, timeout_s, response=True)
        return (out.get("service_response") or {}).get("data") or {}

    async def notify(self, notification_id: str, title: str, message: str) -> None:
        """A persistent notification (every Home Assistant user sees it)."""
        await self._action("persistent_notification/create",
                           {"notification_id": notification_id, "title": title, "message": message}, 15)

    async def dismiss(self, notification_id: str) -> None:
        await self._action("persistent_notification/dismiss", {"notification_id": notification_id}, 15)

    async def mcp_servers(self) -> list[dict]:
        """The MCP client integration's config entries: the MCP servers Home
        Assistant reaches, each with an API of its own."""
        import httpx

        if not self.token:
            raise HaUnavailable("no Supervisor token")
        try:
            async with httpx.AsyncClient(timeout=15) as http:
                r = await http.get(f"{self.base}/api/config/config_entries/entry", params={"domain": "mcp"},
                                   headers={"Authorization": f"Bearer {self.token}"})
        except httpx.HTTPError as e:
            raise HaUnavailable(f"config entries: {type(e).__name__}: {e}") from None
        if r.status_code != 200:
            raise HaUnavailable(f"config entries failed ({r.status_code}): {r.text[:200]}")
        return [{"entry_id": e.get("entry_id"), "title": e.get("title") or "", "state": e.get("state")}
                for e in r.json() if e.get("domain") == "mcp"]

    async def reload_own_entries(self) -> list[str]:
        """Reload the MCP client entries that reach this app. Home Assistant
        reads an MCP server's tools when the entry loads and then only every
        30 minutes, so after an update the agent would keep the previous
        run_code description. The app's entries are the ones Supervisor
        discovery created (source "hassio") under the app's name."""
        import httpx

        if not self.token:
            raise HaUnavailable("no Supervisor token")
        auth = {"Authorization": f"Bearer {self.token}"}
        supervisor = self.base.removesuffix("/core")
        try:
            async with httpx.AsyncClient(timeout=15) as http:
                me = await http.get(f"{supervisor}/addons/self/info", headers=auth)
                entries = await http.get(f"{self.base}/api/config/config_entries/entry", params={"domain": "mcp"},
                                         headers=auth)
                if me.status_code != 200 or entries.status_code != 200:
                    raise HaUnavailable(f"app info {me.status_code}, config entries {entries.status_code}")
                name = (me.json().get("data") or {}).get("name")
                ids = [e["entry_id"] for e in entries.json()
                       if e.get("domain") == "mcp" and e.get("source") == "hassio" and name and e.get("title") == name]
                for entry_id in ids:
                    r = await http.post(f"{self.base}/api/config/config_entries/entry/{entry_id}/reload", headers=auth)
                    if r.status_code != 200:
                        raise HaUnavailable(f"reloading {entry_id} failed ({r.status_code})")
        except httpx.HTTPError as e:
            raise HaUnavailable(f"reload: {type(e).__name__}: {e}") from None
        return ids

    def pool(self) -> "CallPool":
        """Connections that last one run: a cell's calls share them."""
        return CallPool(self)

    async def _fetch_users(self) -> list[dict]:
        import websockets

        if not self.token:
            raise HaUnavailable("no Supervisor token")
        url = self.base.replace("http", "ws", 1) + "/websocket"
        async with websockets.connect(url, max_size=None, open_timeout=10) as ws:
            json.loads(await ws.recv())
            await ws.send(json.dumps({"type": "auth", "access_token": self.token}))
            if json.loads(await ws.recv()).get("type") != "auth_ok":
                raise HaUnavailable("Home Assistant refused the app's token")
            await ws.send(json.dumps({"id": 1, "type": "config/auth/list"}))
            reply = json.loads(await asyncio.wait_for(ws.recv(), 10))
        if not reply.get("success"):
            raise HaUnavailable(f"config/auth/list failed: {reply.get('error')}")
        return reply["result"]

    async def _user_map(self) -> dict[str, dict]:
        if self._users is None or self.clock() - self._users[0] >= CACHE_S:
            self._users = (self.clock(), {u.get("id"): u for u in await self._fetch_users()})
        return self._users[1]

    async def is_admin(self, user_id: str | None) -> bool:
        """An active, human administrator. System users (Supervisor, apps) are
        not: another app's token in a conversation's context is not the
        person speaking. Any failure counts as not an admin (fail-closed)."""
        if not user_id:
            return False
        try:
            users = await self._user_map()
        except Exception as e:  # noqa: BLE001
            log.warning("[hamcp] user lookup failed: %s", e)
            return False
        u = users.get(user_id)
        return bool(u and u.get("is_active") and not u.get("system_generated")
                    and ADMIN_GROUP in (u.get("group_ids") or []))

    async def find_user(self, who: str) -> str:
        """The id of the one active, human user whose id, username or name is
        `who` (case-insensitive). LookupError if none or several match."""
        try:
            users = await self._user_map()
        except HaUnavailable:
            raise
        except Exception as e:  # noqa: BLE001 - websocket errors
            raise HaUnavailable(f"user lookup failed: {type(e).__name__}: {e}") from None
        key = who.strip().casefold()
        found = {uid for uid, u in users.items()
                 if u.get("is_active") and not u.get("system_generated") and key
                 and key in {(uid or "").casefold(), (u.get("username") or "").casefold(),
                             (u.get("name") or "").casefold()}}
        if len(found) != 1:
            raise LookupError(f"{len(found)} Home Assistant users match {who!r}: use the username or user id"
                              if found else f"no active Home Assistant user {who!r}")
        return found.pop()

    async def user_names(self) -> dict[str, str]:
        """User id -> name, looked up again when the cache is old; the last
        known names if Home Assistant cannot answer."""
        with contextlib.suppress(Exception):  # noqa: BLE001 - only labels for the panel
            await self._user_map()
        return {uid: u.get("name") or "" for uid, u in (self._users[1] if self._users else {}).items()}

    async def self_check(self) -> str:
        parts = []
        for api in APIS:
            try:
                parts.append(f"{api}: {len(await self.tools(api))} tools")
            except HaUnavailable as e:
                parts.append(f"{api}: {e}")
        return ", ".join(parts)


class CallPool:
    """One MCP session per API for the length of a run, instead of one per call
    (each new session costs an initialize round trip: ~100 ms a call on a
    Raspberry Pi). The SDK's session lives in an anyio task group that must be
    left by the task that entered it, so a keeper task holds each session
    open until close()."""

    OPEN_TIMEOUT_S = 15.0

    def __init__(self, ha: HomeAssistant) -> None:
        self.ha = ha
        self._open: dict[str, tuple[asyncio.Future, asyncio.Event, asyncio.Task]] = {}
        self._lock = asyncio.Lock()

    async def _keeper(self, api: str, ready: asyncio.Future, stop: asyncio.Event) -> None:
        try:
            async with self.ha._session(api, self.OPEN_TIMEOUT_S) as s:
                ready.set_result(s)
                await stop.wait()
        except BaseException as e:  # noqa: BLE001 - handed to whoever waits for the session
            if not ready.done():
                ready.set_exception(e if isinstance(e, Exception) else HaUnavailable(str(e)))

    async def _get(self, api: str):
        async with self._lock:
            if api not in self._open:
                ready = asyncio.get_running_loop().create_future()
                stop = asyncio.Event()
                self._open[api] = (ready, stop, asyncio.ensure_future(self._keeper(api, ready, stop)))
            ready = self._open[api][0]
        try:
            return await asyncio.shield(ready)
        except Exception:
            await self._drop(api)
            raise

    async def _drop(self, api: str) -> None:
        entry = self._open.pop(api, None)
        if entry:
            entry[1].set()
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(entry[2], 5)

    async def call(self, api: str, name: str, args: dict, timeout_s: float) -> Any:
        check_api(api)
        s = await self._get(api)
        try:
            result = await s.call_tool(name, args, read_timeout_seconds=timedelta(seconds=timeout_s))
        except Exception as e:  # the connection broke (HA restarted, …): the next call reopens it
            if isinstance(err := rejected(name, e), HaToolError):
                raise err from None  # Home Assistant answered: the session is fine
            await self._drop(api)
            raise HaUnavailable(HomeAssistant._why(e)) from None
        return _value(api, name, result)

    async def close(self) -> None:
        for api in list(self._open):
            await self._drop(api)
