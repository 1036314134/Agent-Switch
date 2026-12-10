"""Bounded HTTPS requests; credentials never follow redirects."""
import gzip
import http.client
import io
import ipaddress
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import zlib


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_url(url, allow_local=False):
    if not isinstance(url, str) or len(url) > 2000 or re.search(r'[\s\\\x00-\x1f]', url):
        raise ValueError('服务地址包含无效字符。')
    p = urllib.parse.urlsplit(url)
    if p.username or p.password or not p.hostname or p.fragment or p.query:
        raise ValueError('服务地址必须是无用户名、密码、查询参数及片段的完整地址。')
    try:
        _ = p.port
    except ValueError:
        raise ValueError('端口无效。') from None
    local = p.hostname.lower() in ('localhost', 'localhost.localdomain') or p.hostname.lower().endswith('.localhost')
    try:
        local = local or not ipaddress.ip_address(p.hostname).is_global
    except ValueError:
        pass
    if local and not allow_local:
        raise ValueError('不允许把第三方凭据发送到本地或内网地址。')
    if p.scheme != 'https' and not (allow_local and p.scheme == 'http'):
        raise ValueError('第三方服务必须使用 HTTPS。')
    if '..' in urllib.parse.unquote(p.path).split('/'):
        raise ValueError('服务地址不能包含父目录路径。')
    return url.rstrip('/')


def json_request(url, method='GET', headers=None, data=None, opener=None, timeout=20):
    op = opener or urllib.request.build_opener(NoRedirect())
    body = json.dumps(data).encode() if data is not None else None
    h = {'Accept': 'application/json', 'User-Agent': 'AgentSwitch/0.1', **(headers or {})}
    if data is not None:
        h['Content-Type'] = 'application/json'
    request = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        with op.open(request, timeout=timeout) as response:
            limit = 1024 * 1024
            raw = response.read(limit + 1)
            if len(raw) > limit:
                return {'_error': 'response_too_large'}
            if response.headers.get('Content-Encoding', '').strip().lower() == 'gzip':
                try:
                    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
                        raw = stream.read(limit + 1)
                except (OSError, EOFError, zlib.error):
                    return {'_error': 'invalid_response'}
                if len(raw) > limit:
                    return {'_error': 'response_too_large'}
            try:
                value = json.loads(raw)
                return value if isinstance(value, dict) else {'_error': 'invalid_response'}
            except ValueError:
                return {'_error': 'human_verification_or_invalid_response'}
    except urllib.error.HTTPError as exc:
        with exc:
            return {'_error': 'redirect_blocked' if 300 <= exc.code < 400 else 'http_error', '_status': exc.code}
    except http.client.HTTPException:
        raise ValueError('无法连接服务商或读取响应中断。') from None
    except (OSError, ValueError):
        return {'_error': 'connection_failed'}
