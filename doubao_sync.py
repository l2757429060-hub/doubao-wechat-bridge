"""豆包客户端 ↔ 微信 双向同步的单一入口。

设计：
- 出（豆包→微信）：push 子命令，复用 wechat_push.do_send，单条、限长。
  ClawBot 单会话连续发送有配额（实测第 4 条起 prepare failed），
  所以这里强制压成一条、超长截断，不切块。
- 入（微信→豆包）：cmd_bot.py 每收到一条就追加到 inbox.jsonl；
  本脚本 inbox 子命令读出未处理条目并在 ack 文件里记下 mid，
  避免重复消费。

用法：
  python doubao_sync.py push --stdin          # 从标准输入读正文，推微信
  python doubao_sync.py push --text "内容"
  python doubao_sync.py push --image D:\\a.png [--text "说明"]   # 发图
  python doubao_sync.py inbox                 # 打印未处理条目并标记已读
  python doubao_sync.py inbox --peek          # 只打印，不标记
  python doubao_sync.py sessions              # 列出所有豆包会话（微信里发「列表」同理）
  python doubao_sync.py status                # 通道与积压状态
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
INBOX_FILE = ROOT / "inbox.jsonl"
ACK_FILE = ROOT / "inbox_acked.json"
PUSH_CONFIG = ROOT / "push_config.json"
MAX_CHARS = 1200          # 单条微信正文保守上限（含省略提示）
ACK_KEEP = 1000           # ack 记录保留条数


def _ensure_venv() -> None:
    """wechat_clawbot 只装在本目录 .venv 里。

    外部 agent/计划任务可能用别的 Python 调本脚本（量化项目 venv、系统 Python
    都没有该依赖），这里在 import 失败时自动切换到自带解释器，避免再出现
    ModuleNotFoundError: wechat_clawbot。
    """
    try:
        import wechat_clawbot  # noqa: F401

        return
    except ImportError:
        pass
    venv_py = ROOT / ".venv" / "Scripts" / "python.exe"
    if venv_py.exists() and Path(sys.executable).resolve() != venv_py.resolve():
        # Windows 上 os.execv 是“父进程立即退出、子进程 detach”，在自动化
        # shell 里长任务会随父 shell 结束被带走；用 subprocess.run 等完并
        # 透传退出码与输出。
        import subprocess

        proc = subprocess.run(
            [str(venv_py), str(Path(__file__).resolve()), *sys.argv[1:]]
        )
        raise SystemExit(proc.returncode)


_ensure_venv()


def _load_push_config() -> dict:
    """推送通道配置（push_config.json）。

    示例：
    {
      "primary": "wecom",
      "wecom": {"corpid": "ww...", "secret": "...", "agentid": 1000002, "touser": "@all"},
      "pushplus_token": "",
      "title": "豆包助手"
    }
    primary 指定首选通道；失败后按 wecom → clawbot → pushplus 依次兜底，
    全失败才落 outbox 离线队列。
    """
    try:
        data = json.loads(PUSH_CONFIG.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


WECOM_TOKEN_CACHE = ROOT / "push_token_cache.json"


def _wecom_token(wecom: dict) -> str:
    """企业微信 access_token，带本地缓存（有效期 7200s，提前 5 分钟换新）。"""
    import time as _time
    import urllib.parse
    import urllib.request

    corpid = (wecom.get("corpid") or "").strip()
    secret = (wecom.get("secret") or "").strip()
    if not corpid or not secret:
        raise RuntimeError("未配置 wecom.corpid / wecom.secret")
    now = int(_time.time())
    try:
        cache = json.loads(WECOM_TOKEN_CACHE.read_text("utf-8"))
    except Exception:
        cache = {}
    key = corpid + ":" + secret[-6:]
    hit = cache.get(key) or {}
    if hit.get("token") and int(hit.get("expires_at", 0)) > now + 300:
        return hit["token"]

    qs = urllib.parse.urlencode({"corpid": corpid, "corpsecret": secret})
    with urllib.request.urlopen(
        f"https://qyapi.weixin.qq.com/cgi-bin/gettoken?{qs}", timeout=15
    ) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if data.get("errcode") != 0:
        raise RuntimeError(f"gettoken 失败 errcode={data.get('errcode')} {data.get('errmsg')}")
    token = data["access_token"]
    cache[key] = {"token": token, "expires_at": now + int(data.get("expires_in", 7200))}
    try:
        WECOM_TOKEN_CACHE.write_text(json.dumps(cache), "utf-8")
    except Exception:
        pass
    return token


def _wecom_send(text: str, cfg: dict) -> tuple[bool, str]:
    """企业微信自建应用消息：不限条数（官方限每分钟 20 条），无需实名付费。"""
    import urllib.request

    wecom = cfg.get("wecom") or {}
    agentid = wecom.get("agentid")
    if not agentid:
        return False, "未配置 wecom.agentid"
    try:
        token = _wecom_token(wecom)
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"

    payload = json.dumps(
        {
            "touser": (wecom.get("touser") or "@all").strip(),
            "msgtype": "text",
            "agentid": int(agentid),
            "text": {"content": text},
            "safe": 0,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        f"https://qyapi.weixin.qq.com/cgi-bin/message/send?access_token={token}",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    if data.get("errcode") == 0:
        return True, "ok"
    return False, f"errcode={data.get('errcode')} {data.get('errmsg')}"


def _pushplus_send(text: str, cfg: dict) -> tuple[bool, str]:
    """通过 PushPlus 推到个人微信（pushplus.plus 公众号），无 ClawBot 配额限制。"""
    import urllib.request

    token = (cfg.get("pushplus_token") or "").strip()
    if not token:
        return False, "未配置 pushplus_token"
    title = (cfg.get("title") or "豆包助手").strip() or "豆包助手"
    payload = json.dumps(
        {"token": token, "title": title, "content": text, "template": "txt"},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://www.pushplus.plus/send",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    if data.get("code") == 200:
        return True, "ok"
    return False, f"code={data.get('code')} msg={data.get('msg')}"


def _load_acked() -> list[str]:
    if not ACK_FILE.exists():
        return []
    try:
        return json.loads(ACK_FILE.read_text("utf-8")).get("acked", [])
    except Exception:
        return []


def _save_acked(acked: list[str]) -> None:
    ACK_FILE.write_text(
        json.dumps({"acked": acked[-ACK_KEEP:]}, ensure_ascii=False), "utf-8"
    )


def _clawbot_send(text: str) -> tuple[bool, str]:
    from wechat_push import do_send

    rc = asyncio.run(do_send(text))
    return (rc == 0), ("" if rc == 0 else "ClawBot 被拒或异常")


def _channel_order(cfg: dict) -> list[str]:
    """主通道优先，其余按固定顺序兜底。"""
    has_wecom = bool((cfg.get("wecom") or {}).get("agentid"))
    has_pp = bool((cfg.get("pushplus_token") or "").strip())
    base = ["clawbot"]
    if has_wecom:
        base.append("wecom")
    if has_pp:
        base.append("pushplus")
    primary = (cfg.get("primary") or "clawbot").strip().lower()
    if primary in base:
        base.remove(primary)
        base.insert(0, primary)
    return base


def cmd_push(text: str) -> int:
    text = (text or "").strip()
    if not text:
        print("空内容，不发送", file=sys.stderr)
        return 1
    if len(text) > MAX_CHARS:
        text = text[: MAX_CHARS - 12].rstrip() + "\n…（全文见豆包客户端）"

    cfg = _load_push_config()
    errors = []
    for ch in _channel_order(cfg):
        if ch == "wecom":
            ok, err = _wecom_send(text, cfg)
        elif ch == "pushplus":
            ok, err = _pushplus_send(text, cfg)
        else:
            ok, err = _clawbot_send(text)
        if ok:
            print(f"[{ch}] 已发送")
            return 0
        errors.append(f"{ch}: {err}")
        print(f"[{ch}] 未发出 -> {err}", file=sys.stderr)

    # 所有通道都失败：落本地队列，cmd_bot 在收到下一条微信刷新
    # context/配额、或退避到期后自动补发。
    try:
        import outbox

        oid = outbox.enqueue(text)
        print(
            f"[outbox] 本次未发出({'; '.join(errors)})，已存入离线队列(id={oid})；"
            "给 ClawBot 发条微信激活后会自动补发。",
            file=sys.stderr,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[outbox] 入队失败: {type(exc).__name__}: {exc}", file=sys.stderr)
    return 2


def cmd_push_image(image_path: str, text: str = "") -> int:
    """上传本地图片到微信 CDN 并发 sendImage。

    ClawBot 的图片不是直传 URL，而是 AES-128-ECB 加密上传到 CDN 后拿
    x-encrypted-param 再发消息，SDK 里已有现成实现（send_weixin_media_file）。
    """
    p = Path(image_path)
    if not p.exists():
        print(f"文件不存在: {image_path}", file=sys.stderr)
        return 1
    if p.stat().st_size > 20 * 1024 * 1024:
        print("图片超过 20MB，微信侧会拒收", file=sys.stderr)
        return 1

    from wechat_clawbot.api.client import WeixinApiOptions, close_shared_client
    from wechat_clawbot.auth.accounts import CDN_BASE_URL
    from wechat_clawbot.messaging.send_media import send_weixin_media_file

    account = None
    try:
        account = json.loads((ROOT / "account.json").read_text("utf-8"))
    except Exception:
        pass
    if not account or not account.get("token") or not account.get("user_id"):
        print("没有可用凭据，先跑 login", file=sys.stderr)
        return 1

    opts = WeixinApiOptions(
        base_url=account.get("base_url") or "https://ilinkai.weixin.qq.com",
        token=account["token"],
        context_token=account.get("context_token"),
    )
    cdn = account.get("cdn_base_url") or CDN_BASE_URL

    async def _go() -> int:
        try:
            res = await send_weixin_media_file(str(p), account["user_id"], text or "", opts, cdn)
            print(json.dumps(res, ensure_ascii=False))
            return 0
        except Exception as exc:
            print(f"发图失败: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        finally:
            await close_shared_client()

    return asyncio.run(_go())


def cmd_inbox(peek: bool) -> int:
    if not INBOX_FILE.exists():
        print("[]")
        return 0
    acked = set(_load_acked())
    rows, fresh = [], []
    for line in INBOX_FILE.read_text("utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        mid = str(rec.get("mid") or "")
        if mid and mid in acked:
            continue
        rows.append(rec)
        if mid:
            fresh.append(mid)
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    if rows and not peek:
        _save_acked(_load_acked() + fresh)
    return 0


def cmd_sessions() -> int:
    import session_router

    print(session_router.format_list())
    print()
    print(session_router.current_text())
    return 0


def cmd_status() -> int:
    total = unread = 0
    if INBOX_FILE.exists():
        acked = set(_load_acked())
        for line in INBOX_FILE.read_text("utf-8").splitlines():
            if not line.strip():
                continue
            total += 1
            try:
                mid = str(json.loads(line).get("mid") or "")
            except Exception:
                mid = ""
            if not mid or mid not in acked:
                unread += 1
    account = None
    try:
        account = json.loads((ROOT / "account.json").read_text("utf-8"))
    except Exception:
        pass
    cfg = _load_push_config()
    wecom = cfg.get("wecom") or {}
    print(
        json.dumps(
            {
                "bridge_login": bool(account and account.get("token")),
                "login_user_id": (account or {}).get("user_id"),
                "inbox_total": total,
                "inbox_unread": unread,
                "channels": _channel_order(cfg),
                "wecom_configured": bool(wecom.get("agentid")),
                "wecom_touser": wecom.get("touser") or "@all",
                "pushplus_configured": bool((cfg.get("pushplus_token") or "").strip()),
                "primary": (cfg.get("primary") or "clawbot"),
                "inbox_file": str(INBOX_FILE),
                "checked_at": datetime.now().isoformat(timespec="seconds"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_test() -> int:
    """逐个通道推一条测试消息，用于开通后自检。"""
    cfg = _load_push_config()
    stamp = datetime.now().strftime("%H:%M:%S")
    rc = 0
    for ch in _channel_order(cfg):
        text = f"【通道自检 {stamp}】来自 {ch} 通道的测试消息。"
        if ch == "wecom":
            ok, err = _wecom_send(text, cfg)
        elif ch == "pushplus":
            ok, err = _pushplus_send(text, cfg)
        else:
            ok, err = _clawbot_send(text)
        print(f"{ch}: {'OK' if ok else 'FAIL ' + err}")
        rc = rc or (0 if ok else 1)
    return rc


def main() -> int:
    p = argparse.ArgumentParser(description="豆包 ↔ 微信 同步入口")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("push")
    sp.add_argument("--text", default="")
    sp.add_argument("--stdin", action="store_true")
    sp.add_argument("--image", default="", help="本地图片路径；给了就发图，--text 作为图注")

    si = sub.add_parser("inbox")
    si.add_argument("--peek", action="store_true")

    sub.add_parser("sessions")

    sub.add_parser("status")

    sub.add_parser("test")

    args = p.parse_args()
    if args.cmd == "push":
        if args.image:
            return cmd_push_image(args.image, args.text)
        text = sys.stdin.read() if args.stdin else args.text
        return cmd_push(text)
    if args.cmd == "inbox":
        return cmd_inbox(args.peek)
    if args.cmd == "sessions":
        return cmd_sessions()
    if args.cmd == "test":
        return cmd_test()
    return cmd_status()


if __name__ == "__main__":
    raise SystemExit(main())
