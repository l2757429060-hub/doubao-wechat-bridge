"""微信 ClawBot 命令机器人（网关模式）。

架构：
  微信消息 → cmd_bot.py（只负责收发）→ 本地网关 /internal/command
                                            ├─ deepseek-flash 判意图
                                            ├─ 选股：起 main.py run，/internal/result 轮询
                                            └─ 状态/帮助：直接回文本

路由、执行、文案全部在 webui/quant_core.py，网页和微信共用一份。
网关没起时会回提示，不再本地兜底执行。

依赖：account.json（wechat_push.py login 生成）、webui/gateway.py 在跑。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
import urllib.error
import urllib.request
from dataclasses import asdict, is_dataclass
from datetime import datetime
from pathlib import Path

import session_router

from wechat_clawbot.api.client import (
    WeixinApiOptions,
    _api_post_fetch,
    _build_base_info,
    close_shared_client,
    get_updates,
)
from wechat_clawbot.messaging.send import _build_text_message_req, markdown_to_plain_text

ROOT = Path(__file__).resolve().parent
ACCOUNT_FILE = ROOT / "account.json"
STATE_FILE = ROOT / "cmd_bot_state.json"
LOG_FILE = ROOT / "cmd_bot.log"
INBOX_FILE = ROOT / "inbox.jsonl"
WX_HEARTBEAT = ROOT / "wx_agent.heartbeat"
WX_HEARTBEAT_TTL = 90


def wx_agent_alive(now: float | None = None) -> bool:
    """wx_agent.py 每 5 秒写一次心跳；超过 90 秒没更新就认为它挂了，退回小量兜底。"""
    now = time.time() if now is None else now
    try:
        return (now - float(WX_HEARTBEAT.read_text("utf-8"))) < WX_HEARTBEAT_TTL
    except Exception:
        return False

GATEWAY = "http://127.0.0.1:8090"
RUN_TIMEOUT = 1800

# 系统轻量化类任务：交给网关里的小量（deepseek-flash）直接答，
# 不必让豆包 CLI 跑一整轮。命中条件 = 出现下列系统级说法 + 短句。
LIGHT_HINTS = (
    "轻量化",
    "系统瘦身",
    "精简系统",
    "系统优化",
    "清理磁盘",
    "清理垃圾",
    "开机启动",
    "启动项",
    "资源占用",
    "内存占用",
    "磁盘占用",
    "降低占用",
    "降负载",
    "省资源",
)


def is_light_task(text: str) -> bool:
    """系统轻量化/资源占用这类问题走小量，重的活才给豆包 CLI。"""
    t = (text or "").strip()
    if not t or len(t) > 100:
        return False
    return any(h in t for h in LIGHT_HINTS)


def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


# ── 凭据 ────────────────────────────────────────────

def load_account() -> dict:
    return json.loads(ACCOUNT_FILE.read_text("utf-8"))


def save_account(acc: dict) -> None:
    ACCOUNT_FILE.write_text(json.dumps(acc, indent=2, ensure_ascii=False), "utf-8")


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text("utf-8"))
        except Exception:
            pass
    return {"seen": [], "last_run": ""}


def save_state(state: dict) -> None:
    state["seen"] = state.get("seen", [])[-200:]
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False), "utf-8")


def append_inbox(mid: str, text: str, action: str = "chat", media: list[str] | None = None) -> None:
    """把收到的微信消息落一份到 inbox.jsonl，供豆包端读取。

    action 是网关判定结果：
      chat / chat_fallback → 由 wx_agent.py 调豆包 CLI 回答
      run_selection / train_status / status … → 网关小量自己回，豆包端不抢答
    media 是已解密落盘的附件路径（图片），豆包端的 agent 可以直接 Read。
    """
    try:
        rec = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "mid": mid,
            "text": text,
            "channel": "wechat",
            "action": action,
            "media": media or [],
        }
        with open(INBOX_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as exc:
        log(f"inbox 写入失败: {type(exc).__name__}: {exc}")


MEDIA_DIR = ROOT / "inbound_media"


def _sniff_ext(buf: bytes) -> str:
    if buf[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if buf[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if buf[:4] == b"GIF8":
        return ".gif"
    if buf[:4] == b"RIFF" and buf[8:12] == b"WEBP":
        return ".webp"
    return ".bin"


async def _save_media(buf, content_type, subdir, max_bytes, filename=None) -> dict[str, str]:
    """SDK 的 save_media 回调：把解密后的字节落到 inbound_media/。"""
    if len(buf) > max_bytes:
        raise RuntimeError(f"media too large: {len(buf)} > {max_bytes}")
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    ext = _sniff_ext(buf)
    path = MEDIA_DIR / f"{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}{ext}"
    path.write_bytes(buf)
    return {"path": str(path)}


async def fetch_image(acc: dict, item) -> str | None:
    """下载并解密入站图片，返回本地路径；失败返回 None。"""
    try:
        from wechat_clawbot.auth.accounts import CDN_BASE_URL
        from wechat_clawbot.media.download import download_media_from_item

        cdn = acc.get("cdn_base_url") or CDN_BASE_URL
        opts = await download_media_from_item(
            item,
            cdn,
            _save_media,
            log,
            log,
            "cmd",
        )
        return opts.decrypted_pic_path
    except Exception as exc:
        log(f"图片下载异常: {type(exc).__name__}: {exc}")
        return None


# ── 网关调用 ────────────────────────────────────────

def gateway_command(text: str) -> dict:
    payload = json.dumps({"text": text, "source": "wechat"}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{GATEWAY}/internal/command",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read().decode("utf-8"))


def gateway_result() -> dict:
    with urllib.request.urlopen(f"{GATEWAY}/internal/result", timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def gateway_pending() -> str:
    """配额不足时网关会把这轮结果存下来，等下次上行消息补发。"""
    try:
        with urllib.request.urlopen(f"{GATEWAY}/internal/pending", timeout=10) as resp:
            return (json.loads(resp.read().decode("utf-8")).get("text") or "").strip()
    except Exception:
        return ""


def clear_pending() -> None:
    req = urllib.request.Request(
        f"{GATEWAY}/internal/pending/clear",
        data=b"{}",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
    except Exception:
        pass


async def resend_pending(acc: dict) -> None:
    text = await asyncio.to_thread(gateway_pending)
    if not text:
        return
    log(f"有积压结果 {len(text)} 字，配额刷新后补发")
    if await send_text(acc, text):
        await asyncio.to_thread(clear_pending)
        log("积压结果已补发")


# ── 发送 ────────────────────────────────────────────

async def send_text(acc: dict, text: str) -> bool:
    to = acc.get("user_id")
    if not to:
        log("缺 user_id，无法发送")
        return False
    plain = markdown_to_plain_text(text)
    opts = WeixinApiOptions(
        base_url=acc.get("base_url") or "https://ilinkai.weixin.qq.com",
        token=acc["token"],
        context_token=acc.get("context_token"),
    )
    req = _build_text_message_req(to, plain, opts.context_token, f"cmd-{int(time.time() * 1000)}")
    body = asdict(req) if is_dataclass(req) else req
    body["base_info"] = _build_base_info()
    try:
        raw = await _api_post_fetch(
            base_url=opts.base_url,
            endpoint="ilink/bot/sendmessage",
            body=json.dumps(body, ensure_ascii=False),
            token=opts.token,
            timeout_ms=20000,
            label="cmd",
        )
    except Exception as exc:
        log(f"发送异常: {type(exc).__name__}: {exc}")
        return False
    try:
        parsed = json.loads(raw)
    except Exception:
        parsed = {}
    if parsed.get("ret") not in (None, 0) or not parsed.get("message_id"):
        log(f"发送被拒: {raw[:200]}")
        return False
    log(f"已发送 message_id={parsed.get('message_id')} 内容={plain[:24]!r}")
    return True


# ── 动作处理 ────────────────────────────────────────

async def handle_run(acc: dict, state: dict) -> None:
    deadline = time.time() + RUN_TIMEOUT
    while time.time() < deadline:
        await asyncio.sleep(10)
        try:
            snap = await asyncio.to_thread(gateway_result)
        except Exception as exc:
            log(f"结果轮询失败: {type(exc).__name__}: {exc}")
            continue
        if snap.get("state") == "done":
            state["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            save_state(state)
            text = snap.get("text") or ""
            # 成功结果由项目通知层直接推微信，这里只在失败时补一条，避免重复占配额
            if text.startswith(("选股失败", "选股异常")):
                await send_text(acc, text)
            else:
                log("选股完成，结果已由通知层推送")
            return
    await send_text(acc, "选股超过 30 分钟没回来，去网页 /history 看看。")


async def main_loop(once: bool = False) -> int:
    acc = load_account()
    state = load_state()
    buf = state.get("updates_buf", "")
    run_task: asyncio.Task | None = None
    log("命令机器人启动（网关模式），等待消息…")

    while True:
        try:
            resp = await get_updates(
                base_url=acc.get("base_url") or "https://ilinkai.weixin.qq.com",
                token=acc["token"],
                get_updates_buf=buf,
                timeout_ms=30000,
            )
        except Exception as exc:
            log(f"轮询异常: {type(exc).__name__}: {exc}")
            await asyncio.sleep(5)
            continue

        if resp.get_updates_buf:
            buf = resp.get_updates_buf
            state["updates_buf"] = buf
            save_state(state)

        for msg in resp.msgs or []:
            if msg.context_token and msg.from_user_id == acc.get("user_id"):
                acc["context_token"] = msg.context_token
                if msg.session_id:
                    acc["session_id"] = msg.session_id
                save_account(acc)
                log("已刷新 context_token")

            texts = []
            media_paths = []
            for it in msg.item_list or []:
                t = getattr(it, "text_item", None)
                if t and getattr(t, "text", None):
                    texts.append(t.text)
                    continue
                if getattr(it, "image_item", None) is not None:
                    p = await fetch_image(acc, it)
                    if p:
                        media_paths.append(p)
                        log(f"收到图片: {p}")
                    else:
                        log("收到图片但下载失败")
            text = " ".join(texts).strip()
            if not text and not media_paths:
                continue
            if not text:
                text = "[图片]"

            mid = str(getattr(msg, "message_id", "") or "")
            if mid and mid in state.get("seen", []):
                continue
            if mid:
                state.setdefault("seen", []).append(mid)
                save_state(state)

            log(f"收到消息: {text!r} 附件={len(media_paths)}")

            # 会话管理命令（列表/用/当前/默认）在本地处理，不进网关、不跑 CLI
            handled, ctrl = session_router.control(text)
            if handled and not media_paths:
                log(f"控制命令: {text!r}")
                append_inbox(mid, text, "control", media_paths)
                await send_text(acc, ctrl)
                continue

            try:
                result = await asyncio.to_thread(gateway_command, text)
            except (urllib.error.URLError, ConnectionError) as exc:
                log(f"网关不可用: {exc}")
                append_inbox(mid, text, "chat_fallback", media_paths)
                # wx_agent 活着时它会接这条 inbox 并回复；这边再补一句就变成一问两答。
                if not wx_agent_alive():
                    await send_text(
                        acc,
                        "选股网关没启动。先在电脑上运行 webui\\start_webui.bat，再发一次。",
                    )
                else:
                    log("wx_agent 在线，交它兜底，不补发网关提示")
                continue
            except Exception as exc:
                log(f"网关调用失败: {type(exc).__name__}: {exc}")
                append_inbox(mid, text, "chat_fallback", media_paths)
                if not wx_agent_alive():
                    await send_text(acc, f"网关调用失败: {type(exc).__name__}")
                else:
                    log("wx_agent 在线，交它兜底，不补发错误提示")
                continue

            action = result.get("action", "ignore")
            # 带图的按闲聊处理：图片要交给豆包端看，小量看不了
            if media_paths:
                action = "chat"
            reply = (result.get("reply") or "").strip()
            # 系统轻量化类短问：小量能答就直接答，省一轮 CLI
            if action == "chat" and not media_paths and reply and is_light_task(text):
                action = "light"
            append_inbox(mid, text, action, media_paths)
            log(f"网关判定: {action} accepted={result.get('accepted')}")

            if action == "run_selection":
                if not result.get("accepted"):
                    await send_text(acc, reply or "上一轮还在跑，等它结束再发。")
                else:
                    await send_text(acc, reply)
                    run_task = asyncio.create_task(handle_run(acc, state))
            elif action == "light":
                log("轻量任务交给小量回答")
                await send_text(acc, f"〔小量〕\n{reply}")
            elif action == "chat":
                # 闲聊交给豆包 CLI（wx_agent.py）回答，这里不抢答，避免微信里两个脑子打架
                if wx_agent_alive():
                    log("chat 已转豆包端，跳过小量回复")
                else:
                    log("wx_agent 不在，退回小量回答")
                    if reply:
                        await send_text(acc, reply)
            elif reply:
                await send_text(acc, reply)

        await resend_pending(acc)

        if once:
            break
        if run_task and run_task.done():
            run_task = None

    await close_shared_client()
    log("命令机器人退出")
    return 0


def _run() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    try:
        return asyncio.run(main_loop(once=args.once))
    except BaseException:
        # pythonw 下 stderr 会丢，崩溃栈落到文件，便于事后定位
        import traceback

        try:
            with open(ROOT / "cmd_bot_crash.log", "a", encoding="utf-8") as f:
                f.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} =====\n")
                f.write(traceback.format_exc())
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(_run())
