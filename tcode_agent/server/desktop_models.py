"""Desktop model settings; credentials arrive only over the native gated route."""
import asyncio
import json
import math
import re
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from fastapi import HTTPException

from ..atomic_storage import atomic_write_json, file_transaction
from ..config.manager import ConfigManager
from ..providers.opencode_go import opencode_go_headers
from ..runtime.fast_decisions import ENDPOINTS, Jev, valid_jev, vjev_base
from .config_files import _load_tcode_config
from ..config.options import has_model_key, model_key
from .state import ServerState

LOCK = asyncio.Lock()


def validate_service(payload):
    sid = str(payload.get('id') or '')
    if not re.fullmatch(r'[a-z0-9-]{1,64}', sid):
        raise HTTPException(400, '服务标识无效')
    kind, protocol = payload.get('kind'), payload.get('protocol')
    protocols = ENDPOINTS if kind == 'decision' else {'openai_compatible', 'ollama', 'anthropic'}
    if kind not in ('chat', 'embedding', 'decision') or not isinstance(protocol, str) or protocol not in protocols:
        raise HTTPException(400, '请选择有效的模型用途和接口协议')
    if kind == 'embedding' and protocol == 'anthropic':
        raise HTTPException(400, '此协议不支持嵌入模型')
    base = str(payload.get('base_url') or '').strip().rstrip('/')
    if protocol == 'vjev':
        try:
            base = vjev_base(base)
        except ValueError:
            raise HTTPException(400, '请填写本机或局域网 IPv4 地址和端口，如 http://127.0.0.1:8800/v1') from None
    parsed = urlsplit(base)
    if (parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment):
        raise HTTPException(400, '请填写不含凭据、查询参数的 HTTP(S) 接口地址')
    if protocol != 'vjev' and parsed.scheme == 'http' and parsed.hostname not in {'localhost', '127.0.0.1', '::1'}:
        raise HTTPException(400, '远程模型服务必须使用 HTTPS；本地服务可使用 HTTP')
    models = payload.get('models')
    if not isinstance(models, list) or not 1 <= len(models) <= 50:
        raise HTTPException(400, '请至少填写一个模型 ID，最多 50 个')
    models = list(dict.fromkeys(str(m).strip() for m in models))
    if any(not m or len(m) > 180 or any(ord(c) < 32 for c in m) for m in models):
        raise HTTPException(400, '模型 ID 不能为空或包含控制字符')
    if kind == 'decision' and ((protocol != 'vjev' and base != ENDPOINTS[protocol][0])
                               or not all(valid_jev(protocol, m) for m in models)):
        raise HTTPException(400, '请选择对应的 Jev 决策接口并填写有效的 Jev 模型 ID')
    name = str(payload.get('name') or '').strip()
    if not name or len(name) > 100:
        raise HTTPException(400, '请填写服务名称（不超过 100 字）')
    service = dict(id=sid, name=name, kind=kind, protocol=protocol, base_url=base, models=models)
    if 'goal_rsi' in payload:
        if kind != 'decision' or type(payload['goal_rsi']) is not bool:
            raise HTTPException(400, '只有决策模型可以辅助目标模式的经验学习')
        if payload['goal_rsi']:
            service['goal_rsi'] = True
    return service


def secret_name(sid):
    return 'TCODE_DESKTOP_MODEL_' + sid.replace('-', '_').upper() + '_KEY'


def provider(service):
    base = service['base_url']
    protocol = service['protocol']
    if protocol == 'ollama' and service['kind'] == 'chat' and not base.endswith('/v1'):
        base += '/v1'
    return {'npm': '@ai-sdk/anthropic' if protocol == 'anthropic' else '@ai-sdk/openai-compatible',
            'options': {'baseURL': base, 'apiKeyEnv': secret_name(service['id'])},
            'models': {m: {'name': m} for m in service['models']}}


def settings_view(config):
    services = config.get('desktop_model_services', {})
    rows = [{**s, 'key_saved': s.get('protocol') != 'vjev' and has_model_key(secret_name(s['id']), s)}
            for s in services.values()]
    from ..memory.embedding_provider import EmbeddingProvider
    return {'services': rows, 'embedding_local_only': EmbeddingProvider.local_embedding_enabled(), 'default_chat': config.get('model', ''),
            'default_embedding': config.get('desktop_embedding_default', ''),
            'default_decision': config.get('decision_model') or '',
            'embedding_enabled': bool(config.get('embeddings', {}).get('enabled'))}


