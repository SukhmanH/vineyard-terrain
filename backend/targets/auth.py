"""Sign-in for the tracker: one personal link per family member.

A link is {base}/targets/#t=<token>. The token is after the '#', so browsers never send it to
a server or put it in a Referer; the page keeps it on that device and sends it as a bearer
token. Only a SHA-256 of each token is stored, in users.json beside the tracker database
(mode 600). Removing a person revokes their link at once: the file is read on every request.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
from datetime import datetime, timezone

USERS_FILE = "users.json"
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z .'\-]{0,39}$")


class AuthError(ValueError):
    pass


def _path(folder):
    return os.path.join(folder, USERS_FILE)


def _load(folder):
    try:
        with open(_path(folder), encoding="utf-8") as f:
            doc = json.load(f)
    except FileNotFoundError:
        return {"users": {}}
    if not isinstance(doc.get("users"), dict):
        raise AuthError(f"{_path(folder)} is not a users file")
    return doc


def _save(folder, doc):
    os.makedirs(folder, exist_ok=True)
    tmp = _path(folder) + ".part"
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=1)
    os.replace(tmp, _path(folder))
    os.chmod(_path(folder), 0o600)


def _digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def add_user(folder, name):
    """Give a person a new sign-in token (replacing any old one). Returns the token: it is
    shown once and never stored."""
    name = (name or "").strip()
    if not NAME_RE.match(name):
        raise AuthError("a name is letters, spaces, apostrophes or hyphens, up to 40 long")
    token = secrets.token_urlsafe(32)
    doc = _load(folder)
    doc["users"][name] = {"sha256": _digest(token),
                          "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    _save(folder, doc)
    return token


def remove_user(folder, name):
    doc = _load(folder)
    if doc["users"].pop((name or "").strip(), None) is None:
        return False
    _save(folder, doc)
    return True


def list_users(folder):
    return [{"name": k, "created_at": v.get("created_at")}
            for k, v in sorted(_load(folder)["users"].items())]


def has_users(folder):
    return bool(_load(folder)["users"])


def user_for(folder, token):
    """The name a token belongs to, or None. Every stored digest is compared in constant
    time."""
    if not token or len(token) > 200:
        return None
    digest = _digest(token)
    found = None
    for name, u in _load(folder)["users"].items():
        if hmac.compare_digest(digest, str(u.get("sha256", ""))):
            found = name
    return found


def sign_in_link(base_url, token):
    return f"{base_url.rstrip('/')}/targets/#t={token}"
