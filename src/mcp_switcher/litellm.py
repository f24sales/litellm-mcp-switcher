"""Small LiteLLM management client; never returns upstream secrets."""
import hashlib
import json
import re

import httpx

from .config import csv_names
from .models import Problem, Selection
from .icons import IconCache

DENY = "no-mcp-servers"
MCP_FIELDS = {"mcp_servers", "mcp_access_groups", "mcp_tool_permissions", "mcp_toolsets"}


def permission_selection(permission: dict, inventory: list[dict], *, ignore_missing=False) -> Selection:
    """Resolve stored ids/names/aliases; never interpret an empty scope as all."""
    if permission.get("mcp_access_groups") or permission.get("mcp_toolsets"):
        raise Problem(409, "This key or team uses additive MCP groups/toolsets; use a dedicated explicit scope")
    names = {name: s["server_id"] for s in inventory for name in
             (s["server_id"], s.get("alias"), s.get("server_name")) if name}
    ids = permission.get("mcp_servers") or []
    if DENY in ids:
        return Selection()
    if not ignore_missing and any(x not in names for x in ids):
        raise Problem(409, "The MCP scope contains an unresolved server; reconcile the LiteLLM registry")
    tools = permission.get("mcp_tool_permissions") or {}
    normalized_tools = {names[k]: v for k, v in tools.items() if k in names}
    return Selection(servers={names[x]: normalized_tools.get(names[x]) for x in ids if x in names})


def merge_permission(existing: dict, selection: Selection) -> dict:
    # Preserve independent permissions and replace the entire MCP selection together.
    result = {k: v for k, v in existing.items() if k != "object_permission_id"}
    result.update(mcp_servers=list(selection.servers) or [DENY], mcp_access_groups=[], mcp_toolsets=[],
                  mcp_tool_permissions={s: t for s, t in selection.servers.items() if t is not None})
    return result


def intersect(selection: Selection, ceiling: Selection) -> Selection:
    servers = {}
    for sid, tools in selection.servers.items():
        if sid not in ceiling.servers:
            continue
        upper = ceiling.servers[sid]
        if upper is None:
            servers[sid] = tools
        elif tools is None:
            servers[sid] = upper
        else:
            servers[sid] = sorted(set(tools) & set(upper))
    return Selection(servers=servers)


