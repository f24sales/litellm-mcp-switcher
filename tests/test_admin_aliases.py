import hashlib
import json
import secrets
import uuid

import httpx
import pytest
from mcp_switcher.config import load_configuration
from mcp_switcher.models import ProjectInput, Selection
from mcp_switcher.web import create_web


@pytest.mark.parametrize("dummy_enabled", [True, False])
async def test_aliases_logins_reveal_and_restart(setup, tmp_path, monkeypatch, dummy_enabled):
    service, fake, identities = setup
    service.settings.dummy_mcp = dummy_enabled
    admin, alice, bob = identities
    from mcp_switcher.config import Identity
    op = Identity("operator", "operator-" + "s" * 32, key_names=("alice", "bob"))
    identities.append(op)
    prefix = "LITELLM_MCP_SWITCHER_"
    settings = {
        "ADMIN_VIRTUAL_KEY": admin.bearer, "BEARER_ALIAS": alice.name, "KEY_BEARER": alice.litellm_key,
        "KEY_SWITCHER_BEARER": alice.bearer, "BEARER_ALIAS_02": bob.name, "KEY_BEARER_02": bob.litellm_key,
        "KEY_SWITCHER_BEARER_02": bob.bearer, "ORCHESTRATOR_NAME": op.name, "ORCHESTRATOR_BEARER": op.bearer,
        "ORCHESTRATOR_BEARER_ALIASES": "alice,bob", "PERMISSIONS_FILE": str(tmp_path / "permissions.json"),
        "ROTATION_CREDENTIALS_FILE": service.settings.rotation_credentials_file,
    }
    for k, v in settings.items():
        monkeypatch.setenv(prefix + k, v)
    service.settings.permissions_file = settings["PERMISSIONS_FILE"]
    (tmp_path / "permissions.json").write_text('{"alice":["docs"], "bob":[]}')
    service.db.save_project("alice", ProjectInput(name="report", selection=Selection()))

    lose_response = True

    def upstream(req):
        nonlocal lose_response
        body = json.loads(req.content) if req.content else {}
        path = req.url.path
        if path == "/key/info" and "key" in req.url.params:
            info = next((v for k, v in fake.keys.items() if hashlib.sha256(k.encode()).hexdigest()
                         == req.url.params["key"]), None)
            return httpx.Response(200, json={"info": info}) if info else httpx.Response(404)
        if path == "/v1/mcp/server" and req.method == "POST":
            assert "-" not in body["server_name"]
            assert not any(r.get("alias") == "switcher_dummy" for r in fake.registry)
            fake.registry.append({**body, "url": None})
            return httpx.Response(201, json={"server_id": body["server_id"]})
        if path == "/team/new":
            fake.teams[body["team_id"]] = body
        elif path == "/team/info":
            team = req.url.params["team_id"]
            return httpx.Response(200, json={"team_info": fake.teams[team],
                                            "keys": [{**v, "token": hashlib.sha256(k.encode()).hexdigest()}
                                                     for k, v in fake.keys.items() if v["team_id"] == team]})
        elif path == "/key/generate":
            assert "key" not in body
            key = "sk-" + secrets.token_hex(32)
            fake.keys[key] = body
            if lose_response:
                lose_response = False
                raise httpx.ReadTimeout("Lost key generation reply")
            return httpx.Response(200, json={"key": key})
        elif path == "/key/delete":
            for key in body["keys"]:
                stored = next((k for k in fake.keys if hashlib.sha256(k.encode()).hexdigest() == key), key)
                fake.keys.pop(stored)
        elif path == "/key/update" and "key_alias" in body:
            fake.keys[body["key"]]["key_alias"] = body["key_alias"]
        else:
            return fake.response(req)
        return httpx.Response(200, json={})

    service.upstream.client._transport = httpx.MockTransport(upstream)
    root = "/api/admin/users"

    def auth(key):
        return {"Authorization": "Bearer " + key}

    def restarted():
        return {u.name: u for u in load_configuration()[1]}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_web(service, identities)),
                                 base_url="http://test", headers=auth(admin.bearer)) as c:
        async def rev(name):
            return {"revision": (await c.get(root)).json()["revisions"][name]}

        for token in (bob.bearer, op.bearer):
            assert (await c.post(root + "/alice/credentials/virtual", headers=auth(token))).status_code == 403
            assert (await c.post(root, json={"name": "new"}, headers=auth(token))).status_code == 403
        assert (await c.post(root + "/admin/credentials/virtual")).status_code == 404
        assert (await c.post(root, json={"name": "client"})).status_code == 502
        assert "client" not in restarted()
        assert (await c.post(root, json={"name": "client"})).status_code == 200
        assert sum(v.get("key_alias") == "mcp-switcher-client" for v in fake.keys.values()) == 1
        assert (await c.post(root, json={"name": "client"})).status_code == 409
        created = restarted()["client"]
        assert created.litellm_key in fake.keys and not created.bearer
        assert (await c.post(root + "/client/credentials/switcher")).status_code == 404
        assert (await c.post(root + "/client/login", params=await rev("client"))).status_code == 200
        assert restarted()["client"].litellm_key == created.litellm_key
        for kind in ("switcher", "virtual"):
            r = await c.post(root + "/client/credentials/" + kind)
            assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
            value = r.json()["value"]
            assert value not in (await c.get(root)).text
            if kind == "virtual":
                server_id = str(uuid.uuid5(uuid.NAMESPACE_URL, service.settings.dummy_mcp_url))
                expected = [server_id] if dummy_enabled else ["no-mcp-servers"]
                assert fake.keys[value]["object_permission"]["mcp_servers"] == expected
                assert fake.teams[fake.keys[value]["team_id"]]["object_permission"]["mcp_servers"] == expected
                assert restarted()["client"].allowed_mcps == (("switcher_dummy",) if dummy_enabled else ())
        assert restarted()["client"] == service.users["client"]
        assert (await c.put(root + "/alice/name", params=await rev("alice"), json={"name": "renamed"})).status_code == 200
        assert restarted()["operator"].key_names == ("renamed", "bob")
        assert restarted()["renamed"].owner == "alice"
        assert (await c.get(root + "/renamed")).json()["projects"][0]["name"] == "report"
        assert (await c.get("/api/me", headers=auth(alice.bearer))).json()["name"] == "renamed"
        old_rev = await rev("renamed")
        assert (await c.post(root + "/renamed/login", params=old_rev)).status_code == 200
        assert (await c.post(root + "/renamed/login", params=old_rev)).status_code == 409
        assert (await c.get("/api/me", headers=auth(alice.bearer))).status_code == 401
        new_login = (await c.post(root + "/renamed/credentials/switcher")).json()["value"]
        assert restarted()["renamed"].bearer == new_login
        login_path = root + "/renamed/login"
        for token in (bob.bearer, op.bearer):
            assert (await c.delete(login_path, params=await rev("renamed"), headers=auth(token))).status_code == 403
        assert (await c.delete(login_path, params=old_rev)).status_code == 409
        assert (await c.delete(login_path, params=await rev("renamed"))).status_code == 200
        assert (await c.get("/api/me", headers=auth(new_login))).status_code == 401
        assert (await c.post(root + "/renamed/credentials/switcher")).status_code == 404
        assert (await c.post(root + "/renamed/credentials/virtual")).json()["value"] == alice.litellm_key
        assert restarted()["renamed"].bearer == "" and restarted()["renamed"].litellm_key == alice.litellm_key
        assert restarted()["operator"].key_names == ("renamed", "bob")
        assert (await c.get(root + "/renamed")).json()["projects"][0]["name"] == "report"
        assert (await c.post(login_path, params=await rev("renamed"))).status_code == 200
        assert restarted()["renamed"].bearer not in ("", new_login)
        assert (await c.delete(root + "/renamed", params=await rev("renamed"))).status_code == 200
        assert alice.litellm_key not in fake.keys and bob.litellm_key in fake.keys
        assert (await c.get("/api/me", headers=auth(new_login))).status_code == 401
        assert "renamed" not in restarted() and "alice" not in restarted()
        assert restarted()["operator"].key_names == ("bob",)
        assert not service.db.list_projects("alice")
        assert (await c.post(root, json={"name": "alice"})).status_code == 200
        assert restarted()["alice"].owner != "alice"
        assert restarted()["operator"].key_names == ("bob",)


