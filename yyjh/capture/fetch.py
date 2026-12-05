# -*- coding: utf-8 -*-
"""主动取回 download3 云存档（本工具唯一的联网功能，需显式执行 fetch 命令）。

新版传输层（73670 等）：传输密钥为每请求随机 16 位字符串，用游戏公钥
RSA 封装后放在请求体 auto 字段；被动 HAR 无法恢复该密钥。本模块复用
HAR 中用户本人的登录会话，本地生成随机密钥并向官方游戏服务器发起一次
download3（等同于游戏客户端下载自己的云存档），响应在本地完整解密校验。

- 只连接游戏官方域名白名单，不经过任何第三方服务。
- 不使用系统代理、不跟随重定向；除 code=5 刷新一次版本头外不重试。
- 传输密钥 / realKey 只在内存中使用，不落盘、不写日志。

参考：cunsesjh/yanyu_ios_guanxing 的 capture/retrieve.py（见 NOTICE.md）。
"""
import base64
import datetime as dt
import json
import re
import secrets
import string
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .. import model, ui
from ..config import keytables
from ..core import codecs, xxtea
from ..game import player, protocol, savefmt
from . import envelope
from .har import Har

# 游戏公钥（APK assets/download-public.der，非私钥）。
RSA_N = int(
    'b7e9744b45faa620d31c30e96386e9cd5fb993deca45c9d60894f77db9eea9d078'
    '457694809df70524d730e2c00f046e605323bd5003bf2ca9bbb45cc5115a1dce257d'
    '42034f7e1c7a3e1a68e89a00108d1828ac26bd71ae4ac9b9230b9bc1016746a901'
    '5e70f1d9bd7f564b976164ffc1d96e93ab4066d5cbf402f5fc531151a9805c0716ab'
    'cb9825fe02f3897e57917a64cc2c7a71e88333590aa95923cf4a6be4241af78ca904'
    '5d65b67487194249e36903dda4c975fea73c07c191675445fe5fcf4572f8bd4795ba'
    '81a754505529922f8182719b431ceb2716ca87e2ba83a01e85ef75e463882d0b5376'
    'b6b3d66819e26c2b674f0a9ddefe934243ce87ad', 16)
RSA_E = 65537

HOSTS = frozenset((
    'ios.wlfy.blue8.cn', 'andr.wlfy.blue8.cn',
    'pre.wlfy.blue8.cn',            # 先行服（ios/android 同域名，按渠道头判平台）
    'wlfypre.whalegame.cn',         # 先行服新域名（73618+，HTTPS）
    'wlfyios.whalegame.cn',         # iOS 正式服（73670+，HTTPS）
    'yanyuonline.novastargame.net',  # 国际服
))
COPY_HEADERS = ('ver', 'appver', 'channel', 'realchannel', 'whale', 'lang',
                'blue', 'green', 'user-agent', 'plat', 'sn', 'sn2', 'sn3')
# 客户端更新后服务器会以 code=5 拒绝旧版本头；刷新一次即可继续下载。
CURRENT_GAME_VERSION = '73670'


def _headers(message):
    return {str(h.get('name', '')).strip().lower(): str(h.get('value', '')).strip()
            for h in (message.get('headers') or []) if isinstance(h, dict)}


def _body(message, response=False):
    part = message.get('content' if response else 'postData', {}) or {}
    text = part.get('text', '')
    if not isinstance(text, str):
        return None
    if part.get('encoding') == 'base64':
        return codecs.b64d(text)
    return text.encode('utf-8')


def _platform_of(headers, host):
    if host.startswith('ios.'):
        return 'ios'
    if host.startswith('andr.'):
        return 'android'
    for name in ('realchannel', 'channel'):
        value = (headers.get(name) or '').lower()
        if 'ios' in value:
            return 'ios'
        if 'android' in value or 'andr' in value:
            return 'android'
    plat = (headers.get('plat') or '').strip().lower()
    return plat if plat in ('ios', 'android') else 'android'


