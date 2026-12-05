"""会话路由：把豆包里所有会话接进微信。

原理：
  `doubao --list` 能拿到跨目录、跨设备的未归档会话；
  `doubao --resume <session_id> -C <dir> -p -` 可以从任意目录续接指定会话。
  于是微信侧只要记住一个“当前会话”，后续消息就都打进这一条，历史、
  上下文、工具权限全跟着走；说“默认”就退回 bridge 目录自己那条会话。

对外命令（微信里直接发，斜杠可有可无）：
  列表 / ls                 列出所有会话（带序号，标出当前）
  用 3 / 切换 3 / use 3     切到第 3 条（也接受 session_id 或标题片段）
  当前 / cur                看当前接的是哪条
  默认 / 退出 / off         退回 bridge 目录的默认会话
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DOUBAO_EXE = Path(r"C:\Users\27574\AppData\Local\doubao_cli\app\current\doubao.exe")
CACHE_FILE = ROOT / "sessions_cache.json"
ACTIVE_FILE = ROOT / "active_session.json"
PIN_FILE = ROOT / "bridge_session.json"

CACHE_TTL = 300        # 列表缓存 5 分钟
LIST_LIMIT = 40        # 默认列多少条
TITLE_MAX = 14


# ── 底层调用 ────────────────────────────────────────

def _run(args: list[str], timeout: int = 60) -> tuple[str, str]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            [str(DOUBAO_EXE), *args],
            capture_output=True,
            timeout=timeout,
            cwd=str(ROOT),
            env=env,
        )
    except subprocess.TimeoutExpired:
        return "", f"timeout {timeout}s"
    except Exception as exc:
        return "", f"{type(exc).__name__}: {exc}"
    return (
        (proc.stdout or b"").decode("utf-8", "replace"),
        (proc.stderr or b"").decode("utf-8", "replace"),
    )


def _result_json(stdout: str) -> dict:
    """从 CLI 的混合输出里挑出最后一行 JSON 结果。"""
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if line.startswith('{"type"'):
            try:
                return json.loads(line)
            except Exception:
                continue
    return {}


# ── 会话列表 ────────────────────────────────────────

def list_sessions(refresh: bool = False, limit: int = LIST_LIMIT) -> list[dict]:
    """返回 [{session_id, title, updated_at}]，按最近更新排序。"""
    if not refresh and CACHE_FILE.exists():
        try:
            cache = json.loads(CACHE_FILE.read_text("utf-8"))
            if time.time() - float(cache.get("ts") or 0) < CACHE_TTL:
                rows = cache.get("sessions") or []
                if rows:
                    return rows
        except Exception:
            pass

    out, err = _run(["--list", "--limit", str(limit), "--json"], timeout=60)
    payload = _result_json(out)
    result = (payload.get("result") or {}) if payload else {}
    rows = []
    for s in result.get("sessions") or []:
        sid = str(s.get("session_id") or "")
        if not sid:
            continue
        rows.append(
            {
                "session_id": sid,
                "title": (s.get("title") or "（无标题）").strip(),
                "updated_at": s.get("updated_at") or "",
            }
        )
    if rows:
        try:
            CACHE_FILE.write_text(
                json.dumps({"ts": time.time(), "sessions": rows}, ensure_ascii=False),
                "utf-8",
            )
        except Exception:
            pass
    elif err:
        pass
    return rows


# ── 当前会话 ────────────────────────────────────────

def active() -> dict:
    """当前接进微信的会话；空 dict 表示用默认（bridge 目录本机会话）。"""
    if not ACTIVE_FILE.exists():
        return {}
    try:
        data = json.loads(ACTIVE_FILE.read_text("utf-8"))
        return data if data.get("session_id") else {}
    except Exception:
        return {}


def set_active(session_id: str, title: str = "") -> None:
    ACTIVE_FILE.write_text(
        json.dumps(
            {
                "session_id": session_id,
                "title": title,
                "set_at": datetime.now().isoformat(timespec="seconds"),
            },
            ensure_ascii=False,
        ),
        "utf-8",
    )


def clear_active() -> None:
    try:
        ACTIVE_FILE.unlink()
    except FileNotFoundError:
        pass


def pinned() -> dict:
    """微信专用常驻会话（bridge_session.json）；空 dict 表示还没钉。"""
    if not PIN_FILE.exists():
        return {}
    try:
        data = json.loads(PIN_FILE.read_text("utf-8"))
        return data if data.get("session_id") else {}
    except Exception:
        return {}


def clear_pinned() -> None:
    try:
        PIN_FILE.unlink()
    except FileNotFoundError:
        pass


def set_pinned(session_id: str, title: str = "") -> None:    PIN_FILE.write_text(
        json.dumps(
            {
                "session_id": session_id,
                "title": title,
                "set_at": datetime.now().isoformat(timespec="seconds"),
            },
            ensure_ascii=False,
        ),
        "utf-8",
    )


# ── 文案 ────────────────────────────────────────────

def _short(title: str, n: int = TITLE_MAX) -> str:
    title = (title or "").strip() or "（无标题）"
    return title if len(title) <= n else title[: n - 1] + "…"


def _when(ts: str) -> str:
    try:
        return datetime.fromisoformat(ts).strftime("%m-%d %H:%M")
    except Exception:
        return ""


def format_list(rows: list[dict] | None = None, note: str = "") -> str:
    rows = rows if rows is not None else list_sessions(refresh=True)
    if not rows:
        return "没读到会话列表，可能是 CLI 没登录或者网络不通。"
    cur = (active() or {}).get("session_id")
    lines = [f"共 {len(rows)} 条会话，" + ("当前：▸ 标记" if cur else "当前：微信常驻会话")]
    if note:
        lines.append(note)
    for i, s in enumerate(rows, 1):
        mark = "▸" if s["session_id"] == cur else " "
        lines.append(f"{mark}{i}. {_short(s['title'])} · {_when(s['updated_at'])}")
    lines.append("发「用 序号」切过去，发「默认」退回来。")
    return "\n".join(lines)


def current_text() -> str:
    act = active()
    if not act:
        pin = pinned()
        if pin:
            return f"当前走微信常驻会话 {_short(pin.get('title') or '微信常驻会话', 20)}（{pin['session_id']}），想接别的发「列表」。"
        return "当前走默认会话（bridge 目录里那条，未钉常驻），想接别的发「列表」。"
    rows = list_sessions()
    title = act.get("title") or ""
    idx = ""
    for i, s in enumerate(rows, 1):
        if s["session_id"] == act["session_id"]:
            title = title or s["title"]
            idx = f"（第 {i} 条）"
    return f"当前接的是 {_short(title, 20)} {idx}，发「默认」退回微信常驻会话。"


def _find(arg: str, rows: list[dict]) -> dict | None:
    arg = (arg or "").strip()
    if not arg:
        return None
    if arg.isdigit():
        i = int(arg)
        if 1 <= i <= len(rows):
            return rows[i - 1]
        return None
    for s in rows:
        if s["session_id"] == arg:
            return s
    hits = [s for s in rows if arg in s["title"]]
    return hits[0] if len(hits) == 1 else None


# ── 命令解析 ────────────────────────────────────────

LIST_PAT = re.compile(r"^(?:/)?(?:ls|列表|会话|会话列表)$", re.I)
USE_PAT = re.compile(r"^(?:/)?(?:用|切换|切换到|use|s)\s*(.*)$", re.I)
CUR_PAT = re.compile(r"^(?:/)?(?:当前|当前会话|cur|current)$", re.I)
OFF_PAT = re.compile(r"^(?:/)?(?:默认|退出|退出会话|重置|off|reset)$", re.I)
HELP_PAT = re.compile(r"^(?:/)?(?:帮助|help)$", re.I)


def control(text: str) -> tuple[bool, str]:
    """识别控制命令。返回 (是否命令, 回复正文)。"""
    raw = (text or "").strip()
    if not raw or len(raw) > 40:
        return False, ""

    if LIST_PAT.match(raw):
        return True, format_list()

    m = USE_PAT.match(raw)
    if m:
        arg = (m.group(1) or "").strip()
        rows = list_sessions()
        if not rows:
            return True, "会话列表没读到，稍后再试。先发「列表」看看。"
        if not arg:
            return True, format_list(rows)
        target = _find(arg, rows)
        if not target:
            return True, f"没找到「{arg}」。先发「列表」，按序号切。"
        set_active(target["session_id"], target["title"])
        return True, f"已切到 {_short(target['title'], 20)}（{target['session_id']}），后面的话都进了这条会话。"

    if CUR_PAT.match(raw):
        return True, current_text()

    if OFF_PAT.match(raw):
        clear_active()
        return True, "已退回微信常驻会话。"

    if HELP_PAT.match(raw):
        return True, (
            "微信能接的会话管理：\n"
            "列表 —— 看全部会话（带序号）\n"
            "用 3 —— 切到第 3 条，也认 session_id 或标题片段\n"
            "当前 —— 看现在接的哪条\n"
            "默认 —— 退回默认会话"
        )

    return False, ""


# ── 命令行自检 ──────────────────────────────────────

if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "--json":
        print(json.dumps(list_sessions(refresh=True), ensure_ascii=False, indent=2))
    else:
        print(format_list())
        print()
        print(current_text())
