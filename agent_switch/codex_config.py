"""Round-trip edits of Codex's provider-owned config, preserving shared TOML."""
from __future__ import annotations

from collections.abc import Mapping
import tomllib

import tomlkit


MODEL_FIELDS = ('model', 'review_model', 'model_reasoning_effort', 'plan_mode_reasoning_effort', 'model_catalog_json')
NESTED_FIELDS = {'agents': ('default_subagent_model', 'default_subagent_reasoning_effort'),
                 'memories': ('extract_model', 'consolidation_model')}


def official_defaults(config):
    defaults = {key: config[key] for key in MODEL_FIELDS if key in config}
    for group, keys in NESTED_FIELDS.items():
        settings = config.get(group, {})
        if isinstance(settings, dict):
            defaults[group] = {key: settings[key] for key in keys if key in settings}
    return defaults


def _set_values(target, values):
    for key, value in values.items():
        if value is None:
            target.pop(key, None)
        else:
            target[key] = value


def _provider_table(doc, name, content):
    if 'model_providers' not in doc:
        doc['model_providers'] = tomlkit.table(is_super_table=True)
    tables = doc['model_providers']
    if not isinstance(tables, Mapping):
        raise ValueError('model_providers 必须是 TOML 表。')
    if any(key is not None and key.key == 'model_providers' and key.is_dotted() for key, _ in doc.body):
        # A new section inside a dotted assignment would absorb the root keys below it.
        inline = tomlkit.inline_table()
        inline.update(content)
        tables[name] = inline
    else:
        tables[name] = content


def _render(doc, original):
    result = doc.as_string()
    if '\r\n' in original:
        result = result.replace('\r\n', '\n').replace('\n', '\r\n')
    if tomllib.loads(result) != doc.unwrap():
        raise ValueError('Codex TOML 配置无法完整保留，请检查当前配置。')
    return result


def patch_config(text, values, provider=None):
    """Compatibility for callers editing the former local relay table."""
    doc = tomlkit.parse(text)
    if provider is not None:
        existing = doc.get('model_providers', {}).get('agent_switch')
        if existing and existing.get('name') != 'Agent Switch local relay':
            raise ValueError('已有同名 agent_switch 服务商配置。')
        _provider_table(doc, 'agent_switch', provider)
    _set_values(doc, values)
    return _render(doc, text)


def route_config(text, values, defaults, provider, proxy_origin):
    doc = tomlkit.parse(text)
    profile_name = doc.get('profile')
    profile = doc.get('profiles', {}).get(profile_name, {}) if profile_name else {}
    effective = values.get('model_provider') or 'openai'
    if (profile.get('model_provider') not in (None, '', effective)
            or profile.get('openai_base_url') or profile.get('experimental_bearer_token')):
        raise ValueError(f'当前 Codex profile「{profile_name}」覆盖了目标路由，请调整该 profile。')
    _set_values(doc, values)
    for group, keys in NESTED_FIELDS.items():
        nested = defaults.get(group, {})
        if group not in doc and not nested:
            continue
        if group not in doc:
            doc[group] = tomlkit.table()
        if not isinstance(doc[group], Mapping):
            raise ValueError(f'Codex 配置中的 {group} 必须是 TOML 表。')
        _set_values(doc[group], {key: nested.get(key) for key in keys})
    tables = doc.get('model_providers', {})
    if not isinstance(tables, Mapping):
        raise ValueError('model_providers 必须是 TOML 表。')
    # Keep profiles that explicitly select the old local relay working.
    profiles = doc.get('profiles', {})
    referenced = {item.get('model_provider') for item in profiles.values() if isinstance(item, Mapping)}
    old = tables.get('agent_switch', {})
    if isinstance(old, Mapping) and old.get('name') == 'Agent Switch local relay' and 'agent_switch' not in referenced:
        del tables['agent_switch']
    # Reserved built-in names cannot be overridden. Keep their contents as custom tables.
    for key in ('openai', 'ollama', 'lmstudio'):
        if key in tables and isinstance(tables[key], Mapping):
            suffix = 1
            candidate = 'cc-switch'
            while candidate in tables:
                suffix += 1
                candidate = f'cc-switch-{suffix}'
            tables[candidate] = tables.pop(key)
    if provider is not None:
        _provider_table(doc, 'custom', provider)
    elif 'custom' in tables:
        _provider_table(doc, 'custom', {'name': 'custom', 'base_url': proxy_origin + '/v1',
                                       'wire_api': 'responses', 'experimental_bearer_token': 'PROXY_MANAGED'})
    return _render(doc, text)
