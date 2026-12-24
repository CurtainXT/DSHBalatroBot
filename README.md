# BalatroBot MCP Server

`balatrobot-mcp` 是一个本地 **stdio MCP Server**：把 [BalatroBot](https://github.com/coder/balatrobot) 的 JSON-RPC 2.0 HTTP API 封装成 10 个 MCP 工具，供 DSH 或其他 MCP 客户端调用。没有启动 Balatro 时，也可以打开 `MOCK_MODE`，用内置的离线状态机验证完整工具链路。

- MCP Server 本身使用 **stdio**，不监听网络端口。
- 真实模式默认连接 BalatroBot Mod 的 **`http://127.0.0.1:12346/`**；这个 HTTP 端点由 BalatroBot 提供，不由本项目的 MCP Server 提供。
- 所有 MCP 列表索引都是 **0-based**；BalatroBot RPC 同样使用 0-based。
- 7 个动作工具支持 `thought`（1–2 句中文决策理由）：日志写入项目根目录的 `live_thoughts.jsonl`，并可由 `thought_overlay.py` 实时显示。

## 1. 项目简介与架构

```text
MCP 客户端（DSH 等）
        │ MCP over stdio
        ▼
balatro_mcp.py ── RPCBackend.call(method, params) ──┬─ MOCK_MODE 开启 → mock_rpc.py
                                                     └─ 否则         → balatro_rpc.py
                                                                                 │
                                                                                 │ HTTP POST JSON-RPC 2.0
                                                                                 ▼
                                                              BalatroBot Mod API（默认 127.0.0.1:12346）
```

| 文件 | 职责 |
| --- | --- |
| `balatro_mcp.py` | `FastMCP` 服务与 10 个工具；`main()` 仅以 stdio 启动，首次成功读取并解析 `gamestate` 后才尝试自动拉起实时思考悬浮窗，单纯启动 MCP/DSH 不会弹窗。多数写工具先读取最新 `gamestate`，再在本地校验阶段、索引、排列或卡包选项；7 个动作工具在本地校验通过后、发送写 RPC 前记录 `thought`。`start_run` 先校验 `deck`/`stake`/`seed`/`force`，再读取最新状态，并支持 `force=True` 主动弃局重开。所有业务错误、RPC 错误和笔记错误都会转成统一的结果信封。 |
| `balatro_rpc.py` | 基于 `httpx` 的异步 JSON-RPC 2.0 客户端 `BalatroRPC`；负责超时、读操作重试、连接前写重试、错误分类，以及 `health()` / `gamestate()`。`create_rpc()` 根据 `MOCK_MODE` 选择真实客户端或 `MockRPC`。 |
| `mock_rpc.py` | 离线 `MockRPC`：用与真实后端相同的 `call(method, params)` 接口模拟选盲注、出牌、弃牌、结算、商店、优惠券、重掷、开包、消耗牌和 Boss 限制等流程。用于联调和自动化测试，不是完整的 Balatro 规则引擎。 |
| `models.py` | 宽松兼容 BalatroBot 返回的原始 `gamestate`（`RawGameState` 等），并投影成供决策使用的精简 `StateView`；提供 `shop_offers()` 统一商店候选列表与索引，并结合 `joker_data.py` 输出小丑稀有度与 `alerts` 提醒。 |
| `joker_data.py` | 从本机 `Balatro.exe` 内嵌 `game.lua` 的 `P_CENTERS` 只读解析得到的 150 张小丑静态稀有度字典 `JOKER_RARITIES`（Common / Uncommon / Rare / Legendary），以及 `XMULT_JOKERS`、`PLUS_MULT_JOKERS`、`POSITION_SENSITIVE_JOKERS` 轻量分类集合。 |
| `run_notes.py` | 跨局笔记持久化：默认写项目根目录的 `memory.json`；追加带 UTC 时间戳的记录，单条笔记最长 4000 字符，使用进程内锁与同目录临时文件原子替换；读到损坏文件只报错、不会覆盖。 |
| `thought_log.py` | 实时思考日志与悬浮窗自动拉起：`append_thought()` 以线程锁追加 `live_thoughts.jsonl`，写失败只写 stderr；`ensure_overlay_running()` 用命名互斥量判重，优先同目录 `pythonw.exe` 以无窗口后台方式拉起悬浮窗，每个 MCP 进程最多尝试一次。 |
| `thought_overlay.py` | 标准库 `tkinter` 只读解说悬浮窗：默认置顶、半透明、右上显示，250ms 增量轮询思考日志；控制条可切换置顶、透明度、字号、清空屏幕和关闭，控制条可拖动、右下角可缩放；同名互斥量保证单实例。 |
| `tests/` | `pytest` 自动化测试（模型、笔记、RPC 客户端、MCP 工具、stdio 冒烟、实时思考日志与悬浮窗）。 |
| `pyproject.toml` | 项目元数据、依赖和 pytest 配置。 |

服务的工具名固定为：`get_state`、`select_blind`、`play_cards`、`discard_cards`、`reorder_jokers`、`reorder_hand`、`shop_action`、`save_run_note`、`read_run_notes`、`start_run`。

## 2. 前置环境检查

### 2.1 Python 与项目依赖

要求 **Python >= 3.10**（本项目在 Windows、Python 3.10.6 下验证）。在项目根目录执行：

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

运行依赖：`fastmcp==4.1.8`、`httpx==0.29.0`、`pydantic==2.14.4`；测试依赖：`pytest==9.2.0`。如果已有 `.venv`，只需执行第二行安装/更新本项目及依赖。

### 2.2 真实游戏：Lovely / Steamodded / BalatroBot 检查项

以下只说明真实模式的**外部前置条件**；本仓库不安装 Mod，也不启动游戏。版本与安装方式以 [BalatroBot 官方安装页](https://coder.github.io/balatrobot/installation/) 为准。

| 组件 | 官方输入要求 | 检查点 |
| --- | --- | --- |
| Balatro | Steam 版 v1.0.1+ | 游戏能正常启动并进入主菜单。 |
| [Lovely Injector](https://github.com/ethangreen-dev/lovely-injector#manual-installation) | v0.8.0+ | 已按其手动安装说明安装；Windows 下通常是将 `version.dll` 放在 `Balatro.exe` 同目录。 |
| [Steamodded](https://github.com/Steamodded/smods/wiki) | v1.0.0-beta-1221a+ | 已安装到 `%AppData%\Balatro\Mods\smods\`。 |
| BalatroBot Mod | [最新 release](https://github.com/coder/balatrobot/releases) | 已放入 `%AppData%\Balatro\Mods\balatrobot\`，目录内有 `balatrobot.json`、`balatrobot.lua`、`src\lua\` 等文件；`DebugPlus` 仅调试时需要。 |
| BalatroBot CLI 用 uv | v0.9.21+ | 用官方推荐的 `uvx balatrobot serve` 启动游戏与 API；这不属于本 MCP Server 的 Python 依赖。 |

启动后确认 BalatroBot API 在默认 `127.0.0.1:12346` 可用。若使用 `uvx balatrobot serve --port PORT` 改了端口，请同步把本项目的 `BALATROBOT_URL` 设为 `http://127.0.0.1:PORT`。

### 2.3 连通性检查（直接访问 BalatroBot HTTP API）

以下 PowerShell 命令使用 `Invoke-RestMethod` 发送 JSON-RPC 2.0 请求（不是访问 MCP Server）：

```powershell
# health
$body = @{ jsonrpc = "2.0"; method = "health"; id = 1 } | ConvertTo-Json -Compress
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:12346/" -ContentType "application/json" -Body $body

# gamestate
$body = @{ jsonrpc = "2.0"; method = "gamestate"; id = 2 } | ConvertTo-Json -Compress
$response = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:12346/" -ContentType "application/json" -Body $body
$response.result.state
```

`health` 的期望响应形如 `{"jsonrpc":"2.0","result":{"status":"ok"},"id":1}`；`gamestate` 的 `result.state` 应是一个非空状态名，例如 `BLIND_SELECT` 或 `SELECTING_HAND`。如果连接被拒绝，先检查游戏是否在运行、BalatroBot 是否加载、端口是否被占用。

在 bash / Git Bash 中也可以直接用 `curl`：

```bash
curl -s -X POST http://127.0.0.1:12346/ -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","method":"health","id":1}'
```

## 3. 环境变量速查表

本项目读取下表中的 **7 个可配置环境变量**；不会自动加载 `.env` 文件。请在 Shell 或 MCP 客户端的 `env` 中显式设置。

| 环境变量 | 默认值 | 用途与取值 |
| --- | --- | --- |
| `MOCK_MODE` | 未设置（关闭） | 开启 Mock 后端。去掉首尾空白并转小写后为 `1`、`true`、`yes`、`on` 时启用，其余值/未设置均关闭。开启时 `create_rpc()` 返回 `MockRPC(seed=0)`，不访问 HTTP。 |
| `BALATROBOT_URL` | `http://127.0.0.1:12346` | BalatroBot JSON-RPC 服务根地址，必须以 `http://` 或 `https://` 开头；客户端会去掉末尾 `/` 后再访问 `/`。非默认端口时修改这里。 |
| `BALATROBOT_TIMEOUT` | `30.0` | 单次 HTTP 请求超时（秒）。意外值、非数字或 `<= 0` 回退到 `30.0`。 |
| `BALATROBOT_RETRIES` | `2` | 只读方法（`health`、`gamestate`、`rpc.discover`）的额外重试次数。意外值或负数回退到默认值 `2`。 |
| `BALATRO_MEMORY_PATH` | `<项目根目录>\memory.json` | 笔记文件路径。相对路径相对项目根目录（不是当前工作目录）；支持 `~`；空字符串回退默认路径。 |
| `BALATRO_THOUGHT_LOG_PATH` | `<项目根目录>\live_thoughts.jsonl` | 实时思考 JSONL 路径。相对路径相对项目根目录；空字符串或未设置回退默认路径。MCP Server 与手动启动的悬浮窗必须指向同一文件。 |
| `BALATRO_AUTO_OVERLAY` | 开启（Mock 模式除外） | 自动拉起悬浮窗开关。值为 `0`、`false` 或 `off`（忽略首尾空白与大小写）时关闭；`MOCK_MODE` 开启时默认不拉起，只有显式值为 `1` 才会覆盖。`pytest` 进程因 `PYTEST_CURRENT_TEST` 存在而自动跳过。 |

补充：写操作的重试数固定默认为 `1`，且只对“连接尚未建立”的错误重试，不会在写请求可能已送达后盲目重放；`retry_backoff=0.25` 秒是 `BalatroRPC` 的构造参数，不是环境变量。`BALATROBOT_RETRIES` 不控制写重试次数。`PYTEST_CURRENT_TEST` 是 `pytest` 自动写入的环境标志，本项目只读取它以跳过自动拉起悬浮窗，不是可配置项。

## 4. 启动、模式切换与测试

### 4.1 Mock 模式（无需 Balatro）

在 DSH 配置中设置 `"MOCK_MODE": "1"`（见第 6 节），或在当前 PowerShell 会话中直接启动 stdio Server：

```powershell
$env:MOCK_MODE = "1"
.\.venv\Scripts\python.exe .\balatro_mcp.py
```

`balatro_mcp.py` 是 stdio MCP Server：它启动后等待 MCP 客户端发消息，**不会打开菜单或打印普通 CLI 提示**；请通过 MCP 客户端调用或用 `Ctrl+C` 结束。

验证方式：接入 DSH 后调用 `get_state`。当前 Mock 初始应为 `ok: true`，`state.state == "SELECTING_HAND"`、`state.current_blind == "small"`、`state.blind_target == 300`、`state.money == 20`、手牌 8 张、小丑牌 2 张、消耗牌 2 张。也可以不接 DSH，运行下面的内存内客户端自检（预期输出 `SELECTING_HAND`）：

```powershell
$env:MOCK_MODE = "1"
@'
import asyncio
from fastmcp import Client
from balatro_mcp import create_server

async def main():
    async with Client(create_server()) as client:
        result = await client.call_tool("get_state", {})
        print(result.structured_content["state"]["state"])

asyncio.run(main())
'@ | .\.venv\Scripts\python.exe -
```

Mock 的初始状态故意停在 `SELECTING_HAND`，此时默认的 `start_run({})` 会被 `INVALID_STATE` 拦截；传 `force=True` 才会主动弃局重开。要手工验证普通开局，可先在 Python 中执行 `rpc = MockRPC(seed=0)`、`await rpc.call("menu")` 把该实例切到 `MENU`，再把它传给 `create_server(rpc)` 并调用 `start_run({})`；`GAME_OVER` 自动 `menu` → `start` 与 `force=True` 主动重开流程由自动测试覆盖。

### 4.2 真实游戏模式

先满足第 2.2 节检查项并启动 BalatroBot API，然后关闭 Mock（`MOCK_MODE` 为 `0` 或删除该变量）：

```powershell
Remove-Item Env:MOCK_MODE -ErrorAction SilentlyContinue
$env:BALATROBOT_URL = "http://127.0.0.1:12346"  # 可选，默认即此值
.\.venv\Scripts\python.exe .\balatro_mcp.py
```

真实模式只使用 `BalatroRPC`；游戏或 BalatroBot 不可用时会返回 `RPC_UNAVAILABLE` 等错误，**不会自动降级到 Mock**。在 DSH 中切换时，把配置里的 `"MOCK_MODE": "1"` 改成 `"0"`（或删掉该键），并重新加载 MCP 连接。

### 4.3 自动化测试

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

当前基线为 **200 个测试全部通过**：`tests/test_models.py`（16）、`tests/test_jokers.py`（33）、`tests/test_run_notes.py`（12）、`tests/test_rpc_client.py`（21）、`tests/test_thought_log.py`（17）、`tests/test_mcp_tools.py`（101）。测试用 `tmp_path` 隔离 `BALATRO_MEMORY_PATH` 与 `BALATRO_THOUGHT_LOG_PATH`；`test_mcp_tools.py` 还通过 `BALATRO_AUTO_OVERLAY=0` 防止测试触发真实悬浮窗。若根目录已有真实对局的 `memory.json`，测试会断言其前后字节不变，不会新建、修改或删除该文件；stdio 子进程测试也断言根目录 `live_thoughts.jsonl` 前后字节不变。

**Windows / 沙箱注意：** `tests/test_mcp_tools.py` 中的 stdio 冒烟测试会用 `PythonStdioTransport` 实际拉起一个 Python 子进程并建立 stdio 管道。在 DSH 等受限沙箱中运行时，需要允许创建子进程/管道的权限（本仓库验收时以 `danger-full-access` 运行全量测试）；否则该用例可能因 `WinError 5`（拒绝访问）失败。普通 Windows 终端不受此限制。

### 4.4 实时思考悬浮窗

- **自动拉起**：仅仅通过 `python balatro_mcp.py` 或 DSH 的 stdio MCP 配置启动 MCP 进程不会弹窗，调用 `save_run_note` / `read_run_notes` 也不会触发；只有实际调用游戏工具并首次成功读取、解析 `gamestate` 后，`_fetch_state()` 才调用 `ensure_overlay_running()`（`get_state` 与各动作工具均经过它）。非 Mock 模式默认自动启动；`MOCK_MODE` 开启时默认不启动（即使调用 `get_state` 也不会弹窗），仅在显式 `BALATRO_AUTO_OVERLAY=1` 时覆盖。`pytest` 进程（存在 `PYTEST_CURRENT_TEST`）一律不自动启动。
- **单实例**：悬浮窗持有命名互斥量 `Local\BalatroBotThoughtOverlay`；已有实例时自动拉起直接跳过，手动启动的新进程也会静默退出。每个 MCP 进程最多尝试自动拉起一次，若你关闭悬浮窗，要重连 MCP 或手动启动才会再次出现。
- **手动启动**：双击 `start_overlay.bat`（优先使用 `.venv\Scripts\pythonw.exe`，不存在时回退 `python.exe`），或在项目根目录执行：

```powershell
.\start_overlay.bat
# 或直接运行（需要保留控制台时）
.\.venv\Scripts\python.exe .\thought_overlay.py
# 指定日志文件
.\.venv\Scripts\python.exe .\thought_overlay.py --log .\live_thoughts.jsonl
```

悬浮窗只读取思考日志，不修改日志或游戏状态；文件尚不存在时显示等待提示，之后每 250ms 增量读取。`--log` 未指定时按 `BALATRO_THOUGHT_LOG_PATH`、默认 `live_thoughts.jsonl` 的顺序解析（与 MCP Server 一致）。请在启动悬浮窗的同一 Shell 中设置相同的 `BALATRO_THOUGHT_LOG_PATH`，否则两者可能读/写不同文件。

- **界面与操作**：默认 420×280、位于屏幕右上方偏下、深色半透明（0.84）、置顶、微软雅黑。顶部控制条可拖动，右下角拖动可缩放；按钮依次为 `置顶`（切换置顶）、`透明`（0.92 / 0.82 / 0.68 循环）、`A-` / `A+`（字号 8–20）、`清空`（只清屏幕，不删日志文件）、`×`（关闭悬浮窗，不停止 MCP）。日志按动作着色：出牌绿、弃牌橙、商店金、重排紫、选盲/开局浅蓝；每条显示为 `[HH:MM:SS A<底注>·R<回合> 动作] 思考内容`，新消息自动滚到底部。

## 5. 10 个 MCP 工具速查

### 5.1 通用约定与返回格式

- `indices`、`order`、`target_index`、`card_indices` 中的元素都是整数（不能是字符串或浮点数），全部 **0-based**，直接对应当前返回列表中的位置；不需要加 1。
- 除 `start_run` 的参数会在读取状态前先校验外，每次写操作先读取最新 `gamestate` 并在本地校验；成功时返回新 `state`。购买、出售或使用后列表会变化，下一次操作应以最新 `get_state`/上次返回的 `state` 为准。
- **`thought` 思考参数（7 个动作工具）**：`select_blind`、`play_cards`、`discard_cards`、`reorder_jokers`、`reorder_hand`、`shop_action`、`start_run` 的签名末尾都有 `thought: str = ""`，schema 描述为“请每次必传：1-2句简短中文，说明本步决策理由，实时显示在解说悬浮窗”。成就 Agent 每次调用这 7 个工具都必须传；为向后兼容，schema 层默认空字符串，空值或纯空白不写日志。写入发生在本地参数/阶段校验通过之后、发送写 RPC 之前；被拦截的调用不会留下日志。记录字段为 `ts`（本地 `HH:MM:SS`）、`ante`、`round`、`action`、`thought`；`shop_action` 的 `action` 细分为 `shop:buy` / `shop:sell` / `shop:use` / `shop:reroll` / `shop:next_round`。`thought` 不会发给 BalatroBot，也不影响返回信封；日志写入失败只向 stderr 打印提示，动作仍继续。`get_state`、`save_run_note`、`read_run_notes` 没有 `thought` 参数。
- 业务层统一返回：

```json
{"ok": true, "state": {"state": "SHOP", "money": 22, "...": "..."}}
```

  失败时：

```json
{"ok": false, "error": {"code": "NOT_ALLOWED", "message": "Boss 盲注不能跳过，请选择 play", "hint": "仅在存在时出现"}}
```

  工具不会向客户端抛出堆栈。`save_run_note` / `read_run_notes` 的成功结构见下表，不使用 `state`。常见 `error.code`：`BAD_REQUEST`、`INVALID_STATE`、`NOT_ALLOWED`、`RPC_UNAVAILABLE`、`RPC_TIMEOUT`、`RPC_PROTOCOL_ERROR`、`RPC_INVALID_RESPONSE`、`UPSTREAM_INCOMPATIBLE`、`INVALID_NOTE`、`MEMORY_CORRUPT`、`MEMORY_READ_ERROR`、`MEMORY_WRITE_ERROR`、`INTERNAL_ERROR`。
- 不满足 MCP 输入 schema 的请求（例如 `action` 不在枚举中、应传整数却传字符串）会在进入工具前被 FastMCP 的严格参数校验拒绝，不会发送任何写 RPC；这不属于上面的业务错误信封。

### 5.2 `get_state` 的 `StateView`

`get_state()` 不接受参数，只读，返回精简的 `StateView`（值为 `None` 的字段会省略，空列表仍保留）：

| 字段 | 含义 |
| --- | --- |
| `state` | 当前阶段，如 `BLIND_SELECT`、`SELECTING_HAND`、`ROUND_EVAL`、`SHOP`、`SMODS_BOOSTER_OPENED`、`GAME_OVER`。 |
| `round_num`、`ante_num`、`money`、`deck`、`stake`、`won` | 回合号、底注号、金钱、牌组、赌注、是否已获胜。 |
| `deck_size` | 当前牌堆张数，取自 `raw.cards.count`（BalatroBot 的 `cards` 只统计尚未摸到的牌，不含手牌与弃牌区）；`raw.cards` 不存在时省略。 |
| `current_blind`、`blind_target` | 当前/正在选择的盲注（`small` / `big` / `boss`）及其目标分；`ROUND_EVAL` 时指向刚击败的盲注。 |
| `current_score`、`hands_left`、`discards_left`、`reroll_cost` | 当前盲注已得分、剩余出牌/弃牌次数、当前重掷费用。 |
| `joker_limit`、`consumable_limit` | 小丑牌与消耗牌的槽位上限，用来判断还能否购买。 |
| `hand`、`jokers`、`consumables`、`pack` | 当前手牌、持有的小丑牌/消耗牌、开包阶段的选项。每项的 `i` 是其对应列表的 0-based 索引；`pack` 仅在 `SMODS_BOOSTER_OPENED` 非空。 |
| `shop` | 统一商店候选列表：**卡牌 → 优惠券 → 卡包**，每项带 `kind`（`card` / `voucher` / `pack`）、`price`、`key`、名称等；只用于 `buy` 的 `target_index`。 |
| `blinds` | 始终包含 `small` / `big` / `boss` 三个键；每项有 `name`、`status`、`score`、`effect`、`tag_name`、`tag_effect`。Boss 的名称与效果描述在这里。 |
| `hand_levels` | 已升级牌型（等级 > 1）的等级；未列出的牌型为 1 级。 |
| `alerts` | 可选的单行提醒列表；没有提醒时省略。命中以下条件时给出：小丑站位（`+Mult` 在左、`×Mult` 在右；Blueprint 别放最右；Ceremonial Dagger 右侧不留小丑）、持有或商店出现棒球卡时的当前罕见小丑数量、进入 Boss 盲注前的名称与效果、SHOP 且 `money > 45` 的资金提醒。行动前优先处理。 |

手牌项包含 `i`、`key`、`rank`、`suit`、`enhancement`、`edition`、`seal`、`debuff` 等；小丑牌/消耗牌包含 `i`、`key`、`name`、`effect`、`sell` 等。小丑牌项目还会输出 `rarity`（`Common` / `Uncommon` / `Rare` / `Legendary`，来自 `joker_data.JOKER_RARITIES`）；普通扑克牌、消耗牌、优惠券等非小丑牌不输出 `rarity`。

### 5.3 工具一览

| 工具 | 参数 | 行为与限制 |
| --- | --- | --- |
| `get_state()` | 无 | 只读；返回 `{ok: true, state: StateView}`。 |
| `select_blind(action, thought="")` | `action`: `"play"` 或 `"skip"`；`thought`: `str` | 仅 `BLIND_SELECT`。`play`→RPC `select`，进入选牌；`skip`→RPC `skip`，仅可在非 Boss 盲注使用，成功后会跳过当前盲注并继续留在 `BLIND_SELECT`。Boss 跳过返回 `NOT_ALLOWED`。日志 action 为 `select_blind`。 |
| `play_cards(indices, thought="")` | `indices`: `list[int]`，当前手牌的 1–5 张；`thought`: `str` | 仅 `SELECTING_HAND`；不能为空、重复或越界。→RPC `play {"cards": indices}`；返回新状态（可能仍是 `SELECTING_HAND`，或进入 `ROUND_EVAL` / `GAME_OVER`）。日志 action 为 `play_cards`。 |
| `discard_cards(indices, thought="")` | `indices`: `list[int]`，当前手牌的 1–5 张；`thought`: `str` | 仅 `SELECTING_HAND`，且 `discards_left > 0`；→RPC `discard {"cards": indices}`，返回补牌后的新状态。日志 action 为 `discard_cards`。 |
| `reorder_jokers(order, thought="")` | `order`: `list[int]`，完整排列；`thought`: `str` | 允许 `SELECTING_HAND`、`SHOP`、`SMODS_BOOSTER_OPENED`；没有小丑牌时返回 `NOT_ALLOWED`。`order` 必须恰为 `0..len(jokers)-1` 的完整排列，表示新顺序对应的旧索引，例如 `[1, 0]` 交换前两张。→RPC `rearrange {"jokers": order}`。日志 action 为 `reorder_jokers`。 |
| `reorder_hand(order, thought="")` | `order`: `list[int]`，完整排列；`thought`: `str` | 仅允许 `SELECTING_HAND`、`SMODS_BOOSTER_OPENED`；其他阶段返回 `INVALID_STATE`，没有手牌时返回 `NOT_ALLOWED`。`order` 必须恰为 `0..len(hand)-1` 的完整排列，表示新位置对应的旧 0-based 索引（例如 `[1, 0]` 交换前两张）；非法排列返回 `BAD_REQUEST` 且不发写 RPC。→RPC `rearrange {"hand": order}`。日志 action 为 `reorder_hand`。 |
| `shop_action(action, target_index=None, card_indices=None, thought="")` | `action`: `"buy"` / `"sell"` / `"reroll"` / `"use"` / `"next_round"`；其余两个参数的索引规则见 5.4；`thought`: `str` | 商店交易、消耗牌/开包选项与牌局推进；各 action 的阶段、索引和 RPC 映射见下方。日志 action 为 `shop:<action>`；仅在校验通过后、发送写 RPC 前记录。 |
| `save_run_note(note)` | `note`: `str` | 去掉首尾空白后必须非空且 ≤ 4000 字符；追加一条 `{"created_at": "<UTC ISO8601 Z>", "note": "..."}` 到 `memory.json`。成功：`{"ok": true, "count": N, "note": {"created_at": "...", "note": "..."}}`。 |
| `read_run_notes()` | 无 | 读取全部笔记。文件不存在时成功返回 `{"ok": true, "count": 0, "notes": []}`；文件损坏返回 `ok: false`、`code: "MEMORY_CORRUPT"`，且不会覆盖原文件。成功：`{"ok": true, "count": N, "notes": [...]}`。 |
| `start_run(deck="RED", stake="WHITE", seed=None, force=False, thought="")` | `deck`/`stake`: 枚举字符串；`seed`: 可选非空、非纯空白字符串；`force`: `bool`；`thought`: `str` | `MENU` → RPC `start`；`GAME_OVER` 先 RPC `menu`，轮询确认进入 `MENU` 并等待约 0.5 秒后再 `start`。对局进行中 `force=False` 返回 `INVALID_STATE` 且零写 RPC；`force=True` 先 `menu` 再 `start`（主动弃局重开）。参数非法时在任何 RPC 之前返回 `BAD_REQUEST`；通过状态校验后、首次写 RPC 前记录 `start_run` 日志。详见 5.5。 |

### 5.4 `shop_action` 的索引与阶段映射

签名：`shop_action(action, target_index=None, card_indices=None, thought="")`。`target_index` 必须为整数或省略，`card_indices` 必须为整数列表或省略（传 `[]` 也会被拒绝）。`thought` 不参与 RPC 参数，仅在合法写操作前记录为 `shop:<action>` 日志。下表里的“禁止”表示传入非 `None` 值会返回 `BAD_REQUEST`，不会发出写 RPC。

| `action` | 允许阶段 | `target_index` 的含义 | `card_indices` 的含义 | 对应 RPC |
| --- | --- | --- | --- | --- |
| `buy` | `SHOP` | `state.shop` 的统一 0-based 索引：**card → voucher → pack** | 禁止 | `buy {"card": 原始索引}`、`buy {"voucher": 原始索引}` 或 `buy {"pack": 原始索引}` |
| `sell` | `SELECTING_HAND`、`SHOP` | 合并 0-based 索引：**先全部 `jokers`，再全部 `consumables`** | 禁止 | 若 `target_index < len(jokers)`：`sell {"joker": target_index}`；否则 `sell {"consumable": target_index - len(jokers)}` |
| `reroll` | `SHOP` | 禁止 | 禁止 | `reroll`（无参数） |
| `use`（开包阶段） | `SMODS_BOOSTER_OPENED` | `state.pack` 选项的 0-based 索引 | 可选；1–5 个当前 `hand` 的 0-based 索引，映射为 RPC `targets` | `pack {"card": target_index}`；若传 `card_indices` 则附加 `"targets": card_indices` |
| `use`（使用消耗牌） | `SELECTING_HAND`、`SHOP` | `state.consumables` 的 0-based 索引 | 可选；需要目标手牌的消耗牌必须传，且只能在 `SELECTING_HAND` 阶段传；不需要目标时省略 | `use {"consumable": target_index}`；若传 `card_indices` 则附加 `"cards": card_indices` |
| `next_round` | `SHOP` → `next_round`；`ROUND_EVAL` → `cash_out`；`SMODS_BOOSTER_OPENED` → `pack {"skip": true}` | 禁止 | 禁止 | 按左侧阶段映射；没有独立的“next_round”RPC 用于结算或开包 |

要点：

- **`buy`：**`target_index` 始终按 `StateView.shop`（即 `shop_offers(raw)` 的结果）计数，不是原始 `cards`、`vouchers` 或 `packs` 子列表的索引。Mock 第一次从首轮结算进入 `SHOP` 时（`seed=0`），`shop` 是 `0..5`：`0 card j_abstract`、`1 card j_scholar`、`2 card c_strength`、`3 voucher v_overstock`、`4 pack p_arcana`、`5 pack p_spectral`。购买后列表会变化，请重新读 `state.shop`；别用过期索引。
- **`sell`：**目标按 `jokers + consumables` 的拼接顺序编号；例如有 2 张小丑牌时，卖第 1 张消耗牌用 `target_index=2`。开包阶段不能出售；卖出后索引会前移。
- **`use`（消耗牌）：**在 `SELECTING_HAND`/`SHOP` 中，`target_index` 是 `state.consumables` 的下标。无目标消耗牌（如 Hermit）可省略 `card_indices`；需要手牌目标的牌（如 Magician、Strength）须在 `SELECTING_HAND` 阶段把目标手牌的 0-based 索引放进 `card_indices`。**在 `SHOP` 阶段传 `card_indices` 会返回 `INVALID_STATE`**，即使传了也不会发写 RPC。
- **`use`（开包阶段）：**在 `SMODS_BOOSTER_OPENED` 中，`shop_action("use", ...)` 不是使用已有消耗牌，而是选择 `state.pack` 里的选项：`target_index` 是 `state.pack` 的 0-based 索引；需要目标手牌时把 `card_indices` 传入（服务端转成 `targets`）。例如 Mock 的 Arcana Pack 里 Strength 选项可用 `target_index=1, card_indices=[0, 1]`。选择后可能仍在开包阶段，末次选择后回到 `SHOP`。
- **`next_round` 是三阶段复用动作：**`ROUND_EVAL` 阶段调用它会发送 `cash_out`（进入 `SHOP`）；`SHOP` 阶段调用它才发送 `next_round`（进入 `BLIND_SELECT`）；`SMODS_BOOSTER_OPENED` 阶段调用它会发送 `pack {"skip": true}` 跳过剩余开包选项。`SELECTING_HAND` / `BLIND_SELECT` 不能使用该 action——在选牌阶段用 `play_cards` 或 `discard_cards`，在选盲注阶段用 `select_blind`。
- 所有阶段/索引/重复项校验发生在发送写 RPC 之前；`buy`、`sell`、`reroll`、`use` 的 `target_index` 必须落在当时列表范围内。`next_round`、`reroll` 传任何 `target_index` 或 `card_indices` 都会被拒绝。

### 5.5 `start_run`：开新局、从 GAME_OVER 重开或主动弃局重开

签名：`start_run(deck="RED", stake="WHITE", seed=None, force=False, thought="")`。未指明时 `deck="RED"`、`stake="WHITE"`、`seed=None`、`force=False`、`thought=""`。`thought` 在全部参数与状态校验通过后、第一次写 RPC（`menu` 或 `start`）之前记录一次，action 为 `start_run`。

- **先校验参数，再读取状态。**`deck`/`stake`/`seed`（以及 `force`）在读取 `gamestate`、发送任何 RPC 之前校验完成；任何参数非法都会返回 `BAD_REQUEST`，不读状态、不写 RPC，也不会因为 `force=True` 而先弃局。
- 参数通过后才读取最新 `gamestate`：
  - `MENU`：直接 RPC `start`；无论 `force` 为 `False` 还是 `True` 都不会调用 `menu`。
  - `GAME_OVER`：先 RPC `menu` 回到主菜单，轮询确认进入 `MENU` 后，再等待约 0.5 秒并再次确认仍为 `MENU`，最后才发送 `start`。
  - `BLIND_SELECT`、`SELECTING_HAND`、`ROUND_EVAL`、`SHOP`、`SMODS_BOOSTER_OPENED` 等对局进行中的阶段：`force=False` 返回 `INVALID_STATE` 且**不发送任何写 RPC**，`hint` 会提示传 `force=True` 或先手动退出到主菜单；`force=True` 才会主动弃局：先 RPC `menu`，轮询并缓冲确认 `MENU`，再发送 `start`。
- **`menu` 后的轮询与超时：**每隔 0.05 秒读取 `gamestate`，最长等待 2 秒；进入 `MENU` 后再等待约 0.5 秒并再次确认仍为 `MENU`，才发送 `start`。如果轮询超时或缓冲后状态已变化，返回 `INVALID_STATE` 且**不发送** `start`。
- `force` 只决定是否绕过对局进行中的拦截，不会转发给 BalatroBot 的 `start` RPC；`start` 的参数始终只有 `deck`、`stake` 以及非 `None` 时的 `seed`。
- `deck` 只接受 BalatroBot v1.5.2 `start.lua` 的 15 个枚举值：`RED`、`BLUE`、`YELLOW`、`GREEN`、`BLACK`、`MAGIC`、`NEBULA`、`GHOST`、`ABANDONED`、`CHECKERED`、`ZODIAC`、`PAINTED`、`ANAGLYPH`、`PLASMA`、`ERRATIC`。
- `stake` 只接受 8 个枚举值：`WHITE`、`RED`、`GREEN`、`BLACK`、`BLUE`、`PURPLE`、`ORANGE`、`GOLD`。
- `seed` 省略或为 `null` 时不发送该字段，由游戏使用随机种子；非空字符串原样作为 `"seed"` 传给 RPC。**空字符串或纯空白字符串返回 `BAD_REQUEST`**（`hint` 提示省略 `seed` 或传 `None`），不会误开种子局，且不发送任何 RPC。服务端不推断更细的 seed 格式。类型不符合 schema（例如 `seed` 传整数、`force` 传字符串）由 FastMCP 严格校验在进入工具前拦截；非法 `deck`/`stake` 返回 `BAD_REQUEST`。
- 成功返回 `{ok: true, state: StateView}`；新局通常为 `BLIND_SELECT`、`round_num == 0`、`ante_num == 1`、`money == 4`、`current_blind == "small"`、`blind_target == 300`，手牌/小丑牌/消耗牌/商店为空。
- Mock：初始状态仍是 `SELECTING_HAND`；`MockRPC.call("menu")` 可把任意 Mock 状态切回 `MENU`（幂等），`start` 会重置新一局（所选 `deck`/`stake`、`seed` 字段、金币、牌组、手牌、商店与盲注），新局首次 `select_blind({"action": "play"})` 后 `round_num` 变为 `1`。自动测试覆盖 MENU 开局、GAME_OVER 自动 `menu` → `start`、`force=True` 从全部活动阶段重开、`force=False` 拦截且零写、`force=True` 下非法参数零写、`menu` 后轮询到 `MENU`、超时保护不发送 `start`，以及非法 `seed`（空串/纯空白）拦截。
- **Steamodded 实机兼容说明（BalatroBot v1.5.2）：** 当前 Steamodded 的选牌组 UI 不会设置 `G.GAME.viewed_back`，而原版 `start.lua:116` 直接调用 `G.GAME.viewed_back:change_to(deck_data)`，因此实机从主菜单（包括 `GAME_OVER → menu` 后）调用 `start` 会报 `attempt to index field 'viewed_back' (a nil value)`；这不是等待时间不足。MCP 会把这类 `start.lua` 的 Lua 错误映射为 `UPSTREAM_INCOMPATIBLE`，不自动重试 `start`，并在 `hint` 中说明修复方向。本机已对已安装的 `%AppData%\Balatro\Mods\balatrobot\src\lua\endpoints\start.lua` 做最小兼容修补：在 `G.GAME.selected_back:change_to(deck_data)` 之后、`G.GAME.viewed_back:change_to(deck_data)` 之前加入 `if not G.GAME.viewed_back then G.GAME.viewed_back = Back(deck_data) end`，重启 Balatro 后生效。未打该补丁的环境请先打补丁并重启，否则 `start_run` 仍无法开局。

## 6. MCP 客户端（DSH）接入配置

当前安装的 DSH 0.3.0-rc.3 由 `@deepseek-ai/dsh-mcp-manager` 的 **`servers` 映射**管理 MCP 服务器，不是通用的顶层 `mcpServers` 字段。在 DSH 的 MCP 服务器管理/配置中增加名为 `balatro` 的 stdio 条目，或把下面 `servers.balatro` 合并进已有 `servers` 映射（**只合并这一个键，不要覆盖已有的其它服务器**）：

```json
{
  "servers": {
    "balatro": {
      "transport": "stdio",
      "command": "E:\\DSH_WorkSpace\\BalatroBotWorkspace\\.venv\\Scripts\\python.exe",
      "args": [
        "E:\\DSH_WorkSpace\\BalatroBotWorkspace\\balatro_mcp.py"
      ],
      "cwd": "E:\\DSH_WorkSpace\\BalatroBotWorkspace",
      "env": {
        "MOCK_MODE": "1"
      },
      "enabled": true
    }
  }
}
```

- 如果项目不在 `E:\DSH_WorkSpace\BalatroBotWorkspace`，把 `command`、`args`、`cwd` 及下方可选路径替换成实际绝对路径；JSON 字符串中的反斜杠要写成 `\\`。
- `MOCK_MODE` 的值必须是字符串 `"1"` 或 `"0"`。上面的片段是 **Mock 模式**；真实游戏模式把 `"MOCK_MODE": "1"` 改为 `"MOCK_MODE": "0"`（或删掉该键），并确保 BalatroBot API 正在运行。也可在 `env` 中显式加入 `BALATROBOT_URL`、`BALATROBOT_TIMEOUT`、`BALATROBOT_RETRIES`、`BALATRO_MEMORY_PATH`、`BALATRO_THOUGHT_LOG_PATH`、`BALATRO_AUTO_OVERLAY`，取值见第 3 节。
- 以 `balatro` 注册后，DSH 中工具通常显示为 `mcp__balatro__get_state`、`mcp__balatro__shop_action` 等（前缀由客户端的 MCP server 名称决定）。修改配置或 `env` 后重新加载/重连该 MCP 服务器。

## 7. 首次联调验收清单

按顺序执行，每步都先看返回的 `ok` 与 `state`。所有动作工具都按第 5 节要求传入简短的 `thought`（下面示例已附上）；把 `BALATRO_THOUGHT_LOG_PATH` 指向同一个文件后，可在第 4.4 节的悬浮窗里看到这些解说。

1. **检查真实 API 连通性（仅真实模式）**：用第 2.3 节的 PowerShell 命令分别调用 `health` 与 `gamestate`，确认 `result.status == "ok"` 且能读到 `result.state`。Mock 模式跳过此步，直接进入第 2 步。
2. **读取初始状态**：在 DSH 调用 `get_state`（即 `mcp__balatro__get_state`，参数 `{}`）。Mock 初次应看到 `state.state == "SELECTING_HAND"`、`current_blind == "small"`、`blind_target == 300`、`money == 20`、`hands_left == 4`、`discards_left == 3`；真实游戏可能在 `BLIND_SELECT`，以实际返回为准。若真实游戏当前是主菜单（`MENU`）或 `GAME_OVER`，可先调用 `start_run({"thought": "主菜单开一局默认红色牌组"})` 开一局默认的红色牌组/白色赌注新局，再确认 `state == "BLIND_SELECT"`、`round_num == 0`、`money == 4`；若明确要放弃当前进行中的对局，才调用 `start_run({"force": true, "thought": "主动弃局，重开默认新局"})`（详见 5.5；Steamodded 实机若报 `UPSTREAM_INCOMPATIBLE`，见第 8 节的 `start.lua` 兼容说明）。
3. **选盲注并出牌**：如果 `state.state == "BLIND_SELECT"`，先调用 `select_blind({"action": "play", "thought": "选择小盲，开始本轮"})`。进入 `SELECTING_HAND` 后，Mock 可直接调用 `play_cards({"indices": [0, 1, 2, 3, 4], "thought": "手牌已成皇家同花顺，直接打出"})`，预期进入 `ROUND_EVAL`（当前 Mock 的初始手牌足以过小盲）；真实游戏请按手牌选择 1–5 个合法索引，若仍为 `SELECTING_HAND` 就继续出牌/弃牌，直到 `ROUND_EVAL`。
4. **结算并做一次商店操作**：在 `ROUND_EVAL` 调用 `shop_action({"action": "next_round", "thought": "结算本轮奖励并进入商店"})`（映射为 `cash_out`，应进入 `SHOP`；Mock 此时 `money == 27`）。随后例如 `shop_action({"action": "buy", "target_index": 0, "thought": "买第一个商店报价补充战力"})` 买第一个商店报价，确认 `ok: true`、`money` 减少且 `state.shop` 已更新；再试一次 `shop_action({"action": "reroll", "thought": "重掷商店寻找更合适的牌"})`，确认 `reroll_cost` 按返回结果变化。真实游戏按 `state.shop` 的 `kind`/`price` 选择当前买得起的索引。
5. **写入并读回笔记**：调用 `save_run_note({"note": "首次联调：小盲已过，记录当前路线"})`，确认返回 `ok: true`、`count` 增加且含 UTC 的 `created_at`；再调用 `read_run_notes({})`，确认能读回同一条。检查默认项目根目录的 `memory.json`（或 `BALATRO_MEMORY_PATH` 指向的文件）内容为 `{"notes": [...]}`。
6. **推进到下一轮**：在 `SHOP` 调用 `shop_action({"action": "next_round", "thought": "商店结束，前往下一轮盲注选择"})`，确认 `state.state == "BLIND_SELECT"`；再调用一次 `get_state` 核对新的阶段/回合信息。最后用 `git status --short` 确认本地 `memory.json` 与 `live_thoughts.jsonl` 未进入版本控制（均已在 `.gitignore` 中）。

## 8. 已知边界

- 自动化测试以 `MockRPC` 和 `httpx.MockTransport` 为主；本项目已在本机用 Balatro + Lovely v0.9.0 + Steamodded 26.1002.0 + BalatroBot v1.5.2 完成一次真实 API 首轮联调（读取状态、选盲注、出牌、商店操作、笔记读写与推进到下一盲注）。修复 `start.lua` 的 `viewed_back` 兼容问题并重启游戏后，又实机验证了 `MENU → start_run` 与 `GAME_OVER → menu → start_run`（`BLUE` / `RED` / `seed="GAMEOVER-FIX"`）均成功。真实环境仍请按第 2、7 节检查。
- **本机 `cash_out.lua` 本地补丁（BalatroBot Issue #231，`ROUND_EVAL` 结算抢跑）：** 已修改已安装的 `%AppData%\Balatro\Mods\balatrobot\src\lua\endpoints\cash_out.lua`。门控在 `G.STATE ~= G.STATES.ROUND_EVAL` 时返回 `true` 退出事件；处于 `ROUND_EVAL` 时等待 `G.round_eval`、`G.GAME.current_round` 均存在且 `G.GAME.current_round.dollars ~= nil` 后，才调用 `G.FUNCS.cash_out({ config = {} })`，并保留 `cash_out_started` 防重入。没有采用 `get_UIE_by_ID("cash_out_button")`：提现按钮通过 `major = G.round_eval` 对齐，不是 `G.round_eval` 的子节点，该查找会一直返回 `nil`；改用 `dollars ~= nil` 就绪标记后，实机连发 `play` → `cash_out` 等待约 2.6 秒返回，奖励/出牌费/利息全额到账（`$10` → `$17`）。已安装文件 SHA-256：`782265384129259A50FA3A78AD0B6D92E935423D1C30ACC054005694609D0FD7`；原件备份：`C:\Users\Administrator\AppData\Roaming\Balatro\balatrobot-local-patches\cash_out.lua.before-round-eval-gate`（SHA-256 `63951E6CA25425EE3C88BE254604E32A01831D14FF522DD6C4DCAEEEB02A0CAE`）；另留 `C:\Users\Administrator\AppData\Roaming\Balatro\balatrobot-local-patches\cash_out.lua.round-eval-gate-attempt1`（SHA-256 `F28C6C5B14131C2C614C741B493A50439331BD5693B7123318402AF436FA8580`）供审计。将来升级 BalatroBot Mod 会覆盖 `start.lua` 与 `cash_out.lua`，升级后需重新应用这两项本地补丁。
- **实时思考日志与悬浮窗是旁路辅助，不是对局状态：** `live_thoughts.jsonl` 由 `thought_log.append_thought()` 追加；目录不存在会尝试创建，写入失败只写 stderr、不会阻断游戏动作。`BALATRO_THOUGHT_LOG_PATH` 为相对路径时始终相对项目根目录。自动拉起只发生在 `balatro_mcp._fetch_state()` 成功解析 `gamestate` 之后（即首次实际调用 `get_state` 或任一会读取状态的游戏工具时），仅仅启动 `balatro_mcp.main()` 不会触发；单元测试固定 `BALATRO_AUTO_OVERLAY=0` 并把日志路径隔离到 `tmp_path`。手动启动的悬浮窗与本 MCP 进程必须看到同一环境变量/文件；`thought_overlay.py` 需要标准库 `tkinter` 和图形桌面，无桌面环境仍可运行 MCP 与写日志，但悬浮窗无法显示。悬浮窗的 `清空` 只清屏、不删除文件；`×` 关闭后当前 MCP 进程不会自动重开。
- `MockRPC` 覆盖常用流程与上述测试场景，但不实现全部 Balatro 规则、全部卡牌或所有异常状态组合；真实游戏请以 BalatroBot API 返回的 `gamestate` 为准。
- 写操作发生超时/断连时，游戏状态可能已改变：返回 `RPC_TIMEOUT` 或相关 RPC 错误时，先调用 `get_state` 核对，再决定是否重试下一条操作。