async def probe(service, key, model):
    from ..providers.go_profile import require_normal
    require_normal()
    if model not in service['models']:
        raise HTTPException(400, '请选择此服务中的模型')
    if service['kind'] == 'decision':
        local = service['protocol'] == 'vjev'
        if not local and not key:
            raise HTTPException(400, '请填写 Jev 服务密钥')
        try:
            async with asyncio.timeout(8):
                await Jev(service['protocol'], model, key or '', service['base_url']).chat(
                    state='The page title is Example.', questions={'match': 'Is the title Example?'})
        except Exception:
            if local:
                raise HTTPException(400, 'vJev 测试失败，请检查局域网连接、端口及服务实际提供的模型 ID') from None
            raise HTTPException(400, 'Jev 测试失败，请检查网络、密钥、模型 ID 和决策接口权限') from None
        return {'ok': True, 'message': 'Jev 决策接口已返回有效判断'}
    base = service['base_url']
    headers = {'Authorization': f'Bearer {key}'} if key else {}
    if service['kind'] == 'embedding':
        if service['protocol'] == 'ollama':
            url, body = base.removesuffix('/v1') + '/api/embed', {'model': model, 'input': ['BenchThread connection test']}
        else:
            url, body = base + '/embeddings', {'model': model, 'input': ['BenchThread connection test'], 'encoding_format': 'float'}
    elif service['protocol'] == 'anthropic':
        url = base.removesuffix('/v1') + '/v1/messages'
        headers = {'x-api-key': key, 'anthropic-version': '2023-06-01'}
        body = {'model': model, 'max_tokens': 8, 'messages': [{'role': 'user', 'content': 'Reply OK'}]}
    else:
        if service['protocol'] == 'ollama' and not base.endswith('/v1'):
            base += '/v1'
        # Some compatible endpoints count reasoning against the same limit as
        # the short reply. Keep the probe bounded to a single request.
        url = base + '/chat/completions'
        body = {'model': model, 'max_tokens': 128, 'messages': [{'role': 'user', 'content': 'Reply OK'}]}
        headers.update(opencode_go_headers(base))
    def check_status(status):
        if status != 200:
            messages = {401: '密钥无效或已过期', 403: '服务拒绝访问，请检查账号权限',
                        404: '接口路径或模型 ID 不存在', 429: '服务限流或额度不足'}
            if service['kind'] == 'chat':
                messages.update({403: '请求被拒绝（403），请检查模型服务或代理的访问策略',
                                 407: '代理认证失败（407），请检查代理凭据，不是模型 API Key'})
            raise HTTPException(400, messages.get(status, f'服务返回 HTTP {status}，请检查接口配置')) from None

    limit = 2 * 1024 * 1024
    try:
        if service['kind'] == 'chat':
            # Use the default HTTP client from the same SDK as the chat provider.
            # Its proxy discovery may differ from aiohttp or a separate HTTPX install.
            if service['protocol'] == 'anthropic':
                from anthropic import DefaultAsyncHttpxClient
            else:
                from openai import DefaultAsyncHttpxClient
            try:
                client = DefaultAsyncHttpxClient(follow_redirects=False, timeout=None)
            except Exception as exc:
                # No model URL or response is involved in constructing the SDK transport.
                if type(exc).__name__ == 'InvalidURL' or (isinstance(exc, ValueError) and 'proxy' in str(exc).lower()):
                    raise HTTPException(400, '连接配置无效，请检查代理地址的协议、主机和端口') from None
                if isinstance(exc, ValueError):
                    raise HTTPException(400, '无法初始化模型连接，请检查网络和证书配置') from None
                raise
            async with asyncio.timeout(20), client:
                async with client.stream('POST', url, json=body, headers=headers) as response:
                    check_status(response.status_code)
                    raw = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=65536):
                        if len(raw) + len(chunk) > limit:
                            raise ValueError()
                        raw.extend(chunk)
            data = json.loads(raw)
            if service['protocol'] == 'anthropic':
                content = data.get('content')
                truncated = data.get('stop_reason') == 'max_tokens'
                if not isinstance(content, list) or not all(isinstance(p, dict) and p.get('type') for p in content):
                    raise ValueError()
            else:
                choices = data.get('choices')
                if not isinstance(choices, list) or not choices or not isinstance(choices[0].get('message'), dict):
                    raise ValueError()
                content = choices[0]['message'].get('content')
                truncated = choices[0].get('finish_reason') == 'length'
                if content is not None and not isinstance(content, (str, list)):
                    raise ValueError()
            has_text = bool(content.strip()) if isinstance(content, str) else (
                isinstance(content, list) and any(isinstance(part, dict) and part.get('type') == 'text'
                    and isinstance(part.get('text'), str) and part['text'].strip() for part in content))
            scope = '文本响应正常' if has_text else '已收到接口响应，但未验证到文本回复'
            if truncated and not has_text:
                scope = '接口已连接，但测试达到输出上限，未收到文本回复'
            return {'ok': True, 'text_verified': has_text, 'message': scope + '；流式和工具调用未验证'}

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20), trust_env=False) as client:
            async with client.post(url, json=body, headers=headers, allow_redirects=False) as response:
                check_status(response.status)
                raw = await response.content.read(limit + 1)
                if len(raw) > limit:
                    raise ValueError()
                data = json.loads(raw)
                vector = (data.get('embeddings') or [None])[0] if service['protocol'] == 'ollama' else (data.get('data') or [{}])[0].get('embedding')
                if (not isinstance(vector, list) or not vector or len(vector) > 8192
                        or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in vector)
                        or not any(vector)):
                    raise ValueError()
                return {'ok': True, 'message': f'嵌入模型连接成功，向量维度 {len(vector)}'}
    except HTTPException:
        raise
    except asyncio.TimeoutError:
        raise HTTPException(400, '连接超时，请检查服务地址或网络') from None
    except (ValueError, TypeError, AttributeError, IndexError):
        raise HTTPException(400, '服务返回的格式与所选协议不兼容') from None
    except aiohttp.ClientError:
        raise HTTPException(400, '无法连接模型服务，请检查地址、网络和证书') from None
    except Exception as exc:
        if service['kind'] != 'chat':
            raise
        # An HTTPS CONNECT rejection is a transport exception, not a model response.
        # HTTPX and HTTPX2 expose the status as the first word. Never echo proxy text.
        if type(exc).__name__ == 'ProxyError':
            status = str(exc).partition(' ')[0]
            if status in {'403', '407'}:
                check_status(int(status))
        raise HTTPException(400, '无法连接模型服务，请检查地址、代理、网络和证书') from None


