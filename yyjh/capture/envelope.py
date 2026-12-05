# -*- coding: utf-8 -*-
"""新版传输信封（随机传输密钥 + RSA auto）的解码与重建。

结构与旧 session.py 时间派生路径的关键差异：
    data = Base64( XXTEA_raw( 传输密钥,
               Base64( 版本号(8) + XXTEA_raw(内层密钥, zlib(JSON)) ) + 补零 ) )

- 传输密钥是每请求随机 16 位字符串，RSA 封装后放在请求体 auto 字段，
  被动 HAR 无法恢复，只能由 fetch.py 主动取回时本地生成。
- 外层/内层 XXTEA 均**无尾部长度字**，旧的长度字预言机会误杀正确密钥；
  明文补零到下一个 4 字节边界（已对齐时也补一整块）。
- 外层解出的 base64 文本尾部混有 0~4 个填充字节，逐个砍掉后严格解码。

参考：cunsesjh/yanyu_ios_guanxing 的 capture/envelope.py（见 NOTICE.md）。
"""
import base64
import binascii
import json
import zlib

from ..config.constants import SAVE_VERSION_LEN
from ..core import codecs, xxtea

MAX_SAVE_BYTES = 32 * 1024 * 1024


def open_envelope(stage1):
    """外层 raw 明文（base64 文本 + 填充）-> 信封二进制（版本号8 + 内层密文）。"""
    if not stage1:
        return None
    for drop in range(5):
        chunk = stage1[:len(stage1) - drop] if drop else stage1
        if len(chunk) % 4 == 1:          # base64 有效长度不可能是 4n+1
            continue
        padded = chunk + b"=" * ((4 - len(chunk) % 4) % 4)
        try:
            env = base64.b64decode(padded, validate=True)
        except (binascii.Error, ValueError):
            continue
        if (len(env) > SAVE_VERSION_LEN and len(env) % 4 == 0
                and env[:SAVE_VERSION_LEN].isdigit()):
            return env
    return None


def inflate_json(plain):
    """内层 raw 明文 -> JSON dict；容忍 zlib/gzip 头与 ≤7 字节尾部填充。"""
    if not plain:
        return None
    for wbits in (15, -15, 47):
        try:
            dec = zlib.decompressobj(wbits)
            raw = dec.decompress(plain, MAX_SAVE_BYTES + 1)
            if len(raw) > MAX_SAVE_BYTES or not dec.eof or dec.unconsumed_tail:
                continue
            if len(dec.unused_data) > 7:
                continue
            result = json.loads(raw)
            if isinstance(result, dict):
                return result
        except (zlib.error, ValueError, UnicodeError):
            continue
    return None


def open_full(cipher, key, inner_keys):
    """传输层解密 -> (存档 dict, 8 位版本号, 内层密钥)；失败返回 None。

    inner_keys 按优先级逐候选验证（extra 恢复的 psw × 渠道后缀）。
    """
    if not cipher or len(cipher) < 16 or len(cipher) % 4:
        return None
    stage1 = xxtea.decrypt_raw(cipher, key)
    env = open_envelope(stage1)
    if not env:
        return None
    version = env[:SAVE_VERSION_LEN].decode("ascii")
    inner = env[SAVE_VERSION_LEN:]
    seen = set()
    for ik in inner_keys:
        if not ik or ik in seen:
            continue
        seen.add(ik)
        plain = xxtea.decrypt_raw(inner, ik)
        data = inflate_json(plain)
        if data is not None:
            return data, version, ik
    return None


def _pad_full(buf):
    """补零到下一 4 字节边界；已对齐时也补一整块（游戏加密语义）。"""
    return buf + b"\x00" * (4 - len(buf) % 4)


def build_envelope(data, version, inner_key, transfer_key, level=6):
    """按新版信封重建 data 密文（合成测试与格式文档用，与 open_full 互逆）。"""
    version_text = str(version).zfill(SAVE_VERSION_LEN)
    packed = codecs.zlib_c(json.dumps(
        data, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8"), level)
    inner = xxtea.encrypt_raw(_pad_full(packed), inner_key)
    text = codecs.b64e(version_text.encode("ascii") + inner).encode("ascii")
    return xxtea.encrypt_raw(_pad_full(text), transfer_key)