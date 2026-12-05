# doubao-wechat-bridge 微信接入豆包

把豆包 CLI 接进微信，做成一整套能用的双向通道：微信发消息 → 豆包 agent 跑一轮 → 结果推回微信；图片两个方向都能走；豆包里的任意会话都能从微信切进去接着聊。

不是官方接口，是复刻 ClawBot 的私有协议 + 本地常驻进程拼起来的个人工具。

## 链路

```
微信（你） ──长轮询──> cmd_bot.py ──> 网关 /internal/command 判 action
                                   │
                                   ├─ run_selection / status / 轻量任务 → 小量（deepseek-flash）直接回
                                   └─ chat → inbox.jsonl
                                                │
                                     wx_agent.py（每 5 秒轮询）
                                                │
                                   doubao.exe -C <dir> [--resume <会话ID>] -p -
                                                │
                                      stdout ──> wechat_push ──> 微信（你）
```

## 会话切换（session_router.py）

`doubao --list` 能拿到跨目录、跨设备的未归档会话，`--resume <session_id>` 能从任意目录续接。
微信侧只记一个“当前会话”：

| 微信发 | 效果 |
|---|---|
| `列表` / `ls` | 列出全部会话，带序号，▸ 标当前 |
| `用 3` / `切换 3` / `use <session_id>` / `用 标题片段` | 切过去 |
| `当前` / `cur` | 看现在接的哪条 |
| `默认` / `退出` / `off` | 退回 bridge 目录的默认会话 |

指定会话被归档或删除时自动退回默认会话，消息不会掉。

## 轻量任务分流

`轻量化 / 系统瘦身 / 资源占用 / 开机启动 / 清理磁盘` 这类短问（≤100 字）直接交给网关里的小量答，
回复带 `〔小量〕`，不再空跑一整轮 CLI。重的活还是豆包 agent 做。

## 部署

```powershell
python -m venv .venv
.\.venv\Scripts\pip install wechat-clawbot
.\.venv\Scripts\python wechat_push.py login     # 扫码，生成 account.json
```

两个常驻进程（各自有单实例锁，开机启动项见 `start_*.vbs`）：

| 进程 | 作用 |
|---|---|
| `cmd_bot_supervisor.py` → `cmd_bot.py` | 微信收发 + 网关路由 + 会话命令 + 轻量分流 |
| `wx_agent.py` | 读 inbox → 调豆包 CLI → 推回微信 |

## 命令行

```powershell
.\.venv\Scripts\python doubao_sync.py push --text "内容"
.\.venv\Scripts\python doubao_sync.py push --image D:\a.png --text "图注"
.\.venv\Scripts\python doubao_sync.py inbox --peek
.\.venv\Scripts\python doubao_sync.py sessions
.\.venv\Scripts\python doubao_sync.py status
```

## 注意

- `account.json` 里是微信登录凭据，**已被 .gitignore 排除**，别手滑提交。
- ClawBot 单会话连续发送有配额，实测第 4 条起 `prepare failed`，所以回复强制压成一条、限 1200 字。
- token 过期要重新 `wechat_push.py login` 扫码。
- 本仓库路径按 `D:\Tools\wechat-bridge` 写死，换机器要改 `ROOT` / `DOUBAO_EXE`。

## 微信常驻会话（钉死的固定会话）

默认不再用 `-c` 续接目录里最近一条会话（那样会被巡检/其他会话抢位，导致重复回复）。

- `bridge_session.json` 记录 `session_id`，微信默认聊天永远 `--resume` 这条；
- 首次创建：在工作目录 `bridge_home\` 里新建一条会话，提示词写明「只收发微信、不跑巡检」；
- `session_router.pinned()` 读取，`wx_agent.handle()` 无手动切换时走它；
- 常驻会话被归档/删除时自动解除钉定并退回目录会话，回复里会带提示行；
- 想换别的会话照旧发「列表 / 用 3」，发「默认」退回常驻会话。
