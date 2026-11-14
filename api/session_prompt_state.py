"""Content-free snapshots of the serving WebUI's pending user prompts."""

import math
import re


def _timing_request(kind, data, id_key):
    """Allowlist supplied metadata; never infer an ID, timestamp or deadline."""
    request = {'kind': kind}
    if isinstance(data, dict):
        prompt_id = data.get(id_key)
        if isinstance(prompt_id, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', prompt_id):
            request['prompt_id'] = prompt_id
        for key in ('requested_at', 'expires_at'):
            value = data.get(key)
            # Bound before isfinite: arbitrary-size ints must not be coerced
            # to float. Exact numeric types also exclude bool and subclasses.
            if type(value) in (int, float) and 0 <= value <= 253402300799 and math.isfinite(value):
                request[key] = value
        requested = request.get('requested_at')
        expires = request.get('expires_at')
        # Zero expiry explicitly means unlimited, not an expired deadline.
        if requested is not None and expires and requested > expires:
            del request['expires_at']
    return request


def snapshot_pending_prompts():
    """Use the same approval reconciliation and clarify queues as WebUI cards.

    Locks are acquired separately, never nested. This is a request-time snapshot,
    not an atomic transaction across both queues. No prompt content escapes.
    """
    from api import clarify
    from api import route_approvals as approvals

    counts = {}
    timing = {}
    with approvals._lock:
        for sid in set(approvals._pending) | set(approvals._gateway_queues):
            head, _, _ = approvals.reconcile_gateway_pending_mirror_locked(sid)
            queue = approvals._pending.get(sid)
            mirrors = queue if isinstance(queue, list) else [queue] if queue else []
            producers = list(approvals._gateway_queues.get(sid) or [])
            # One producer can have one UI mirror. Count the request once,
            # including producers whose callback has not created a mirror yet.
            tokens = {approvals._gateway_mirror_entry_token(p) for p in producers}
            identities = {
                (str(p.data.get('run_id') or ''), str(p.data.get('approval_id') or ''))
                for p in producers if p.data.get('approval_id')
            }
            count = len(producers)
            for item in mirrors:
                if isinstance(item, dict) and item.get(approvals._GATEWAY_MIRROR_FLAG):
                    token = item.get(approvals._GATEWAY_MIRROR_TOKEN)
                    identity = (str(item.get('run_id') or ''), str(item.get('approval_id') or ''))
                    if (token and token in tokens) or (identity[1] and identity in identities):
                        continue
                count += 1
            if count:
                counts[sid] = {'approval': count}
                data = head if head is not None else producers[0].data if producers else None
                # Polling order remains authoritative. For a bound head mirror,
                # use the matching producer's current metadata, not its copy.
                if isinstance(head, dict) and head.get(approvals._GATEWAY_MIRROR_FLAG):
                    token = head.get(approvals._GATEWAY_MIRROR_TOKEN)
                    identity = (str(head.get('run_id') or ''), str(head.get('approval_id') or ''))
                    for producer in producers:
                        producer_identity = (str(producer.data.get('run_id') or ''),
                                             str(producer.data.get('approval_id') or ''))
                        if ((token and token == approvals._gateway_mirror_entry_token(producer))
                                or (identity[1] and identity == producer_identity)):
                            data = producer.data
                            break
                timing.setdefault(sid, []).append(_timing_request('approval', data, 'approval_id'))
    with clarify._lock:
        for sid in set(clarify._pending) | set(clarify._gateway_queues):
            queue = clarify._gateway_queues.get(sid) or []
            count = len(queue) if queue else int(bool(clarify._pending.get(sid)))
            if count:
                counts.setdefault(sid, {})['clarification'] = count
                data = queue[0].data if queue else clarify._pending.get(sid)
                timing.setdefault(sid, []).append(_timing_request('clarification', data, 'clarify_id'))
    return {
        sid: {
            'waiting_for_user': True,
            'pending_prompt_count': sum(kinds.values()),
            'pending_prompt_types': sorted(kinds),
            'prompt_timing': {'status': 'ok', 'requests': timing.get(sid, [])},
        }
        for sid, kinds in counts.items()
    }


def prompt_fields(state=None):
    """Stable defaults for a session with no unresolved UI prompt."""
    return state if state is not None else {
        'waiting_for_user': False,
        'pending_prompt_count': 0,
        'pending_prompt_types': [],
        'prompt_timing': {'status': 'ok', 'requests': []},
    }
