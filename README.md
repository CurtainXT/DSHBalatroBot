# BalatroBot MCP Server

`balatrobot-mcp` 是一个本地 **stdio MCP Server**：把 [BalatroBot](https://github.com/coder/balatrobot) 的 JSON-RPC 2.0 HTTP API 封装成 10 个 MCP 工具，供 DSH 或其他 MCP 客户端调用。没有启动 Balatro 时，也可以打开 `MOCK_MODE`，用内置的离线状态机验证完整工具链路。

- MCP Server 本身使用 **stdio**，不监听网络端口。
- 真实模式默认连接 BalatroBot Mod 的 **`http://127.0.0.1:12346/`**；这个 HTTP 端点由 BalatroBot 提供，不由本项目的 MCP Server 提供。
- 所有 MCP 列表索引都是 **0-based**；BalatroBot RPC 同样使用 0-based。
- 7 个动作工具支持 `thought`（1–2 句中文决策理由）：日志写入项目根目录的 `live_thoughts.jsonl`，并可由 `thought_overlay.py` 实时显示与中文语音播报（默认 `edge-tts`；配置 `FISH_API_KEY` 后优先使用 Fish Audio 免费 `s3-pro-free`「蓝色大肥鱼」声线）；默认播完当前句再播最新待播句，`BALATRO_TTS_INTERRUPT=1` 可恢复新句立即打断；收起态由语音 token 驱动字幕，按 token 精准切到正在朗读的记录并同步逐字输出（`BALATRO_TYPEWRITER_MS`，默认 `65`）；待机时支持 3 / 8 / 25 秒三段式思考演出（`BALATRO_IDLE_ANIMATION`、`BALATRO_IDLE_QUIP_SECONDS`）。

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
| `models.py` | 宽松兼容 BalatroBot 返回的原始 `gamestate`（`RawGameState` 等），并投影成供决策使用的精简 `StateView`；接入 `hand_eval.py` 输出 `best_plays` 与 `deck_summary`，提供 `shop_offers()` 统一商店候选列表与索引，并结合 `joker_data.py` 输出小丑稀有度与经过升级的 `alerts` 战术提醒。 |
| `hand_eval.py` | 本地扑克牌型识别与保守估分模块：识别全部标准牌型及 Wild / Stone / Debuff 兼容规则，按 1 级底分、计分牌增强与版本、红蜡封重触发、留手 Steel 和已持有小丑的静态分类估算分数；`best_plays()` 输出最多 4 个候选，`build_deck_summary()` 从剩余牌堆明细生成紧凑透视。 |
| `joker_data.py` | 从本机 `Balatro.exe` 内嵌 `game.lua` 的 `P_CENTERS` 只读解析得到的 150 张小丑静态稀有度字典 `JOKER_RARITIES`（Common / Uncommon / Rare / Legendary），以及 `XMULT_JOKERS`、`PLUS_MULT_JOKERS`、`POSITION_SENSITIVE_JOKERS` 轻量分类集合。 |
| `run_notes.py` | 跨局笔记持久化：默认写项目根目录的 `memory.json`；追加带 UTC 时间戳的记录，单条笔记最长 4000 字符，使用进程内锁与同目录临时文件原子替换；读到损坏文件只报错、不会覆盖。 |
| `thought_log.py` | 实时思考日志与悬浮窗自动拉起：`append_thought()` 以线程锁追加 `live_thoughts.jsonl`，写失败只写 stderr；`ensure_overlay_running()` 用命名互斥量判重，优先同目录 `pythonw.exe` 以无窗口后台方式拉起悬浮窗，每个 MCP 进程最多尝试一次。 |
| `thought_overlay.py` | 基于 **PySide6 (Qt6)** 的只读透明漫画思考气泡：每像素 Alpha、抗锯齿 QPainter 绘制、微软雅黑与平滑缩放挂件，默认置顶、屏幕右下方（底边距底部 72px），250ms 增量轮询思考日志。默认收起只显示最新一句；悬停控制条或双击气泡可「展开 / 收起」最近 50 条可平滑滚轮滚动的历史，展开时底边锚定、按所在屏幕可用区域向上扩展。可拖到虚拟桌面任意屏幕（负坐标/右侧副屏均可）、自动吸附并记忆位置、右下角可缩放宽度；默认加载本地小鲸鱼立绘 `assets/whale_mascot.png`（可替换或隐藏），支持单击隐藏/唤回、双击展开、右键菜单与滚轮互动；同名互斥量保证单实例。 |
| `thought_tts.py` | 免费轻量中文语音播报：无 Key 时用 `edge-tts`；有 `FISH_API_KEY` 时优先用 Fish Audio 免费模型 `s3-pro-free`，失败/超时/429 时本次自动回退 `edge-tts`。单专属守护线程合成，Windows 用标准库 `ctypes` 调 WinMM MCI 播放临时 MP3，不依赖 ffmpeg/pygame；`speak(text, token=...)` 用 token 串联开播/结束回调，结束原因区分 `completed` / `error` / `superseded` / `stopped`；默认播完当前句再播最新待播句（旧待播仍只保留最新 1 条，已出队合成中的句子不会被丢弃），`BALATRO_TTS_INTERRUPT=1` 时新句立即打断，静音/关闭始终立即打断。 |
| `tests/` | `pytest` 自动化测试（模型、笔记、RPC 客户端、MCP 工具、stdio 冒烟、实时思考日志、悬浮窗与 TTS 语音）。 |
| `pyproject.toml` | 项目元数据、依赖和 pytest 配置。 |

服务的工具名固定为：`get_state`、`select_blind`、`play_cards`、`discard_cards`、`reorder_jokers`、`reorder_hand`、`shop_action`、`save_run_note`、`read_run_notes`、`start_run`。

## 2. 前置环境检查

### 2.1 Python 与项目依赖

要求 **Python >= 3.10**（本项目在 Windows、Python 3.10.6 下验证）。在项目根目录执行：

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

运行依赖：`edge-tts==7.4.2`、`fastmcp==4.1.8`、`httpx==0.29.0`、`pydantic==2.14.4`、`PySide6==6.12.1`；测试依赖：`pytest==9.2.0`。如果已有 `.venv`，只需执行第二行安装/更新本项目及依赖。语音播报不需要安装 `ffmpeg`、`pygame` 等重型音频库。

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

本项目读取下表中的 **25 个可配置环境变量**；不会自动加载 `.env` 文件。请在 Shell 或 MCP 客户端的 `env` 中显式设置。

| 环境变量 | 默认值 | 用途与取值 |
| --- | --- | --- |
| `MOCK_MODE` | 未设置（关闭） | 开启 Mock 后端。去掉首尾空白并转小写后为 `1`、`true`、`yes`、`on` 时启用，其余值/未设置均关闭。开启时 `create_rpc()` 返回 `MockRPC(seed=0)`，不访问 HTTP。 |
| `BALATROBOT_URL` | `http://127.0.0.1:12346` | BalatroBot JSON-RPC 服务根地址，必须以 `http://` 或 `https://` 开头；客户端会去掉末尾 `/` 后再访问 `/`。非默认端口时修改这里。 |
| `BALATROBOT_TIMEOUT` | `30.0` | 单次 HTTP 请求超时（秒）。意外值、非数字或 `<= 0` 回退到 `30.0`。 |
| `BALATROBOT_RETRIES` | `2` | 只读方法（`health`、`gamestate`、`rpc.discover`）的额外重试次数。意外值或负数回退到默认值 `2`。 |
| `BALATRO_MEMORY_PATH` | `<项目根目录>\memory.json` | 笔记文件路径。相对路径相对项目根目录（不是当前工作目录）；支持 `~`；空字符串回退默认路径。 |
| `BALATRO_THOUGHT_LOG_PATH` | `<项目根目录>\live_thoughts.jsonl` | 实时思考 JSONL 路径。相对路径相对项目根目录；空字符串或未设置回退默认路径。MCP Server 与手动启动的悬浮窗必须指向同一文件。 |
| `BALATRO_AUTO_OVERLAY` | 开启（Mock 模式除外） | 自动拉起悬浮窗开关。值为 `0`、`false` 或 `off`（忽略首尾空白与大小写）时关闭；`MOCK_MODE` 开启时默认不拉起，只有显式值为 `1` 才会覆盖。`pytest` 进程因 `PYTEST_CURRENT_TEST` 存在而自动跳过。 |
| `BALATRO_IDLE_ANIMATION` | 开启（`1`） | 悬浮窗三段式待机演出总开关。去除首尾空白并转小写后为 `0`、`false` 或 `off` 时完全关闭（不启动待机计时、呼吸/思考点动画、垫场碎碎念和长等待提示）；其余值（含未设置/空字符串）开启。 |
| `BALATRO_IDLE_QUIP_SECONDS` | `8.0` | 进入垫场碎碎念的待机秒数阈值（非负有限数）。`0` 时只保留呼吸/思考动画与 25 秒长等待提示，不替换正文；负数、非数字、`nan`、`inf` 记 stderr 并回退 `8.0`；空值或未设置使用 `8.0`。 |
| `BALATRO_MASCOT_PATH` | `<项目根目录>\assets\whale_mascot.png` | 挂件 PNG 路径；相对路径相对项目根目录，支持 `~`。手动启动的 `--mascot 路径` 优先于此变量。默认使用仓库内本地小鲸鱼素材；路径不存在时静默回退纯气泡，不留空白占位。 |
| `BALATRO_MASCOT_SIZE` | `112` | 挂件目标高度（像素）；`0` 隐藏挂件并回退纯气泡。正数小于 64 按 64、大于 220 按 220 钳制；负数或非整数记 stderr 并回退 `112`；空值或未设置使用默认值。 |
| `BALATRO_TTS_ENABLED` | 开启（`1`） | 悬浮窗语音播报开关。去除首尾空白并转小写后为 `0`、`false` 或 `off` 时静音；未设置或为空字符串时开启。 |
| `BALATRO_TTS_INTERRUPT` | 关闭（`False`） | 仅当去除首尾空白并转小写后为 `1`、`true`、`yes` 或 `on` 时开启旧行为：新 thought 到达时立即打断正在播放的当前句并播最新句；未设置、空值或其他值均为关闭。关闭时当前句自然播完，期间多条新 thought 只保留最新 1 条待播。静音与关闭窗口不受该变量影响，始终立即停止。 |
| `BALATRO_TTS_VOLUME` | `80` | 语音播报音量，整数 `0–100`。超出范围自动钳制到 `0..100`；非整数记 stderr 并回退默认值 `80`，空值或未设置直接使用默认值 `80`。悬浮窗运行中可用控制条 `音-` / `音+` 或语音区域滚轮实时调节（`±10`）；调节只改音量数值，不解除手动静音。 |
| `BALATRO_TYPEWRITER_MS` | `65` | 收起态逐字输出基础间隔（毫秒）；仅在语音开启且收到开播回调时生效。`0` 关闭打字机、直接显示全文；非整数字符串或负数记 stderr 并回退默认值 `65`；空值或未设置使用默认值。`duration_ms` 有效时实际间隔按本句音频时长自适应（见第 4.2 节），无法取得时使用本值。静音（语音关闭）、等待兜底或合成失败时直接显示全文，不启动打字。 |
| `FISH_API_KEY` | 空（未配置） | Fish Audio API Key。非空时优先走 Fish Audio 免费模型；超时、限流（429）或报错时本次自动静默回退 `edge-tts`。不配置则直接使用 `edge-tts`。 |
| `FISH_AUDIO_MODEL` | `s3-pro-free` | Fish Audio 模型，默认严格为免费模型 `s3-pro-free`，不会自动回落到付费模型。 |
| `FISH_AUDIO_VOICE_ID` | `fe50cdf3040449298470d58ff0991e1d` | Fish Audio 参考声线 ID（「蓝色大肥鱼」）；备用声线：`4414d91f86844e57ba5e511ccb78fa6d`。 |
| `FISH_AUDIO_SPEED` | `1.15` | Fish Audio 语速（正数，放在请求体 `prosody.speed`）。非数字或 `<= 0` 时记 stderr 并回退默认值。 |
| `FISH_AUDIO_TIMEOUT` | `6.0` | Fish Audio 请求超时（秒，正数）。非数字或 `<= 0` 时回退默认值；超时会触发本次 `edge-tts` 回退。 |
| `BALATRO_EDGE_VOICE` | `zh-CN-XiaoyiNeural` | `edge-tts` 音色，默认偏活泼少女解说感。 |
| `BALATRO_EDGE_RATE` | `+15%` | `edge-tts` 语速。 |
| `BALATRO_EDGE_PITCH` | `+10Hz` | `edge-tts` 音调。 |
| `BALATRO_EDGE_BYPASS_PROXY` | `1`（开启） | 是否仅在 `edge-tts` 合成期间临时绕过系统代理、直连 `speech.platform.bing.com`。去空白转小写后为 `0`、`false` 或 `off` 时关闭；未设置或为空字符串时开启。不会关闭全局代理或修改注册表，合成结束（含异常）后恢复原 `NO_PROXY` / `no_proxy`。 |
| `BALATRO_EDGE_TIMEOUT` | `8.0` | 单次 `edge-tts` 合成超时（秒，正数，按 `asyncio.wait_for` 执行）。非数字、零或负数记 stderr 并回退默认值 `8.0`；空值或未设置直接使用默认值。超时会抛出并记录合成错误、清理临时文件，不会卡住语音线程，后续句子仍会继续处理。 |

补充：`BALATRO_TTS_VOLUME`、`BALATRO_TTS_INTERRUPT`、`FISH_API_KEY`、`FISH_AUDIO_*` 与 `BALATRO_EDGE_*` 仅由 `thought_tts.py` 读取，`BALATRO_TYPEWRITER_MS`、`BALATRO_IDLE_ANIMATION`、`BALATRO_IDLE_QUIP_SECONDS`、`BALATRO_MASCOT_PATH`、`BALATRO_MASCOT_SIZE` 仅由 `thought_overlay.py` 读取；文本值为空字符串时回退默认值。写操作的重试数固定默认为 `1`，且只对“连接尚未建立”的错误重试，不会在写请求可能已送达后盲目重放；`retry_backoff=0.25` 秒是 `BalatroRPC` 的构造参数，不是环境变量。`BALATROBOT_RETRIES` 不控制写重试次数。`PYTEST_CURRENT_TEST` 是 `pytest` 自动写入的环境标志，本项目只读取它以跳过自动拉起悬浮窗，不是可配置项。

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

当前基线为 **307 个测试全部通过**：`tests/test_hand_eval.py`（33）、`tests/test_models.py`（28）、`tests/test_jokers.py`（33）、`tests/test_run_notes.py`（12）、`tests/test_rpc_client.py`（21）、`tests/test_thought_log.py`（51）、`tests/test_thought_tts.py`（28）、`tests/test_mcp_tools.py`（101）。测试用 `tmp_path` 隔离 `BALATRO_MEMORY_PATH` 与 `BALATRO_THOUGHT_LOG_PATH`；`test_mcp_tools.py` 还通过 `BALATRO_AUTO_OVERLAY=0` 防止测试触发真实悬浮窗；`test_thought_log.py` 与 `test_thought_tts.py` 通过 `BALATRO_TTS_ENABLED=0` 禁用真实语音，并以替身 mock 掉 `edge_tts`、`httpx` 和 `winmm`，不会联网或真实发声。逐字输出使用 fake TTS 回调与 Qt 离屏事件循环验证，不真实发声；待机演出由虚拟时钟直接推进 `_idle_tick` 验证，不等待真实 3/8/25 秒。悬浮窗测试在 `tests/conftest.py` 中设置 `QT_QPA_PLATFORM=offscreen` 并共享一个 `QApplication`，所有 Qt 用例在离屏后端运行、不访问真实显示桌面；鲸鱼挂件用例使用临时目录中的素材/位置状态文件（`state_path`），不读写真实用户状态。若根目录已有真实对局的 `memory.json`，测试会断言其前后字节不变，不会新建、修改或删除该文件；stdio 子进程测试也断言根目录 `live_thoughts.jsonl` 前后字节不变。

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

- **透明漫画气泡外观（PySide6 / Qt6）**：窗口使用 `Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool` 与 `Qt.WA_TranslucentBackground` 实现每像素 Alpha，QPainter 开启抗锯齿/平滑缩放绘制：默认宽 420px，四周约 14px 透明外边距，主气泡为纯白 `#FFFFFF`、约 28px 大圆角、深蓝 `#24346B` 3px 描边，带淡蓝灰柔和投影；右下角两颗一大一小独立椭圆思考泡泡同样是白底、深蓝描边与柔和投影，不被主气泡裁切。字体为 Microsoft YaHei UI 11pt（`A-` / `A+` 可在 9–18pt 间调整，正文约 1.45 倍行高）。默认置顶且**不启用全局半透明**（不透明度 1.0；点 `透明` 依次循环 0.92 / 0.80 / 1.0）。小鲸鱼挂件的替换与互动见下方说明。
- **小鲸鱼挂件与互动**：默认加载随仓库分发的本地透明立绘 `assets/whale_mascot.png`（蓝发小女仆）；也可手动启动时加 `--mascot 路径`，或设置 `BALATRO_MASCOT_PATH` 指向新 PNG。`BALATRO_MASCOT_SIZE` 默认 112px（范围 64–220）；设为 `0` 或图片缺失/损坏时优雅回退纯气泡。挂件默认位于气泡右下方、露出气泡下沿，不遮挡正文；窗口中心位于当前屏幕左半区时，立绘会以 **QPainter 镜像**（水平翻转）贴到气泡左侧，位置与左右镜像随拖动/屏幕切换实时更新。气泡、尾巴、挂件均保持透明背景，挂件按原图比例平滑缩放，底边与气泡下沿对齐。将窗口拖到屏幕左右/顶部/底部附近（约 24px 内）会自动吸附屏幕边缘，并把 `x` 与 `anchor_bottom` 写入用户本地状态文件（Windows `%LOCALAPPDATA%\BalatroBot\thought_overlay_state.json`，无则 `%APPDATA%`，再退回 `~/.local/share/BalatroBot/thought_overlay_state.json`），下次启动恢复位置并经过虚拟桌面可见性校正，避免完全移出屏幕。
  **互动**：鼠标单击小鲸鱼可隐藏气泡（只留小鲸鱼；`_records`/日志不变），再单击恢复气泡；双击小鲸鱼在气泡可见时切换展开历史、气泡隐藏时恢复气泡并展开；右键小鲸鱼或气泡弹出原生右键菜单（开启/静音语音、同步模式 A/B、展开/收起历史、显示/隐藏气泡、关闭悬浮窗）；按住小鲸鱼拖动超过 5px 才视为拖动（4px 内松开仍算点击，避免误触）；滚轮悬停小鲸鱼时向上/向下每次放大/缩小 8px（钳制 64–220px，底边锚点不变）；滚轮位于控制条语音区域时调音量，展开历史时滚动列表。待机时小鲸鱼会轻呼吸浮动并轻微歪头；语音开播瞬间做一次约 5px 的开心小跳。挂件在展开历史时仍显示在角落；隐藏气泡、展开历史或调整大小时历史真实记录与日志都不受影响。
- **默认收起态**：只渲染当前语音驱动的记录（空闲时为最新 1 条思路），高度随这一句的行数在约 120–220px 内自适应；顶部彩色圆角胶囊按动作着色（出牌绿、弃牌橙、商店金、重排紫、选盲/开局浅蓝，白字），旁边 `A4·R9 · 19:21:04` 为底注/回合与本地时间，随后是思考正文。内存中始终只保留最近 50 条记录；语音开启且上一条仍在合成/播报时，收起态气泡保持正在展示的那一条（不会瞬间跳到最新句），直到新句的 `on_playback_start` 按 token 切过来或合成失败才兜底刷新（详见下文）；无语音时静音直接显示最新全文。
- **向上展开 / 收起与多屏**：悬停显示顶部控制条，按钮中的 `展开` / `收起` 切换两种模式；**双击气泡内容区**也可快速切换（控制条与缩放手柄区域会拦下双击，不会重复触发）。展开时底边 `y + height` 保持不变，窗口向上扩展到约 340px 高；扩展高度通过 `QGuiApplication.screenAt(底边中心/窗口中心)` 找到窗口当前所在屏幕的 `availableGeometry()`，顶边不超过当前屏幕可用区域顶部（靠近任务栏/屏幕顶端时自动减小高度），负坐标和右侧/左侧扩展副屏都按虚拟桌面全局坐标处理，不会钳回主屏。展开态显示最近 50 条按时间排序的记录（彩色动作标签，平滑滚轮滚动、无系统滚动条），进入或收到新消息时自动滚到最新一条；点 `收起` 后底边仍保持不动，窗口向下收紧回最新单句。
- **控制条与其他操作**：控制条按钮依次为 `置顶`（切换置顶）、`透明`（循环透明度）、`展开` / `收起`、`语音`（一键开启 / 静音）、`音-` / `音+`（音量每次 `-10%` / `+10%`）、`A-` / `A+`、`清空`、`×`（关闭悬浮窗，不停止 MCP）；平时完全隐藏，鼠标移入气泡时右上角浮现半透明圆角浅蓝工具条，移出约 350ms 后隐藏。语音按钮开启时显示当前音量（如 `语音80%`），静音时固定显示 `静音`；鼠标悬停在语音按钮或 `音-` / `音+` 区域时，滚轮向上 / 向下可直接 `+10` / `-10` 调音量，且不会误触发历史列表滚动。调节音量（包括在静音状态下调大）只改变数值，**不覆盖手动设置的静音状态**。按住气泡内容任意处可拖动窗口到虚拟桌面任意位置（负坐标/右侧副屏均可；仅保证至少 64×48px 留在虚拟桌面内防止彻底丢失）；右下角隐藏手柄可拖动缩放宽度并自动重排正文和尾巴。收起态点 `清空` 会清空当前显示与内存里的最近 50 条历史缓存，回到等待第一句思路的提示；**不会删除 `live_thoughts.jsonl` 文件**，之后的新记录仍会继续显示（旧行不会重放）。
- **中文语音播报（默认 `edge-tts`）**：`thought_overlay.py` 启动时创建 `thought_tts.ThoughtTTS`，只对启动之后新追加的 `thought` 自动播报；启动前已有的 `live_thoughts.jsonl` 只渲染文字，绝不回放历史。只朗读 `thought` 正文（剔除时间戳/Ante/Round 前缀和换行）。开箱默认使用 `edge-tts`：音色 `zh-CN-XiaoyiNeural`、语速 `+15%`、音调 `+10Hz`，无需任何 API Key。默认开启 `BALATRO_EDGE_BYPASS_PROXY=1`：`synthesize_edge()` 只在本次合成期间把 `speech.platform.bing.com` 临时加入 `NO_PROXY`，合成结束（包括异常）后恢复原有 `NO_PROXY` / `no_proxy`，不会关闭全局代理或修改注册表；设为 `0` / `false` / `off` 则恢复走系统代理。本机实测系统代理下首包约需 6–9 秒，旁路后 38 字句子约 1.0–1.6 秒（实际延迟视网络而定）。单次 `edge-tts` 合成默认有 8.0 秒显式超时保护（`BALATRO_EDGE_TIMEOUT`），超时只记 stderr 并清理本次临时文件，不会让语音线程一直挂起。所有合成与播放都在名为 `balatro-thought-tts` 的专属守护线程中完成；Windows 通过标准库 `ctypes` 调用 WinMM MCI 播放临时 MP3，并在播完或打断后清理临时文件，不安装 `ffmpeg` / `pygame`。音量默认为 `80`（环境变量 `BALATRO_TTS_VOLUME`，范围 `0–100`），按 `×10` 映射到 MCI 的 `0–1000`：`open` 成功后、`play` 前先发送一次 `setaudio balatro_tts volume to <音量×10>`，播放中每 20ms 轮询时若发现音量改变，会在同一语音线程内立即补发 `setaudio` 指令，实现播报途中实时调整；`setaudio` 失败只记 stderr，不会阻断播放。
- **逐字打字机与语音 token 同步（语音驱动字幕）**：环境变量 `BALATRO_TYPEWRITER_MS`（默认 `65` 毫秒，`0` 关闭）控制收起态逐字显示。每条新日志在绑定 token（单调递增序号，按最近 50 条滚动清理）后调用 `ThoughtTTS.speak(thought, token=token)`；`on_playback_start(token, text, duration_ms)` 与 `on_playback_done(token, reason)` 经 Qt 信号排队到主线程，由 token 反查完整 `record`。收起态语音开启时：① 空闲/空气泡收到新句，先以完整句锁定高度并显示 `……`，启动 `TYPEWRITER_FALLBACK_MS = 2000` 毫秒兜底定时器，同时送去合成；② 正在展示某句时收到更新记录，只追加进历史与更新语音待播槽，绝不覆盖正在展示的气泡标题/胶囊/正文；③ 收到 `on_playback_start` 后，气泡才切换为该 token 对应记录的胶囊、元信息与正文，并按 `clamp(duration_ms / max(1, len(text)) * 0.92, 30, 140)` 毫秒作为逐字基础间隔；`duration_ms` 为空或无效时使用 `BALATRO_TYPEWRITER_MS`，该值为 `0` 或展开时直接显示全文；④ `on_playback_done` 的 `completed` 让气泡停在刚念完的完整句上，`error` 且已无待播/在播音频时立刻显示最新一条完整记录（包括从 `……` 等待态兜底），`superseded` 只移除对应旧 token。空闲等待超过 2 秒无开播回调时也会直接揭示最新全文，不阻塞文字显示。静音时立即刷新到最新记录全文且不再调用 TTS；点击静音打断正在播的句子时同样立即追平最新一条。展开历史始终实时渲染全部最近记录（不延迟），切换回收起态时优先保留仍在映射中的当前活跃语音记录，否则显示最新全文；清空、展开/收起、关闭窗口会取消当前打字与兜底定时器。显示过中文/英文停顿标点 `，。！？；、…,.!?;` 后，下一字延迟为 `min(基础间隔 × 2.2, 260ms)`。启动时已有历史不朗读也不播放打字动画。`ThoughtTTS` 在 MCI `open` 成功后、`play` 前查询 `status balatro_tts length` 得到毫秒时长，在 `play` 成功瞬间回调；回调异常只记 stderr，不阻断播放。
- **三段式待机思考演出**：仅在「已收到至少 1 条真实记录 + 收起态 + 无正在进行的打字机 + 语音空闲（未合成/播报/非忙碌）」时计时，以约 100ms 的低开销刷新驱动；新 `thought` 到达、开始语音播报、点击 `清空` 或关闭窗口都会立刻归零待机状态，展开历史时暂停并在收起后按已累计时间继续（不丢计时）。`3s` 起进入阶段一：两颗思考小圆点按约 2.4 秒周期柔和呼吸，元信息右侧循环显示 `· 思考中.` / `··` / `···`（0.4 秒/步），加载了 `mascot.png` 时挂件以约 2px、2.8 秒周期轻微上下浮动；`8s` 起进入阶段二：按上一条真实记录动作选用本地台词池（`play_cards`/`discard_cards`、`shop_action`、其余动作为一组），约每 9 秒轮换、避免连续重复，气泡胶囊临时改为靛蓝色 `思考`，正文显示垫场碎碎念——这些台词只在展示层生成，**绝不追加进 `_records`、内存历史或 `live_thoughts.jsonl`**；`25s` 起进入阶段三：元信息区显示 `长思考 / 压缩中 · 已等待 XXs`（实时递增）。展开历史始终只显示真实记录。`BALATRO_IDLE_QUIP_SECONDS=0` 只关闭垫场换字（仍保留阶段一动画与阶段三长等待提示）；`BALATRO_IDLE_ANIMATION=0` 完全关闭待机计时与全部三段演出。语音播放/合成/等待开播期间不会误触发待机演出。
- **Fish Audio 免费「蓝色大肥鱼」声线（可选）**：免费申请并在启动悬浮窗的 Shell 中设置 `FISH_API_KEY` 即优先使用 Fish Audio 的 `$0` 免费模型 `s3-pro-free`：`POST https://api.fish.audio/v1/tts`，`Authorization: Bearer <FISH_API_KEY>`、`Content-Type: application/json`、请求头 `model: s3-pro-free`；请求体 `{"text": ..., "reference_id": "fe50cdf3040449298470d58ff0991e1d", "format": "mp3", "latency": "low", "prosody": {"speed": 1.15}}`。默认声线 ID 是「蓝色大肥鱼」；可用 `FISH_AUDIO_VOICE_ID=4414d91f86844e57ba5e511ccb78fa6d` 切换备用声线，用 `FISH_AUDIO_SPEED` / `FISH_AUDIO_TIMEOUT` 调整语速（默认 1.15）和请求超时（默认 6.0 秒）。即使配置了 Key，模型默认也严格是 `s3-pro-free`，不会自动切换到付费模型；若 Fish 请求超时、返回 429 或报错，本次只在 stderr 记录并自动静默回退到 `edge-tts`。`FISH_API_KEY` 未设置或为空时直接走 `edge-tts`。完整变量表见第 3 节。
- **防积压 / token 生命周期 / 播报策略 / 静音 / 关闭**：语音待播槽只保留最新 1 条文本；`ThoughtTTS.speak(text, token)` 递增 `_request_seq`，而静音/关闭递增 `_stop_seq`。默认非打断模式：一旦某句已出队开始合成，只要未被静音/关闭（`_is_active(stop_seq)`）就照常合成并播放，期间更新 `thought` 不会作废当前进度；当前句播完后立刻播放最后一条待播。`BALATRO_TTS_INTERRUPT=1`（`true` / `yes` / `on`）启用立即打断：新句到达会停止当前播放，合成中但尚未开声的旧句也会因 `_request_seq` 过期被丢弃。每条 token 的结束原因：`completed`（自然播完）、`error`（合成失败/超时，包括 `BALATRO_EDGE_TIMEOUT` 默认 8.0 秒超时）、`superseded`（未播放前被更新请求取代）、`stopped`（静音或关闭）。`edge-tts` 单次合成由 `BALATRO_EDGE_TIMEOUT` 保护；超时只记 stderr、清理临时文件并发出 `error`。`thought` 正文为空或 `BALATRO_TTS_ENABLED` 为 `0` / `false` / `off` 时不发请求。点击静音或关闭会立即作废当前与待播 token、停止 MCI、清理临时文件；静音时气泡立刻追平 `records[-1]`，之后新记录也直接全文显示。任何网络或播放异常只写 stderr，不影响气泡文字显示，也不会改变游戏状态或返回给 MCP 的内容。

## 5. 10 个 MCP 工具速查

### 5.1 通用约定与返回格式

- `indices`、`order`、`target_index`、`card_indices` 中的元素都是整数（不能是字符串或浮点数），全部 **0-based**，直接对应当前返回列表中的位置；不需要加 1。
- 除 `start_run` 的参数会在读取状态前先校验外，每次写操作先读取最新 `gamestate` 并在本地校验；成功时返回新 `state`。购买、出售或使用后列表会变化，下一次操作应以最新 `get_state`/上次返回的 `state` 为准。
- **`thought` 思考参数（7 个动作工具）**：`select_blind`、`play_cards`、`discard_cards`、`reorder_jokers`、`reorder_hand`、`shop_action`、`start_run` 的签名末尾都有 `thought: str = ""`，schema 描述为“请每次必传：1-2句自然口语中文（20-45字），像玩家边打牌边跟朋友吐槽/解说；严禁出现 D_Q/S_T/C_A/j_xxx 等牌面代码、英文小丑名、加号连写公式或精确零头算账，直接说‘几张杂牌/红桃同花/凑齐了大概四千分’。”。成就 Agent 每次调用这 7 个工具都必须传，且要说人话、适合直接朗读（详见 `ACHIEVEMENT_PROMPT.md` 第零条第 7 点）；为向后兼容，schema 层默认空字符串，空值或纯空白不写日志。写入发生在本地参数/阶段校验通过之后、发送写 RPC 之前；被拦截的调用不会留下日志。记录字段为 `ts`（本地 `HH:MM:SS`）、`ante`、`round`、`action`、`thought`；`shop_action` 的 `action` 细分为 `shop:buy` / `shop:sell` / `shop:use` / `shop:reroll` / `shop:next_round`。`thought` 不会发给 BalatroBot，也不影响返回信封；日志写入失败只向 stderr 打印提示，动作仍继续。`get_state`、`save_run_note`、`read_run_notes` 没有 `thought` 参数。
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
| `deck_summary` | 仅当 `state` 为 `SELECTING_HAND` / `SHOP` / `SMODS_BOOSTER_OPENED` 且 `raw.cards` 返回牌堆明细时输出：`suits`（`S`/`H`/`C`/`D` 剩余张数）、`wild`、`aces`、`faces`（J/Q/K 总数）、`rank_counts`（数量最多的前 3 个点数）及仅在非零时出现的 `special`（如 `glass`、`steel`、`red_seal`）。`raw.cards.cards` 为空/缺失时优雅省略，`deck_size` 仍按 `raw.cards.count` 输出。 |
| `best_plays` | 仅 `SELECTING_HAND` 输出，最多 4 个精简候选：`{"indices":[...], "hand":"Flush", "est":1420, "clears":true}`，必要时附极短 `note`（如使用玻璃牌，或 The Psychic 下不足 5 张时 `est: 0`）。`est` 是保守估算分，不是精确承诺；排序优先能一击过关且消耗玻璃/高价值牌更少，其次按估算分降序并按牌型去重。 |
| `current_blind`、`blind_target` | 当前/正在选择的盲注（`small` / `big` / `boss`）及其目标分；`ROUND_EVAL` 时指向刚击败的盲注。 |
| `current_score`、`hands_left`、`discards_left`、`reroll_cost` | 当前盲注已得分、剩余出牌/弃牌次数、当前重掷费用。 |
| `joker_limit`、`consumable_limit` | 小丑牌与消耗牌的槽位上限，用来判断还能否购买。 |
| `hand`、`jokers`、`consumables`、`pack` | 当前手牌、持有的小丑牌/消耗牌、开包阶段的选项。每项的 `i` 是其对应列表的 0-based 索引；`pack` 仅在 `SMODS_BOOSTER_OPENED` 非空。 |
| `shop` | 统一商店候选列表：**卡牌 → 优惠券 → 卡包**，每项带 `kind`（`card` / `voucher` / `pack`）、`price`、`key`、名称等；只用于 `buy` 的 `target_index`。 |
| `blinds` | 始终包含 `small` / `big` / `boss` 三个键；每项有 `name`、`status`、`score`、`effect`、`tag_name`、`tag_effect`。Boss 的名称与效果描述在这里。 |
| `hand_levels` | 已升级牌型（等级 > 1）的等级；未列出的牌型为 1 级。 |
| `alerts` | 可选的单行提醒列表；没有提醒时省略。保留小丑站位（`+Mult` 在左、`×Mult` 在右；Blueprint 别放最右；Ceremonial Dagger 右侧不留小丑）、持有或商店出现棒球卡时的当前罕见小丑数量、进入 Boss 盲注前的名称与效果、SHOP 且 `money > 45` 的资金提醒。新增：`SELECTING_HAND` 遇 Boss 时把当前 Boss 硬限制置顶（如 The Psychic 必须出 5 张、The Eye 不能重复牌型、The Needle 只剩 1 手、花色/人头牌削弱等；`BLIND_SELECT` 才保留旧的 Boss 预告）；`SHOP` 且 `ante_num <= 6`、`money < 25` 的满额利息纪律提醒；`SHOP` 且 `ante_num >= 4` 且没有已知 `×Mult` 小丑时的乘区短板预警；持有 Hanging Chad / Photograph 等首张重触发小丑且手牌有玻璃牌、版本牌或红蜡封/人头牌时提示用 `reorder_hand`。行动前优先处理。 |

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
- **实时思考日志与悬浮窗是旁路辅助，不是对局状态：** `live_thoughts.jsonl` 由 `thought_log.append_thought()` 追加；目录不存在会尝试创建，写入失败只写 stderr、不会阻断游戏动作。`BALATRO_THOUGHT_LOG_PATH` 为相对路径时始终相对项目根目录。自动拉起只发生在 `balatro_mcp._fetch_state()` 成功解析 `gamestate` 之后（即首次实际调用 `get_state` 或任一会读取状态的游戏工具时），仅仅启动 `balatro_mcp.main()` 不会触发；单元测试固定 `BALATRO_AUTO_OVERLAY=0` 并把日志路径隔离到 `tmp_path`。手动启动的悬浮窗与本 MCP 进程必须看到同一环境变量/文件；`thought_overlay.py` 基于 `PySide6`（Qt6）与图形桌面，支持 Windows 虚拟桌面的负坐标/右侧扩展副屏；无桌面环境仍可运行 MCP 与写日志，但悬浮窗无法显示。单元测试经 `QT_QPA_PLATFORM=offscreen` 运行，不访问真实桌面；默认 `mascot.png` 不存在时不报错。悬浮窗的 `清空` 会清空当前显示与内存中的最近 50 条缓存并回到等待提示，但不会删除 `live_thoughts.jsonl`；`×` 关闭后当前 MCP 进程不会自动重开。
- **语音播报是尽力而为的辅助功能：** `edge-tts` 默认需要联网合成，配置 Fish 后仍可能需要应对限流或网络波动，失败时会在 stderr 留下提示并回退（Fish → edge）或跳过本句；它不会阻塞或影响悬浮窗更新。连续快速产生多条 thought 时待播槽只保留最新一条，较早尚未开播的待播文本会被有意丢弃；默认当前句仍会播完，字幕由 token 绑定停留在正在朗读的那一条。启动时已有日志不回放，因此若在悬浮窗启动之前断线重连，只能重播启动后的新记录。WinMM MCI 播放依赖 Windows；非 Windows 或音频设备不可用时文字显示仍正常，只是听不到语音。单元测试全部 mock 网络、`edge_tts` 与 `winmm`，不会真正联网或发声。
- `MockRPC` 覆盖常用流程与上述测试场景，但不实现全部 Balatro 规则、全部卡牌或所有异常状态组合；真实游戏请以 BalatroBot API 返回的 `gamestate` 为准。
- 写操作发生超时/断连时，游戏状态可能已改变：返回 `RPC_TIMEOUT` 或相关 RPC 错误时，先调用 `get_state` 核对，再决定是否重试下一条操作。
