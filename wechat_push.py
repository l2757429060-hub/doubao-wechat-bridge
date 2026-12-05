"""微信 ClawBot 推送桥：独立 venv 跑，不污染量化项目依赖。

用法：
  python wechat_push.py login                  # 生成二维码，等微信扫码
  python wechat_push.py send --text "内容"      # 推送文本
  python wechat_push.py send --file msg.txt     # 推送文件内容
  python wechat_push.py status                  # 查看凭据状态
"""
import argparse
import asyncio
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ACCOUNT_FILE = ROOT / "account.json"
QR_PNG = ROOT / "qr.png"
LOG_FILE = ROOT / "wechat_push.log"

MAX_CHUNK = 1500  # 单条微信文本保守上限


def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_account() -> dict | None:
    if not ACCOUNT_FILE.exists():
        return None
    try:
        return json.loads(ACCOUNT_FILE.read_text("utf-8"))
    except Exception as e:
        log(f"读取凭据失败: {e}")
        return None


def write_qr_png(data: str) -> bool:
    """把扫码内容渲染成 PNG；缺依赖时返回 False，不阻断登录流程。"""
    try:
        import qrcode

        qr = qrcode.QRCode(
            box_size=10, border=4, error_correction=qrcode.constants.ERROR_CORRECT_M
        )
        qr.add_data(data)
        qr.make(fit=True)
        qr.make_image(fill_color="black", back_color="white").save(str(QR_PNG))
        return True
    except Exception as e:  # 缺 Pillow / 写盘失败都只降级，不影响扫码轮询
        log(f"生成二维码图片失败（不影响扫码）: {type(e).__name__}: {e}")
        return False


async def do_login(force: bool = True) -> int:
    from wechat_clawbot.api.client import close_shared_client
    from wechat_clawbot.auth.accounts import DEFAULT_BASE_URL
    from wechat_clawbot.auth.login_qr import (
        start_weixin_login_with_qr,
        wait_for_weixin_login,
    )

    log("正在获取微信登录二维码...")
    try:
        start = await start_weixin_login_with_qr(api_base_url=DEFAULT_BASE_URL, force=force)
        if not start.qrcode_url:
            log(f"获取二维码失败: {start.message}")
            return 1

        log(f"QR_DATA: {start.qrcode_url}")
        if write_qr_png(start.qrcode_url):
            log(f"二维码已生成: {QR_PNG}")
        else:
            log("qrcode 库不可用，只能使用上面的 QR_DATA 字符串")

        log("请用微信扫码确认（我→设置→插件→ClawBot 需已启用）")
        wait = await wait_for_weixin_login(
            session_key=start.session_key,
            api_base_url=DEFAULT_BASE_URL,
            verbose=True,
        )
        if not wait.connected:
            log(f"登录未完成: {wait.message}")
            return 1
        if not wait.account_id or not wait.bot_token:
            log("服务器未返回完整凭据")
            return 1

        account = {
            "token": wait.bot_token,
            "base_url": wait.base_url or DEFAULT_BASE_URL,
            "account_id": wait.account_id,
            "user_id": wait.user_id,
            "saved_at": datetime.now(timezone.utc).isoformat(),
        }
        ACCOUNT_FILE.write_text(json.dumps(account, indent=2, ensure_ascii=False), "utf-8")
        log(f"✅ 登录成功 account_id={wait.account_id} user_id={wait.user_id}")
        return 0
    finally:
        await close_shared_client()


def _split(text: str, limit: int = MAX_CHUNK) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks, buf = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if buf:
                chunks.append(buf)
                buf = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(buf) + len(line) + 1 > limit:
            chunks.append(buf)
            buf = line
        else:
            buf = f"{buf}\n{line}" if buf else line
    if buf:
        chunks.append(buf)
    return [c for c in chunks if c.strip()] or [""]


async def do_send(text: str) -> int:
    from dataclasses import asdict, is_dataclass

    from wechat_clawbot.api.client import (
        WeixinApiOptions,
        _api_post_fetch,
        _build_base_info,
        close_shared_client,
    )
    from wechat_clawbot.messaging.send import _build_text_message_req, markdown_to_plain_text

    account = load_account()
    if not account:
        log("没有凭据，先跑 login")
        return 1
    to = account.get("user_id")
    if not to:
        log("凭据里缺 user_id，请重新 login")
        return 1

    plain = markdown_to_plain_text(text)
    opts = WeixinApiOptions(
        base_url=account.get("base_url") or "https://ilinkai.weixin.qq.com",
        token=account["token"],
        context_token=account.get("context_token"),
    )

    def _raw_send(chunk: str) -> str:
        req = _build_text_message_req(to, chunk, opts.context_token, f"push-{int(time.time() * 1000)}")
        body = asdict(req) if is_dataclass(req) else req
        body["base_info"] = _build_base_info()
        return json.dumps(body, ensure_ascii=False)

    chunks = _split(plain)
    try:
        for i, chunk in enumerate(chunks, 1):
            raw = await _api_post_fetch(
                base_url=opts.base_url,
                endpoint="ilink/bot/sendmessage",
                body=_raw_send(chunk),
                token=opts.token,
                timeout_ms=20000,
                label="push",
            )
            # SDK 不校验业务码，这里必须自己看 ret / message_id
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = {}
            if parsed.get("ret") not in (None, 0) or not parsed.get("message_id"):
                log(f"发送被拒: {raw}")
                return 1
            log(f"已发送 {i}/{len(chunks)} message_id={parsed.get('message_id')}")
            if i < len(chunks):
                await asyncio.sleep(1.0)
        return 0
    except Exception as e:
        log(f"发送失败: {type(e).__name__}: {e}")
        return 1
    finally:
        await close_shared_client()


def do_status() -> int:
    account = load_account()
    if not account:
        log("未登录：没有 account.json")
        return 1
    log(f"已登录 account_id={account.get('account_id')} user_id={account.get('user_id')}")
    log(f"保存于 {account.get('saved_at')}  base_url={account.get('base_url')}")
    log(f"token={account.get('token', '')[:6]}***")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="微信 ClawBot 推送桥")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_login = sub.add_parser("login")
    p_login.add_argument("--keep", action="store_true", help="复用未过期二维码")

    p_send = sub.add_parser("send")
    p_send.add_argument("--text", default="")
    p_send.add_argument("--file", default="")
    p_send.add_argument("--stdin", action="store_true", help="从标准输入读 UTF-8 内容")

    sub.add_parser("status")

    args = parser.parse_args()
    if args.cmd == "login":
        return asyncio.run(do_login(force=not args.keep))
    if args.cmd == "send":
        if args.stdin:
            text = sys.stdin.read()
        elif args.file:
            text = Path(args.file).read_text("utf-8")
        else:
            text = args.text
        if not text.strip():
            log("没有内容可发")
            return 1
        return asyncio.run(do_send(text))
    return do_status()


if __name__ == "__main__":
    sys.exit(main())
