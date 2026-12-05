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
  python doubao_sync.py push --image D:\a.png [--text "说明"]   # 发图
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
MAX_CHARS = 1200          # 单条微信正文保守上限（含省略提示）
ACK_KEEP = 1000           # ack 记录保留条数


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
    from wechat_push import do_send

    return asyncio.run(do_send(text))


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
    print(
        json.dumps(
            {
                "bridge_login": bool(account and account.get("token")),
                "login_user_id": (account or {}).get("user_id"),
                "inbox_total": total,
                "inbox_unread": unread,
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
