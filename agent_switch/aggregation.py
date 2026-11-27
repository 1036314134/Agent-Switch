"""Codex model selection and the corresponding Responses relay routes."""
from __future__ import annotations

import re


MODEL_ID = re.compile(r'[A-Za-z0-9._:/-]{1,160}')
PREFIX = 'as-provider-'
# Shared catalog values recognized by both the CLI and desktop clients.
REASONING_LEVELS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh')


def aggregation_capabilities(value):
    if not isinstance(value, dict):
        raise ValueError('聚合模型能力必须包含有效的输入类型和推理档位。')
    image = value.get('image_input', False)
    levels = value.get('reasoning_levels', [])
    if not isinstance(image, bool) or not isinstance(levels, list) or any(level not in REASONING_LEVELS for level in levels):
        raise ValueError('图片输入必须为布尔值，推理档位可选 ' + '、'.join(REASONING_LEVELS) + '。')
    return {'image_input': image, 'reasoning_levels': [level for level in REASONING_LEVELS if level in levels]}


def model_list(primary, extra):
    if not isinstance(extra, list) or len(extra) > 64:
        raise ValueError('每家服务商最多可添加 64 个额外模型。')
    models = [primary]
    for value in extra:
        if not isinstance(value, str) or not MODEL_ID.fullmatch(value):
            raise ValueError('额外模型列表中有无效的模型 ID。')
        if value not in models:
            models.append(value)
    return models


def provider_routes(provider):
    caps = aggregation_capabilities(provider.get('aggregation_capabilities', {}))
    effort = provider.get('effort')
    routes = {}
    for model in model_list(provider['model'], provider.get('extra_models', [])):
        levels = caps['reasoning_levels']
        if not levels and model == provider['model'] and effort in REASONING_LEVELS:
            levels = [effort]
        default_effort = effort if effort in levels else 'medium' if 'medium' in levels else next(iter(levels), None)
        routes[model] = {'provider_id': provider['id'], 'model': model, 'name': provider['name'],
                         'image_input': caps['image_input'], 'reasoning_levels': levels, 'default_effort': default_effort}
    return routes


def build_group(state, selection, group_id):
    if not isinstance(selection, dict):
        raise ValueError('请选择聚合成员和默认服务商。')
    members = selection.get('members')
    default = selection.get('default_id')
    if (not isinstance(members, list) or not 1 <= len(members) <= 64
            or any(not isinstance(pid, str) for pid in members)
            or len(set(members)) != len(members) or default not in members):
        raise ValueError('默认服务商必须在所选聚合成员中，最多可选 64 家。')
    providers = {p['id']: p for p in state['providers']}
    routes = {}
    endpoints = {}
    for pid in [default, *(p for p in members if p != default)]:
        provider = providers.get(pid)
        if (not provider or provider.get('client') != 'codex' or provider['protocol'] != 'openai'
                or not provider.get('has_key')):
            raise ValueError('聚合成员必须是已配置密钥的 Codex Responses 服务商。')
        endpoints[pid] = provider['base_url']
        for model, route in provider_routes(provider).items():
            slug = model if pid == default else f'{PREFIX}{pid}/{model}'
            if pid == default and model.startswith(PREFIX):
                raise ValueError(f'默认服务商的模型 ID 不能以 {PREFIX} 开头。')
            routes[slug] = route
    return {'kind': 'aggregation', 'id': group_id, 'members': list(endpoints),
            'default_id': default, 'endpoints': endpoints, 'routes': routes}


def model_catalog(routes):
    # Codex reads this at startup; older stored route snapshots have no capability declarations.
    models = []
    for priority, (slug, route) in enumerate(routes.items()):
        label = f'{route["model"]} · {route["name"]}'
        models.append({'slug': slug, 'display_name': label, 'description': label,
                       'visibility': 'list', 'supported_in_api': True, 'priority': priority,
                       'shell_type': 'shell_command', 'base_instructions': 'You are a coding assistant.',
                       'supported_reasoning_levels': [{'effort': level, 'description': level} for level in route.get('reasoning_levels', [])],
                       # Older Codex versions gate the entire reasoning object on this flag.
                       'default_reasoning_level': route.get('default_effort'),
                       'supports_reasoning_summaries': bool(route.get('reasoning_levels')), 'default_reasoning_summary': 'none',
                       'support_verbosity': False, 'supports_parallel_tool_calls': False,
                       'input_modalities': ['text', 'image'] if route.get('image_input') else ['text'], 'experimental_supported_tools': [],
                       'truncation_policy': {'mode': 'bytes', 'limit': 10000}})
    return {'models': models}
