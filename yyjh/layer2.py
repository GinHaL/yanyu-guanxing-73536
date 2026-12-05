# -*- coding: utf-8 -*-
"""HAR 解析与角色唯一存档输出；无 local / ADB / 内存或密钥缓存流程。"""
import argparse
import os

from . import report, ui
from .capture import decode as har_decode
from .config import paths


def pipeline_capture(args):
    path = paths.resolve(args.input)
    if not os.path.isfile(path):
        raise ui.UserError(f"找不到 HAR 文件：{path}")
    if not path.lower().endswith(".har"):
        raise ui.UserError("仅支持输入 .har 文件")
    ui.title("从 HAR 解析存档")
    ui.info(f"  输入：{os.path.basename(path)}")
    try:
        result = har_decode.decode(path)
        saved = report.write_latest(
            result, paths.resolve_out(args.outdir) if getattr(args, "outdir", None) else None
        )
    except har_decode.UnsupportedVersion as exc:
        raise ui.UserError(str(exc)) from exc
    except har_decode.DownloadFormatChanged as exc:
        raise ui.UserError(f"下载存档解析失败：{exc.reason}") from exc
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise ui.UserError(f"HAR 处理失败：{exc}") from exc

    ui.ok(f"完成：{result.nick or '未命名角色'} "
          f"{result.runtime}·s{result.server or '0'} "
          f"版本 {result.version}，{result.field_count} 字段")
    ui.info("  保存位置：" + paths.rel(saved["dir"]))
    return saved


def pipeline_fetch(args):
    """主动取回：新版随机传输密钥无法被动解密时，用本人会话联网下载。"""
    from .capture import fetch as har_fetch

    path = paths.resolve(args.input)
    if not os.path.isfile(path):
        raise ui.UserError(f"找不到 HAR 文件：{path}")
    if not path.lower().endswith(".har"):
        raise ui.UserError("仅支持输入 .har 文件")
    ui.title("主动取回云存档")
    ui.info(f"  输入：{os.path.basename(path)}")
    session = har_fetch.session_from_har(path)
    ui.step("会话", f"{session['platform']}·s{session['area']} "
                   f"账号 {session['account'][:3]}***")
    if getattr(args, "check", False):
        ui.ok("离线检查通过：HAR 含完整登录会话；去掉 --check 即实际联网取回")
        return None
    ui.info("  即将向官方游戏服务器发起一次 download3（使用 HAR 中本人会话，不经过第三方）")
    try:
        result = har_fetch.acquire(session, path)
        saved = report.write_latest(
            result, paths.resolve_out(args.outdir) if getattr(args, "outdir", None) else None
        )
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise ui.UserError(f"主动取回失败：{exc}") from exc
    ui.ok(f"完成：{result.nick or '未命名角色'} "
          f"{result.runtime}·s{result.server or '0'} "
          f"版本 {result.version}，{result.field_count} 字段")
    ui.info("  保存位置：" + paths.rel(saved["dir"]))
    return saved


def add_parsers(sub):
    p = sub.add_parser("capture", help="解析 >=73536 的 HAR 并替换该角色唯一存档")
    p.add_argument("input", metavar="抓包.har")
    p.add_argument("--outdir", help="自定义角色存档目录")
    p.set_defaults(func=pipeline_capture)
    f = sub.add_parser("fetch", help="用 HAR 会话主动取回云存档（联网；新版随机传输密钥适用）")
    f.add_argument("input", metavar="抓包.har")
    f.add_argument("--outdir", help="自定义角色存档目录")
    f.add_argument("--check", action="store_true",
                   help="只离线检查 HAR 会话是否完整，不联网")
    f.set_defaults(func=pipeline_fetch)
    return p
