# 豆包 ↔ 微信 同步

## 链路（模式 C：小量管指令，豆包 CLI 管闲聊）

```
微信（你） ──长轮询──> cmd_bot.py ──> 网关 8090 /internal/command 判 action
                                   │
                                   ├─ run_selection / train_status / status → 小量（deepseek-flash）直接回
                                   └─ chat → inbox.jsonl（带 action）
                                                │
                                     wx_agent.py（每 5 秒轮询）
                                                │
                                   doubao.exe -C D:\Tools\wechat-bridge -c -p -
                                                │
                                      stdout ──> wechat_push ──> 微信（你）
```

`-c` 让同一目录下的 CLI 会话连续，微信里是**一段连贯对话**，不是每条从零开始。
这段会话可以用 `doubao -C D:\Tools\wechat-bridge --export <session_id>` 复盘。

## 谁在回你

| 你在微信说 | 谁回答 |
|---|---|
| 跑一下选股 / 训练怎么样 / 状态 | 小量（deepseek-flash，网关） |
| 系统轻量化、资源占用、开机启动这类短问 | 小量（gateway 直接答，标〔小量〕，不跑 CLI） |
| 列表 / 用 3 / 当前 / 默认 | cmd_bot 本地处理（session_router），不进网关不跑 CLI |
| 其余任何话 | 豆包 CLI（当前接的那条会话，同一套工具） |

小量不再抢答闲聊。如果 `wx_agent` 挂了（心跳 `wx_agent.heartbeat` 超过 90 秒没更新），
`cmd_bot` 会自动退回小量兜底，不会让你对着空气说话。

## 会话接入（session_router.py）

`doubao --list` 能拿到跨目录、跨设备的未归档会话，`--resume <session_id>` 能从任意目录
续接指定会话（实测记忆、上下文、工具都在）。所以微信侧只记一个“当前会话”：

| 微信发 | 效果 |
|---|---|
| `列表` / `ls` | 列出全部会话，带序号，▸ 标当前 |
| `用 3` / `切换 3` / `use <session_id>` / `用 标题片段` | 切过去，之后每条都打进这条 |
| `当前` / `cur` | 现在接的是哪条 |
| `默认` / `退出` / `off` | 退回 bridge 目录的默认会话（`-c`） |

状态落在 `active_session.json`，列表缓存 `sessions_cache.json`（5 分钟）。
指定会话被归档/删掉时，`wx_agent` 自动退回默认会话，消息不会掉地上。
非默认会话的回复会带一个 `〔会话标题〕` 前缀，免得分不清谁在说话。

## 命令

```powershell
# 推一条到微信（限长 1200 字；ClawBot 单会话第 4 条起拒发，所以只发一条）
.\.venv\Scripts\python.exe doubao_sync.py push --text "内容"

# 直接问豆包 CLI（不进微信，只在本机回显）
"问题" | doubao.exe -C D:\Tools\wechat-bridge -c -p -

# 看微信侧流水
.\.venv\Scripts\python.exe doubao_sync.py inbox --peek
.\.venv\Scripts\python.exe doubao_sync.py status

# 看所有豆包会话（等于微信里发「列表」）
.\.venv\Scripts\python.exe doubao_sync.py sessions
```

## 进程

| 进程 | 作用 | 单实例保护 |
|---|---|---|
| `cmd_bot_supervisor.py` → `cmd_bot.py` | 微信收发 + 网关路由 | `cmd_bot_supervisor.lock` |
| `wx_agent.py` | 读 inbox → 调 CLI → 推回微信 | `wx_agent.lock` |

两个都有开机启动项（Startup 里的 `wechat-cmd-bot.vbs`、`wechat-wx-agent.vbs`）。

注意：venv 的 `pythonw.exe` 是 redirector，会用同一条命令行再拉一个真实解释器，
进程列表里每个逻辑进程会看到父子两条，属正常，不是重复实例。

## 图片

两个方向都通了。

**上行（豆包 → 微信）**：`doubao_sync.py push --image <路径> [--text 图注]`。
不是直传 URL，而是 AES-128-ECB 加密后传到 `novac2c.cdn.weixin.qq.com`，拿到
`x-encrypted-param` 再发 `sendImage`（SDK 的 `send_weixin_media_file` 已封装）。
实测返回 `{"messageId": "openclaw-weixin:1796487447209-cc6442a7"}`。

**下行（微信 → 豆包）**：`cmd_bot.py` 收到 `image_item` 就下载解密，
落到 `inbound_media/`，路径写进 `inbox.jsonl` 的 `media` 字段。
`wx_agent.py` 把路径塞进 prompt，agent 用 `Read` 直接看文件。
带图的消息一律按 `chat` 处理（小量看不了图）。

```powershell
# 发一张图到微信
.\.venv\Scripts\python.exe doubao_sync.py push --image D:\a.png --text "图注"
```

## 已知限制

- ClawBot 单会话连续发送有配额，实测第 4 条起 `prepare failed`。镜像只发一条，不切块。
- token 过期需 `python wechat_push.py login` 重新扫码。
- `wx_agent` 每条消息要跑一次完整 agent 回合（实测 8-10 秒，复杂问题更久），
  这期间新消息排队，按顺序处理。
- 会话列表读的是 CLI 侧“未归档会话”，归档掉的看不到，也就切不过去。
- 轻量任务判定是关键词 + 长度 ≤100 字，只认“轻量化/系统瘦身/资源占用/开机启动”这类
  系统级说法；命中后由小量答，答不了再退给 CLI。

