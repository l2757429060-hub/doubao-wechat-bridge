"""调试：直接打印 sendMessage 的原始响应（SDK 吞掉了业务错误码）。"""
import asyncio
import json
import sys

from wechat_clawbot.api.client import (
    WeixinApiOptions,
    _api_post_fetch,
    _build_base_info,
    close_shared_client,
)
from wechat_clawbot.messaging.send import _build_text_message_req


def dataclass_to_dict(obj):
    from dataclasses import asdict, is_dataclass

    if is_dataclass(obj):
        return asdict(obj)
    return obj


async def main() -> int:
    account = json.loads(open("account.json", encoding="utf-8").read())
    to = account["user_id"]
    text = sys.argv[1] if len(sys.argv) > 1 else "调试消息"
    req = _build_text_message_req(to, text, account.get("context_token"), "debug-client-id-2")
    body = dataclass_to_dict(req)
    body["base_info"] = _build_base_info()
    raw = await _api_post_fetch(
        base_url=account.get("base_url") or "https://ilinkai.weixin.qq.com",
        endpoint="ilink/bot/sendmessage",
        body=json.dumps(body),
        token=account["token"],
        timeout_ms=20000,
        label="debugSend",
    )
    print("RAW_RESPONSE:", raw)
    await close_shared_client()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
