"""Smith overlay: GET /api/session/context_breakdown — read-only context overview.

A WebUI port of the Hermes Desktop plugin ``hermes-context-overview``
(https://github.com/AsoTora/hermes-context-overview). The Desktop plugin is a
React + ``@hermes/plugin-sdk`` status-bar contribution and cannot load in this
vanilla-JS WebUI, so this overlay re-hosts only its data plane:

*   Gateway path — one canonical ``session.context_breakdown`` RPC over the
    profile's own local Gateway (``api.gateway_sessions.connect_local``), the
    same verb the Desktop host polls. Returns the resident agent's category
    estimates over the compression tip's model history plus the context-file
    manifest; when no agent is resident the Gateway answers from the session's
    frozen system prompt and tools pin. Payload bodies (``categories``,
    ``context_files``) pass through UNMODIFIED: labels, counts and order are
    Gateway-owned and never re-derived here.
*   Fallback path — when the RPC cannot answer (Gateway down, session not
    Gateway-resident, method unsupported) OR answers with NO categories
    (the Gateway agent is not resident and the session row has no frozen
    system prompt to measure — the shape of every WebUI-relayed session row
    on this host) the route projects the same occupancy numbers the composer
    context ring already shows (the #1436 rule:
    ``post_compression_context_tokens_estimate`` wins over ``last_prompt_tokens``,
    NEVER cumulative input_tokens) from persisted per-session counters. That
    projection carries NO categories — ``data_quality`` says which case
    produced the fallback instead of implying a breakdown that never measured
    anything. Only native forks (``session_source == "fork"``) skip the RPC.

Privacy boundary mirrors the plugin: metadata and token estimates only — no
transcript, prompt body, attachment content, or tool output ever leaves this
process, and the route mutates nothing. A value with no recorded source is
``null``, never inferred.
"""
from __future__ import annotations

import asyncio
import time
from urllib.parse import parse_qs

# One Gateway round-trip per popover poll (60 s) plus a manual refresh: bound it
# well under the browser's own api() timeout so the UI decides the failure, not
# a socket. Owner resolution adds one session.resume before the retry.
_RPC_TIMEOUT_SECONDS = 9.0
_TOTAL_TIMEOUT_SECONDS = 20.0

_OCCUPANCY_SOURCES = {
    "provider_usage": "exact provider measurement",
    "provider_usage_plus_delta": "provider usage plus local delta",
    "local_estimate": "local estimate",
}

def _field(source, name):
    if isinstance(source, dict):
        return source.get(name)
    return getattr(source, name, None)


