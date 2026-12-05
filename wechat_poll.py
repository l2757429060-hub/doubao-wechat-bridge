"""监听 ClawBot 上行消息，抓 context_token（bot 主动推送必须先有会话上下文）。"""
import argparse
import asyncio
import json
import sys

from wechat_clawbot.api.client import close_shared_client, get_updates


def brief(items) -> str:
    out = []
    for it in items or []:
        t = getattr(it, "text_item", None)
        if t and getattr(t, "text", None):
            out.append(t.text)
    return " | ".join(out)


async def main(seconds: int) -> int:
    account = json.loads(open("account.json", encoding="utf-8").read())
    base = account.get("base_url") or "https://ilinkai.weixin.qq.com"
    token = account["token"]
    buf = ""
    deadline = asyncio.get_event_loop().time() + seconds
    try:
        while asyncio.get_event_loop().time() < deadline:
            resp = await get_updates(base_url=base, token=token, get_updates_buf=buf, timeout_ms=30000)
            if resp.errmsg or resp.ret not in (None, 0):
                print(f"[resp] ret={resp.ret} errcode={resp.errcode} errmsg={resp.errmsg}", flush=True)
            if resp.get_updates_buf:
                buf = resp.get_updates_buf
            for msg in resp.msgs or []:
                print(
                    f"[msg] from={msg.from_user_id} session={msg.session_id} "
                    f"context_token={(msg.context_token or '')[:12]}*** text={brief(msg.item_list)}",
                    flush=True,
                )
                if msg.context_token and msg.from_user_id == account.get("user_id"):
                    account["context_token"] = msg.context_token
                    if msg.session_id:
                        account["session_id"] = msg.session_id
                    open("account.json", "w", encoding="utf-8").write(
                        json.dumps(account, indent=2, ensure_ascii=False)
                    )
                    print("[saved] context_token 已写入 account.json", flush=True)
    finally:
        await close_shared_client()
    print("[done] 监听结束", flush=True)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=180)
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.seconds)))
