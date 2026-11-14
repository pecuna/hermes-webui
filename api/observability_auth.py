"""Read-only sessions API credentials. Local setup; no browser auth reuse.

Clients send Authorization: Bearer <key>. Only the SHA-256 verifier is stored.
One key, one profile, GET /api/sessions/active only. Rotation is immediate.
"""
import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs

PROFILE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
KEY_RE = re.compile(r"[A-Za-z0-9_-]{32,256}\Z")


def key_path():
    from api.config import STATE_DIR
    return Path(STATE_DIR) / "sessions-api-key.json"


def read_record(path):
    """Fail closed on missing, corrupt, linked, or overly permissive files."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > 4096:
                return None
            record = json.load(f)
        if not isinstance(record, dict) or record.get("version") != 1:
            return None
        if not PROFILE_RE.fullmatch(str(record.get("profile", ""))):
            return None
        digest = record.get("key_sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            return None
        return record
    except (OSError, ValueError, UnicodeError):
        return None


def _reply(handler, status, message):
    body = json.dumps({"error": message}).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    if status == 401:
        handler.send_header("WWW-Authenticate", 'Bearer realm="hermes-sessions"')
    handler.end_headers()
    handler.wfile.write(body)
    return False


def check_api_key(handler, parsed):
    """None: interactive auth continues; bool: machine auth decided request.

    Explicit Bearer credentials never fall back to a cookie or disabled auth.
    Client cookies cannot change the key's profile or broaden its scope.
    """
    # HTTP/1.1 reuses the Handler across requests, not the authentication.
    handler.sessions_api_profile = None
    values = handler.headers.get_all("Authorization", []) if hasattr(handler.headers, "get_all") else [handler.headers.get("Authorization", "")]
    values = [v for v in values if v]
    bearer_present = any(v.split(" ", 1)[0].lower() == "bearer" for v in values)
    if not bearer_present:
        # This endpoint is never public, even with no verifier installed.
        if parsed.path == "/api/sessions/active":
            from api.auth import is_auth_enabled
            if not is_auth_enabled():
                return _reply(handler, 401, "API key required")
        return None
    if len(values) != 1:
        return _reply(handler, 401, "Invalid API key")
    parts = values[0].split(" ")
    token = parts[1] if len(parts) == 2 else ""
    if not KEY_RE.fullmatch(token):
        return _reply(handler, 401, "Invalid API key")
    record = read_record(key_path())
    if not record or not hmac.compare_digest(record["key_sha256"], hashlib.sha256(token.encode()).hexdigest()):
        return _reply(handler, 401, "Invalid API key")
    if handler.command != "GET" or parsed.path != "/api/sessions/active":
        return _reply(handler, 403, "API key is restricted to GET /api/sessions/active")
    query = parse_qs(parsed.query, keep_blank_values=True)
    if "all_profiles" in query or "profile" in query:
        return _reply(handler, 403, "API key is restricted to its configured profile")
    from api import profiles
    if profiles._is_isolated_profile_mode() and not profiles._profiles_match(record["profile"], profiles.get_active_profile_name()):
        return _reply(handler, 403, "Profile access forbidden")
    handler.sessions_api_profile = record["profile"]
    return True


def configure(path, token, profile="default"):
    """Atomically install a verifier. No plaintext in config or logs."""
    if not KEY_RE.fullmatch(token):
        raise ValueError("key must be 32-256 URL-safe characters (letters, digits, _ or -)")
    if not PROFILE_RE.fullmatch(profile):
        raise ValueError("invalid profile name")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"version": 1, "profile": profile, "key_sha256": hashlib.sha256(token.encode()).hexdigest(), "changed_at": datetime.now(timezone.utc).isoformat()}
    _write_record(path, record)


def _write_record(path, record):
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".sessions-api-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(record, f)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
        dfd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=Path(os.environ.get("HERMES_WEBUI_STATE_DIR", str(Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser() / "webui"))))
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("generate", "set"):
        p = sub.add_parser(command)
        p.add_argument("--profile", default="default")
        p.add_argument("--output" if command == "generate" else "--key-file", type=Path, required=True)
    sub.add_parser("status")
    sub.add_parser("revoke")
    args = parser.parse_args(argv)
    path = args.state_dir / "sessions-api-key.json"
    try:
        if args.command == "status":
            record = read_record(path)
            print(json.dumps({"enabled": bool(record), "profile": record["profile"] if record else None, "verifier_file": str(path)}))
        elif args.command == "revoke":
            path.parent.mkdir(parents=True, exist_ok=True)
            _write_record(path, {"version": 1, "revoked": True})
            print("API key revoked; effective immediately.")
        else:
            if args.command == "generate":
                if not PROFILE_RE.fullmatch(args.profile):
                    raise ValueError("invalid profile name")
                token = "hws_" + secrets.token_urlsafe(32)
                # Never overwrite a client secret accidentally. Plaintext is
                # handed off only through this owner-only file, not stdout.
                fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(token + "\n")
                    f.flush()
                    os.fsync(f.fileno())
            else:
                token = args.key_file.read_text(encoding="utf-8").rstrip("\r\n")
            configure(path, token, args.profile)
            print(f"API key configured for profile {args.profile}; verifier: {path}")
            if args.command == "generate":
                print(f"Client secret saved to {args.output} (0600). Keep it private.")
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Setup failed ({type(exc).__name__}); no secret was printed.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