def _int(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _gateway_error_status(exc) -> str:
    from hermes_cli.gateway_client import GatewayRPCError

    if isinstance(exc, GatewayRPCError):
        reason = (str(exc) or "error").strip().lower()
        if "not found" in reason or reason == "not_found":
            return "not_live"
        if "method" in reason or "unknown" in reason or "unsupported" in reason:
            return "unsupported"
        return "refused"
    return "unavailable"


async def _gateway_rpc(home, sid):
    """(payload, status) for one breakdown RPC, resolving a continuation owner once.

    The browser-side id may be a display segment of a compression lineage; the
    Gateway keys live sessions by the canonical owner, so a ``not_found`` first
    answer resolves the owner through ``session.resume`` (display projection)
    exactly like ``SessionRelay.run`` does before retrying.
    """
    from api.gateway_sessions import connect_local
    from hermes_cli.gateway_client import GatewayRPCError

    async with connect_local(home) as client:
        try:
            payload = await asyncio.wait_for(
                client.rpc("session.context_breakdown", session_id=sid),
                timeout=_RPC_TIMEOUT_SECONDS,
            )
            return payload, "ok"
        except GatewayRPCError as exc:
            if _gateway_error_status(exc) != "not_live":
                return None, _gateway_error_status(exc)
        snapshot = await asyncio.wait_for(
            client.rpc("session.resume", session_id=sid, display_projection=True),
            timeout=_RPC_TIMEOUT_SECONDS,
        )
        owner = str(snapshot.get("session_id") or "").strip() if isinstance(snapshot, dict) else ""
        if not owner or owner == sid:
            return None, "not_live"
        try:
            payload = await asyncio.wait_for(
                client.rpc("session.context_breakdown", session_id=owner),
                timeout=_RPC_TIMEOUT_SECONDS,
            )
            return payload, "ok"
        except GatewayRPCError as exc:
            return None, _gateway_error_status(exc)


def _gateway_breakdown(home, sid):
    """Run the RPC on a throwaway loop (request threads hold none of their own)."""
    try:
        return asyncio.run(asyncio.wait_for(_gateway_rpc(home, sid), timeout=_TOTAL_TIMEOUT_SECONDS))
    except Exception:
        return None, "unavailable"


def _occupancy(used, maximum, source_label, estimated=None):
    percent = None
    free = None
    if used is not None and maximum:
        percent = round((used / maximum) * 100, 1)
        free = max(0, maximum - used)
    return {
        "used": used,
        "max": maximum,
        "percent": percent,
        "free": free,
        "source": source_label or "unknown",
        "estimated": bool(estimated) if estimated is not None else None,
    }


def _from_gateway_payload(payload, sid):
    """Normalize occupancy; pass ``categories``/``context_files`` through verbatim."""
    if not isinstance(payload, dict):
        return None
    used = _int(payload.get("context_used"))
    maximum = _int(payload.get("context_max"))
    source_key = str(payload.get("context_source") or "provider_usage")
    occupancy = _occupancy(used, maximum, source_key, payload.get("context_estimated"))
    return {
        "data_origin": "gateway_rpc",
        "occupancy": occupancy,
        "estimated_total": _int(payload.get("estimated_total")),
        "categories": payload.get("categories") if isinstance(payload.get("categories"), list) else [],
        "context_files": payload.get("context_files") if isinstance(payload.get("context_files"), list) else [],
        "model": str(payload.get("model") or "") or None,
        "data_quality": [
            "Category estimates are the Gateway's snapshot for this conversation; "
            "a running turn updates them when the next model call completes.",
        ],
    }


def _from_persisted(source):
    """Ring-rule occupancy from persisted counters — no categories, by contract."""
    from api.routes import _sessions_active_context

    used, used_source, total, percent, scope = _sessions_active_context(source)
    notes = [
        "Category estimates and the context-file manifest require the Gateway "
        "session RPC; this projection only exposes the persisted per-session "
        "usage counters the composer ring shows.",
        "Occupancy is the last completed model call for this session; mid-turn "
        "deltas exist only inside the worker's stream.",
    ]
    occupancy = {
        "used": used,
        "max": total,
        "percent": percent,
        "free": (max(0, total - used) if used is not None and total else None),
        "source": used_source or "unknown",
        "estimated": True if used is not None else None,
        "scope": scope,
    }
    return {
        "data_origin": "webui_persisted",
        "occupancy": occupancy,
        "estimated_total": None,
        "categories": [],
        "context_files": [],
        "model": _field(source, "model") or None,
        "threshold_tokens": _int(_field(source, "threshold_tokens")),
        "data_quality": notes,
    }


def handle_session_context_breakdown(handler, parsed) -> bool:
    """GET /api/session/context_breakdown?session_id=… — read-only projection."""
    from api.helpers import bad, j

    query = parse_qs(parsed.query)
    sid = (query.get("session_id", [""])[0] or "").strip()
    if not sid:
        bad(handler, "session_id is required")
        return True

    from api import profiles as profiles_api

    key_profile = getattr(handler, "sessions_api_profile", None)
    active_profile = key_profile or profiles_api.get_active_profile_name()

    from api.config import LOCK, SESSIONS

    with LOCK:
        live = SESSIONS.get(sid)
        source = live
    if source is None:
        from api.routes import _sessions_active_index_rows

        for item in _sessions_active_index_rows():
            if isinstance(item, dict) and str(item.get("session_id") or "").strip() == sid:
                source = item
                break
    if source is None:
        bad(handler, "Session not found.", status=404)
        return True
    if not profiles_api._profiles_match(_field(source, "profile"), active_profile):
        # Existence in another profile is not disclosed to this credential/scope.
        bad(handler, "Session not found.", status=404)
        return True

    payload = {
        "session_id": sid,
        "profile": _field(source, "profile"),
        "source": _field(source, "source_label") or _field(source, "session_source") or _field(source, "source_tag"),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    gateway_status = "not_attempted"
    breakdown = None
    # WebUI-relayed chats run ON the Gateway under the browser's own session id
    # even though their persisted ``raw_source`` is null (the source of the
    # 2026-12-08 "no categories" report: an external-source-only gate skipped
    # the RPC for exactly these sessions). So every non-fork session asks the
    # Gateway first; only an actual answer (or its absence) decides the path.
    is_fork = _field(source, "session_source") == "fork"
    if not is_fork:
        try:
            home = profiles_api.get_hermes_home_for_profile(
                _field(source, "profile") or active_profile)
        except Exception:
            home = None
        if home:
            raw, gateway_status = _gateway_breakdown(home, sid)
            if raw is not None:
                breakdown = _from_gateway_payload(raw, sid)
                if breakdown is None:
                    gateway_status = "malformed"
                elif not breakdown["categories"]:
                    # Agentless with no frozen prompt: an empty category list is
                    # a MEASUREMENT gap, not zero occupancy — the persisted ring
                    # numbers are the honest floor, so degrade with a note.
                    breakdown, gateway_status = None, "no_categories"
                else:
                    occ = breakdown["occupancy"]
                    if not occ.get("used") or not occ.get("max"):
                        # Categories without an occupancy window happen on the
                        # live-agent path (the compressor reports no
                        # context_length for some local models). The ring's
                        # persisted counters ARE the owner-visible occupancy;
                        # borrowing them keeps the popover consistent with the
                        # ring while data_quality names the merged source.
                        fallback_occ = _from_persisted(source)["occupancy"]
                        if fallback_occ.get("used") or fallback_occ.get("max"):
                            breakdown["occupancy"] = fallback_occ
                            breakdown["data_quality"] = [
                                "The Gateway breakdown reported no occupancy "
                                "window for this session; the used/max numbers "
                                "come from the persisted composer-ring counters."
                            ] + list(breakdown["data_quality"])
    if breakdown is None:
        breakdown = _from_persisted(source)
        if gateway_status not in ("not_attempted", "ok"):
            label = {
                "not_live": "not Gateway-resident",
                "unsupported": "not supported by this Gateway",
                "refused": "refused by the Gateway",
                "unavailable": "unavailable",
                "malformed": "answered with an unexpected payload",
                "no_categories": "answered without category data (its agent is "
                                 "not resident and this session has no frozen "
                                 "system prompt to measure)",
            }.get(gateway_status, gateway_status)
            breakdown["data_quality"] = [
                f"The Gateway context_breakdown RPC was {label}; showing persisted "
                "usage counters instead."
            ] + list(breakdown["data_quality"])
    payload.update(breakdown)
    payload["gateway_status"] = gateway_status
    j(handler, payload, pretty=False)
    return True
