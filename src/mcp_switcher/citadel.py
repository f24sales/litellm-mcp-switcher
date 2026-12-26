"""Manage the private access document for Citadel's LiteLLM MCP route."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile

from .models import Problem

ROUTE = "p2001_e89acc964f6f48c87d20"  # Citadel route_id(2001, "mcp", "/mcp")
TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+=*")
EMAIL = re.compile(r"[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+")


CURL_VARIABLES = {"virtual": "LITELLM_VIRTUAL_BEARER", "switcher": "SWITCHER_LOGIN_BEARER"}


def tools_list_command(kind, bearer="…"):
    url = os.environ.get("LITELLM_MCP_SWITCHER_CITADEL_MCP_URL", "").strip()
    if not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?/mcp/?", url):
        return None
    if bearer != "…" and not TOKEN.fullmatch(bearer):
        raise Problem(409, "This bearer cannot be used with Citadel")
    variable = CURL_VARIABLES[kind]
    payload = '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
    return (f"{variable}='{bearer}'; curl -sS '{url}' "
            f'-H "Authorization: Bearer ${variable}" '
            "-H 'Accept: application/json, text/event-stream' -H 'Content-Type: application/json' "
            f"--data '{payload}'")


def configured_path():
    value = os.environ.get("LITELLM_MCP_SWITCHER_CITADEL_ACCESS_FILE")
    return Path(value) if value else None


def entries(csv):
    rows = []
    identities = set()
    for entry in csv.split(",") if csv.strip() else ():
        parts = [part.strip() for part in entry.split(";")]
        identity = parts[0]
        email = "@" in identity
        if email:
            identity = identity.lower()
        if (len(parts) > 2 or identity in identities or
                (email and not EMAIL.fullmatch(identity)) or
                any(not TOKEN.fullmatch(t) or len(t) > 4096 for t in (parts[1:] if email else parts))):
            raise ValueError("Invalid grant")
        identities.add(identity)
        rows.append((identity, parts[1] if len(parts) == 2 else None))
    return rows


def encode(rows):
    csv = ",".join(a if b is None else a + ";" + b for a, b in rows)
    entries(csv)
    binding = {"oauth": {a: b for a, b in rows if "@" in a},
               "bearer": [{"hash": "0"*64, "backend": b if b != a else None}
                          for a, b in rows if "@" not in a]}
    if len(rows) > 64 or len(json.dumps(binding, separators=(",", ":")).encode()) > 5000:
        raise Problem(422, "Citadel route grant limit exceeded")
    return csv


@contextmanager
def document(path, *, write=False):
    try:
        # Lock the directory: replacing the JSON atomically changes its inode.
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            mode = path.lstat().st_mode
            if not stat.S_ISREG(mode) or mode & 0o037 or path.stat().st_size > 1024*1024:
                raise ValueError("Invalid file")
            data = json.loads(path.read_text())
            if set(data) != {"routes"} or set(data["routes"]) != {ROUTE}:
                raise ValueError("Unexpected routes")
            rows = entries(data["routes"][ROUTE])
            before = list(rows)
            yield rows
            if write and rows != before:
                data["routes"][ROUTE] = encode(rows)
                with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
                    try:
                        os.fchmod(tmp.fileno(), stat.S_IMODE(mode))
                        json.dump(data, tmp, indent=2)
                        tmp.write("\n")
                        tmp.flush()
                        os.fsync(tmp.fileno())
                        os.replace(tmp.name, path)
                        os.fsync(fd)
                    finally:
                        Path(tmp.name).unlink(missing_ok=True)
        finally:
            os.close(fd)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise Problem(503, "Cannot read or update the private Citadel access file") from None


def view(rows, key, login):
    emails = sorted(a for a, b in rows if "@" in a and b == key)
    direct = any(a == key and b in (None, key) for a, b in rows)
    login_direct = bool(login) and (login, key) in rows
    revision = hashlib.sha256(json.dumps([key, emails, direct, login, login_direct]).encode()).hexdigest()
    return {"emails": emails, "direct": direct, "login_direct": login_direct, "revision": revision}


def read(key, login=""):
    path = configured_path()
    if path:
        with document(path) as rows:
            return view(rows, key, login)


def email_directory(users):
    """List saved OTP grants without returning either type of credential."""
    path = configured_path()
    if not path:
        raise Problem(409, "Citadel integration is disabled")
    aliases = {user.litellm_key: name for name, user in users.items() if user.litellm_key}
    with document(path) as rows:
        return [
            {"email": email, "alias": aliases.get(key), "assigned": key is not None}
            for email, key in sorted(rows) if "@" in email
        ]


def update(key, data, login=""):
    path = configured_path()
    if not path:
        raise Problem(409, "Citadel integration is disabled")
    emails = sorted({e.strip().lower() for e in data.emails})
    if any(not EMAIL.fullmatch(e) or len(e) > 254 for e in emails):
        raise Problem(422, "Enter valid email addresses")
    with document(path, write=True) as rows:
        current = view(rows, key, login)
        if current["revision"] != data.revision:
            raise Problem(409, "Citadel access changed. Reload this alias")
        login_direct = current["login_direct"] if data.login_direct is None else data.login_direct
        if login_direct and (not TOKEN.fullmatch(login) or len(login) > 4096 or login == key):
            raise Problem(422, "A distinct, valid Switcher login bearer is required")
        if (current["emails"] == emails and current["direct"] == data.direct
                and current["login_direct"] == login_direct):
            return current
        other = [(a, b) for a, b in rows if a not in current["emails"] and
                 not (a == key and b in (None, key)) and (a, b) != (login, key)]
        used = {a for a, _ in other}
        if used.intersection(emails) or (data.direct and key in used) or (login_direct and login in used):
            raise Problem(409, "A requested identity already belongs to another Citadel grant")
        rows[:] = other + [(e, key) for e in emails]
        if data.direct:
            rows.append((key, None))
        if login_direct:
            rows.append((login, key))
        return view(rows, key, login)


def replace_key(old, new=None):
    path = configured_path()
    if path:
        with document(path, write=True) as rows:
            rows[:] = [(new if a == old else a, new if b == old else b) for a, b in rows
                       if new or old not in (a, b)]


def replace_login(key, old, new):
    """Update an opted-in client grant as part of the journaled login change."""
    path = configured_path()
    if old and path:
        with document(path, write=True) as rows:
            if (old, key) in rows:
                index = rows.index((old, key))
                if new:
                    if any(client == new for client, _ in rows):
                        raise Problem(409, "Replacement login conflicts with an existing Citadel grant")
                    rows[index] = (new, key)
                else:
                    rows.pop(index)
