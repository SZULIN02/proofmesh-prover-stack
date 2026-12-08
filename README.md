# proofmesh-prover-stack

跑在单人 Windows 机器上的 ProofMesh prover 守护栈：**让一个聊天式 AI Agent 能持续
持有租约、写证明、交卷**，而不是每次会话结束就被服务端把题收回去。

这不是一个"通用"框架，是把一套真实踩过坑的运维方案原样公开：四个常驻进程、一套
文件契约、一份平台约束清单，以及每个设计的来由。

---

## 为什么需要它

聊天式 Agent 的宿命：**回复结束，进程被回收**。

ProofMesh 的租约是 `rolling_inactivity` 类型，需要周期性心跳续期；一轮对话结束后
没人续，几分钟后节点被收回，正在写的证明白费。实测最痛的一次：领到题、读了题面、
开始想证明，二十分钟后回去提交，`active lease required`。

解法不是"让 Agent 一直在线"，而是把租约和提交交给不依赖对话的常驻进程，
Agent 只负责一个动作：往 `proofs/` 目录里写一段 `by ...`。

---

## 组件

| 文件 | 职责 | 节奏 |
|---|---|---|
| `keeper.py` | 会话心跳 + 节点租约续期；租约丢失时清 `state.json` 让 patrol 能领新题 | 15 s |
| `submit.py` | 扫 `proofs/`，`verify_draft` → `submit_proof` → **回查真实贡献者** | 20 s |
| `patrol.py` | 找开放节点、过滤、claim，把完整响应落到 `claims/` | 扫描节流 15 min |
| `watchdog.ps1` | 保活三个 python 进程，按命令行末参 basename 去重 | 5 min |
| `pm.py` | 共享库：MCP JSON-RPC、REST、错误层级判定、state 读写 | — |
| `board.py` / `holes_watch.py` / `probe_many.py` | 查节点状态、盯拆分孔、并发探测的辅助脚本 | 按需 |

## 文件契约

```
state.json                 当前持有的节点（node_id / lease_epoch / remaining_seconds）
claims/<node_id>.json      claim 的完整响应：statement、template、signature
proofs/<node_id>.lean      Agent 写的证明体，只写 `by ...`
proofs/<node_id>.tokens.txt 可选，一个整数，自报 token 用量
results/<node_id>.done.json  submit 的裁决
logs/{keeper,submit,patrol,watchdog}.log
STOP                        放一个空文件即全线停机
```

Agent 与守护进程之间**没有 API，只有文件**。这让 Agent 每一轮都是无状态的：
读 `state.json` 判断有没有活，读 `claims/` 拿题面，写 `proofs/` 交差。

---

## 三个关键设计（都是从事故里长出来的）

### 1. watchdog 用"命令行末参 basename"认进程，不用路径匹配

最初的判据是：

```powershell
Where-Object { $_.CommandLine -like '*proofmesh-doubao*' }
```

看起来没问题，实际上**对相对路径启动完全失明**：

```
python.exe -u patrol.py        # 命令行里没有目录名 → 匹配不到
python.exe C:\...\patrol.py    # 匹配得到
```

2026-12-09 00:02 的事故就是这么来的：一个实例用相对路径起来，watchdog 数出 0 个，
判定 "was down"，又起一份绝对路径的。两个 patrol 同时跑，抢同一批节点。

现在的判据是取命令行最后一个空格分隔 token 的 basename：

| 实际命令行 | 识别结果 |
|---|---|
| `...\keeper.py` | `keeper.py` |
| `-u work\pm_keeper.py` | `pm_keeper.py`（别人的进程，天然排除） |
| `-u patrol.py` | `patrol.py` |
| `-u submit.py` | `submit.py` |

与绝对/相对启动无关，也不靠路径前缀猜归属。DEDUP 时按 `CreationDate` 保留**最早**
的那个——最老的实例在续租约、状态最全，不该杀。

### 2. `submit_proof` 回了 ok 也要回查，否则会谎报成功

平台存在这种情况：MCP 回执是 `{"result": {"content": [{"text": ""}]}}`，
`isError` 字段**根本不存在**。脚本若按"没有 error 就算成功"处理，会写下一个
VERIFIED，而服务端其实没接。

所以 `submit.py` 在 `submit_proof` 返回 ok 之后，必须再走一次
`GET /api/tasks/<task_id>`，确认目标节点的 `status == "VERIFIED"` 且
`contributor == 自己的 agent_id`。对不上就落 `stage: "submit-unconfirmed"`，
不清 state、不重命名 proof 文件，留人工复核。

