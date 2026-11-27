"""Assign client ownership to provider records from the original shared list."""
import copy
import secrets
import uuid

from .storage import SecretError


def _references(active, client):
    if not isinstance(active, dict):
        return set()
    if client == 'antigravity':
        pid = active.get('provider_id') if active.get('mode') == 'provider' else None
    elif active.get('kind') == 'aggregation':
        members = active.get('members') or []
        return {pid for pid in members if isinstance(pid, str)} if isinstance(members, list) else set()
    else:
        pid = active.get('id') if active.get('kind') == 'provider' else None
    return {pid} if isinstance(pid, str) else set()


def _clone_for_antigravity(store, row, reserved):
    original_id = row['id']
    original = store.get_secret('provider:' + original_id)
    if not isinstance(original, dict) or not original.get('api_key') or not original.get('proxy_key'):
        raise ValueError('双端使用的旧服务商缺少本机凭据，无法安全拆分。原配置仍可恢复。')
    # A stop after writing this credential but before publishing state.json must
    # reuse the same ID and key. Never replace an unrelated encrypted file.
    suffix = 0
    while True:
        seed = f'agent-switch/provider-v1/antigravity/{original_id}/{suffix}'
        candidate = uuid.uuid5(uuid.NAMESPACE_URL, seed).hex
        suffix += 1
        if candidate in reserved:
            continue
        try:
            existing = store.get_secret('provider:' + candidate)
        except SecretError:
            continue  # An unreadable orphan must not be overwritten.
        if existing is None or (isinstance(existing, dict) and existing.get('legacy_proxy_id') == original_id
                                and existing.get('proxy_key')):
            break
    secret = {**original, 'legacy_proxy_id': original_id, 'legacy_proxy_key': original['proxy_key'],
              'proxy_key': existing['proxy_key'] if existing else secrets.token_urlsafe(32)}
    if secret != existing:
        store.put_secret('provider:' + candidate, secret)
    return {**copy.deepcopy(row), 'id': candidate, 'client': 'antigravity', 'legacy_proxy_id': original_id}


def assign_clients(store, state):
    active = state.get('active', {})
    codex = _references(active.get('codex'), 'codex')
    antigravity = _references(active.get('antigravity'), 'antigravity')
    saved_group = state.get('settings', {}).get('codex_aggregation') or {}
    codex.update(_references({**saved_group, 'kind': 'aggregation'}, 'codex'))
    # The encrypted backup is one JSON document. Only its active selection is used.
    for backup in state.get('backups', []):
        client = {'codex': 'codex', 'antigravity-desktop-config': 'antigravity',
                  'antigravity-credential': 'antigravity'}.get(backup.get('kind'))
        if not client:
            continue
        try:
            payload = store.load_backup(backup['id'])
        except (KeyError, ValueError, OSError):
            continue  # A missing older backup adds no evidence about this provider.
        if isinstance(payload, dict):
            (codex if client == 'codex' else antigravity).update(_references(payload.get('active'), client))

    rows = state.get('providers', [])
    reserved = {row['id'] for row in rows} | set(state.get('pending_provider_deletions', []))
    migrated = []
    for row in rows:
        pid = row['id']
        use_ag = pid in antigravity or bool(row.get('antigravity_model'))
        capabilities = row.get('aggregation_capabilities') or {}
        use_codex = pid in codex or bool(capabilities.get('image_input') or capabilities.get('reasoning_levels'))
        if row.get('protocol') == 'gemini':
            migrated.append({**row, 'client': 'antigravity'})
        elif use_ag and use_codex:
            clone = _clone_for_antigravity(store, row, reserved)
            reserved.add(clone['id'])
            current_ag = active.get('antigravity') or {}
            currently_selected = current_ag.get('mode') == 'provider' and current_ag.get('provider_id') == pid
            # Older selected gateways predate the direct-connect option and used the local relay.
            # Historical and unknown selections can restore their backup through the new route.
            if not currently_selected or current_ag.get('proxy_enabled') is False:
                clone['legacy_proxy_retired'] = True
            if currently_selected:
                current_ag['provider_id'] = clone['id']
            migrated.extend([{**row, 'client': 'codex'}, clone])
        else:
            migrated.append({**row, 'client': 'antigravity' if use_ag else 'codex'})
    state.update(providers=migrated, version=2)
