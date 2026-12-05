# -*- coding: utf-8 -*-
"""新版随机传输密钥信封与主动取回：纯合成输入，不发起真实网络请求。"""
import base64
import json

import pytest

from yyjh import ui
from yyjh.capture import decode, envelope, fetch
from yyjh.core import codecs, xxtea
from yyjh.game import protocol, savefmt

ACCOUNT = "fake-account-007"
SESSION = "9019039227"
PSW = "testpsw8"
INNER = PSW + "po06ewkx"
SAVE = {"EncryptID": ACCOUNT, "DBVersion": 73670, "ServerID": 53,
        "MainRole": {"Name": "合成角色", "Level": 9}, "Roles": [], "Rnds": [1]}


def _h(**values):
    return [{"name": key, "value": str(value)} for key, value in values.items()]


def _k_and_key():
    k = codecs.b64e(xxtea.encrypt(b"abc123XYZ987", protocol.key0(ACCOUNT)))
    return k, protocol.derive(ACCOUNT, k)["real_key"]


def _session(real_key):
    return dict(url="http://andr.wlfy.blue8.cn/api_command", account=ACCOUNT,
                session=SESSION, area="53", protocol_key=real_key,
                headers={"ver": "73670", "appver": "73570",
                         "channel": "lanjing_android_taptap",
                         "realchannel": "lanjing_android_taptap",
                         "whale": "82", "lang": "cn", "blue": "0" * 32,
                         "green": "1796491628", "plat": "android"},
                platform="android")


def _login_entries(with_k=True):
    k, _ = _k_and_key()
    check = {
        "startedDateTime": "2026-12-05T17:23:35+00:00",
        "request": {"url": "http://andr.wlfy.blue8.cn/api_check_user",
                    "headers": _h(ver=73670, appver=73570, whale=82, lang="cn",
                                  channel="lanjing_android_taptap")},
        "response": {"status": 200, "headers": _h(k=k) if with_k else [],
                     "content": {"text": json.dumps({"code": 0, "data": {"acc": ACCOUNT}})}},
    }
    cmd = {
        "startedDateTime": "2026-12-05T17:27:07+00:00",
        "request": {"url": "http://andr.wlfy.blue8.cn/api_command",
                    "headers": _h(command="download3", acc=ACCOUNT, session=SESSION,
                                  area=53, ver=73670, appver=73570, plat="android",
                                  whale=82, channel="lanjing_android_taptap")},
        "response": {"status": 200, "headers": [],
                     "content": {"text": json.dumps({"code": 0})}},
    }
    return check, cmd


def _write_har(tmp_path, entries):
    path = tmp_path / "synthetic.har"
    path.write_text(json.dumps({"log": {"entries": entries}}), encoding="utf-8")
    return str(path)


# ────────────────────────── 信封 ──────────────────────────

def test_envelope_roundtrip_and_wrong_key():
    key = "Ab3dEfGh1jKlMn0p"
    cipher = envelope.build_envelope(SAVE, 73670, INNER, key)
    got = envelope.open_full(cipher, key, ["wrongkeyxxxxxxxx", INNER])
    assert got == (SAVE, "00073670", INNER)
    assert envelope.open_full(cipher, "WrongKey12345678", [INNER]) is None


def test_open_envelope_strips_1_to_4_padding_bytes():
    packed = codecs.zlib_c(json.dumps({"a": 1}).encode())
    env = b"00073670" + xxtea.encrypt_raw(envelope._pad_full(packed), INNER)
    text = codecs.b64e(env).encode("ascii")
    for extra in range(1, 5):
        assert envelope.open_envelope(text + b"\x00" * extra) == env
    assert envelope.open_envelope(b"not base64!!") is None


def test_inflate_json_tolerates_trailing_padding():
    packed = codecs.zlib_c(json.dumps({"a": 1}).encode())
    assert envelope.inflate_json(packed + b"\x00" * 4) == {"a": 1}
    assert envelope.inflate_json(packed + b"\x00" * 8) is None


# ────────────────────────── RSA 封装 ──────────────────────────

def test_rsa_wrap_pkcs1_v1_5_roundtrip():
    # 两个梅森素数构造测试模数（与游戏公钥无关），用私钥指数验证封装结构。
    p, q = (1 << 521) - 1, (1 << 127) - 1
    n = p * q
    d = pow(65537, -1, (p - 1) * (q - 1))
    message = b"Ab3dEfGh1jKlMn0p"
    ct = fetch.rsa_wrap(message, modulus=n)
    size = (n.bit_length() + 7) // 8
    assert len(ct) == size
    encoded = pow(int.from_bytes(ct, "big"), d, n).to_bytes(size, "big")
    assert encoded[:2] == b"\x00\x02"
    sep = encoded.index(b"\x00", 2)
    assert b"\x00" not in encoded[2:sep]
    assert encoded[sep + 1:] == message


