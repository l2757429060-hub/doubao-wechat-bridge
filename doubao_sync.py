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
    """可选的第三方稳定通道配置（PushPlus）。

    push_config.json 示例：
    {"primary": "clawbot", "pushplus_token": "xxx", "title": "豆包助手"}
    primary=pushplus 时先走 PushPlus；否则 ClawBot 被拒后用它兜底。
    """
    try:
        data = json.loads(PUSH_CONFIG.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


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


def cmd_push(text: str) -> int:
    text = (text or "").strip()
    if not text:
        print("空内容，不发送", file=sys.stderr)
        return 1
    if len(text) > MAX_CHARS:
        text = text[: MAX_CHARS - 12].rstrip() + "\n…（全文见豆包客户端）"

    cfg = _load_push_config()
    pp_token = (cfg.get("pushplus_token") or "").strip()
    pp_primary = (cfg.get("primary") or "clawbot").strip().lower() == "pushplus"

    # 可选：PushPlus 作为主通道（不受 ClawBot 会话窗口/配额影响）
    if pp_primary and pp_token:
        ok, err = _pushplus_send(text, cfg)
        if ok:
            print("[pushplus] 已发送")
            return 0
        print(f"[pushplus] 主通道失败，转 ClawBot: {err}", file=sys.stderr)

    from wechat_push import do_send

    rc = asyncio.run(do_send(text))
    if rc == 0:
        return 0

    # ClawBot 被配额/会话窗口拒绝（如 prepare failed）：若配了 PushPlus，
    # 先用它即时兜底，避免等用户发微信激活；PushPlus 也不可用再落离线队列。
    if pp_token:
        ok, err = _pushplus_send(text, cfg)
        if ok:
            print("[pushplus] ClawBot 未发出，已由 PushPlus 兜底发送", file=sys.stderr)
            return 0
        print(f"[pushplus] 兜底通道也失败: {err}", file=sys.stderr)

    # 落本地队列，cmd_bot 在收到下一条微信刷新 context/配额、或退避
    # 到期后自动补发。
    try:
        import outbox

        oid = outbox.enqueue(text)
        print(
            f"[outbox] 本次未发出，已存入离线队列(id={oid})；"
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
    print(
        json.dumps(
            {
                "bridge_login": bool(account and account.get("token")),
                "login_user_id": (account or {}).get("user_id"),
                "inbox_total": total,
                "inbox_unread": unread,
                "pushplus_configured": bool((cfg.get("pushplus_token") or "").strip()),
                "pushplus_primary": (cfg.get("primary") or "clawbot").lower() == "pushplus",
                "inbox_file": str(INBOX_FILE),
                "checked_at": datetime.now().isoformat(timespec="seconds"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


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
    return cmd_status()


if __name__ == "__main__":
    raise SystemExit(main())