def session_from_har(path):
    """按时间正序扫描 HAR，选出最新的同账号完整登录会话。

    ProxyPin 等工具导出的条目可能是倒序（新→旧），状态机必须正序处理。
    返回 dict(url, account, session, area, protocol_key, headers, platform)。
    """
    entries = sorted(Har(path).entries,
                     key=lambda e: e.get('startedDateTime') or '')
    account = key = selected = None
    context_headers = {}
    for entry in entries:
        req = entry.get('request') or {}
        res = entry.get('response') or {}
        url = urlsplit(req.get('url', ''))
        if url.hostname not in HOSTS or url.path not in ('/api_check_user', '/api_command'):
            continue
        h, rh = _headers(req), _headers(res)
        try:
            payload = json.loads(_body(res, True) or b'{}')
        except (ValueError, TypeError, UnicodeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        acc = h.get('acc')
        if url.path == '/api_check_user':
            data = payload.get('data')
            if isinstance(data, dict):
                acc = data.get('acc') or acc
            # 成功登录是新会话边界；失败的校验不能抹掉可用会话。
            if (not acc or not 200 <= res.get('status', 0) < 300
                    or payload.get('code') != 0):
                continue
            account = key = selected = None
            context_headers = {}
        if acc and acc != account:
            account, key, selected = acc, None, None
            context_headers = {}
        if account:
            context_headers.update({name: value for name, value in h.items()
                                    if name in COPY_HEADERS})
        if rh.get('k') and account:
            key = selected = None
            try:
                key = protocol.derive(account, rh['k'])['real_key']
            except (ValueError, TypeError, KeyError):
                continue
        session = rh.get('session') or h.get('session')
        area = h.get('area') or h.get('server')
        if (url.path == '/api_command' and account and key and session
                and len(session) <= 4096
                and re.fullmatch(r'[1-9][0-9]{0,5}', area or '')
                and 200 <= res.get('status', 0) < 300
                and payload.get('code', 0) == 0):
            selected = dict(
                url=f'{url.scheme}://{url.hostname}/api_command',
                account=account, session=session, area=area,
                protocol_key=key, headers=context_headers.copy(),
                platform=_platform_of(context_headers, url.hostname or ''))
    if selected is None:
        raise ui.UserError(
            'HAR 未匹配到完整登录会话；请从登录前开始抓包，确保包含登录校验'
            '（k 响应头）及登录后的区服请求，再重新导出 HAR')
    return selected


def rsa_wrap(message, modulus=RSA_N, exponent=RSA_E):
    """RSAES-PKCS1-v1_5 公钥加密，与游戏客户端的 Cipher 一致。"""
    size = (modulus.bit_length() + 7) // 8
    if len(message) > size - 11:
        raise ValueError('RSA 消息过长')
    padding = bytes(secrets.randbelow(255) + 1 for _ in range(size - len(message) - 3))
    encoded = b'\x00\x02' + padding + b'\x00' + message
    return pow(int.from_bytes(encoded, 'big'), exponent, modulus).to_bytes(size, 'big')


def _prepare(session):
    """构造一次 download3 请求；返回 (body, headers, 本地随机传输密钥)。"""
    key = ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(16))
    auto = codecs.b64e(rsa_wrap(key.encode('ascii')))
    payload = json.dumps({'stamp': 0, 'auto': auto}, separators=(',', ':')).encode('ascii')
    body = codecs.b64e(xxtea.encrypt(payload, session['protocol_key'])).encode('ascii')
    headers = {k: v for k, v in session['headers'].items() if k in COPY_HEADERS}
    headers.update(acc=session['account'], session=session['session'], area=session['area'],
                   command='download3', **{'Content-Type': 'application/x-www-form-urlencoded',
                                           'Accept-Encoding': 'identity'})
    return body, headers, key


def _inner_candidates(payload, session):
    """extra = base64(XXTEA(psw(8), realKey)) -> psw × 渠道后缀候选。"""
    extra = payload.get('extra')
    if not isinstance(extra, str) or not extra:
        return ()
    blob = codecs.b64d(extra)
    plain = xxtea.decrypt(blob, session['protocol_key']) if blob else None
    try:
        psw = plain.decode('ascii') if plain else ''
    except UnicodeError:
        return ()
    if not re.fullmatch(r'[A-Za-z0-9]{8}', psw):
        return ()
    suffixes = keytables.suffix_order(session['platform']) + ['00000000']
    return tuple(psw + suffix for suffix in suffixes)