def test_prepare_builds_valid_request():
    _, real_key = _k_and_key()
    session = _session(real_key)
    body, headers, key = fetch._prepare(session)
    assert len(key) == 16 and key.isalnum()
    obj = json.loads(xxtea.decrypt(codecs.b64d(body.decode("ascii")), real_key))
    assert obj["stamp"] == 0
    assert len(base64.b64decode(obj["auto"])) == 256
    assert headers["command"] == "download3"
    assert headers["session"] == SESSION
    assert headers["Accept-Encoding"] == "identity"


# ────────────────────────── 会话提取 ──────────────────────────

def test_session_from_har_handles_reversed_entries(tmp_path):
    check, cmd = _login_entries()
    path = _write_har(tmp_path, [cmd, check])  # ProxyPin 式倒序
    session = fetch.session_from_har(path)
    assert session["account"] == ACCOUNT
    assert session["session"] == SESSION
    assert session["area"] == "53"
    assert session["platform"] == "android"
    assert session["url"] == "http://andr.wlfy.blue8.cn/api_command"


def test_session_from_har_requires_k(tmp_path):
    check, cmd = _login_entries(with_k=False)
    path = _write_har(tmp_path, [check, cmd])
    with pytest.raises(ui.UserError, match="登录会话"):
        fetch.session_from_har(path)


# ────────────────────────── 主动取回（mock 网络） ──────────────────────────

def _ok_payload(session, key, save=None):
    cipher = envelope.build_envelope(save or SAVE, "00073670", INNER, key)
    return {"code": 0, "data": codecs.b64e(cipher),
            "extra": codecs.b64e(xxtea.encrypt(PSW.encode(), session["protocol_key"]))}


def test_fetch_save_decodes_random_key_response(monkeypatch):
    _, real_key = _k_and_key()
    session = _session(real_key)

    def fake_post(sess):
        _, _, key = fetch._prepare(sess)
        return _ok_payload(sess, key), key

    monkeypatch.setattr(fetch, "_post_download3", fake_post)
    data, version, inner_key = fetch.fetch_save(session)
    assert data == SAVE
    assert version == "00073670"
    assert inner_key == INNER


def test_fetch_save_refreshes_version_on_code5(monkeypatch):
    _, real_key = _k_and_key()
    session = _session(real_key)
    calls = []

    def fake_post(sess):
        calls.append(dict(sess["headers"]))
        if len(calls) == 1:
            return {"code": 5}, "unusedkey1234567"
        _, _, key = fetch._prepare(sess)
        return _ok_payload(sess, key), key

    monkeypatch.setattr(fetch, "_post_download3", fake_post)
    data, _, _ = fetch.fetch_save(session)
    assert data == SAVE
    assert len(calls) == 2
    assert calls[1]["ver"] == fetch.CURRENT_GAME_VERSION
    assert calls[1]["appver"] == fetch.CURRENT_GAME_VERSION


def test_fetch_save_expired_session(monkeypatch):
    _, real_key = _k_and_key()
    monkeypatch.setattr(fetch, "_post_download3",
                        lambda sess: ({"code": 6}, "unusedkey1234567"))
    with pytest.raises(ui.UserError, match="失效"):
        fetch.fetch_save(_session(real_key))


def test_acquire_builds_save_result(monkeypatch):
    _, real_key = _k_and_key()
    session = _session(real_key)

    def fake_post(sess):
        _, _, key = fetch._prepare(sess)
        return _ok_payload(sess, key), key

    monkeypatch.setattr(fetch, "_post_download3", fake_post)
    result = fetch.acquire(session, "synthetic.har")
    assert result.account == ACCOUNT
    assert result.version == "00073670"
    assert result.nick == "合成角色"
    assert result.server == "53"
    assert result.captured_at
    assert result.data == SAVE


# ────────────────────────── 被动失败指引 ──────────────────────────

def test_passive_failure_points_to_fetch(tmp_path):
    k, real_key = _k_and_key()
    save = {"EncryptID": ACCOUNT, "DBVersion": 73570, "MainRole": {"Name": "合成"}}
    content = savefmt.build_old(save, "00073570", INNER)
    # 错误 token 封装 → 时间派生路径必然失败；请求体携带 RSA auto 特征。
    blob = codecs.b64e(xxtea.encrypt(content.encode("ascii"), "wrongtoken123456"))
    body = json.dumps({"code": 0, "data": blob,
                       "extra": codecs.b64e(xxtea.encrypt(PSW.encode(), real_key))})
    auto_body = codecs.b64e(xxtea.encrypt(
        json.dumps({"stamp": 0, "auto": "Zm9v"}).encode("ascii"), real_key))
    check, cmd = _login_entries()
    cmd["request"]["postData"] = {"mimeType": "application/x-www-form-urlencoded",
                                  "text": auto_body}
    cmd["request"]["headers"] = _h(command="download3", acc=ACCOUNT, session=SESSION,
                                   area=53, ver=73570, plat="android")
    cmd["response"]["content"]["text"] = body
    path = _write_har(tmp_path, [check, cmd])
    with pytest.raises(decode.DownloadFormatChanged) as excinfo:
        decode.decode(path)
    assert "fetch" in excinfo.value.reason