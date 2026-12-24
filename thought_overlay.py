"""只读的 Balatro 实时中文思路挂件（PySide6 / Qt6，每像素透明）。

默认在屏幕右下角显示小鲸鱼挂件，头顶是漫画思考气泡：柔和的淡蓝灰投影、
圆角纯白主气泡、深海蓝描边和两颗指向鲸鱼头顶的思考小泡泡。默认只显示最新
一句思路；悬停出现控制条，可向上展开最近 50 条的平滑滚轮历史。窗口支持
Windows 虚拟桌面的任意副屏（包括负坐标与不同 DPI 的逻辑像素），并始终以
小鲸鱼底部为锚点向上撑开。启动时抢占 ``Local\\BalatroBotThoughtOverlay``
互斥量保证单实例；每 250ms 增量读取 thought_log 的 JSONL，不修改日志文件。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
import time
from collections import deque
from dataclasses import replace as dataclass_replace
from pathlib import Path
from typing import Any, Iterable, Mapping

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QCursor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import QApplication, QMenu, QWidget

from thought_log import (
    acquire_overlay_mutex,
    release_overlay_mutex,
    thought_log_path,
)
from thought_tts import (
    DEFAULT_TTS_VOLUME,
    MAX_TTS_VOLUME,
    MIN_TTS_VOLUME,
    ThoughtTTS,
    clean_thought,
)


BUBBLE_BG = "#ffffff"
OUTLINE = "#24346b"
TEXT_COLOR = "#24346b"
META_COLOR = "#7b89ad"
CONTROL_BG = "#edf2ff"
CONTROL_OUTLINE = "#b8c7eb"
CONTROL_FG = "#24346b"
CONTROL_ACTIVE = "#1d4ed8"
SHADOW_RGB = (66, 86, 140)

ACTION_COLORS: dict[str, str] = {
    "play": "#22c55e",      # 出牌：绿
    "discard": "#f97316",   # 弃牌：橙
    "shop": "#d97706",      # 商店：金
    "reorder": "#8b5cf6",   # 重排：紫
    "select": "#4f6ef7",    # 选盲 / 开局：亮蓝
    "other": "#64748b",
}

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_MASCOT_PATH = PROJECT_ROOT / "assets" / "whale_mascot.png"
DEFAULT_MASCOT_SIZE = 112
MIN_MASCOT_SIZE = 64
MAX_MASCOT_SIZE = 220
MASCOT_WHEEL_STEP = 8
DEFAULT_MASCOT_PATH_ENV = "BALATRO_MASCOT_PATH"
DEFAULT_MASCOT_SIZE_ENV = "BALATRO_MASCOT_SIZE"
DEFAULT_IDLE_ANIMATION_ENV = "BALATRO_IDLE_ANIMATION"
DEFAULT_IDLE_QUIP_SECONDS_ENV = "BALATRO_IDLE_QUIP_SECONDS"
DEFAULT_PLACEHOLDER = (
    "等待第一句思路…\n"
    "调用带 thought 参数的 balatro 工具后，决策理由会实时显示在这里。"
)

# 多屏与窗口可见性的最小重叠量（逻辑像素）。
MIN_VISIBLE_WIDTH = 64
MIN_VISIBLE_HEIGHT = 48
LINE_HEIGHT_FACTOR = 1.45

# 小鲸鱼挂件交互与动画（逻辑像素 / 毫秒）。
SNAP_DISTANCE_PX = 28
MASCOT_CLICK_MOVE_THRESHOLD = 5.0
MASCOT_BOUNCE_MS = 200
MASCOT_JUMP_MS = 340
MASCOT_JUMP_PX = 5.0
MASCOT_BREATH_PX = 2.0
MASCOT_TILT_DEGREES = 2.0
MASCOT_CLICK_DELAY_MS = 400
RANGE_LINE = "#e2e8f8"

DEFAULT_TYPEWRITER_MS = 65
TYPEWRITER_FALLBACK_MS = 2000
TYPEWRITER_WAIT_TEXT = "……"
TYPEWRITER_PAUSE_FACTOR = 2.2
TYPEWRITER_PAUSE_CAP_MS = 260.0
TYPEWRITER_SYNC_FACTOR = 0.92
TYPEWRITER_MIN_SYNC_MS = 30.0
TYPEWRITER_MAX_SYNC_MS = 140.0
TYPEWRITER_PUNCTUATION = frozenset("，。！？；、…,.!?;")

DEFAULT_IDLE_ANIMATION = True
DEFAULT_IDLE_QUIP_SECONDS = 8.0
IDLE_THINK_SECONDS = 3.0
IDLE_LONG_WAIT_SECONDS = 25.0
IDLE_QUIP_ROTATE_SECONDS = 9.0
IDLE_REFRESH_MS = 100
IDLE_DOTS_INTERVAL = 0.4
IDLE_MASCOT_BOB_PX = 2.0
IDLE_TAIL_PULSE_PERIOD = 2.4
IDLE_BADGE_COLOR = "#5b6ee1"
IDLE_THINK_DOTS = (".", "..", "...")
IDLE_QUIP_POOLS: dict[str, tuple[str, ...]] = {
    "play_discard": (
        "唔，让我掏出计算器算算怎么出分最高…",
        "这手牌有点讲究，我仔细瞧瞧…",
        "等我盘算一下留哪些牌更稳妥…",
        "容我想想这波怎么打最划算…",
    ),
    "shop": (
        "商店刷得有点纠结，看看买哪个最值…",
        "摸摸钱包，算算这点金币怎么花…",
        "让我看看这轮还要不要补点战力…",
    ),
    "general": (
        "先观察一下局势，想想这轮怎么开…",
        "正在规划接下来的路线，稍等一下下…",
        "脑子高速运转中，马上就好…",
    ),
}
_IDLE_FALSE_VALUES = frozenset({"0", "false", "off"})


def typewriter_ms_from_env(
    environ: Mapping[str, str] | None = None,
) -> int:
    """解析 ``BALATRO_TYPEWRITER_MS``；0 表示关闭，非法值回退默认 65。"""

    env = os.environ if environ is None else environ
    raw = env.get("BALATRO_TYPEWRITER_MS")
    if raw is None or not str(raw).strip():
        return DEFAULT_TYPEWRITER_MS
    text = str(raw).strip()
    try:
        value = int(text)
    except ValueError:
        print(
            f"[thought_overlay] BALATRO_TYPEWRITER_MS 非法值 {raw!r}，"
            f"使用默认值 {DEFAULT_TYPEWRITER_MS}",
            file=sys.stderr,
            flush=True,
        )
        return DEFAULT_TYPEWRITER_MS
    if value < 0:
        print(
            f"[thought_overlay] BALATRO_TYPEWRITER_MS 不能为负数（{raw!r}），"
            f"使用默认值 {DEFAULT_TYPEWRITER_MS}",
            file=sys.stderr,
            flush=True,
        )
        return DEFAULT_TYPEWRITER_MS
    return value


def idle_settings_from_env(
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, float]:
    """解析待机演出的 ``(是否开启, 垫场阈值秒数)``。"""

    env = os.environ if environ is None else environ
    raw_animation = env.get("BALATRO_IDLE_ANIMATION")
    animation_enabled = (
        DEFAULT_IDLE_ANIMATION
        if raw_animation is None
        else str(raw_animation).strip().lower() not in _IDLE_FALSE_VALUES
    )
    raw_seconds = env.get("BALATRO_IDLE_QUIP_SECONDS")
    if raw_seconds is None or not str(raw_seconds).strip():
        return animation_enabled, DEFAULT_IDLE_QUIP_SECONDS
    text = str(raw_seconds).strip()
    try:
        seconds = float(text)
    except ValueError:
        print(
            f"[thought_overlay] BALATRO_IDLE_QUIP_SECONDS 非法值 {raw_seconds!r}，"
            f"使用默认值 {DEFAULT_IDLE_QUIP_SECONDS}",
            file=sys.stderr,
            flush=True,
        )
        return animation_enabled, DEFAULT_IDLE_QUIP_SECONDS
    if not math.isfinite(seconds) or seconds < 0:
        print(
            f"[thought_overlay] BALATRO_IDLE_QUIP_SECONDS 必须是非负有限数"
            f"（{raw_seconds!r}），使用默认值 {DEFAULT_IDLE_QUIP_SECONDS}",
            file=sys.stderr,
            flush=True,
        )
        return animation_enabled, DEFAULT_IDLE_QUIP_SECONDS
    return animation_enabled, seconds


def mascot_size_from_env(environ: Mapping[str, str] | None = None) -> int:
    """解析 ``BALATRO_MASCOT_SIZE``：0 隐藏；正数钳制到 64..220；非法回退 112。"""

    env = os.environ if environ is None else environ
    raw = env.get(DEFAULT_MASCOT_SIZE_ENV)
    if raw is None or not str(raw).strip():
        return DEFAULT_MASCOT_SIZE
    text = str(raw).strip()
    try:
        value = int(text)
    except ValueError:
        print(
            f"[thought_overlay] {DEFAULT_MASCOT_SIZE_ENV} 非法值 {raw!r}，"
            f"使用默认值 {DEFAULT_MASCOT_SIZE}",
            file=sys.stderr,
            flush=True,
        )
        return DEFAULT_MASCOT_SIZE
    if value < 0:
        print(
            f"[thought_overlay] {DEFAULT_MASCOT_SIZE_ENV} 不能为负数（{raw!r}），"
            f"使用默认值 {DEFAULT_MASCOT_SIZE}",
            file=sys.stderr,
            flush=True,
        )
        return DEFAULT_MASCOT_SIZE
    if value == 0:
        return 0
    return max(MIN_MASCOT_SIZE, min(MAX_MASCOT_SIZE, value))


def mascot_path_from_env(
    explicit: str | os.PathLike[str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path | None:
    """解析挂件路径：显式参数 > ``BALATRO_MASCOT_PATH`` > assets/whale_mascot.png。"""

    if explicit is not None:
        text = str(explicit).strip()
        return Path(text).expanduser() if text else None
    env = os.environ if environ is None else environ
    raw = env.get(DEFAULT_MASCOT_PATH_ENV)
    if raw is not None and str(raw).strip():
        candidate = Path(str(raw).strip()).expanduser()
        if not candidate.is_absolute():
            candidate = PROJECT_ROOT / candidate
        return candidate
    return DEFAULT_MASCOT_PATH


def overlay_state_path() -> Path:
    """位置记忆文件（用户本地状态，不写入项目根目录）。"""

    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if base:
        return Path(base) / "BalatroBot" / "thought_overlay_state.json"
    return Path.home() / ".local" / "share" / "BalatroBot" / "thought_overlay_state.json"


def action_label(action: Any) -> tuple[str, str]:
    """返回 (中文动作标签, 配色 tag)。"""

    raw = str(action or "").strip()
    key = raw.lower()
    if key.startswith("shop"):
        return "商店", "shop"
    if key in {"play_cards", "play"}:
        return "出牌", "play"
    if key in {"discard_cards", "discard"}:
        return "弃牌", "discard"
    if key in {"reorder_jokers", "reorder_hand", "rearrange"}:
        return "重排", "reorder"
    if key in {"select_blind", "select", "skip"}:
        return "选盲", "select"
    if key in {"start_run", "start", "menu"}:
        return "开局", "select"
    return raw or "动作", "other"


def _count_text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return "?"
    return str(value)


def format_thought(record: Mapping[str, Any]) -> str:
    """把一条 JSONL 记录格式化为 ``[01:22:15 A3·R6 出牌] ...``（日志调试用）。"""

    label, _ = action_label(record.get("action"))
    timestamp = str(record.get("ts") or "--:--:--")
    ante = _count_text(record.get("ante"))
    round_num = _count_text(record.get("round"))
    text = str(record.get("thought") or "").replace("\r", " ").replace("\n", " ")
    return f"[{timestamp} A{ante}·R{round_num} {label}] {text.strip()}"


def format_meta(record: Mapping[str, Any]) -> str:
    """气泡顶部元信息：``A4·R9 · 19:21:04``。"""

    timestamp = str(record.get("ts") or "--:--:--")
    return (
        f"A{_count_text(record.get('ante'))}·"
        f"R{_count_text(record.get('round'))} · {timestamp}"
    )


class LogTail:
    """增量读取 JSONL；处理尾部半行、截断、替换与删除后重建。"""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self.offset = 0
        self.identity: tuple[int, int] | None = None
        self.live = False

    def _reset(self) -> None:
        self.offset = 0
        self.identity = None
        self.live = False

    def poll(self) -> tuple[list[dict[str, Any]], bool, bool]:
        """返回 (新记录列表, 是否重置显示, 文件当前是否存在)。"""

        try:
            stat = self.path.stat()
        except OSError:
            reset = self.live
            self._reset()
            return [], reset, False

        ident = (stat.st_dev, stat.st_ino)
        reset = False
        if not self.live:
            self.live = True
            self.identity = ident
            self.offset = 0
        elif ident != self.identity or stat.st_size < self.offset:
            reset = True
            self.identity = ident
            self.offset = 0

        try:
            with self.path.open("rb") as handle:
                handle.seek(self.offset)
                chunk = handle.read()
        except OSError:
            reset = reset or self.live
            self._reset()
            return [], reset, False

        if not chunk:
            return [], reset, True
        last_newline = chunk.rfind(b"\n")
        if last_newline < 0:
            # 尚未写完的一行：保留 offset，下一轮再读。
            return [], reset, True

        complete = chunk[: last_newline + 1]
        self.offset += len(complete)
        records: list[dict[str, Any]] = []
        for raw_line in complete.splitlines():
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                decoded = raw_line.decode("utf-8")
                value = json.loads(decoded)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(value, dict):
                records.append(value)
        return records, reset, True


# --------------------------------------------------------------------------- 多屏与几何


def _union_rects(rects: Iterable[QRect]) -> QRect:
    result = QRect()
    for rect in rects:
        if rect.isNull():
            continue
        result = QRect(rect) if result.isNull() else result.united(rect)
    return result


def virtual_desktop_rect() -> QRect:
    """所有屏幕 geometry 的并集（Windows 虚拟桌面坐标，可为负）。"""

    app = QGuiApplication.instance()
    if app is None:
        return QRect()
    return _union_rects(screen.geometry() for screen in app.screens())


def clamp_to_virtual_desktop(
    x: float,
    y: float,
    width: int,
    height: int,
    desktop: QRect | None = None,
) -> tuple[int, int]:
    """轻量防丢失：只保证窗口至少一小条留在虚拟桌面内，不钳回主屏。

    窗口的左上角可以是任意负值/扩展坐标；只有拖到完全看不见时才把它拉回
    虚拟桌面的边缘，并保留 ``MIN_VISIBLE_WIDTH`` × ``MIN_VISIBLE_HEIGHT``。
    """

    if desktop is None:
        desktop = virtual_desktop_rect()
    x_i = int(round(float(x)))
    y_i = int(round(float(y)))
    if desktop.isNull() or width <= 0 or height <= 0:
        return x_i, y_i
    keep_x = min(MIN_VISIBLE_WIDTH, width)
    keep_y = min(MIN_VISIBLE_HEIGHT, height)
    min_x = desktop.x() - width + keep_x
    max_x = desktop.x() + desktop.width() - keep_x
    min_y = desktop.y() - height + keep_y
    max_y = desktop.y() + desktop.height() - keep_y
    if min_x > max_x:
        min_x = max_x = desktop.x()
    if min_y > max_y:
        min_y = max_y = desktop.y()
    return max(min_x, min(max_x, x_i)), max(min_y, min(max_y, y_i))


def _rounded_path(rect: QRectF, radius: float) -> QPainterPath:
    path = QPainterPath()
    path.addRoundedRect(rect, float(radius), float(radius))
    return path


def _paint_round_shadow(
    painter: QPainter,
    rect: QRectF,
    radius: float,
    *,
    spread: int = 8,
    offset_y: float = 3.0,
) -> None:
    """用多层低透明度淡蓝灰路径模拟柔和投影，避免生硬暗边。"""

    for step in range(spread, 0, -1):
        alpha = max(1, int(round(8.0 * (1.0 - (step - 1) / float(spread)))))
        color = QColor(*SHADOW_RGB)
        color.setAlpha(alpha)
        layer = rect.adjusted(-step, -step + offset_y, step, step + offset_y)
        painter.fillPath(_rounded_path(layer, radius + step), color)


def _paint_ellipse_shadow(
    painter: QPainter,
    rect: QRectF,
    *,
    spread: int = 7,
    offset_y: float = 3.0,
) -> None:
    for step in range(spread, 0, -1):
        alpha = max(1, int(round(7.0 * (1.0 - (step - 1) / float(spread)))))
        color = QColor(*SHADOW_RGB)
        color.setAlpha(alpha)
        path = QPainterPath()
        path.addEllipse(rect.adjusted(-step, -step + offset_y, step, step + offset_y))
        painter.fillPath(path, color)


# --------------------------------------------------------------------------- 文本排版


def _line_height(font: QFont) -> int:
    return max(1, int(round(QFontMetricsF(font).lineSpacing() * LINE_HEIGHT_FACTOR)))


def _wrap_text(text: str, font: QFont, max_width: float) -> list[str]:
    """按实际字体宽度折行；保留用户换行并按中文字符自然断行。"""

    metrics = QFontMetricsF(font)
    width = max(1.0, float(max_width))
    lines: list[str] = []
    for paragraph in str(text).split("\n"):
        if paragraph == "":
            lines.append("")
            continue
        current = ""
        for char in paragraph:
            trial = current + char
            if current and metrics.horizontalAdvance(trial) > width:
                lines.append(current.rstrip())
                current = "" if char.isspace() else char
            else:
                current = trial
        lines.append(current.rstrip())
    return lines or [""]


def _elide_line(line: str, font: QFont, max_width: float) -> str:
    metrics = QFontMetricsF(font)
    width = max(1.0, float(max_width))
    if metrics.horizontalAdvance(line) <= width:
        return line
    ellipsis = "…"
    low, high = 0, len(line)
    while low < high:
        middle = (low + high + 1) // 2
        trial = line[:middle].rstrip() + ellipsis
        if metrics.horizontalAdvance(trial) <= width:
            low = middle
        else:
            high = middle - 1
    result = line[:low].rstrip() + ellipsis
    if metrics.horizontalAdvance(result) <= width:
        return result
    return ellipsis if metrics.horizontalAdvance(ellipsis) <= width else ""


def _fit_lines(
    text: str,
    font: QFont,
    max_width: float,
    max_height: float | None = None,
) -> tuple[list[str], int]:
    """返回 (折行后的行列表, 行高)；超过高度时在最后一行省略号截断。"""

    lines = _wrap_text(text, font, max_width)
    line_height = _line_height(font)
    if max_height is None:
        return lines, line_height
    max_lines = max(0, int(max_height // line_height))
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        if lines:
            lines[-1] = _elide_line(lines[-1] + "…", font, max_width)
    return lines, line_height


# --------------------------------------------------------------------------- 窗口


class ThoughtOverlay(QWidget):
    """透明漫画思考气泡；只读日志，不写任何文件。"""

    tts_playback_started = Signal(object, str, object)
    tts_playback_done = Signal(object, str)

    POLL_MS = 250
    WIDTH = 420
    HEIGHT = 160
    MIN_WIDTH = 300
    MIN_HEIGHT = 120
    COLLAPSED_MAX_HEIGHT = 220
    EXPANDED_HEIGHT = 340
    BOTTOM_MARGIN = 72
    FONT_FAMILY = "Microsoft YaHei UI"
    BASE_FONT_SIZE = 11
    MIN_FONT_SIZE = 9
    MAX_FONT_SIZE = 18
    ALPHA_LEVELS = (1.0, 0.92, 0.80)
    RECORD_LIMIT = 50
    HIDE_DELAY_MS = 350
    OUTER_MARGIN = 14
    SIDE_MARGIN = OUTER_MARGIN
    TOP_MARGIN = OUTER_MARGIN
    TAIL_ZONE = 48
    TAIL_BIG_RADIUS = 13.5
    TAIL_SMALL_RADIUS = 6.5
    RADIUS = 28
    OUTLINE_WIDTH = 3.0
    PAD_X = 20
    PAD_TOP = 12
    PAD_BOTTOM = 12
    HEADER_HEIGHT = 24
    HEADER_GAP = 5
    ROW_GAP = 14
    GRIP_HIT = 30
    DEFAULT_MASCOT_SIZE = DEFAULT_MASCOT_SIZE
    MIN_MASCOT_SIZE = MIN_MASCOT_SIZE
    MAX_MASCOT_SIZE = MAX_MASCOT_SIZE
    SNAP_DISTANCE_PX = SNAP_DISTANCE_PX
    MASCOT_BOUNCE_MS = MASCOT_BOUNCE_MS
    MASCOT_JUMP_MS = MASCOT_JUMP_MS
    MASCOT_JUMP_PX = MASCOT_JUMP_PX
    MASCOT_BREATH_PX = MASCOT_BREATH_PX
    MASCOT_TILT_DEGREES = MASCOT_TILT_DEGREES
    MASCOT_CLICK_MOVE_THRESHOLD = MASCOT_CLICK_MOVE_THRESHOLD
    MASCOT_CLICK_DELAY_MS = MASCOT_CLICK_DELAY_MS
    SCROLL_STEP_PX = 48.0
    VOLUME_STEP = 10
    TYPEWRITER_FALLBACK_MS = TYPEWRITER_FALLBACK_MS
    IDLE_THINK_SECONDS = IDLE_THINK_SECONDS
    IDLE_LONG_WAIT_SECONDS = IDLE_LONG_WAIT_SECONDS
    IDLE_QUIP_ROTATE_SECONDS = IDLE_QUIP_ROTATE_SECONDS
    IDLE_REFRESH_MS = IDLE_REFRESH_MS
    IDLE_MASCOT_BOB_PX = IDLE_MASCOT_BOB_PX
    MIN_VISIBLE_WIDTH = MIN_VISIBLE_WIDTH
    MIN_VISIBLE_HEIGHT = MIN_VISIBLE_HEIGHT

    def __init__(
        self,
        app: QApplication | QGuiApplication | None,
        log_path: str | os.PathLike[str],
        *,
        mascot: str | os.PathLike[str] | None = None,
        tts: Any | None = None,
        mascot_size: int | None = None,
        state_path: str | os.PathLike[str] | None = None,
    ) -> None:
        super().__init__(None)
        self.app = app if app is not None else QApplication.instance()
        if self.app is None:
            raise RuntimeError("需要先创建 QApplication 才能创建悬浮窗")
        self.log_path = Path(log_path)
        self.tail = LogTail(self.log_path)
        self._tts = tts if tts is not None else ThoughtTTS()
        self._sync_interrupt_fallback = False
        self.typewriter_ms = typewriter_ms_from_env()
        self._mascot_target_size = (
            int(mascot_size)
            if mascot_size is not None
            else mascot_size_from_env()
        )
        if self._mascot_target_size > 0:
            self._mascot_target_size = max(
                self.MIN_MASCOT_SIZE,
                min(self.MAX_MASCOT_SIZE, self._mascot_target_size),
            )
        self._state_path = (
            Path(state_path) if state_path is not None else overlay_state_path()
        )
        (
            self.idle_animation_enabled,
            self.idle_quip_seconds,
        ) = idle_settings_from_env()
        self._initial_poll_done = False
        self._closed = False

        self._font_size = self.BASE_FONT_SIZE
        self._topmost = True
        self._alpha_index = 0
        self._window_opacity = float(self.ALPHA_LEVELS[0])
        self._width = int(self.WIDTH)
        self._height = int(self.HEIGHT)
        self._bubble_height = int(self.HEIGHT)
        self._x = 0
        self._y = 0
        self._anchor_bottom: int | None = None
        self._mirrored = False
        self._bubble_hidden = False
        self._grip_rect = QRectF()

        self._records: deque[dict[str, Any]] = deque(maxlen=self.RECORD_LIMIT)
        self._expanded = False
        self._placeholder_text: str | None = DEFAULT_PLACEHOLDER
        self._missing: bool | None = None
        self._display_record: Mapping[str, Any] | None = None
        self._active_token: Any | None = None
        self._next_token = 1
        self._token_to_record: dict[Any, Mapping[str, Any]] = {}
        self._record_tokens: dict[int, Any] = {}
        self._tts_inflight: set[Any] = set()
        self._tts_busy = False

        self._controls_visible = False
        self._control_bar_rect = QRectF()
        self._control_boxes: dict[str, QRectF] = {}
        self._control_labels: dict[str, str] = {}
        self._control_font = self._make_font(9)
        self._badge_font = self._make_font(9, bold=True)
        self._meta_font = self._make_font(9)
        self._body_font = self._make_font(self._font_size)

        self._mascot_pixmap: QPixmap | None = None
        self._mascot_photo: Any = None
        self._mascot_path: Path | None = None
        self._mascot_load_error: str | None = None
        self._mascot_alpha: QPixmap | None = None

        self._drag_mode: str | None = None
        self._move_dx: float | None = None
        self._move_dy: float | None = None
        self._resize_origin: tuple[float, int] | None = None
        self._press_origin: tuple[float, float] | None = None
        self._press_mascot = False
        self._drag_moved = False
        self._pending_mascot_click = False

        # 小鲸鱼交互动画（本地展示层，独立于日志与语音状态）。
        self._bounce_started_at: float | None = None
        self._jump_started_at: float | None = None

        # 最近一次渲染后的可见内容，供调试与测试读取。
        self._layout_mode = "placeholder"
        self._content_lines: list[str] = []
        self._content_text_top = 0.0
        self._content_header_y = 0.0
        self._content_record: Mapping[str, Any] | None = None
        self._visible_texts: list[str] = []
        self._visible_thought_texts: list[str] = []
        self._visible_badges: list[tuple[str, str]] = []
        self._bubble_badge_override: tuple[str, str] | None = None
        self._bubble_meta_override: str | None = None

        self._history_rows: list[tuple[dict[str, Any], list[str], float]] = []
        self._history_viewport = QRectF()
        self._history_scroll: float | None = None
        self._history_target_scroll: float | None = None
        self._history_max_scroll = 0.0

        # 收起态逐字演出；高度始终由整句完整文本计算，避免窗口抖动。
        self._typewriter_active = False
        self._typewriter_waiting = False
        self._typewriter_full_text: str | None = None
        self._typewriter_shown_chars = 0
        self._typewriter_base_delay = float(self.typewriter_ms)
        self._bubble_text_override: str | None = None

        # 三段式待机演出：只影响本地显示，不写入日志或 _records。
        self._idle_elapsed = 0.0
        self._idle_running_since: float | None = None
        self._idle_stage = 0
        self._idle_quip_text: str | None = None
        self._idle_quip_bucket = -1
        self._idle_quip_pool_key: str | None = None
        self._idle_last_quip: str | None = None
        self._idle_view_key: tuple[Any, ...] = (0, 0, 0, None)
        self._idle_rng = random.Random()

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(self.POLL_MS)
        self._poll_timer.timeout.connect(self._poll_log)
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self._hide_controls_if_outside)
        self._mascot_click_timer = QTimer(self)
        self._mascot_click_timer.setSingleShot(True)
        self._mascot_click_timer.timeout.connect(self._finish_mascot_click)
        self._mascot_anim_timer = QTimer(self)
        self._mascot_anim_timer.setInterval(16)
        self._mascot_anim_timer.timeout.connect(self._mascot_anim_tick)
        self._scroll_timer = QTimer(self)
        self._scroll_timer.setInterval(15)
        self._scroll_timer.timeout.connect(self._scroll_tick)
        self._typewriter_timer = QTimer(self)
        self._typewriter_timer.setSingleShot(True)
        self._typewriter_timer.timeout.connect(self._typewriter_tick)
        self._typewriter_fallback_timer = QTimer(self)
        self._typewriter_fallback_timer.setSingleShot(True)
        self._typewriter_fallback_timer.timeout.connect(
            self._typewriter_fallback
        )
        self._idle_timer = QTimer(self)
        self._idle_timer.setInterval(self.IDLE_REFRESH_MS)
        self._idle_timer.timeout.connect(self._idle_tick)

        self.tts_playback_started.connect(
            self._on_tts_playback_started,
            Qt.ConnectionType.QueuedConnection,
        )
        self.tts_playback_done.connect(
            self._on_tts_playback_done,
            Qt.ConnectionType.QueuedConnection,
        )
        self._install_tts_playback_callback()

        self._setup_window()
        self._load_mascot(mascot, self._mascot_target_size)
        self._position_initial()
        self._restore_saved_position()
        self._render()

    # ------------------------------------------------------------------ 初始化与窗口标志
    def _make_font(self, point_size: int, *, bold: bool = False) -> QFont:
        font = QFont(self.FONT_FAMILY, point_size)
        font.setPointSize(point_size)
        font.setBold(bold)
        font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
        font.setHintingPreference(QFont.HintingPreference.PreferFullHinting)
        return font

    def _setup_window(self) -> None:
        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.setAutoFillBackground(False)
        self.setMouseTracking(True)
        self.setWindowOpacity(self._window_opacity)

    def _load_mascot(
        self,
        mascot: str | os.PathLike[str] | None,
        target_size: int | None = None,
    ) -> None:
        candidate = mascot_path_from_env(mascot)
        self._mascot_pixmap = None
        self._mascot_photo = None
        self._mascot_path = None
        self._mascot_load_error = None
        self._mascot_alpha = None
        if target_size is None or int(target_size) <= 0:
            return
        if candidate is None:
            return
        try:
            if not candidate.is_file():
                return
            pixmap = QPixmap(str(candidate))
            if pixmap.isNull():
                raise ValueError("QPixmap 无法解码该图片")
            target = max(
                self.MIN_MASCOT_SIZE,
                min(self.MAX_MASCOT_SIZE, int(target_size)),
            )
            pixmap = pixmap.scaled(
                target,
                target,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self._mascot_pixmap = pixmap
            self._mascot_photo = pixmap
            self._mascot_path = candidate
        except Exception as exc:  # noqa: BLE001 - 坏图静默忽略，不影响气泡
            self._mascot_pixmap = None
            self._mascot_photo = None
            self._mascot_path = None
            self._mascot_load_error = f"{type(exc).__name__}: {exc!r}"

    def _position_initial(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            available = QRect(screen.availableGeometry())
        else:
            available = QRect(0, 0, 1920, 1080)
        self._width = int(self.WIDTH)
        self._x = available.x() + available.width() - self._width - 28
        bottom_margin = 0 if self._has_mascot() else self.BOTTOM_MARGIN
        self._anchor_bottom = (
            available.y() + available.height() - bottom_margin
        )
        self._y = self._anchor_bottom - self._height

    def _restore_saved_position(self) -> None:
        """只恢复小鲸鱼底部锚点与水平位置；坏文件/缺失静默忽略。"""

        if not self._has_mascot():
            return
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            x = int(data["x"])
            anchor_bottom = int(data["anchor_bottom"])
        except Exception:  # noqa: BLE001 - 本地位置记忆损坏不应影响启动
            return
        if abs(x) > 10_000_000 or abs(anchor_bottom) > 10_000_000:
            return
        self._x = x
        self._anchor_bottom = anchor_bottom
        self._y = anchor_bottom - self._height

    def _save_position_state(self) -> None:
        if not self._has_mascot() or self._anchor_bottom is None:
            return
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "x": int(self._x),
                "anchor_bottom": int(self._anchor_bottom),
            }
            self._state_path.write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
        except Exception as exc:  # noqa: BLE001 - 写位置失败只告警
            print(
                f"[thought_overlay] 保存位置失败：{exc}",
                file=sys.stderr,
                flush=True,
            )

    def _has_mascot(self) -> bool:
        return self._mascot_pixmap is not None and not self._mascot_pixmap.isNull()

    def _mascot_area_height(self) -> int:
        if not self._has_mascot():
            return 0
        _width, height = self._mascot_size()
        return int(round(height))

    def _should_mirror(self) -> bool:
        if not self._has_mascot():
            return False
        available = self._available_geometry_for_window()
        center_x = float(self._x) + self._width / 2.0
        screen_center = float(available.x()) + available.width() / 2.0
        return center_x < screen_center

    def _mascot_size(self) -> tuple[float, float]:
        pixmap = self._mascot_pixmap
        if pixmap is None or pixmap.isNull():
            return 0.0, 0.0
        return float(pixmap.width()), float(pixmap.height())

    def _mascot_rect(self) -> QRectF | None:
        width, height = self._mascot_size()
        if width <= 0 or height <= 0:
            return None
        bottom = float(self._height)
        top = bottom - height
        if self._mirrored:
            left = float(self.OUTER_MARGIN)
        else:
            left = float(self._width - self.OUTER_MARGIN) - width
        return QRectF(left, top, width, height)

    def _text_width(self) -> tuple[float, float]:
        left = float(self.OUTER_MARGIN + self.PAD_X)
        right_inset = float(self.OUTER_MARGIN + self.PAD_X)
        return left, max(80.0, float(self._width) - left - right_inset)

    def _body_rect(self) -> QRectF:
        bubble_height = float(self._bubble_height)
        return QRectF(
            float(self.OUTER_MARGIN),
            float(self.OUTER_MARGIN),
            max(1.0, float(self._width - 2 * self.OUTER_MARGIN)),
            max(1.0, bubble_height - self.OUTER_MARGIN - self.TAIL_ZONE),
        )

    def _tail_rects(self) -> tuple[QRectF, QRectF]:
        body_bottom = float(self._bubble_height - self.TAIL_ZONE)
        big_radius = float(self.TAIL_BIG_RADIUS)
        small_radius = float(self.TAIL_SMALL_RADIUS)
        if self._has_mascot():
            mascot_rect = self._mascot_rect()
            assert mascot_rect is not None
            whale_center_x = mascot_rect.center().x()
            if self._mirrored:
                big_cx = whale_center_x + 12.0
                small_cx = big_cx - 29.0
            else:
                big_cx = whale_center_x - 12.0
                small_cx = big_cx + 29.0
        else:
            big_cx = float(self._width - self.OUTER_MARGIN - 82)
            small_cx = big_cx + 29.0
        big_cy = body_bottom + 8.0
        small_cy = body_bottom + 27.0
        return (
            QRectF(
                big_cx - big_radius,
                big_cy - big_radius,
                big_radius * 2.0,
                big_radius * 2.0,
            ),
            QRectF(
                small_cx - small_radius,
                small_cy - small_radius,
                small_radius * 2.0,
                small_radius * 2.0,
            ),
        )

    # ------------------------------------------------------------------ 屏幕与几何
    def _screen_at(self, point: QPoint) -> Any | None:
        return QGuiApplication.screenAt(point)

    def _available_geometry_for_window(self) -> QRect:
        """按窗口底边点（其次中心点）所在屏幕取得 availableGeometry。"""

        anchor = self._anchor_bottom
        if anchor is None:
            anchor = self._y + self._height
        bottom_point = QPoint(
            int(self._x + self._width / 2.0), int(anchor) - 1
        )
        center_point = QPoint(
            int(self._x + self._width / 2.0),
            int(self._y + self._height / 2.0),
        )
        screen = None
        for point in (bottom_point, center_point):
            screen = self._screen_at(point)
            if screen is not None:
                break
        if screen is None:
            app = QGuiApplication.instance()
            screens = list(app.screens()) if app is not None else []
            if screens:
                cx = float(self._x) + self._width / 2.0
                cy = float(self._y) + self._height / 2.0
                def _distance(candidate: Any) -> float:
                    rect = candidate.geometry()
                    if cx < rect.x():
                        dx = rect.x() - cx
                    elif cx > rect.x() + rect.width():
                        dx = cx - (rect.x() + rect.width())
                    else:
                        dx = 0.0
                    if cy < rect.y():
                        dy = rect.y() - cy
                    elif cy > rect.y() + rect.height():
                        dy = cy - (rect.y() + rect.height())
                    else:
                        dy = 0.0
                    return dx * dx + dy * dy
                screen = min(screens, key=_distance)
            else:
                screen = app.primaryScreen() if app is not None else None
        if screen is not None:
            return QRect(screen.availableGeometry())
        return QRect(0, 0, 1920, 1080)

    def _bounded_height(self, desired: int, limit: int) -> int:
        """按收起/展开上限与当前屏幕可用顶部空间约束高度。"""

        height = max(self.MIN_HEIGHT, min(int(limit), int(desired)))
        if self._anchor_bottom is not None:
            available = self._available_geometry_for_window()
            allowed = max(
                1,
                int(self._anchor_bottom)
                - available.top()
                - self._mascot_area_height(),
            )
            height = min(height, allowed)
        return max(1, int(height))

    def _update_grip_rect(self) -> None:
        if self._bubble_hidden and self._has_mascot():
            self._grip_rect = QRectF()
            return
        if self._has_mascot():
            body = self._body_rect()
            self._grip_rect = QRectF(
                body.right() - self.GRIP_HIT,
                body.bottom() - self.GRIP_HIT,
                float(self.GRIP_HIT),
                float(self.GRIP_HIT),
            )
            return
        self._grip_rect = QRectF(
            float(self._width - self.GRIP_HIT),
            float(self._height - self.GRIP_HIT),
            float(self.GRIP_HIT),
            float(self.GRIP_HIT),
        )

    def _apply_geometry(self) -> None:
        if self._anchor_bottom is not None:
            self._y = int(self._anchor_bottom) - int(self._height)
        self._x, self._y = clamp_to_virtual_desktop(
            self._x,
            self._y,
            self._width,
            self._height,
        )
        self._anchor_bottom = self._y + self._height
        self.setFixedSize(self._width, self._height)
        self.move(self._x, self._y)
        self._mirrored = self._should_mirror()
        self._update_grip_rect()
        self.update()

    def _snap_to_screen_edges(self) -> bool:
        """松手时吸附当前屏幕左右/可用底边；不改变虚拟桌面负坐标行为。"""

        available = self._available_geometry_for_window()
        snap = float(self.SNAP_DISTANCE_PX)
        moved = False
        left = float(available.x())
        right = float(available.x() + available.width())
        bottom = float(available.y() + available.height())
        if abs(float(self._x) - left) <= snap:
            self._x = int(round(left))
            moved = True
        elif abs(float(self._x + self._width) - right) <= snap:
            self._x = int(round(right)) - self._width
            moved = True
        anchor = (
            self._anchor_bottom
            if self._anchor_bottom is not None
            else self._y + self._height
        )
        if abs(float(anchor) - bottom) <= snap:
            self._anchor_bottom = int(round(bottom))
            moved = True
        if moved:
            self._apply_geometry()
        return moved

    # ------------------------------------------------------------------ 公开状态 / 测试辅助
    @property
    def display_mode(self) -> str:
        return "expanded" if self._expanded else "collapsed"

    def visible_text(self) -> str:
        """返回实际绘制的内容文字（不含悬停控制条）。"""

        return "\n".join(self._visible_texts)

    def _thought_text(self, record: Mapping[str, Any]) -> str:
        text = str(record.get("thought") or "").replace("\r", " ").replace("\n", " ").strip()
        return text or "（未提供思路）"

    # ------------------------------------------------------------------ 语音同步与逐字演出
    def _install_tts_playback_callback(self) -> None:
        try:
            setattr(
                self._tts,
                "on_playback_start",
                self._threadsafe_tts_playback_started,
            )
            setattr(
                self._tts,
                "on_playback_done",
                self._threadsafe_tts_playback_done,
            )
        except Exception as exc:  # noqa: BLE001 - 第三方替身可能禁止动态属性
            print(
                f"[thought_overlay] 无法安装语音回调：{exc}",
                file=sys.stderr,
                flush=True,
            )

    def _threadsafe_tts_playback_started(
        self, token: Any, text: Any, duration_ms: Any
    ) -> None:
        """可由语音线程调用：只发 Qt 信号，由主线程收到后更新界面。"""

        try:
            self.tts_playback_started.emit(token, str(text), duration_ms)
        except RuntimeError:
            pass

    def _threadsafe_tts_playback_done(self, token: Any, reason: Any) -> None:
        try:
            self.tts_playback_done.emit(token, str(reason))
        except RuntimeError:
            pass

    def _bind_record_token(self, record: dict[str, Any]) -> int:
        while len(self._records) >= self.RECORD_LIMIT:
            oldest = self._records.popleft()
            old_token = self._record_tokens.pop(id(oldest), None)
            if old_token is not None:
                self._token_to_record.pop(old_token, None)
        token = self._next_token
        self._next_token += 1
        self._records.append(record)
        self._record_tokens[id(record)] = token
        self._token_to_record[token] = record
        return token

    def _token_for_record(self, record: Mapping[str, Any]) -> Any | None:
        return self._record_tokens.get(id(record))

    def _record_for_token(self, token: Any) -> Mapping[str, Any] | None:
        return self._token_to_record.get(token)

    def _on_tts_playback_started(
        self, token: Any, text: str, duration_ms: Any
    ) -> None:
        if self._closed:
            return
        if token not in self._tts_inflight or not self._voice_enabled():
            return
        record = self._record_for_token(token)
        if record is None:
            return
        self._reset_idle_state()
        self._active_token = token
        self._display_record = record
        self._start_mascot_jump()
        if self._expanded:
            self._typewriter_timer.stop()
            self._typewriter_fallback_timer.stop()
            self._typewriter_active = False
            self._typewriter_waiting = False
            self._typewriter_full_text = None
            self._bubble_text_override = None
            return
        full_text = self._thought_text(record)
        if self.typewriter_ms <= 0:
            self._clear_typewriter_state()
            self._render()
            return
        base_delay = float(self.typewriter_ms)
        if isinstance(duration_ms, (int, float)) and not isinstance(
            duration_ms, bool
        ):
            numeric = float(duration_ms)
            if math.isfinite(numeric) and numeric > 0:
                adaptive = (
                    numeric / max(1, len(full_text)) * TYPEWRITER_SYNC_FACTOR
                )
                base_delay = max(
                    TYPEWRITER_MIN_SYNC_MS,
                    min(TYPEWRITER_MAX_SYNC_MS, adaptive),
                )
        self._begin_typewriter(full_text, base_delay)

    def _on_tts_playback_done(self, token: Any, reason: str) -> None:
        if self._closed:
            return
        if token not in self._tts_inflight:
            return
        self._tts_inflight.discard(token)
        self._tts_busy = bool(self._tts_inflight)
        if reason == "error" and not self._tts_inflight:
            self._reveal_latest_now()
        self._update_idle_state()

    def _clear_typewriter_state(self) -> None:
        self._typewriter_timer.stop()
        self._typewriter_fallback_timer.stop()
        self._typewriter_active = False
        self._typewriter_waiting = False
        self._typewriter_full_text = None
        self._typewriter_shown_chars = 0
        self._bubble_text_override = None

    def _speak_record(self, record: Mapping[str, Any], token: Any) -> bool:
        thought = record.get("thought")
        if not isinstance(thought, str) or not thought.strip():
            return False
        self._reset_idle_state()
        self._tts_inflight.add(token)
        self._tts_busy = True
        try:
            self._tts.speak(thought, token=token)
        except Exception as exc:  # noqa: BLE001 - 语音异常绝不影响显示
            self._tts_inflight.discard(token)
            self._tts_busy = bool(self._tts_inflight)
            print(
                f"[thought_overlay] 语音播报调用失败：{exc}",
                file=sys.stderr,
                flush=True,
            )
            return False
        return True

    def _present_record_now(
        self, record: Mapping[str, Any], token: Any | None
    ) -> None:
        self._clear_typewriter_state()
        self._active_token = token
        self._display_record = record
        self._bubble_text_override = None
        self._render()

    def _reveal_latest_now(self) -> None:
        if not self._records:
            return
        latest = self._records[-1]
        token = self._token_for_record(latest)
        self._clear_typewriter_state()
        self._active_token = token
        self._display_record = latest
        self._bubble_text_override = None
        self._render()

    def _on_new_records(
        self, items: list[tuple[dict[str, Any], int]]
    ) -> None:
        if not items:
            return
        self._reset_idle_state()
        latest_record, latest_token = items[-1]
        if self._expanded:
            if self._voice_enabled():
                for record, token in items:
                    self._speak_record(record, token)
            else:
                self._display_record = latest_record
                self._active_token = latest_token
            self._render()
            return
        if not self._voice_enabled():
            self._present_record_now(latest_record, latest_token)
            self._update_idle_state()
            return
        bubble_empty = (
            self._active_token is None
            or self._display_record is None
            or self._active_token not in self._token_to_record
        )
        for record, token in items:
            self._speak_record(record, token)
        if bubble_empty and not self._typewriter_waiting:
            # 没有正在显示的旧句：先挂轻量等待提示，收到开播回调或兜底后再揭示。
            wait_record, wait_token = items[0]
            self._clear_typewriter_state()
            self._active_token = wait_token
            self._display_record = wait_record
            self._typewriter_full_text = self._thought_text(wait_record)
            self._typewriter_base_delay = float(self.typewriter_ms)
            self._typewriter_waiting = True
            self._bubble_text_override = TYPEWRITER_WAIT_TEXT
            self._render()
            self._typewriter_fallback_timer.start(self.TYPEWRITER_FALLBACK_MS)
        self._render()
        self._update_idle_state()

    def _begin_typewriter(self, full_text: str, base_delay: float) -> None:
        self._reset_idle_state()
        self._typewriter_timer.stop()
        self._typewriter_fallback_timer.stop()
        self._typewriter_waiting = False
        self._typewriter_active = False
        self._typewriter_full_text = full_text
        self._typewriter_base_delay = max(1.0, float(base_delay))
        if not full_text:
            self._bubble_text_override = None
            self._render()
            return
        self._typewriter_shown_chars = 1
        if len(full_text) <= 1:
            self._bubble_text_override = None
            self._typewriter_full_text = None
            self._render()
            return
        self._typewriter_active = True
        self._bubble_text_override = full_text[:1]
        self._render()
        delay = self._typewriter_delay_after(full_text[0])
        self._typewriter_timer.start(max(1, int(round(delay))))

    def _typewriter_delay_after(
        self, char: str, base_delay: float | None = None
    ) -> float:
        base = (
            self._typewriter_base_delay
            if base_delay is None
            else float(base_delay)
        )
        if char in TYPEWRITER_PUNCTUATION:
            return min(base * TYPEWRITER_PAUSE_FACTOR, TYPEWRITER_PAUSE_CAP_MS)
        return base

    def _typewriter_tick(self) -> None:
        if self._closed or not self._typewriter_active:
            return
        if self._expanded:
            self._clear_typewriter_state()
            self._render()
            return
        full_text = self._typewriter_full_text or ""
        shown = min(len(full_text), self._typewriter_shown_chars + 1)
        self._typewriter_shown_chars = shown
        if shown >= len(full_text):
            self._typewriter_active = False
            self._typewriter_full_text = None
            self._bubble_text_override = None
            self._render()
            self._update_idle_state()
            return
        self._bubble_text_override = full_text[:shown]
        self._render()
        delay = self._typewriter_delay_after(full_text[shown - 1])
        self._typewriter_timer.start(max(1, int(round(delay))))

    def _typewriter_fallback(self) -> None:
        if (
            self._closed
            or self._expanded
            or not self._typewriter_waiting
        ):
            return
        self._typewriter_fallback_timer.stop()
        self._reveal_latest_now()
        self._update_idle_state()

    # ------------------------------------------------------------------ 三段式待机演出
    def _idle_conditions_met(self) -> bool:
        return (
            self.idle_animation_enabled
            and bool(self._records)
            and not self._expanded
            and not self._bubble_hidden
            and not self._typewriter_active
            and not self._typewriter_waiting
            and not self._tts_busy
            and not self._tts_inflight
        )

    def _idle_stage_for(self, elapsed: float) -> int:
        if not self.idle_animation_enabled:
            return 0
        if elapsed >= self.IDLE_LONG_WAIT_SECONDS:
            return 3
        if self.idle_quip_seconds > 0 and elapsed >= self.idle_quip_seconds:
            return 2
        if elapsed >= self.IDLE_THINK_SECONDS:
            return 1
        return 0

    def _idle_pool_key(self) -> str:
        if not self._records:
            return "general"
        _label, tag = action_label(self._records[-1].get("action"))
        if tag in {"play", "discard"}:
            return "play_discard"
        if tag == "shop":
            return "shop"
        return "general"

    def _pick_idle_quip(self, pool_key: str) -> str:
        pool = IDLE_QUIP_POOLS.get(pool_key, IDLE_QUIP_POOLS["general"])
        candidates = tuple(item for item in pool if item != self._idle_last_quip) or pool
        choice = self._idle_rng.choice(candidates)
        self._idle_last_quip = choice
        return choice

    def _prepare_idle_quip(self, elapsed: float) -> None:
        if self.idle_quip_seconds <= 0 or elapsed < self.idle_quip_seconds:
            return
        pool_key = self._idle_pool_key()
        bucket = int(
            max(0.0, elapsed - self.idle_quip_seconds)
            // self.IDLE_QUIP_ROTATE_SECONDS
        )
        if (
            self._idle_quip_text is None
            or self._idle_quip_pool_key != pool_key
            or self._idle_quip_bucket != bucket
        ):
            self._idle_quip_text = self._pick_idle_quip(pool_key)
            self._idle_quip_bucket = bucket
            self._idle_quip_pool_key = pool_key

    def _idle_view_signature(self) -> tuple[Any, ...]:
        stage = self._idle_stage
        if stage <= 0:
            return (0, 0, 0, None)
        dots = (
            int(self._idle_elapsed / IDLE_DOTS_INTERVAL)
            % len(IDLE_THINK_DOTS)
            if stage < 3
            else 0
        )
        seconds = int(self._idle_elapsed) if stage >= 3 else 0
        quip = self._idle_quip_text if stage >= 2 else None
        return (stage, dots, seconds, quip)

    def _reset_idle_state(self) -> None:
        if hasattr(self, "_idle_timer"):
            self._idle_timer.stop()
        self._idle_running_since = None
        self._idle_elapsed = 0.0
        self._idle_stage = 0
        self._idle_quip_text = None
        self._idle_quip_bucket = -1
        self._idle_quip_pool_key = None
        self._idle_last_quip = None
        self._idle_view_key = (0, 0, 0, None)

    def _update_idle_state(self, advance: bool = False) -> None:
        if self._closed:
            return
        now = time.monotonic()
        if not self._idle_conditions_met():
            self._idle_timer.stop()
            self._idle_running_since = None
            self._idle_stage = 0
            self._idle_view_key = (0, 0, 0, None)
            return
        if self._idle_running_since is None:
            self._idle_running_since = now
        elif advance:
            delta = max(0.0, now - self._idle_running_since)
            self._idle_elapsed += delta
            self._idle_running_since = now
        self._idle_stage = self._idle_stage_for(self._idle_elapsed)
        if self._idle_stage >= 2:
            self._prepare_idle_quip(self._idle_elapsed)
        if not self._idle_timer.isActive():
            self._idle_timer.start(self.IDLE_REFRESH_MS)
        signature = self._idle_view_signature()
        if signature != self._idle_view_key:
            self._idle_view_key = signature
            self._render()
        else:
            self.update()

    def _idle_tick(self) -> None:
        if self._closed:
            return
        self._update_idle_state(advance=True)

    def _idle_tail_scales(self) -> tuple[float, float]:
        if self._idle_stage < 1:
            return 1.0, 1.0
        phase = (
            2.0
            * math.pi
            * (self._idle_elapsed % IDLE_TAIL_PULSE_PERIOD)
            / IDLE_TAIL_PULSE_PERIOD
        )
        return (
            1.0 + 0.09 * math.sin(phase),
            1.0 + 0.11 * math.sin(phase + 1.2),
        )

    def _idle_mascot_offset(self) -> float:
        if self._idle_stage < 1:
            return 0.0
        period = 1.6 if self._idle_stage >= 2 else 2.8
        return self.IDLE_MASCOT_BOB_PX * math.sin(
            2.0 * math.pi * self._idle_elapsed / period
        )

    def _idle_mascot_tilt(self) -> float:
        if self._idle_stage < 2:
            return 0.0
        return self.MASCOT_TILT_DEGREES * math.sin(
            2.0 * math.pi * self._idle_elapsed / 2.1
        )

    def _animation_now(self) -> float:
        return time.monotonic()

    def _start_mascot_jump(self) -> None:
        if not self._has_mascot():
            return
        self._jump_started_at = self._animation_now()
        if not self._mascot_anim_timer.isActive():
            self._mascot_anim_timer.start()
        self.update()

    def _start_mascot_bounce(self) -> None:
        if not self._has_mascot():
            return
        self._bounce_started_at = self._animation_now()
        if not self._mascot_anim_timer.isActive():
            self._mascot_anim_timer.start()
        self.update()

    def _mascot_jump_offset(self) -> float:
        started = self._jump_started_at
        if started is None:
            return 0.0
        elapsed = self._animation_now() - started
        duration = self.MASCOT_JUMP_MS / 1000.0
        if elapsed < 0.0 or elapsed >= duration:
            return 0.0
        return -self.MASCOT_JUMP_PX * math.sin(math.pi * elapsed / duration)

    def _mascot_bounce_scale(self) -> tuple[float, float]:
        started = self._bounce_started_at
        if started is None:
            return 1.0, 1.0
        elapsed = self._animation_now() - started
        duration = self.MASCOT_BOUNCE_MS / 1000.0
        if elapsed < 0.0 or elapsed >= duration:
            return 1.0, 1.0
        pulse = math.sin(math.pi * elapsed / duration) * (
            1.0 - elapsed / duration
        )
        return 1.0 + 0.10 * pulse, 1.0 - 0.10 * pulse

    def _mascot_draw_offset_y(self) -> float:
        return self._idle_mascot_offset() + self._mascot_jump_offset()

    def _mascot_anim_tick(self) -> None:
        if self._closed:
            self._mascot_anim_timer.stop()
            return
        now = self._animation_now()
        jump_duration = self.MASCOT_JUMP_MS / 1000.0
        bounce_duration = self.MASCOT_BOUNCE_MS / 1000.0
        if (
            self._jump_started_at is not None
            and now - self._jump_started_at >= jump_duration
        ):
            self._jump_started_at = None
        if (
            self._bounce_started_at is not None
            and now - self._bounce_started_at >= bounce_duration
        ):
            self._bounce_started_at = None
        self.update()
        if (
            self._jump_started_at is None
            and self._bounce_started_at is None
        ):
            self._mascot_anim_timer.stop()


    # ------------------------------------------------------------------ 文本绘制辅助
    @staticmethod
    def _baseline_for_center(metrics: QFontMetricsF, center_y: float) -> float:
        return center_y + (metrics.ascent() - metrics.descent()) / 2.0

    def _paint_lines(
        self,
        painter: QPainter,
        lines: list[str],
        x: float,
        top: float,
        font: QFont,
        color: str,
    ) -> None:
        painter.setFont(font)
        painter.setPen(QColor(color))
        metrics = QFontMetricsF(font)
        line_height = _line_height(font)
        baseline = top + metrics.ascent()
        for index, line in enumerate(lines):
            if line:
                painter.drawText(QPointF(x, baseline + index * line_height), line)

    def _paint_record_header(
        self,
        painter: QPainter,
        record: Mapping[str, Any],
        x: float,
        y: float,
        *,
        badge_override: tuple[str, str] | None = None,
        meta_override: str | None = None,
    ) -> None:
        if badge_override is not None:
            label, color = badge_override
        else:
            label, tag = action_label(record.get("action"))
            color = ACTION_COLORS.get(tag, ACTION_COLORS["other"])
        badge_metrics = QFontMetricsF(self._badge_font)
        badge_width = badge_metrics.horizontalAdvance(label) + 24.0
        badge_rect = QRectF(x, y, badge_width, float(self.HEADER_HEIGHT))
        badge_path = _rounded_path(badge_rect, self.HEADER_HEIGHT / 2.0)
        painter.fillPath(badge_path, QColor(color))
        painter.setFont(self._badge_font)
        painter.setPen(QColor("#ffffff"))
        painter.drawText(
            QPointF(
                x + (badge_width - badge_metrics.horizontalAdvance(label)) / 2.0,
                self._baseline_for_center(
                    badge_metrics, y + self.HEADER_HEIGHT / 2.0
                ),
            ),
            label,
        )
        meta_metrics = QFontMetricsF(self._meta_font)
        painter.setFont(self._meta_font)
        painter.setPen(QColor(META_COLOR))
        painter.drawText(
            QPointF(
                x + badge_width + 9.0,
                self._baseline_for_center(
                    meta_metrics, y + self.HEADER_HEIGHT / 2.0
                ),
            ),
            meta_override if meta_override is not None else format_meta(record),
        )

    # ------------------------------------------------------------------ 渲染数据计算
    def _render(self) -> None:
        if self._closed:
            return
        self._visible_texts = []
        self._visible_thought_texts = []
        self._visible_badges = []
        self._bubble_badge_override = None
        self._bubble_meta_override = None

        if self._bubble_hidden and self._has_mascot():
            # 隐藏气泡后窗口只剩小鲸鱼：仍保持脚底锚点与当前位置不变。
            self._layout_mode = "hidden"
            self._bubble_height = 0
            self._height = max(1, self._mascot_area_height())
            self._history_rows = []
            self._controls_visible = False
            self._control_bar_rect = QRectF()
            self._control_boxes = {}
            self._control_labels = {}
            self._apply_geometry()
            self._idle_view_key = self._idle_view_signature()
            return

        records = list(self._records)
        if not records:
            self._layout_mode = "placeholder"
            self._history_rows = []
            self._display_record = None
            self._render_placeholder()
        elif self._expanded:
            self._layout_mode = "history"
            self._render_history(records)
        else:
            self._layout_mode = "bubble"
            self._history_rows = []
            record = self._current_bubble_record()
            if record is not None:
                self._render_bubble(record)
        self._layout_controls()
        self._apply_geometry()
        self._idle_view_key = self._idle_view_signature()

    def _current_bubble_record(self) -> Mapping[str, Any] | None:
        if not self._records:
            return None
        if self._active_token is not None:
            record = self._token_to_record.get(self._active_token)
            if record is not None:
                return record
        if (
            self._display_record is not None
            and self._token_for_record(self._display_record) is not None
        ):
            return self._display_record
        self._display_record = self._records[-1]
        self._active_token = self._token_for_record(self._display_record)
        return self._display_record

    def _render_placeholder(self) -> None:
        text = self._placeholder_text or DEFAULT_PLACEHOLDER
        inner_left, inner_width = self._text_width()
        natural_lines, natural_line_height = _fit_lines(
            text, self._body_font, inner_width
        )
        desired = (
            self.OUTER_MARGIN
            + self.PAD_TOP
            + len(natural_lines) * natural_line_height
            + self.PAD_BOTTOM
            + self.TAIL_ZONE
        )
        self._bubble_height = self._bounded_height(
            desired, self.COLLAPSED_MAX_HEIGHT
        )
        self._height = self._bubble_height + self._mascot_area_height()
        body_bottom = float(self._bubble_height - self.TAIL_ZONE)
        text_top = float(self.OUTER_MARGIN + self.PAD_TOP)
        max_text_height = max(1.0, body_bottom - self.PAD_BOTTOM - text_top)
        lines, _ = _fit_lines(text, self._body_font, inner_width, max_text_height)
        self._content_record = None
        self._content_header_y = 0.0
        self._content_text_top = text_top
        self._content_lines = lines
        self._visible_texts = list(lines)

    def _render_bubble(self, record: Mapping[str, Any]) -> None:
        inner_left, inner_width = self._text_width()
        thought = self._thought_text(record)
        idle_stage = self._idle_stage if self.idle_animation_enabled else 0

        label, tag = action_label(record.get("action"))
        badge_color = ACTION_COLORS.get(tag, ACTION_COLORS["other"])
        meta_text = format_meta(record)
        natural_text = thought
        if idle_stage >= 2 and self._idle_quip_text is not None:
            label = "思考"
            badge_color = IDLE_BADGE_COLOR
            natural_text = self._idle_quip_text
        if idle_stage >= 3:
            meta_text = (
                f"长思考 / 压缩中 · 已等待 {int(self._idle_elapsed)}s"
            )
        elif idle_stage >= 1:
            dots = IDLE_THINK_DOTS[
                int(self._idle_elapsed / IDLE_DOTS_INTERVAL)
                % len(IDLE_THINK_DOTS)
            ]
            meta_text = f"{meta_text}  · 思考中{dots}"

        natural_lines, natural_line_height = _fit_lines(
            natural_text, self._body_font, inner_width
        )
        desired = (
            self.OUTER_MARGIN
            + self.PAD_TOP
            + self.HEADER_HEIGHT
            + self.HEADER_GAP
            + len(natural_lines) * natural_line_height
            + self.PAD_BOTTOM
            + self.TAIL_ZONE
        )
        self._bubble_height = self._bounded_height(
            desired, self.COLLAPSED_MAX_HEIGHT
        )
        self._height = self._bubble_height + self._mascot_area_height()
        body_bottom = float(self._bubble_height - self.TAIL_ZONE)
        header_y = float(self.OUTER_MARGIN + self.PAD_TOP)
        text_top = float(header_y + self.HEADER_HEIGHT + self.HEADER_GAP)
        max_text_height = max(1.0, body_bottom - self.PAD_BOTTOM - text_top)
        display_text = (
            self._bubble_text_override
            if self._bubble_text_override is not None
            else natural_text
        )
        lines, _ = _fit_lines(
            display_text, self._body_font, inner_width, max_text_height
        )
        self._content_record = record
        self._content_header_y = header_y
        self._content_text_top = text_top
        self._content_lines = lines

        self._visible_badges = [(label, badge_color)]
        shown_text = display_text
        self._visible_thought_texts = [shown_text]
        self._visible_texts = [label, meta_text, shown_text]
        self._bubble_badge_override = (
            (label, badge_color) if idle_stage >= 1 else None
        )
        self._bubble_meta_override = meta_text if idle_stage >= 1 else None

    def _render_history(self, records: list[dict[str, Any]]) -> None:
        self._bubble_height = self._bounded_height(
            self.EXPANDED_HEIGHT, self.EXPANDED_HEIGHT
        )
        self._height = self._bubble_height + self._mascot_area_height()
        inner_left, inner_width = self._text_width()
        body_bottom = float(self._bubble_height - self.TAIL_ZONE)
        viewport_top = float(self.OUTER_MARGIN + self.PAD_TOP)
        viewport = QRectF(
            float(inner_left),
            viewport_top,
            float(inner_width),
            max(1.0, body_bottom - self.PAD_BOTTOM - viewport_top),
        )
        self._history_viewport = viewport
        line_height = _line_height(self._body_font)
        rows: list[tuple[dict[str, Any], list[str], float]] = []
        total = 0.0
        for record in records:
            thought = self._thought_text(record)
            lines = _wrap_text(thought, self._body_font, inner_width)
            row_height = (
                self.HEADER_HEIGHT
                + self.HEADER_GAP
                + len(lines) * line_height
            )
            rows.append((record, lines, float(row_height)))
            total += float(row_height)
            total += float(self.ROW_GAP)
        if rows:
            total -= float(self.ROW_GAP)
        self._history_rows = rows
        self._history_max_scroll = max(0.0, total - viewport.height())
        if self._history_scroll is None:
            self._history_scroll = self._history_max_scroll
            self._history_target_scroll = self._history_max_scroll
        else:
            self._history_scroll = max(
                0.0, min(float(self._history_scroll), self._history_max_scroll)
            )
            if self._history_target_scroll is None:
                self._history_target_scroll = self._history_scroll
            else:
                self._history_target_scroll = max(
                    0.0,
                    min(float(self._history_target_scroll), self._history_max_scroll),
                )
        self._refresh_history_visibility()

    def _refresh_history_visibility(self) -> None:
        self._visible_texts = []
        self._visible_thought_texts = []
        self._visible_badges = []
        if self._layout_mode != "history" or not self._history_rows:
            return
        top = float(self._history_scroll or 0.0)
        bottom = top + self._history_viewport.height()
        cursor = float(self._history_viewport.top()) - top
        for record, lines, row_height in self._history_rows:
            row_top = cursor
            row_bottom = cursor + row_height
            if row_bottom > float(self._history_viewport.top()) + 0.01 and row_top < float(
                self._history_viewport.bottom()
            ) - 0.01:
                label, tag = action_label(record.get("action"))
                self._visible_badges.append(
                    (label, ACTION_COLORS.get(tag, ACTION_COLORS["other"]))
                )
                text = self._thought_text(record)
                self._visible_thought_texts.append(text)
                self._visible_texts.extend([label, format_meta(record), text])
            cursor = row_bottom + float(self.ROW_GAP)
        # 保持与 top/bottom 的显式关联，便于阅读（滚动位置本身来自同一状态）。
        _ = (top, bottom)

    def _layout_controls(self) -> None:
        voice_label = (
            f"语音{self._current_volume()}%" if self._voice_enabled() else "静音"
        )
        labels: list[tuple[str, str]] = [
            ("pin", "置顶"),
            ("alpha", "透明"),
            ("sync", "同步B" if self._interrupt_enabled() else "同步A"),
            ("mode", "收起" if self._expanded else "展开"),
            ("voice", voice_label),
            ("volume_down", "音-"),
            ("volume_up", "音+"),
            ("minus", "A-"),
            ("plus", "A+"),
            ("clear", "清空"),
            ("close", "×"),
        ]
        metrics = QFontMetricsF(self._control_font)
        bar_pad = 5.0
        gap = 2.0
        pad_x = 4.0
        available = max(40.0, float(self._width) - 2 * self.OUTER_MARGIN - 4.0)

        def measure(pad: float, spacing: float) -> tuple[list[float], float]:
            widths = [
                float(metrics.horizontalAdvance(text)) + 2.0 * pad
                for _key, text in labels
            ]
            total = sum(widths) + spacing * (len(labels) - 1) + 2.0 * bar_pad
            return widths, total

        widths, total = measure(pad_x, gap)
        if total > available:
            pad_x, gap = 2.0, 0.0
            widths, total = measure(pad_x, gap)
        if total > available:
            bar_pad = 2.0
            widths, total = measure(pad_x, gap)

        bar_right = float(self._width - self.OUTER_MARGIN - 2)
        bar_left = max(float(self.OUTER_MARGIN + 2), bar_right - total)
        bar_top = float(self.OUTER_MARGIN + 3)
        self._control_bar_rect = QRectF(bar_left, bar_top, total, 30.0)
        boxes: dict[str, QRectF] = {}
        cursor = bar_left + bar_pad
        for (key, _text), button_width in zip(labels, widths):
            boxes[key] = QRectF(cursor, bar_top + 2.0, button_width, 26.0)
            cursor += button_width + gap
        self._control_labels = {key: text for key, text in labels}
        self._control_boxes = boxes

    def _control_at(self, x: float, y: float) -> str | None:
        if not self._controls_visible:
            return None
        for name, rect in self._control_boxes.items():
            if rect.contains(QPointF(x, y)):
                return name
        return None

    def _control_foreground(self, key: str) -> str:
        if key == "pin" and self._topmost:
            return CONTROL_ACTIVE
        if key == "voice" and self._voice_enabled():
            return CONTROL_ACTIVE
        if key == "sync" and self._interrupt_enabled():
            return CONTROL_ACTIVE
        return CONTROL_FG

    # ------------------------------------------------------------------ 绘制
    @staticmethod
    def _scaled_rect_about_center(rect: QRectF, scale: float) -> QRectF:
        center = rect.center()
        width = rect.width() * scale
        height = rect.height() * scale
        return QRectF(
            center.x() - width / 2.0,
            center.y() - height / 2.0,
            width,
            height,
        )

    def _draw_background(self, painter: QPainter) -> None:
        mascot_rect = self._mascot_rect()
        if self._has_mascot() and mascot_rect is not None:
            self._paint_whale_decorations(painter, mascot_rect)

        bubble_visible = not (self._bubble_hidden and self._has_mascot())
        if bubble_visible:
            body_rect = self._body_rect()
            big_rect, small_rect = self._tail_rects()
            big_scale, small_scale = self._idle_tail_scales()
            if big_scale != 1.0:
                big_rect = self._scaled_rect_about_center(big_rect, big_scale)
            if small_scale != 1.0:
                small_rect = self._scaled_rect_about_center(
                    small_rect, small_scale
                )

            _paint_round_shadow(painter, body_rect, float(self.RADIUS))
            _paint_ellipse_shadow(painter, big_rect)
            _paint_ellipse_shadow(painter, small_rect)

            pen = QPen(QColor(OUTLINE))
            pen.setWidthF(float(self.OUTLINE_WIDTH))
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.setBrush(QColor(BUBBLE_BG))
            painter.drawPath(_rounded_path(body_rect, float(self.RADIUS)))
            painter.drawEllipse(big_rect)
            painter.drawEllipse(small_rect)

        if self._has_mascot() and mascot_rect is not None:
            self._paint_mascot(painter, mascot_rect)

    @staticmethod
    def _paint_star(
        painter: QPainter, center: QPointF, radius: float, color: QColor
    ) -> None:
        path = QPainterPath()
        for index in range(8):
            angle = -math.pi / 2.0 + index * math.pi / 4.0
            reach = radius if index % 2 == 0 else radius * 0.36
            point = QPointF(
                center.x() + math.cos(angle) * reach,
                center.y() + math.sin(angle) * reach,
            )
            if index == 0:
                path.moveTo(point)
            else:
                path.lineTo(point)
        path.closeSubpath()
        painter.fillPath(path, color)

    def _paint_whale_decorations(
        self, painter: QPainter, mascot_rect: QRectF
    ) -> None:
        """鲸鱼周围轻量水波、气泡与星点；不创建额外窗口。"""

        center = mascot_rect.center()
        phase = self._idle_elapsed
        painter.save()
        # 两条柔和的水波波纹，贴近小鲸鱼下方，跟随待机轻微起伏。
        for index, (lift, alpha, width) in enumerate(
            ((0.0, 135, 3.0), (5.0, 78, 2.2))
        ):
            left = center.x() - mascot_rect.width() * 0.92
            right = center.x() + mascot_rect.width() * 0.92
            y = (
                mascot_rect.bottom()
                - 2.0
                - lift
                + math.sin(phase * 1.8 + index * 1.3) * 1.5
            )
            wave = QPainterPath()
            wave.moveTo(left, y)
            wave.cubicTo(
                left + (right - left) * 0.30,
                y - 6.0,
                left + (right - left) * 0.70,
                y + 6.0,
                right,
                y,
            )
            pen = QPen(QColor(147, 197, 253, alpha))
            pen.setWidthF(width)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(wave)

        # 透明小气泡缓慢上升，使用确定性相位避免闪烁。
        for index, (rel_x, radius, alpha) in enumerate(
            ((-0.58, 5.0, 135), (0.62, 3.8, 115), (0.38, 2.8, 95))
        ):
            bob = math.sin(phase * 1.2 + index * 1.7) * 3.0
            cx = max(
                float(self.OUTER_MARGIN - 4),
                min(
                    float(self._width - self.OUTER_MARGIN + 4),
                    center.x() + rel_x * mascot_rect.width(),
                ),
            )
            cy = mascot_rect.top() + mascot_rect.height() * (0.30 + index * 0.20) + bob
            cy = max(2.0, cy)
            bubble = QRectF(
                cx - radius, cy - radius, radius * 2.0, radius * 2.0
            )
            painter.setPen(QPen(QColor(96, 165, 250, alpha), 1.4))
            fill = QColor(191, 219, 254)
            fill.setAlpha(52)
            painter.setBrush(fill)
            painter.drawEllipse(bubble)

        # 星点光斑：位置跟着小鲸鱼左右镜像，亮度随待机呼吸。
        star_side = 1.0 if self._mirrored else -1.0
        twinkle = 0.72 + 0.28 * math.sin(phase * 2.0)
        for index, (rel_x, rel_y, radius) in enumerate(
            ((0.72, 0.22, 5.0), (0.86, 0.52, 3.2), (0.56, 0.68, 2.6))
        ):
            sx = center.x() + star_side * mascot_rect.width() * rel_x * 0.75
            sy = mascot_rect.top() + mascot_rect.height() * rel_y
            sx = max(4.0, min(float(self._width - 4), sx))
            star_color = QColor(253, 230, 138, int(190 * twinkle))
            self._paint_star(
                painter,
                QPointF(sx, sy),
                radius * (0.8 + 0.25 * twinkle + index * 0.04),
                star_color,
            )
        painter.restore()

    def _paint_mascot(
        self, painter: QPainter, mascot_rect: QRectF
    ) -> None:
        pixmap = self._mascot_pixmap
        if pixmap is None or pixmap.isNull():
            return
        offset_y = self._mascot_draw_offset_y()
        tilt = self._idle_mascot_tilt()
        scale_x, scale_y = self._mascot_bounce_scale()
        center = mascot_rect.center()
        foot_y = mascot_rect.bottom()
        painter.save()
        painter.translate(center.x(), foot_y + offset_y)
        if abs(tilt) > 1e-9:
            painter.rotate(tilt)
        if abs(scale_x - 1.0) > 1e-9 or abs(scale_y - 1.0) > 1e-9:
            painter.scale(scale_x, scale_y)
        target = QRectF(
            -mascot_rect.width() / 2.0,
            -mascot_rect.height(),
            mascot_rect.width(),
            mascot_rect.height(),
        )
        painter.drawPixmap(target, pixmap, QRectF(pixmap.rect()))
        painter.restore()

    def _paint_controls(self, painter: QPainter) -> None:
        if not self._controls_visible:
            return
        bar_path = _rounded_path(self._control_bar_rect, 15.0)
        fill = QColor(CONTROL_BG)
        fill.setAlpha(236)
        border = QColor(CONTROL_OUTLINE)
        border.setAlpha(238)
        painter.fillPath(bar_path, fill)
        pen = QPen(border)
        pen.setWidthF(1.0)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(bar_path)

        control_metrics = QFontMetricsF(self._control_font)
        painter.setFont(self._control_font)
        for key, rect in self._control_boxes.items():
            text = self._control_labels.get(key, "")
            active = self._control_foreground(key) == CONTROL_ACTIVE
            if active:
                active_path = _rounded_path(rect.adjusted(0.5, 0.5, -0.5, -0.5), 12.0)
                highlight = QColor(29, 78, 216)
                highlight.setAlpha(32)
                painter.fillPath(active_path, highlight)
            color = QColor(self._control_foreground(key))
            painter.setPen(color)
            baseline = self._baseline_for_center(
                control_metrics, rect.top() + rect.height() / 2.0
            )
            painter.drawText(
                QPointF(
                    rect.left()
                    + (rect.width() - control_metrics.horizontalAdvance(text)) / 2.0,
                    baseline,
                ),
                text,
            )

        if self._grip_rect.isEmpty():
            return
        grip_pen = QPen(QColor(OUTLINE))
        grip_pen.setWidthF(1.8)
        grip_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(grip_pen)
        grip_right = self._grip_rect.right() - 2.0
        grip_bottom = self._grip_rect.bottom() - 2.0
        for offset in (11.0, 18.0):
            painter.drawLine(
                QPointF(grip_right, grip_bottom - offset),
                QPointF(grip_right - offset, grip_bottom),
            )

    def paintEvent(self, event: Any) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        painter.setRenderHints(
            QPainter.RenderHint.Antialiasing
            | QPainter.RenderHint.TextAntialiasing
            | QPainter.RenderHint.SmoothPixmapTransform,
            True,
        )
        try:
            self._draw_background(painter)
            inner_left, _ = self._text_width()
            body_rect = self._body_rect()
            painter.save()
            painter.setClipRect(body_rect.adjusted(1.0, 1.0, -1.0, -1.0))
            if self._layout_mode == "placeholder":
                self._paint_lines(
                    painter,
                    self._content_lines,
                    inner_left,
                    self._content_text_top,
                    self._body_font,
                    META_COLOR,
                )
            elif self._layout_mode == "bubble" and self._content_record is not None:
                self._paint_record_header(
                    painter,
                    self._content_record,
                    inner_left,
                    self._content_header_y,
                    badge_override=self._bubble_badge_override,
                    meta_override=self._bubble_meta_override,
                )
                self._paint_lines(
                    painter,
                    self._content_lines,
                    inner_left,
                    self._content_text_top,
                    self._body_font,
                    TEXT_COLOR,
                )
            elif self._layout_mode == "history":
                painter.save()
                painter.setClipRect(self._history_viewport)
                y = self._history_viewport.top() - float(self._history_scroll or 0.0)
                for record, lines, row_height in self._history_rows:
                    self._paint_record_header(painter, record, inner_left, y)
                    self._paint_lines(
                        painter,
                        lines,
                        inner_left,
                        y + self.HEADER_HEIGHT + self.HEADER_GAP,
                        self._body_font,
                        TEXT_COLOR,
                    )
                    y += row_height + self.ROW_GAP
                painter.restore()
            painter.restore()
            self._paint_controls(painter)
        finally:
            painter.end()

    # ------------------------------------------------------------------ 日志轮询
    def start(self) -> None:
        if self._closed:
            return
        self._poll_log()
        self._poll_timer.start(self.POLL_MS)

    def _show_placeholder(self, text: str) -> None:
        self._placeholder_text = text
        self._expanded = False
        self._clear_typewriter_state()
        self._records.clear()
        self._record_tokens.clear()
        self._token_to_record.clear()
        self._tts_inflight.clear()
        self._tts_busy = False
        self._active_token = None
        self._display_record = None
        self._history_scroll = None
        self._history_target_scroll = None
        self._scroll_timer.stop()
        self._reset_idle_state()
        self._render()

    def _poll_log(self) -> None:
        if self._closed:
            return
        first_poll = not self._initial_poll_done
        try:
            records, reset, exists = self.tail.poll()
            if not exists:
                if self._missing is not True or reset or self._records:
                    self._missing = True
                    self._show_placeholder(
                        "等待思路日志出现…\n" + str(self.log_path)
                    )
            else:
                self._missing = False
                if reset:
                    self._show_placeholder("思路日志已重置，等待新思路…")
                if records:
                    self._placeholder_text = None
                    items: list[tuple[dict[str, Any], int]] = []
                    for record in records:
                        token = self._bind_record_token(record)
                        items.append((record, token))
                    self._history_scroll = None
                    self._history_target_scroll = None
                    self._scroll_timer.stop()
                    if first_poll:
                        # 启动时的历史直接显示全文，不播放打字动画，也不朗读。
                        self._clear_typewriter_state()
                        self._display_record = self._records[-1]
                        self._active_token = self._token_for_record(
                            self._display_record
                        )
                        self._render()
                    else:
                        self._on_new_records(items)
        except Exception:  # noqa: BLE001 - 悬浮窗不得因读日志异常退出
            pass
        finally:
            self._initial_poll_done = True
            self._update_idle_state()

    # ------------------------------------------------------------------ 悬停控制条
    def _set_controls_visible(self, visible: bool) -> None:
        if self._closed:
            return
        self._controls_visible = bool(visible)
        self.update()

    def _show_controls(self, _event: Any = None) -> None:
        if self._closed or (self._bubble_hidden and self._has_mascot()):
            return
        self._cancel_hide_job()
        self._layout_controls()
        self._set_controls_visible(True)

    def _cancel_hide_job(self) -> None:
        self._hide_timer.stop()

    def _schedule_hide_controls(self, _event: Any = None) -> None:
        if self._closed:
            return
        self._hide_timer.start(self.HIDE_DELAY_MS)

    def _cursor_global_pos(self) -> QPoint:
        return QCursor.pos()

    def _pointer_inside_window(self) -> bool:
        point = self._cursor_global_pos()
        return (
            self._x <= point.x() < self._x + self._width
            and self._y <= point.y() < self._y + self._height
        )

    def _hide_controls_if_outside(self) -> None:
        if self._closed:
            return
        if not self._pointer_inside_window():
            self._set_controls_visible(False)

    def _invoke_control(self, name: str) -> None:
        actions = {
            "pin": self.toggle_topmost,
            "alpha": self.cycle_alpha,
            "sync": self.toggle_sync_mode,
            "mode": self.toggle_mode,
            "voice": self.toggle_voice,
            "volume_down": self.decrease_volume,
            "volume_up": self.increase_volume,
            "minus": self.decrease_font,
            "plus": self.increase_font,
            "clear": self.clear_view,
            "close": self.close,
        }
        action = actions.get(name)
        if action is not None:
            action()

    def toggle_topmost(self) -> None:
        if self._closed:
            return
        self._topmost = not self._topmost
        was_visible = self.isVisible()
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, self._topmost)
        if was_visible:
            self.show()
        self.update()

    def _voice_enabled(self) -> bool:
        return bool(getattr(self._tts, "enabled", False))

    def _interrupt_enabled(self) -> bool:
        settings = getattr(self._tts, "settings", None)
        if settings is not None and hasattr(settings, "interrupt"):
            return bool(settings.interrupt)
        return bool(self._sync_interrupt_fallback)

    def toggle_sync_mode(self) -> None:
        """切换 A（当前句播完再播最新）与 B（新句立即打断）。"""

        if self._closed:
            return
        new_value = not self._interrupt_enabled()
        try:
            settings = getattr(self._tts, "settings", None)
            if settings is not None and hasattr(settings, "interrupt"):
                self._tts.settings = dataclass_replace(
                    settings, interrupt=new_value
                )
            else:
                self._sync_interrupt_fallback = new_value
        except Exception as exc:  # noqa: BLE001
            print(
                f"[thought_overlay] 切换同步模式失败：{exc}",
                file=sys.stderr,
                flush=True,
            )
            return
        self._layout_controls()
        self.update()

    def _current_volume(self) -> int:
        try:
            value = int(getattr(self._tts, "volume", DEFAULT_TTS_VOLUME))
        except (TypeError, ValueError, OverflowError):
            value = DEFAULT_TTS_VOLUME
        return max(MIN_TTS_VOLUME, min(MAX_TTS_VOLUME, value))

    def adjust_volume(self, delta: int) -> int:
        """调节当前语音音量；静音时只改数值，不自动取消静音。"""

        if self._closed:
            return self._current_volume()
        try:
            adjust = getattr(self._tts, "adjust_volume", None)
            if callable(adjust):
                adjust(delta)
            else:
                setter = getattr(self._tts, "set_volume", None)
                if callable(setter):
                    setter(self._current_volume() + int(delta))
        except Exception as exc:  # noqa: BLE001 - 音量异常不能退出悬浮窗
            print(
                f"[thought_overlay] 调节语音音量失败：{exc}",
                file=sys.stderr,
                flush=True,
            )
        if not self._closed:
            self._layout_controls()
            self.update()
        return self._current_volume()

    def increase_volume(self) -> int:
        return self.adjust_volume(self.VOLUME_STEP)

    def decrease_volume(self) -> int:
        return self.adjust_volume(-self.VOLUME_STEP)

    def _voice_zone_at(self, x: float, y: float) -> bool:
        if not self._controls_visible:
            return False
        point = QPointF(x, y)
        for key in ("voice", "volume_down", "volume_up"):
            rect = self._control_boxes.get(key)
            if rect is not None and rect.contains(point):
                return True
        return False

    def toggle_voice(self) -> None:
        """一键切换语音开启/静音；静音会由语音线程立刻停止当前播放。"""

        try:
            toggle = getattr(self._tts, "toggle", None)
            if callable(toggle):
                toggle()
            else:
                self._tts.set_enabled(not self._voice_enabled())
        except Exception as exc:  # noqa: BLE001
            print(f"[thought_overlay] 切换语音失败：{exc}", file=sys.stderr, flush=True)
        if not self._closed:
            self._reset_idle_state()
            if not self._voice_enabled():
                # 手动静音：语音线程负责立刻停止；气泡直接追赶到最新记录全文。
                self._tts_inflight.clear()
                self._tts_busy = False
                if self._records:
                    self._reveal_latest_now()
                else:
                    self._clear_typewriter_state()
                    self._render()
            else:
                # 从静音恢复：若刚好处于待机垫场，立即回到真实记录。
                self._render()
            self._layout_controls()
            self.update()
            self._update_idle_state()

    def cycle_alpha(self) -> None:
        if self._closed:
            return
        self._alpha_index = (self._alpha_index + 1) % len(self.ALPHA_LEVELS)
        self._window_opacity = float(self.ALPHA_LEVELS[self._alpha_index])
        self.setWindowOpacity(self._window_opacity)
        self.update()

    def toggle_mode(self) -> None:
        if self._closed:
            return
        self._anchor_bottom = self._y + self._height
        # 展开时显示完整历史；切回收起态后直接显示最新一句全文，不重放动画。
        self._clear_typewriter_state()
        self._expanded = not self._expanded
        if self._records and not self._expanded:
            current = (
                self._token_to_record.get(self._active_token)
                if self._active_token is not None
                else None
            )
            self._display_record = current or self._records[-1]
            self._active_token = self._token_for_record(self._display_record)
        self._history_scroll = None
        self._history_target_scroll = None
        self._scroll_timer.stop()
        self._update_idle_state()
        self._render()

    def _set_font_size(self, new_size: int) -> None:
        new_size = max(self.MIN_FONT_SIZE, min(self.MAX_FONT_SIZE, int(new_size)))
        if new_size == self._font_size:
            return
        self._font_size = new_size
        self._body_font = self._make_font(self._font_size)
        self._history_scroll = None
        self._history_target_scroll = None
        self._scroll_timer.stop()
        self._render()

    def increase_font(self) -> None:
        self._set_font_size(self._font_size + 1)

    def decrease_font(self) -> None:
        self._set_font_size(self._font_size - 1)

    def clear_view(self) -> None:
        self._show_placeholder(DEFAULT_PLACEHOLDER)

    def _shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._poll_timer.stop()
        self._hide_timer.stop()
        self._scroll_timer.stop()
        self._cancel_pending_mascot_click()
        self._mascot_anim_timer.stop()
        self._reset_idle_state()
        self._clear_typewriter_state()
        tts = getattr(self, "_tts", None)
        close_tts = getattr(tts, "close", None)
        if callable(close_tts):
            try:
                close_tts()
            except Exception as exc:  # noqa: BLE001
                print(f"[thought_overlay] 关闭语音失败：{exc}", file=sys.stderr, flush=True)

    def close(self) -> bool:  # type: ignore[override]
        if self._closed:
            return True
        self._shutdown()
        self.hide()
        return bool(super().close())

    def closeEvent(self, event: Any) -> None:  # noqa: N802
        self._shutdown()
        event.accept()

    # ------------------------------------------------------------------ 平滑历史滚动
    def _scroll_history(self, steps: int) -> None:
        if not self._expanded or not self._records:
            return
        if self._history_target_scroll is None:
            self._history_target_scroll = float(self._history_scroll or 0.0)
        target = float(self._history_target_scroll) + float(steps) * self.SCROLL_STEP_PX
        target = max(0.0, min(self._history_max_scroll, target))
        self._history_target_scroll = target
        if self._history_scroll is None:
            self._history_scroll = target
        if abs(target - self._history_scroll) < 0.5:
            self._history_scroll = target
            self._scroll_timer.stop()
            self._refresh_history_visibility()
            self.update()
            return
        if not self._scroll_timer.isActive():
            self._scroll_timer.start()

    def _scroll_tick(self) -> None:
        if self._closed:
            self._scroll_timer.stop()
            return
        if self._history_target_scroll is None or self._history_scroll is None:
            self._scroll_timer.stop()
            return
        difference = self._history_target_scroll - self._history_scroll
        if abs(difference) < 0.5:
            self._history_scroll = self._history_target_scroll
            self._scroll_timer.stop()
        else:
            self._history_scroll += difference * 0.35
        self._refresh_history_visibility()
        self.update()

    def _on_mousewheel(self, event: Any) -> str:
        if self._closed:
            return "break"
        delta = 0
        raw_delta = getattr(event, "delta", None)
        if raw_delta is not None:
            delta = int(raw_delta or 0)
        if not delta and hasattr(event, "angleDelta"):
            try:
                delta = int(event.angleDelta().y())
            except Exception:
                delta = 0
        if delta:
            x, y = self._event_local_xy(event)
            if self._has_mascot() and self._in_mascot(x, y):
                self._resize_mascot_by_wheel(delta)
                return "break"
            if self._voice_zone_at(x, y):
                self.adjust_volume(
                    self.VOLUME_STEP if delta > 0 else -self.VOLUME_STEP
                )
                return "break"
            if self._expanded and self._records:
                self._scroll_history(-1 if delta > 0 else 1)
        return "break"

    def _resize_mascot_by_wheel(self, delta: int) -> None:
        """滚轮悬停小鲸鱼时以 8px 步进缩放；底边锚点保持不变。"""

        if self._closed or not self._has_mascot() or not delta:
            return
        target = self._mascot_target_size + (
            MASCOT_WHEEL_STEP if delta > 0 else -MASCOT_WHEEL_STEP
        )
        target = max(self.MIN_MASCOT_SIZE, min(self.MAX_MASCOT_SIZE, target))
        if target == self._mascot_target_size:
            return
        self._anchor_bottom = self._y + self._height
        self._mascot_target_size = target
        self._load_mascot(self._mascot_path, target)
        self._render()

    # ------------------------------------------------------------------ 鼠标事件
    @staticmethod
    def _event_local_xy(event: Any) -> tuple[float, float]:
        position = getattr(event, "position", None)
        if callable(position):
            point = position()
            return float(point.x()), float(point.y())
        x = getattr(event, "x", 0)
        y = getattr(event, "y", 0)
        if callable(x):
            x = x()
        if callable(y):
            y = y()
        return float(x or 0), float(y or 0)

    @staticmethod
    def _event_global_xy(event: Any) -> tuple[float, float]:
        position = getattr(event, "globalPosition", None)
        if callable(position):
            point = position()
            return float(point.x()), float(point.y())
        if hasattr(event, "x_root") or hasattr(event, "y_root"):
            return float(getattr(event, "x_root", 0) or 0), float(
                getattr(event, "y_root", 0) or 0
            )
        global_x = getattr(event, "globalX", None)
        global_y = getattr(event, "globalY", None)
        if callable(global_x):
            global_x = global_x()
        if callable(global_y):
            global_y = global_y()
        if global_x is not None or global_y is not None:
            return float(global_x or 0), float(global_y or 0)
        return ThoughtOverlay._event_local_xy(event)

    def _is_in_bubble(self, x: float, y: float) -> bool:
        if self._bubble_hidden and self._has_mascot():
            return False
        return (
            self.OUTER_MARGIN <= x <= self._width - self.OUTER_MARGIN
            and self.OUTER_MARGIN <= y <= self._bubble_height - self.TAIL_ZONE
        )

    def _in_mascot(self, x: float, y: float) -> bool:
        rect = self._mascot_rect()
        return rect is not None and rect.contains(QPointF(x, y))

    def _in_grip(self, x: float, y: float) -> bool:
        return (
            not self._bubble_hidden
            and not self._grip_rect.isEmpty()
            and self._grip_rect.contains(QPointF(x, y))
        )

    def _cancel_pending_mascot_click(self) -> None:
        self._mascot_click_timer.stop()
        self._pending_mascot_click = False

    def _finish_mascot_click(self) -> None:
        if self._closed or not self._pending_mascot_click:
            return
        self._pending_mascot_click = False
        self._drag_mode = None
        self.toggle_bubble_visibility()

    def toggle_bubble_visibility(self) -> None:
        """单击小鲸鱼时只隐藏/恢复气泡；气泡隐藏后不干扰游戏。"""

        if self._closed or not self._has_mascot():
            return
        self._anchor_bottom = self._y + self._height
        self._bubble_hidden = not self._bubble_hidden
        self._cancel_pending_mascot_click()
        self._clear_typewriter_state()
        if self._bubble_hidden:
            self._expanded = False
            self._controls_visible = False
            self._reset_idle_state()
        else:
            self._history_scroll = None
            self._history_target_scroll = None
            self._scroll_timer.stop()
        self._render()
        if not self._bubble_hidden:
            self._update_idle_state()

    def _toggle_history_visible(self) -> None:
        if self._closed:
            return
        if self._bubble_hidden and self._has_mascot():
            self._bubble_hidden = False
            self._clear_typewriter_state()
            self._expanded = False
            self._render()
        self.toggle_mode()

    def _show_context_menu(self, global_pos: Any = None) -> None:
        if self._closed:
            return
        if global_pos is None:
            position = self._cursor_global_pos()
        elif isinstance(global_pos, (tuple, list)):
            position = QPoint(int(global_pos[0]), int(global_pos[1]))
        elif isinstance(global_pos, QPoint):
            position = global_pos
        else:
            position = QPoint(global_pos)
        menu = self._build_context_menu()
        self._context_menu = menu
        menu.exec(position)

    def _build_context_menu(self) -> QMenu:
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background-color: #ffffff; color: #24346b; "
            "border: 1px solid #b8c7eb; padding: 4px; } "
            "QMenu::item { padding: 5px 16px; border-radius: 4px; } "
            "QMenu::item:selected { background-color: #edf2ff; } "
            "QMenu::item:disabled { color: #9ca3af; }"
        )
        voice_action = menu.addAction(
            "静音语音" if self._voice_enabled() else "开启语音"
        )
        voice_action.triggered.connect(
            lambda checked=False: self.toggle_voice()
        )
        interrupt = self._interrupt_enabled()
        if interrupt:
            sync_text = "同步模式：切换为 A（播完当前句）"
        else:
            sync_text = "同步模式：切换为 B（新句立即打断）"
        sync_action = menu.addAction(sync_text)
        sync_action.triggered.connect(
            lambda checked=False: self.toggle_sync_mode()
        )
        history_action = menu.addAction(
            "收起历史" if self._expanded else "展开历史"
        )
        history_action.triggered.connect(
            lambda checked=False: self._toggle_history_visible()
        )
        bubble_text = "显示气泡" if self._bubble_hidden else "隐藏气泡"
        bubble_action = menu.addAction(bubble_text)
        bubble_action.setEnabled(self._has_mascot())
        bubble_action.triggered.connect(
            lambda checked=False: self.toggle_bubble_visibility()
        )
        menu.addSeparator()
        close_action = menu.addAction("关闭悬浮窗")
        close_action.triggered.connect(lambda checked=False: self.close())
        return menu

    def _on_double_click(self, event: Any) -> str:
        """双击气泡切换历史；双击小鲸鱼同样切换历史，单击则点击判定的另一半。"""

        if self._closed:
            return "break"
        x, y = self._event_local_xy(event)
        if self._controls_visible:
            if self._control_at(x, y) is not None:
                self._drag_mode = None
                return "break"
            if self._in_grip(x, y):
                return "break"
        if self._has_mascot() and self._in_mascot(x, y):
            self._cancel_pending_mascot_click()
            self._drag_mode = None
            self._drag_moved = False
            self._press_mascot = False
            self._toggle_history_visible()
            return "break"
        if self._is_in_bubble(x, y):
            self._cancel_pending_mascot_click()
            self._drag_mode = None
            self.toggle_mode()
        return "break"

    def _on_press(self, event: Any) -> str:
        if self._closed:
            return "break"
        x, y = self._event_local_xy(event)
        global_x, global_y = self._event_global_xy(event)
        if self._bubble_hidden and self._has_mascot():
            self._cancel_pending_mascot_click()
            self._press_origin = (global_x, global_y)
            self._drag_moved = False
            self._press_mascot = self._in_mascot(x, y)
            if self._press_mascot:
                self._start_mascot_bounce()
                self._drag_mode = "move"
                self._move_dx = global_x - self._x
                self._move_dy = global_y - self._y
            else:
                self._drag_mode = None
            return "break"
        self._cancel_pending_mascot_click()
        if self._controls_visible:
            name = self._control_at(x, y)
            if name is not None:
                self._drag_mode = None
                self._invoke_control(name)
                return "break"
            if self._in_grip(x, y):
                self._press_origin = (global_x, global_y)
                self._drag_moved = False
                self._press_mascot = False
                self._drag_mode = "resize"
                self._resize_origin = (global_x, self._width)
                return "break"
        self._press_origin = (global_x, global_y)
        self._drag_moved = False
        self._press_mascot = self._in_mascot(x, y)
        if self._press_mascot:
            self._start_mascot_bounce()
        self._drag_mode = "move"
        self._move_dx = global_x - self._x
        self._move_dy = global_y - self._y
        return "break"

    def _on_drag(self, event: Any) -> str:
        if self._closed or self._drag_mode is None:
            return "break"
        if self._drag_mode == "move":
            if self._move_dx is None or self._move_dy is None:
                return "break"
            global_x, global_y = self._event_global_xy(event)
            if self._press_origin is not None:
                dx = global_x - self._press_origin[0]
                dy = global_y - self._press_origin[1]
                if math.hypot(dx, dy) > self.MASCOT_CLICK_MOVE_THRESHOLD:
                    self._drag_moved = True
            else:
                self._drag_moved = True
            new_x = int(round(global_x - self._move_dx))
            new_y = int(round(global_y - self._move_dy))
            self._x, self._y = clamp_to_virtual_desktop(
                new_x, new_y, self._width, self._height
            )
            self._anchor_bottom = self._y + self._height
            self._apply_geometry()
            return "break"
        if self._drag_mode == "resize" and self._resize_origin is not None:
            self._drag_moved = True
            global_x, _global_y = self._event_global_xy(event)
            start_x, start_width = self._resize_origin
            available = self._available_geometry_for_window()
            max_width = max(self.MIN_WIDTH, available.width() - 24)
            new_width = start_width + int(round(global_x - start_x))
            new_width = max(self.MIN_WIDTH, min(max_width, new_width))
            if new_width != self._width:
                self._width = new_width
                self._history_scroll = None
                self._history_target_scroll = None
                self._scroll_timer.stop()
                self._render()
        return "break"

    def _on_release(self, _event: Any) -> str:
        mode = self._drag_mode
        moved = self._drag_moved
        mascot_press = self._press_mascot
        if mode == "move" and mascot_press and not moved:
            self._pending_mascot_click = True
            self._mascot_click_timer.start(self.MASCOT_CLICK_DELAY_MS)
        elif mode == "move" and moved:
            self._snap_to_screen_edges()
            self._save_position_state()
        elif mode == "resize" and moved:
            self._save_position_state()
        self._drag_mode = None
        self._resize_origin = None
        self._move_dx = None
        self._move_dy = None
        self._press_origin = None
        self._drag_moved = False
        self._press_mascot = False
        return "break"

    # ------------------------------------------------------------------ Qt 事件 -> 内部处理
    def enterEvent(self, event: Any) -> None:  # noqa: N802
        self._show_controls()
        super().enterEvent(event)

    def leaveEvent(self, event: Any) -> None:  # noqa: N802
        self._schedule_hide_controls()
        super().leaveEvent(event)

    def mousePressEvent(self, event: Any) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._on_press(event)
            event.accept()
            return
        if event.button() == Qt.MouseButton.RightButton:
            self._cancel_pending_mascot_click()
            self._drag_mode = None
            gx, gy = self._event_global_xy(event)
            self._show_context_menu(QPoint(int(round(gx)), int(round(gy))))
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event: Any) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._on_double_click(event)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event: Any) -> None:  # noqa: N802
        if self._drag_mode is not None:
            self._on_drag(event)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: Any) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._on_release(event)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event: Any) -> None:  # noqa: N802
        self._on_mousewheel(event)
        event.accept()


# --------------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Balatro 实时漫画思考气泡（Qt6）")
    parser.add_argument(
        "--log",
        default=None,
        help="JSONL 日志路径（默认 BALATRO_THOUGHT_LOG_PATH 或项目根 live_thoughts.jsonl）",
    )
    parser.add_argument(
        "--mascot",
        default=None,
        help="挂件 PNG 路径（默认 BALATRO_MASCOT_PATH 或 assets/whale_mascot.png；不存在时回退纯气泡）",
    )
    args = parser.parse_args(argv)

    mutex = acquire_overlay_mutex()
    if mutex is None:
        return 0

    try:
        app = QApplication.instance() or QApplication(sys.argv[:1])
        app.setApplicationName("BalatroBot Thought Overlay")
        overlay = ThoughtOverlay(
            app, thought_log_path(args.log), mascot=args.mascot
        )
        overlay.show()
        overlay.start()
        return int(app.exec())
    except Exception as exc:  # noqa: BLE001
        print(f"[thought_overlay] 启动失败: {exc}", file=sys.stderr)
        return 1
    finally:
        release_overlay_mutex(mutex)


if __name__ == "__main__":
    raise SystemExit(main())