async def model_settings(payload, *, actor=None):
    async with LOCK:
        workdir = ServerState.get_workdir()
        action = payload.get('action')
        from ..providers import subscriptions
        if str(action).startswith("subscription_") or (action == "list" and subscriptions.desktop()):
            from .go_settings import desktop_subscription_settings
            return await desktop_subscription_settings(payload, actor=actor)
        if subscriptions.active():
            raise HTTPException(409, '请先明确切回我的模型，再配置或测试其他服务。')
        if action == 'list':
            return settings_view(_load_tcode_config(workdir))
        service = None if action == 'reset_decision' else validate_service(payload)
        key = payload.get('api_key')
        if action == 'save':
            update = payload.get('key_update')
            if key is not None or update not in (None, 'stored', 'cleared'):
                raise HTTPException(400, '请通过桌面设置保管密钥')
            if update:
                # The plaintext never rides along with the save request.
                exists = has_model_key(secret_name(service['id']), service)
                if exists != (update == 'stored'):
                    raise HTTPException(409, '密钥状态已变化，请重试')
                key = True if exists else ''
        local_jev = service is not None and service['protocol'] == 'vjev'
        if local_jev and key is not None:
            raise HTTPException(400, '自托管 vJev 使用无密钥连接，请勿填写密钥')
        if action != 'save' and key is not None and (not isinstance(key, str) or len(key) > 8192 or '\n' in key or '\r' in key):
            raise HTTPException(400, '密钥格式无效')
        if action == 'test':
            # Never use another saved service's key for an edited endpoint.
            if key is None and not local_jev:
                old = _load_tcode_config(workdir).get('desktop_model_services', {}).get(service['id'])
                if not old or old['base_url'] != service['base_url'] or old['protocol'] != service['protocol']:
                    raise HTTPException(400, '地址或协议已改变，请重新填写密钥再测试')
                key = model_key(secret_name(service['id']), base_url=service['base_url'])
            return await probe(service, key, payload.get('model_id') or service['models'][0])
        if action not in {'save', 'default', 'reset_decision'} or (action != 'save' and key is not None):
            raise HTTPException(400, '未知操作')
        # Only write the desktop config root, never merge and persist workspace
        # overrides or credentials from developer/production configuration.
        path = Path(ConfigManager.resolve_config_root(workdir)) / 'tcode.json'
        with file_transaction(path):
            try:
                stored = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
            except (OSError, ValueError) as exc:
                raise HTTPException(409, '无法读取现有模型配置，未覆盖原文件') from exc
            if not isinstance(stored, dict) or not isinstance(stored.get('desktop_model_services', {}), dict):
                raise HTTPException(409, '现有模型配置格式无效，未覆盖原文件')
            if action == 'reset_decision':
                stored.pop('decision_model', None)
                atomic_write_json(path, stored)
                return {**settings_view(_load_tcode_config(workdir)), 'message': '快速判断已恢复使用主模型，已保存的 Jev 服务仍可选择。'}
            services = stored.setdefault('desktop_model_services', {})
            prior = services.get(service['id'])
            if prior and prior['kind'] != service['kind']:
                raise HTTPException(400, '不能更改已有服务的用途，请添加新服务')
            if prior and (prior['protocol'] == 'vjev') != local_jev:
                raise HTTPException(400, '切换自托管和云端服务时，请添加新服务')
            if action == 'default':
                if not prior or prior != service:
                    raise HTTPException(400, '请先保存此服务，再设置默认模型')
            elif prior and not local_jev and (prior['base_url'] != service['base_url'] or prior['protocol'] != service['protocol']) and key is None:
                raise HTTPException(400, '地址或协议已改变，请重新填写密钥（本地无密钥服务可留空并选择清除密钥）')
            services[service['id']] = service
            if service['kind'] == 'chat':
                current = str(stored.get('model', ''))
                prefix = 'desktop-' + service['id'] + '/'
                if current.startswith(prefix) and current[len(prefix):] not in service['models']:
                    raise HTTPException(400, '该模型当前为默认模型，请先切换默认模型再移除')
                stored.setdefault('provider', {})['desktop-' + service['id']] = provider(service)
            model = payload.get('model_id') or service['models'][0]
            if model not in service['models']:
                raise HTTPException(400, '默认模型不在此服务中')
            if service['kind'] == 'decision':
                prefix = 'desktop-' + service['id'] + '/'
                if key == '' and prior and action == 'save':
                    if str(stored.get('decision_model', '')).startswith(prefix):
                        stored.pop('decision_model', None)
                elif not local_jev and not (key if key is not None else prior and has_model_key(secret_name(service['id']), service)):
                    raise HTTPException(400, '请填写 Jev 服务密钥后再启用')
                else:
                    stored['decision_model'] = prefix + model
            elif action == 'default':
                if service['kind'] == 'chat':
                    stored['model'] = 'desktop-' + service['id'] + '/' + model
                else:
                    stored['desktop_embedding_default'] = service['id'] + '/' + model
                    stored['embeddings'] = {'enabled': True, 'provider': 'ollama' if service['protocol'] == 'ollama' else 'openai_compatible',
                                            'model': model, 'options': {'baseURL': service['base_url'], 'apiKeyEnv': secret_name(service['id'])}}
            elif service['kind'] == 'embedding' and prior != service and str(stored.get('desktop_embedding_default', '')).startswith(service['id'] + '/'):
                raise HTTPException(400, '请添加新服务并切换默认模型；当前默认嵌入服务保持不变，以免静默改变索引来源')
            atomic_write_json(path, stored)
        return {**settings_view(_load_tcode_config(workdir)), 'message': '已保存。更换嵌入模型后请重建相关向量索引；不会自动删除或重建已有数据。' if service['kind'] == 'embedding' and action == 'default' else '已保存，后续新任务使用新配置；进行中的任务不受影响。'}