async def test_email_directory_is_admin_only_and_checks_assignments_on_reveal(setup, tmp_path, monkeypatch):
    from mcp_switcher import citadel

    service, _, users = setup
    admin, alice, bob = users
    directory = tmp_path / "access.json"
    monkeypatch.setenv("LITELLM_MCP_SWITCHER_CITADEL_ACCESS_FILE", str(directory))
    rows = [("Z@example.org", bob.litellm_key), (alice.bearer, alice.litellm_key),
            ("a@example.org", alice.litellm_key), ("c@example.org", "unmanaged-key"),
            ("empty@example.org", None), ("b@example.org", alice.litellm_key)]
    directory.write_text(json.dumps({"routes": {citadel.ROUTE: citadel.encode(rows)}}))
    directory.chmod(0o600)
    app = create_web(service, users)
    path = "/api/admin/citadel/emails"
    reveal = "/api/admin/users/alice/credentials/virtual"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(path)).status_code == 401
        client.headers["Authorization"] = "Bearer " + alice.bearer
        assert (await client.get(path)).status_code == 403
        assert (await client.post(reveal, json={"email": "a@example.org"})).status_code == 403
        client.headers["Authorization"] = "Bearer " + admin.bearer
        response = await client.get(path)
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {"entries": [
            {"email": "a@example.org", "alias": "alice", "assigned": True},
            {"email": "b@example.org", "alias": "alice", "assigned": True},
            {"email": "c@example.org", "alias": None, "assigned": True},
            {"email": "empty@example.org", "alias": None, "assigned": False},
            {"email": "z@example.org", "alias": "bob", "assigned": True},
        ]}
        data = {"email": "a@example.org"}
        assert (await client.post(reveal, json=data)).json() == {"value": alice.litellm_key}
        citadel.replace_key(alice.litellm_key, bob.litellm_key)
        assert (await client.post(reveal, json=data)).status_code == 409
        assert (await client.post(reveal)).json() == {"value": alice.litellm_key}
        monkeypatch.delenv("LITELLM_MCP_SWITCHER_CITADEL_ACCESS_FILE")
        assert (await client.get(path)).status_code == 409