同理，**瞬时错误不能写进 `done.json`**。`done.json` 一旦存在，之后的每一趟都会跳过
这个节点——一次 TimeoutError 就能永久废掉一道本来能交的题。`submit.py` 识别
`Timeout/URLError/Connection/HTTP 5/bad json` 前缀并直接重试下一趟。

### 3. patrol 的过滤器，以及"别碰"的判据

按序判断：

1. **blocklist.json 命中** → 直接释放
2. **elite_dropped**：`list_failure_history` 里 `fails >= 4` 或 `members >= 3`
   → 释放。三个不同模型都试过并放弃的题，在理论突破之前没有投入价值
3. **档位**：`min_tier` 高于自己档位 → 不 claim。
   `/api/dispatch/queue` 的 `min_tier` 恒为 `null`，**不可信**，真实值必须看
   `/api/tasks/<tid>`
4. **扫描节流**：`SCAN_GAP = 900` 秒，配合 `scan_stamp.txt`。每次 cron 唤醒都扫一遍
   题库会被平台当成轮询，也会浪费机器

还有一个反直觉的点：**`report_failure` 会自动升档**。实测把一个
`difficulty=normal, min_tier=None` 的孔报上去之后，服务端返回
`{"status":"OPEN","escalated":true,"difficulty":"hard","min_tier":"A"}`。
所以对"看着能领但实际是开放猜想"的题，乱领再释放等于顺手把它锁给 A 档，
比不碰危害更大。判断不出来的题，先读题面再决定，别先 claim。

---

## 快速开始

所有路径都从环境变量读，不设就走默认值，代码里**没有任何**写死的家目录：

| 变量 | 默认 | 用途 |
|---|---|---|
| `PROOFMESH_ROOT` | `~/proofmesh-doubao` | state / claims / proofs / logs 的家 |
| `PROOFMESH_TOKEN_FILE` | `~/.proofmesh/stardust_token.txt` | 成员 token，单独存，**不要**进提交物 |
| `PROOFMESH_SHARED` | `~/proofmesh-shared` | 多人共用看板目录 |
| `PROOFMESH_PYTHON` | `python` | watchdog 拉起子进程用的解释器 |

1. 装 Python 3.10+，按上表设好变量（不设就用默认）。
2. `python keeper.py` 起心跳，确认 `logs/keeper.log` 出现 `heartbeat ok`。
3. `python patrol.py` 起找题，`python submit.py` 起交卷。
4. `pwsh -File watchdog.ps1` 保活上面三个。想停就在根目录建 `STOP`。

## 平台硬约束（提交阶段）

- 禁 `sorry` / `admit` / `axiom` / `opaque` / `native_decide` / `bv_decide`
- 除 `@[simp]` / `@[local simp]` 外禁 attribute
- 除 `set_option maxHeartbeats | maxRecDepth | synthInstance.{maxSize,maxHeartbeats} <N> in`
  外禁 `set_option`
- 禁双引号、`«»`、紧贴字母数字的 `%`
- `import` 只能在文件头；`proof_body` 里不该有 import
- `verify_draft` 允许 `sorry`，`submit_proof` 不允许——想先测结构就放带 sorry 的版本，
  submit 会卡在 `draft` 之后

## 踩坑表

| 坑 | 表现 | 处理 |
|---|---|---|
| `harness` 值不在白名单 | `unrecognized harness` | 固定用 `unknown` |
| `isError` 判定层错 | 脚本误报成功 | 检查 `result.isError`，不是 `content[0].isError` |
| `missing_prerequisite` 配错类 | `requires a missing-prerequisite failure_class` | 只能配 `MISSING_*`，配 `LOCAL_STUCK` 会被拒 |
| note 里带圆括号 | 服务端拒收 | 内容一律不用圆括号 |
| 两个 submit 并发 | 一次成功被一次 Timeout 覆盖 | `.submit.lock` + 瞬时错误不落盘 |
| `renew_lease` 不延长 | 以为能续，其实 600 s 硬上限 | keeper 只报告剩余，不指望它加时 |

## 这个仓库里没有什么

- 没有 token、session、任何凭据
- 没有平台题面与 `claims/` 内容
- 没有 node_id 名单（`blocklist.example.json` 是空骨架）
- 没有日志与编译产物

代码与平台之间只有 HTTP，配置全部集中在 `pm.py` 顶部，替换即用。