class LiteLLM:
    def __init__(self, settings, transport=None):
        self.admin = settings.litellm_admin_virtual_key.get_secret_value()
        self.catalog_key = settings.tool_catalog_key.get_secret_value()
        self.catalog_server_ids = frozenset(csv_names(settings.tool_catalog_server_ids, "Tool catalog server IDs"))
        if bool(self.catalog_key) != bool(self.catalog_server_ids):
            raise ValueError("Configure both the tool catalog key and its server IDs")
        self.icons = IconCache(settings.icon_directory)
        self.client = httpx.AsyncClient(base_url=settings.litellm_api_base_url.rstrip("/"),
            timeout=settings.litellm_request_timeout_seconds, transport=transport, follow_redirects=False)

    async def request(self, method, path, *, token=None, **kwargs):
        try:
            response = await self.client.request(method, path,
                headers={"Authorization": "Bearer " + (token or self.admin)}, **kwargs)
        except httpx.HTTPError:
            raise Problem(502, "LiteLLM connection failed; the result of a write may be uncertain") from None
        if response.status_code >= 400:
            raise Problem(502, f"LiteLLM rejected the operation (HTTP {response.status_code})")
        try:
            return response.json()
        except (json.JSONDecodeError, ValueError):
            raise Problem(502, "LiteLLM returned an invalid response") from None

    async def inventory(self):
        data = await self.request("GET", "/v1/mcp/server")
        if not isinstance(data, list):
            raise Problem(502, "LiteLLM MCP registry is unavailable")
        return [{**{k: s.get(k) for k in ("server_id", "server_name", "alias", "description")},
                 "icon": self.icons.lookup(s)}
                for s in data]

    async def scope(self, identity, inventory, *, ignore_missing=False, allow_blocked=False):
        info = await self.inspect_key(identity.litellm_key)
        if info is None and allow_blocked:
            # Blocked keys cannot self-authenticate. Only administration and
            # startup may inspect their saved permissions through management.
            record = await self.managed_key_info(identity.litellm_key)
            if record and record.get("blocked") is True:
                info = record
        if info is None or (info.get("blocked") and not allow_blocked):
            raise Problem(403, "The virtual bearer is disabled or unavailable")
        if not info.get("team_id"):
            raise Problem(409, "A dedicated LiteLLM team is required for each managed key")
        team = await self.request("GET", "/team/info", params={"team_id": info["team_id"]})
        if len(team.get("keys", [])) != 1:
            raise Problem(409, "The dedicated MCP team must contain exactly one key")
        key_permission = info.get("object_permission") or {}
        team_permission = team["team_info"].get("object_permission") or {}
        ceiling = permission_selection(team_permission, inventory, ignore_missing=ignore_missing)
        active = permission_selection(key_permission, inventory, ignore_missing=ignore_missing)
        # Empty key scope would inherit the team: show its real effective state.
        if not key_permission.get("mcp_servers") and not key_permission.get("mcp_tool_permissions"):
            active = ceiling
        info["_switcher_raw_active"] = active.model_dump()
        active = intersect(active, ceiling)
        return info, team["team_info"], ceiling, active

    async def write_key(self, identity, info, selection):
        await self.request("POST", "/key/update", json={"key": identity.litellm_key,
            "object_permission": merge_permission(info.get("object_permission") or {}, selection)})

    async def write_team(self, team, selection):
        await self.request("POST", "/team/update", json={"team_id": team["team_id"],
            "object_permission": merge_permission(team.get("object_permission") or {}, selection)})

    async def generate_virtual_key(self, parameters):
        result = await self.request("POST", "/key/generate", json=parameters)
        key = result.get("key") if isinstance(result, dict) else None
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{24,512}", key):
            raise Problem(502, "LiteLLM did not return a usable virtual bearer")
        return key

    async def create_replacement_key(self, new_key, parameters):
        await self.request("POST", "/key/generate", json={**parameters, "key": new_key})

    async def delete_key(self, key):
        await self.request("POST", "/key/delete", json={"keys": [key]})

    async def restore_key_alias(self, key, alias):
        await self.request("POST", "/key/update", json={"key": key, "key_alias": alias})

    async def managed_key_exists(self, key):
        return await self.managed_key_info(key) is not None

    async def managed_key_info(self, key):
        # Self-authentication also fails for expired/blocked keys. Check the
        # management record before reporting a permanent deletion.
        hashed = hashlib.sha256(key.encode()).hexdigest()
        try:
            response = await self.client.get("/key/info", params={"key": hashed},
                                             headers={"Authorization": "Bearer " + self.admin})
            if response.status_code == 404:
                return None
            response.raise_for_status()
            info = response.json()["info"]
            if not isinstance(info, dict):
                raise ValueError
            return None if info.get("status") == "deleted" else info
        except (httpx.HTTPError, KeyError, ValueError):
            raise Problem(502, "LiteLLM could not verify the managed key record") from None

    async def inspect_key(self, key):
        try:
            response = await self.client.get("/key/info", headers={"Authorization": "Bearer " + key})
            if response.status_code in {401, 403}:
                return None
            if response.status_code != 200:
                raise Problem(502, "LiteLLM key verification is unavailable")
            data = response.json()
            info = data.get("info") if isinstance(data, dict) else None
            if not isinstance(info, dict):
                raise ValueError
            return info
        except (httpx.HTTPError, ValueError):
            raise Problem(502, "LiteLLM key verification is unavailable") from None

    async def refresh_tools(self, identity):
        data = await self.request("POST", "/mcp/notify-tools-changed", token=identity.litellm_key, json={})
        if (data.get("notification") != "notifications/tools/list_changed"
                or data.get("permissions_changed") is not False):
            raise Problem(502, "LiteLLM did not confirm the tool-list change notification")
        return {key: data.get(key) for key in ("notification", "notified_connections",
                                             "permissions_changed", "client_refresh_required")}

    async def tools(self, server_id):
        token = self.catalog_key if server_id in self.catalog_server_ids else None
        data = await self.request("GET", "/mcp-rest/tools/list", token=token, params={"server_id": server_id})
        if not isinstance(data, dict) or data.get("status") in {"error", "failed"} or data.get("error"):
            raise Problem(502, "Upstream tool discovery failed")
        tools = data.get("tools")
        if not isinstance(tools, list) or any(not isinstance(t, dict) or not isinstance(t.get("name"), str) for t in tools):
            raise Problem(502, "Upstream tool discovery returned an invalid catalog")
        return [{"name": t["name"], "description": t["description"][:1500] if isinstance(t.get("description"), str) else ""} for t in tools]

    async def close(self):
        await self.client.aclose()