async def test_admin_can_disable_and_restore_the_same_bearer_after_startup(setup):
    from dataclasses import replace
    from mcp_switcher.aliases import alias_revision
    from mcp_switcher.startup import prune_configured_access

    service, fake, users = setup
    admin, alice, bob = users
    service.users = {n: replace(t, allowed_mcps=("tasks", "docs")) for n, t in service.users.items()}
    key = alice.litellm_key
    changes = []

    def upstream(req):
        if req.url.path == "/key/info" and req.url.params.get("key"):
            assert req.headers["authorization"] == "Bearer " + admin.bearer
            assert req.url.params["key"] == hashlib.sha256(key.encode()).hexdigest()
            return httpx.Response(200, json={"info": fake.keys[key]})
        if req.url.path in ("/key/block", "/key/unblock"):
            assert req.method == "POST" and json.loads(req.content) == {"key": key}
            assert req.headers["authorization"] == "Bearer " + admin.bearer
            changes.append(req.url.path)
            fake.keys[key]["blocked"] = req.url.path == "/key/block"
            return httpx.Response(200, json={})
        if req.url.path == "/key/info" and fake.keys[key].get("blocked"):
            if req.headers["authorization"] == "Bearer " + key:
                return httpx.Response(403, json={})
        return fake.response(req)

    service.upstream.client._transport = httpx.MockTransport(upstream)
    app = create_web(service, users)
    path = "/api/admin/users/alice"
    data = {"enabled": False, "revision": alias_revision(alice)}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        client.headers["Authorization"] = "Bearer " + alice.bearer
        assert (await client.put(path + "/enabled", json=data)).status_code == 403
        client.headers["Authorization"] = "Bearer " + admin.bearer
        stale = {**data, "revision": "0"*64}
        assert (await client.put(path + "/enabled", json=stale)).status_code == 409
        assert not changes
        original = (await client.get(path)).json()
        assert original["bearer_enabled"]
        for _ in range(2):
            assert (await client.put(path + "/enabled", json=data)).json()["bearer_enabled"] is False
        await prune_configured_access(service)
        assert not (await client.get(path)).json()["bearer_enabled"]
        assert (await client.get("/api/state", headers={"Authorization": "Bearer " + alice.bearer})).status_code == 403
        data["enabled"] = True
        assert (await client.put(path + "/enabled", json=data)).json()["bearer_enabled"]
        assert (await client.get(path)).json()["active"] == original["active"]
        assert changes == ["/key/block", "/key/unblock"]
        assert "blocked" not in fake.keys[bob.litellm_key]
