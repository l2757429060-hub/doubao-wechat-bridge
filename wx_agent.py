"""微信 → 豆包 CLI → 微信 的自动回填工。

链路：
  cmd_bot.py 收到微信消息 → 网关判定 action=chat → inbox.jsonl（多带一个 action 字段）
  → 本进程读到未处理的 chat 条目 → 调 `doubao.exe -C <dir> -c -p -` 执行一次
  → 取 stdout → 推回微信 → 标记已处理

为什么用 -c：让同一个工作目录下的 CLI 会话连续，微信里就是一段连贯对话，
而不是每条消息都从零开始。会话可以用 `doubao --list` / `--export` 复盘。

不处理 action=run_selection / train_status / status 这类系统指令——那些归网关的小量。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import session_router

ROOT = Path(__file__).resolve().parent
INBOX_FILE = ROOT / "inbox.jsonl"
ACK_FILE = ROOT / "inbox_acked.json"
LOG_FILE = ROOT / "wx_agent.log"

DOUBAO_EXE = Path(r"C:\Users\27574\AppData\Local\doubao_cli\app\current\doubao.exe")
WORK_DIR = str(ROOT)
TURN_TIMEOUT = 300
MAX_CHARS = 1200
POLL_SECONDS = 5
HANDLED_ACTIONS = {"chat", "chat_fallback", "ignore"}


def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_acked() -> list[str]:
    if not ACK_FILE.exists():
        return []
    try:
        return json.loads(ACK_FILE.read_text("utf-8")).get("acked", [])
    except Exception:
        return []


def save_acked(acked: list[str]) -> None:
    ACK_FILE.write_text(json.dumps({"acked": acked[-1000:]}, ensure_ascii=False), "utf-8")


def unread() -> list[dict]:
    if not INBOX_FILE.exists():
        return []
    acked = set(load_acked())
    rows = []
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
    return rows


def build_prompt(text: str, ts: str, media: list[str] | None = None) -> str:
    parts = [f"【微信消息 · {ts}】", text]
    if media:
        parts.append(f"\n【对方发来 {len(media)} 张图片，已解密落盘，用 Read 工具直接看文件】：")
        parts.extend(f"- {p}" for p in media)
    parts.append(
        "\n（你在微信里收到这条即时消息，正文会原样发回对方微信。"
        "只回答这一条：不要读取或处理 inbox.jsonl、不要执行定时巡检、"
        "不要补发历史图片或旧结果——那是别的会话的活，重复了微信里会刷屏。"
        "直接给回答，不要展示工具调用过程；回答控制在 1200 字内。"
        "要发图片，运行："
        r"D:\Tools\wechat-bridge\.venv\Scripts\python.exe "
        r"D:\Tools\wechat-bridge\doubao_sync.py push --image <图片绝对路径> --text \"图注\""
        "）"
    )
    return "\n".join(parts)


def call_cli(prompt: str, resume: bool, session_id: str = "") -> tuple[bool, str, str]:
    """调一次豆包 CLI。返回 (ok, stdout, stderr)。

    给了 session_id 就用 --resume 打进那条会话（跨目录也能接），
    否则退回本目录 -c 续接最近会话。
    """
    base = [str(DOUBAO_EXE), "-C", WORK_DIR]
    if session_id:
        base += ["--resume", session_id]
    elif resume:
        base.append("-c")
    base += ["-p", "-"]
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            base,
            input=prompt.encode("utf-8"),
            capture_output=True,
            timeout=TURN_TIMEOUT,
            cwd=WORK_DIR,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return False, "", f"timeout {TURN_TIMEOUT}s"
    out = (proc.stdout or b"").decode("utf-8", "replace").strip()
    err = (proc.stderr or b"").decode("utf-8", "replace").strip()
    return (bool(out) and proc.returncode == 0), out, err


def send_wx(text: str) -> bool:
    text = (text or "").strip()
    if not text:
        return False
    if len(text) > MAX_CHARS:
        text = text[: MAX_CHARS - 12].rstrip() + "\n…（全文见豆包 CLI 会话）"
    from wechat_push import do_send

    import asyncio

    return asyncio.run(do_send(text)) == 0


def handle(rec: dict, resume: bool) -> bool:
    text = rec.get("text") or ""
    ts = rec.get("ts") or ""
    media = rec.get("media") or []
    act = session_router.active()
    if act:
        sid = act.get("session_id") or ""
        title = act.get("title") or ""
        switched = True
    else:
        # 没手动切会话时，默认钉在微信专用常驻会话，不再用 -c 追目录里最近那条
        pin = session_router.pinned()
        sid = pin.get("session_id") or ""
        title = pin.get("title") or "微信常驻会话"
        switched = False
    log(
        f"处理 {rec.get('mid')} action={rec.get('action')} 字数={len(text)} 附件={len(media)}"
        + (f" 会话={title}({sid})" if sid else " 会话=默认")
    )
    prompt = build_prompt(text, ts, media)
    ok, out, err = call_cli(prompt, resume, sid)
    note = ""
    if not ok and sid:
        # 那条会话被归档/删除/换设备时，退回默认会话，别让消息掉地上
        log(f"指定会话续接失败（{err[:120]}），退回默认会话")
        if any(k in err for k in ("not_found", "不存在", "没有可续接", "archived", "归档")):
            if switched:
                session_router.clear_active()
                note = f"（原会话 {title or sid} 已失效，已自动退回微信常驻会话）\n"
            else:
                session_router.clear_pinned()
                note = f"（常驻会话 {sid} 已失效，已解除钉定，本次走目录会话）\n"
        sid = ""
        ok, out, err = call_cli(prompt, resume, "")
    if not ok and resume:
        # 会话不存在或续接失败时退回新会话
        log(f"续接失败，改新会话重试：{err[:160]}")
        ok, out, err = call_cli(prompt, resume=False, session_id="")
    if not ok:
        log(f"CLI 失败：{err[:300]}")
        send_wx(f"豆包端这条没跑通（{err[:80] or '无输出'}），你再发一次试试。")
        return False
    log(f"CLI 返回 {len(out)} 字")
    if sid and switched:
        short = title if len(title) <= 12 else title[:11] + "…"
        out = f"〔{short}〕\n{out}"
    if note:
        out = note + out
    sent = send_wx(out)
    log("已推回微信" if sent else "推回微信失败")
    return sent


def main_loop(once: bool = False) -> int:
    # 单实例
    import msvcrt

    lock_path = ROOT / "wx_agent.lock"
    fh = open(lock_path, "a+b")
    try:
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        log("已有 wx_agent 在跑，本实例退出")
        return 0

    log("wx_agent 启动，监听 inbox…")
    resume = True
    while True:
        # 心跳：cmd_bot 靠它判断要不要退回小量兜底
        try:
            (ROOT / "wx_agent.heartbeat").write_text(str(time.time()), "utf-8")
        except Exception:
            pass
        rows = [r for r in unread() if (r.get("action") or "chat") in HANDLED_ACTIONS]
        if rows:
            for rec in rows:
                ok = handle(rec, resume)
                if ok:
                    resume = True
                    save_acked(load_acked() + [str(rec.get("mid") or "")])
                else:
                    # 失败也标记，避免同一条反复重试烧配额；失败信息已回微信
                    save_acked(load_acked() + [str(rec.get("mid") or "")])
                if once:
                    return 0
        if once:
            return 0
        time.sleep(POLL_SECONDS)


def _run() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--once", action="store_true")
    args = p.parse_args()
    try:
        return main_loop(once=args.once)
    except BaseException:
        import traceback

        try:
            with open(ROOT / "wx_agent_crash.log", "a", encoding="utf-8") as f:
                f.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} =====\n")
                f.write(traceback.format_exc())
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(_run())