def _decode_response(payload, key, session):
    if not isinstance(payload, dict) or payload.get('code') != 0:
        code = payload.get('code') if isinstance(payload, dict) else None
        if code == 6:
            raise ui.UserError('登录会话已失效（code=6）；请在游戏重新登录并进入角色，'
                               '再抓取导出新的 HAR')
        if code == 5:
            raise ui.UserError('游戏服务器要求更新客户端版本（code=5），刷新版本头后仍被拒绝')
        raise ui.UserError(f'游戏服务器未返回成功的 download3 响应（code={code}）')
    text = payload.get('data')
    cipher = codecs.b64d(text) if isinstance(text, str) else None
    if not cipher:
        raise ui.UserError('download3 响应缺少合法存档数据')
    got = envelope.open_full(cipher, key, _inner_candidates(payload, session))
    if not got:
        raise ui.UserError('响应未通过内层解密校验（渠道后缀未知或封装再次变化）；'
                           '不输出残缺存档')
    data, version, inner_key = got
    declared = data.get('DBVersion')
    if declared is not None and str(declared) != str(int(version)):
        raise ui.UserError('存档真实版本号与解密版本头不一致')
    if str(data.get('ServerID', session['area'])) != session['area']:
        raise ui.UserError('返回存档区服与请求不一致')
    if data.get('EncryptID') and str(data['EncryptID']) != session['account']:
        raise ui.UserError('返回存档账号与请求不一致')
    if not isinstance(data.get('MainRole'), dict):
        raise ui.UserError('返回存档缺少 MainRole，不能作为完整存档')
    return data, version, inner_key


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _post_download3(session):
    """向官方服务器发起一次 download3；返回 (响应 JSON, 本次传输密钥)。"""
    url = urlsplit(session['url'])
    if (url.hostname not in HOSTS or url.scheme not in ('http', 'https')
            or url.path != '/api_command' or url.username or url.password or url.port):
        raise ui.UserError('请求目标不是受支持的游戏官方服务器')
    body, headers, key = _prepare(session)
    request = urllib.request.Request(session['url'], data=body, headers=headers, method='POST')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=30) as response:
            raw = response.read(envelope.MAX_SAVE_BYTES + 1)
    except urllib.error.HTTPError as error:
        raise ui.UserError(f'游戏服务器拒绝请求（HTTP {error.code}）；'
                           '请确认 HAR 会话和登录状态仍有效') from None
    except (urllib.error.URLError, OSError) as error:
        raise ui.UserError('游戏服务器连接失败；请检查网络及 HAR 会话有效期'
                           '（本命令不使用系统代理，未重试）') from None
    if len(raw) > envelope.MAX_SAVE_BYTES:
        raise ui.UserError('游戏服务器响应超过大小限制')
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        raise ui.UserError('游戏服务器返回的不是有效 JSON') from None
    return payload, key


def fetch_save(session):
    """取回并解码；code=5 时刷新一次版本头重试。"""
    payload, key = _post_download3(session)
    headers = session.get('headers') or {}
    if (isinstance(payload, dict) and payload.get('code') == 5
            and (str(headers.get('ver') or '') != CURRENT_GAME_VERSION
                 or str(headers.get('appver') or '') != CURRENT_GAME_VERSION)):
        session = dict(session)
        session['headers'] = dict(headers, ver=CURRENT_GAME_VERSION,
                                  appver=CURRENT_GAME_VERSION)
        payload, key = _post_download3(session)
    return _decode_response(payload, key, session)


def acquire(session, source):
    """主动取回完整存档并构造 SaveResult，接入既有保存/网页流程。"""
    data, version, inner_key = fetch_save(session)
    version_text = '%08d' % int(version)
    result = model.SaveResult(
        source=source, runtime=session['platform'], account=session['account'],
        save_id=savefmt.save_id_of(session['account']), server=session['area'],
        version=version_text,
        captured_at=dt.datetime.now(dt.timezone.utc).isoformat(),
        inner_key=inner_key, data=data)
    result.player = player.build(data, version_text)
    result.step('数据来源', '主动 download3（本人会话，官方服务器）')
    result.step('协议层', 'realKey 来自 HAR 登录握手')
    result.step('传输层', '本地随机密钥 + 游戏公钥 RSA 封装')
    result.step('内层', 'XXTEA、zlib 和 JSON 全部通过')
    return result