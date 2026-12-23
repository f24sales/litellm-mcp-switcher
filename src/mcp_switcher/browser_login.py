"""Revocable WebUI sessions bound to the browser origin and current login bearer."""
import hashlib
import json
import re
import secrets
import time

from fastapi.responses import JSONResponse
from sqlalchemy import select

from .models import Problem

COOKIE = "__Secure-mcp-switcher-login"
COOKIE_OPTIONS = dict(path="/api/", secure=True, httponly=True, samesite="strict")
LIFETIME = 90 * 86400


def identity_hash(identity):
    return hashlib.sha256(json.dumps([identity.owner, identity.bearer]).encode()).hexdigest()


def session_id(cookie, proof):
    if not all(re.fullmatch(r"[a-z0-9]{64}", part or "") for part in (cookie, proof)):
        return None
    return hashlib.sha256((cookie + ":" + proof).encode()).hexdigest()


def requested_session(request):
    return session_id(request.cookies.get(COOKIE), request.headers.get("X-Switcher-Device"))


def authenticate_browser(db, request, identities):
    sid = requested_session(request)
    if sid:
        table = db.browser_logins
        with db.engine.connect() as conn:
            record = conn.execute(select(table.c.identity_hash, table.c.persistent).where(
                table.c.session_id == sid, table.c.expires > time.time())).first()
        if record:
            for identity in identities:
                if ((identity.admin or identity.orchestrator or identity.litellm_key) and identity.bearer
                        and secrets.compare_digest(record.identity_hash, identity_hash(identity))):
                    request.state.remembered = bool(record.persistent)
                    return identity


def save(db, request, user, persistent):
    table = db.browser_logins
    old = requested_session(request)
    # Updating an existing browser login keeps other tabs on the same session.
    reuse = old and "authorization" not in request.headers
    cookie = request.cookies[COOKIE] if reuse else secrets.token_hex(32)
    proof = request.headers["X-Switcher-Device"] if reuse else secrets.token_hex(32)
    now = time.time()
    with db.engine.begin() as conn:
        conn.execute(table.delete().where(table.c.expires <= now))
        values = {"identity_hash": identity_hash(user), "expires": now + LIFETIME, "persistent": int(persistent)}
        if reuse:
            updated = conn.execute(table.update().where(table.c.session_id == old,
                table.c.identity_hash == values["identity_hash"]).values(**values))
            if updated.rowcount != 1:
                raise Problem(401, "Browser login has ended")
        else:
            if old:
                conn.execute(table.delete().where(table.c.session_id == old))
            conn.execute(table.insert().values(session_id=session_id(cookie, proof), **values))
    response = JSONResponse({"device": proof, "remembered": persistent})
    response.set_cookie(COOKIE, cookie, max_age=LIFETIME if persistent else None, **COOKIE_OPTIONS)
    return response


def forget(db, request):
    sid = requested_session(request)
    if not sid:
        raise Problem(401, "A browser session is required")
    with db.engine.begin() as conn:
        conn.execute(db.browser_logins.delete().where(db.browser_logins.c.session_id == sid))
    response = JSONResponse({"signed_out": True})
    response.delete_cookie(COOKIE, **COOKIE_OPTIONS)
    return response
