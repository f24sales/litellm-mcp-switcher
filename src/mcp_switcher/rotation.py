"""MCP-only key replacement with a private, crash-recoverable credentials journal."""
import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from . import citadel
from .models import Problem


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class CredentialStore:
    def __init__(self, path):
        self.path = Path(path)

    def read(self):
        try:
            with self.path.open() as stream:
                if stat.S_IMODE(os.fstat(stream.fileno()).st_mode) & 0o077:
                    raise ValueError("Rotation credentials must be private (mode 0600)")
                data = json.load(stream)
            if data.get("version") != 1 or not isinstance(data.get("keys"), dict) or not isinstance(
                    data.get("operations"), dict):
                raise ValueError("Invalid rotation credentials journal")
            return data
        except FileNotFoundError:
            return {"version": 1, "keys": {}, "operations": {}}

    def overlay(self, identities):
        records = self.read()["keys"]
        result = []
        for identity in identities:
            record = records.get(identity.name) if identity.litellm_key else None
            if record:
                if digest(identity.litellm_key) not in record["config_hashes"]:
                    raise ValueError("Configured key conflicts with rotation credentials; reconcile privately")
                identity = replace(identity, litellm_key=record["key"])
            result.append(identity)
        return result

    @contextmanager
    def locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(str(self.path) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Problem(409, "Another rotation is in progress; retry the same operation later") from None
            yield
        finally:
            os.close(fd)

    def write(self, data):
        fd, temporary = tempfile.mkstemp(prefix=".rotation-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(data, stream, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


# Compare authority and configured limits, not counters/timestamps changed by use.
GRANT_FIELDS = ("team_id", "user_id", "organization_id", "project_id", "agent_id", "models", "aliases",
                "allowed_routes", "permissions", "object_permission", "metadata", "budget_id",
                "max_budget", "soft_budget", "budget_duration", "model_max_budget", "model_rpm_limit",
                "model_tpm_limit", "tpm_limit", "rpm_limit", "max_parallel_requests", "blocked",
                "tpd_limit", "config", "allowed_cache_controls", "guardrails", "policies", "prompts",
                "mcp_rpm_limit", "tag_rpm_limit", "allowed_passthrough_routes", "denied_passthrough_routes",
                "allowed_vector_store_indexes", "rpm_limit_type", "tpm_limit_type", "router_settings",
                "access_group_ids", "enforced_params", "end_user_budget_id")


def permission(value):
    return {k: v for k, v in (value or {}).items() if k != "object_permission_id"}


def grants(info):
    fields = {field: info.get(field) for field in GRANT_FIELDS}
    fields["object_permission"] = permission(info.get("object_permission"))
    return digest(fields)


def replacement_parameters(info):
    # Replacing a key creates a new accounting identity. Refuse keys whose expiry or
    # budget/spend history cannot be preserved through the community management API.
    unsupported = ("expires", "budget_id", "end_user_budget_id", "max_budget", "soft_budget", "budget_duration",
                   "budget_limits", "model_max_budget", "budget_fallbacks", "spend", "auto_rotate",
                   "rotation_interval", "temp_budget_increase", "temp_budget_expiry", "blocked")
    if info.get("models") != ["no-default-models"] or any(info.get(k) not in (None, 0, {}, []) for k in unsupported):
        raise Problem(409, "Replacement rotation supports unexpired MCP-only keys without spend, budgets or "
                      "automatic rotation; this key requires separate operator handling")
    data = {field: info[field] for field in GRANT_FIELDS if info.get(field) not in (None, {}, [])}
    data["object_permission"] = permission(info.get("object_permission"))
    # LiteLLM requires unique aliases. Restore the original after revoking its old owner.
    data.update(key_alias=None, spend=0, send_invite_email=False)
    return data


def public(operation_id, operation):
    return {"operation_id": operation_id, "target_key": operation["alias"], "status": operation["status"],
            "external_update_required": operation["status"] in {"verified", "conflict", "uncertain"},
            "message": operation["message"]}


class Rotation:
    def __init__(self, service):
        self.service = service
        self.store = CredentialStore(service.settings.rotation_credentials_file)

    def authorize(self, actor, key_name):
        if not actor.admin and not actor.orchestrator:
            raise Problem(403, "Bearer rotation requires an administrator or assigned orchestrator")
        if not key_name:
            raise Problem(422, "An explicit bearer alias is required")
        return self.service.target(actor, key_name)

    async def preview(self, target):
        inventory = await self.service.upstream.inventory()
        info, _, _, _ = await self.service.upstream.scope(target, inventory)
        replacement_parameters(info)
        return {"target_key": target.name, "revision": digest([target.name, target.litellm_key, grants(info), info.get("key_alias")]),
                "operation_id": str(uuid.uuid4()), "old_key_revoked_after_replacement_verified": True,
                "external_update_required": True,
                "message": "Rotate only on explicit request. Update external clients afterwards. Run the Citadel scan manually "
                           "to apply managed access changes."}, info

    def activate(self, data, operation):
        alias, key = operation["alias"], operation["new_key"]
        citadel.replace_key(operation["old_key"], key)
        previous = data["keys"].get(alias, {})
        hashes = set(previous.get("config_hashes", [])) | {digest(operation["old_key"]), digest(key)}
        data["keys"][alias] = {"key": key, "config_hashes": sorted(hashes)}

    def refresh(self, data):
        for alias, record in data["keys"].items():
            if alias in self.service.users:
                self.service.users[alias] = replace(self.service.users[alias], litellm_key=record["key"])

    async def discard_unpublished(self, operation):
        # Only the generate response contains the plaintext. After a lost response
        # the dedicated team and private per-operation alias identify the orphan.
        team = operation["parameters"]["team_id"]
        old_hash = hashlib.sha256(operation["old_key"].encode()).hexdigest()
        upstream = self.service.upstream

        async def team_keys():
            result = await upstream.request("GET", "/team/info", params={"team_id": team})
            keys = result.get("keys")
            if ((result.get("team_info") or {}).get("team_id") != team or not isinstance(keys, list)
                    or not all(isinstance(k, dict) and k.get("team_id") == team for k in keys)
                    or sum(k.get("token") == old_hash for k in keys) != 1):
                raise Problem(409, "Cannot verify the current key in its dedicated team")
            return [k for k in keys if k.get("token") != old_hash]

        others = await team_keys()
        if not others:
            return
        if (len(others) != 1 or others[0].get("key_alias") != operation["candidate_alias"]
                or not re.fullmatch(r"[0-9a-f]{64}", others[0].get("token") or "")):
            raise Problem(409, "Cannot identify the unpublished rotation key")
        await upstream.delete_key(others[0]["token"])
        if await team_keys():
            raise Problem(502, "Unpublished replacement cleanup is not confirmed")

    async def reconcile(self, data, operation):
        """Finish a journaled replacement; never create another key during startup recovery."""
        upstream = self.service.upstream
        new = await upstream.inspect_key(operation["new_key"]) if operation.get("new_key") else None
        old = await upstream.inspect_key(operation["old_key"])
        if new is not None:
            if "candidate_alias" in operation and old is not None and (
                    new.get("team_id") != operation["parameters"]["team_id"]
                    or new.get("key_alias") != operation["candidate_alias"]):
                raise Problem(409, "Cannot verify the identity of the replacement key")
            if (grants(new) != operation["grants"] or (old is not None and
                    (grants(old) != operation["grants"] or old.get("key_alias") != operation["key_alias"]))):
                if old is not None:
                    await upstream.delete_key(operation["new_key"])
                    if await upstream.inspect_key(operation["new_key"]) is not None:
                        raise Problem(502, "Candidate cleanup is not confirmed")
                    operation.update(status="conflict", message="Grants changed; candidate removed and old key "
                                     "retained. Obtain a fresh preview after reviewing the key")
                else:
                    self.activate(data, operation)
                    operation.update(status="conflict", message="Replacement grants changed after revocation; "
                                     "review LiteLLM and update external consumers privately")
            else:
                if old is not None:
                    await upstream.delete_key(operation["old_key"])
                    if await upstream.inspect_key(operation["old_key"]) is not None:
                        raise Problem(502, "Old-key revocation is not confirmed")
                # The candidate is now the sole key; retain it even if alias restoration fails.
                self.activate(data, operation)
                self.store.write(data)
                self.refresh(data)
                if new.get("key_alias") != operation["key_alias"]:
                    await upstream.restore_key_alias(operation["new_key"], operation["key_alias"])
                    new = await upstream.inspect_key(operation["new_key"])
                    if new is None or new.get("key_alias") != operation["key_alias"] or grants(new) != operation["grants"]:
                        raise Problem(502, "Replacement alias restoration is not confirmed")
                operation.update(status="verified", message="New key persisted and verified; old key revoked. "
                                 "Update external consumers and run the Citadel scan manually")
                operation.pop("old_key")
                operation.pop("new_key")
                operation.pop("parameters")
        else:
            if old is None:
                raise Problem(502, "Neither rotation credential could be verified; reconcile LiteLLM privately")
            if "candidate_alias" in operation:
                await self.discard_unpublished(operation)
                operation.pop("new_key", None)
            if grants(old) != operation["grants"] or old.get("key_alias") != operation["key_alias"]:
                operation.update(status="conflict", message="Key grants changed during rotation; review "
                                 "LiteLLM before retrying")
            else:
                operation.update(status="retryable", message="Old key remains valid. Retry rotate with the "
                                 "same operation_id and revision")
        self.store.write(data)
        self.refresh(data)

    async def recover(self):
        data = self.store.read()
        pending = [op for op in data["operations"].values() if op["status"] in {"pending", "uncertain", "retryable"}]
        if not pending:
            return
        with self.store.locked():
            data = self.store.read()
            for operation in data["operations"].values():
                if operation["status"] in {"pending", "uncertain", "retryable"}:
                    if operation["alias"] not in self.service.users:
                        continue
                    await self.reconcile(data, operation)

    async def execute(self, actor, key_name, action, revision=None, operation_id=None):
        target = self.authorize(actor, key_name)
        if action == "preview":
            return (await self.preview(target))[0]
        if action not in {"rotate", "status"}:
            raise Problem(422, "Use action preview, rotate or status")
        try:
            operation_id = str(uuid.UUID(operation_id or ""))
        except ValueError:
            raise Problem(422, "Supply the UUID operation_id returned by preview") from None
        if action == "status":
            operation = self.store.read()["operations"].get(operation_id)
            if not operation or operation["alias"] != target.name:
                raise Problem(404, "Rotation operation not found for this bearer alias")
            return public(operation_id, operation)
        async with self.service.key_locks[target.name]:
            with self.store.locked():
                data = self.store.read()
                if key_name in data.get("alias_changes", {}):
                    raise Problem(409, "Complete the pending alias change before rotating")
                self.refresh(data)
                target = self.service.target(actor, key_name)
                operation = data["operations"].get(operation_id)
                if operation:
                    if operation["alias"] != target.name or operation["revision"] != revision:
                        raise Problem(409, "Operation ID already belongs to another rotation request")
                    if operation["status"] in {"verified", "conflict"}:
                        return public(operation_id, operation)
                    await self.reconcile(data, operation)
                    if operation["status"] != "retryable":
                        return public(operation_id, operation)
                else:
                    if any(op["alias"] == target.name and op["status"] in {"pending", "retryable", "uncertain"}
                           for op in data["operations"].values()):
                        raise Problem(409, "Resolve the existing rotation operation before starting another")
                    preview, info = await self.preview(target)
                    if not revision or preview["revision"] != revision:
                        raise Problem(409, "Key or grants changed; obtain a fresh rotation preview")
                    operation = {"alias": target.name, "revision": revision, "grants": grants(info),
                                 "key_alias": info.get("key_alias"), "parameters": replacement_parameters(info),
                                 "old_key": target.litellm_key, "candidate_alias": "mcp-rotation-" + uuid.uuid4().hex,
                                 "status": "pending", "message": "Rotation journal saved; result pending"}
                    data["operations"][operation_id] = operation
                # Durable intent precedes the API call, including every retry.
                operation.update(status="pending", message="Rotation journal saved; result pending")
                self.store.write(data)
                try:
                    if "candidate_alias" in operation:
                        parameters = {**operation["parameters"], "key_alias": operation["candidate_alias"]}
                        key = await self.service.upstream.generate_virtual_key(parameters)
                        if key == operation["old_key"]:
                            raise Problem(502, "LiteLLM returned the current key")
                        operation["new_key"] = key
                        self.store.write(data)
                    else:
                        # Finish an operation begun by a version with a preselected candidate.
                        await self.service.upstream.create_replacement_key(operation["new_key"], operation["parameters"])
                except Problem:
                    operation.update(status="uncertain", message="LiteLLM write result is uncertain; retry "
                                     "this operation_id and revision")
                    self.store.write(data)
                try:
                    await self.reconcile(data, operation)
                except Problem:
                    operation.update(status="uncertain", message="Rotation verification is unavailable; retry "
                                     "this operation_id and revision")
                    self.store.write(data)
                    self.refresh(data)
                return public(operation_id, operation)
