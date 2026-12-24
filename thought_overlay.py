"""只读的 Balatro 实时中文思路悬浮窗（标准库 tkinter）。

启动时抢占 ``Local\\BalatroBotThoughtOverlay`` 互斥量保证单实例；
每 250ms 增量读取 thought_log 写出的 JSONL，不修改日志文件。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Mapping

try:
    import tkinter as tk
except Exception:  # pragma: no cover - 仅影响无 tkinter 环境的启动提示
    tk = None  # type: ignore[assignment]

from thought_log import (
    acquire_overlay_mutex,
    release_overlay_mutex,
    thought_log_path,
)


BG = "#0d1117"
BAR_BG = "#161b22"
BORDER = "#30363d"
FG = "#e6edf3"
MUTED = "#8b949e"
ACCENT = "#58a6ff"

ACTION_COLORS: dict[str, str] = {
    "play": "#7ee787",      # 出牌：绿
    "discard": "#ffa657",   # 弃牌：橙
    "shop": "#f2cc60",      # 商店：金
    "reorder": "#d2a8ff",   # 重排：紫
    "select": "#79c0ff",    # 选盲 / 开局：浅蓝
    "other": "#c9d1d9",
}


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
    """把一条 JSONL 记录格式化为 ``[01:22:15 A3·R6 出牌] ...``。"""

    label, _ = action_label(record.get("action"))
    timestamp = str(record.get("ts") or "--:--:--")
    ante = _count_text(record.get("ante"))
    round_num = _count_text(record.get("round"))
    text = str(record.get("thought") or "").replace("\r", " ").replace("\n", " ")
    return f"[{timestamp} A{ante}·R{round_num} {label}] {text.strip()}"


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


class ThoughtOverlay:
    """无边框深色悬浮窗；只读日志，不写任何文件。"""

    POLL_MS = 250
    WIDTH = 420
    HEIGHT = 280
    MIN_WIDTH = 300
    MIN_HEIGHT = 150
    FONT_FAMILY = "Microsoft YaHei UI"
    BASE_FONT_SIZE = 11
    ALPHA_LEVELS = (0.92, 0.82, 0.68)

    def __init__(self, root: Any, log_path: str | os.PathLike[str]) -> None:
        if tk is None:
            raise RuntimeError("当前 Python 环境缺少 tkinter")
        self.root = root
        self.log_path = Path(log_path)
        self.tail = LogTail(self.log_path)
        self._closed = False
        self._font_size = self.BASE_FONT_SIZE
        self._topmost = True
        self._alpha_index = 0
        self._placeholder_active = True
        self._missing: bool | None = None
        self._move_dx: int | None = None
        self._move_dy: int | None = None
        self._resize_origin: tuple[int, int, int, int] | None = None

        self._configure_window()
        self._build_ui()
        self._position_initial()

    def _configure_window(self) -> None:
        self.root.configure(bg=BG)
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", 0.84)
        self.root.minsize(self.MIN_WIDTH, self.MIN_HEIGHT)

    def _bar_button(self, text: str) -> Any:
        button = tk.Label(
            self.bar,
            text=text,
            bg=BAR_BG,
            fg=FG,
            font=(self.FONT_FAMILY, 9),
            padx=6,
            pady=4,
            cursor="hand2",
        )
        button.pack(side="right", padx=1, pady=4)
        return button

    def _build_ui(self) -> None:
        self.frame = tk.Frame(
            self.root,
            bg=BG,
            highlightthickness=1,
            highlightbackground=BORDER,
        )
        self.frame.pack(fill="both", expand=True)

        self.bar = tk.Frame(self.frame, bg=BAR_BG, height=30)
        self.bar.pack(fill="x")
        self.bar.pack_propagate(False)
        self.title = tk.Label(
            self.bar,
            text=" 思路解说",
            bg=BAR_BG,
            fg=FG,
            font=(self.FONT_FAMILY, 9, "bold"),
            padx=4,
            cursor="fleur",
        )
        self.title.pack(side="left", fill="y")
        for widget in (self.bar, self.title):
            widget.bind("<ButtonPress-1>", self._start_move)
            widget.bind("<B1-Motion>", self._on_move)
            widget.bind("<ButtonRelease-1>", self._stop_move)

        self.close_button = self._bar_button("×")
        self.clear_button = self._bar_button("清空")
        self.plus_button = self._bar_button("A+")
        self.minus_button = self._bar_button("A-")
        self.alpha_button = self._bar_button("透明")
        self.pin_button = self._bar_button("置顶")
        self.close_button.bind("<Button-1>", lambda _event: self.close())
        self.clear_button.bind("<Button-1>", lambda _event: self.clear_view())
        self.plus_button.bind("<Button-1>", lambda _event: self.increase_font())
        self.minus_button.bind("<Button-1>", lambda _event: self.decrease_font())
        self.alpha_button.bind("<Button-1>", lambda _event: self.cycle_alpha())
        self.pin_button.bind("<Button-1>", lambda _event: self.toggle_topmost())
        self._update_pin_button()

        self.text = tk.Text(
            self.frame,
            bg=BG,
            fg=FG,
            insertbackground=FG,
            selectbackground="#264f78",
            bd=0,
            highlightthickness=0,
            wrap="word",
            padx=12,
            pady=8,
            font=(self.FONT_FAMILY, self._font_size),
            state="disabled",
            cursor="arrow",
        )
        self.text.pack(fill="both", expand=True)
        self.text.tag_configure("placeholder", foreground=MUTED)
        for tag, color in ACTION_COLORS.items():
            self.text.tag_configure(tag, foreground=color)

        self.grip = tk.Label(
            self.frame,
            text="◢",
            bg=BG,
            fg=MUTED,
            cursor="size_nw_se",
            font=(self.FONT_FAMILY, 9),
        )
        self.grip.place(relx=1.0, rely=1.0, anchor="se")
        self.grip.bind("<ButtonPress-1>", self._start_resize)
        self.grip.bind("<B1-Motion>", self._on_resize)
        self.grip.bind("<ButtonRelease-1>", self._stop_resize)

        self._show_placeholder(
            "等待第一句思路…\n"
            "调用带 thought 参数的 balatro 工具后，决策理由会实时显示在这里。"
        )

    def _position_initial(self) -> None:
        self.root.update_idletasks()
        screen_width = self.root.winfo_screenwidth()
        x = max(16, screen_width - self.WIDTH - 28)
        y = 48
        self.root.geometry(f"{self.WIDTH}x{self.HEIGHT}+{x}+{y}")

    def _update_pin_button(self) -> None:
        self.pin_button.configure(fg=ACCENT if self._topmost else MUTED)

    def _show_placeholder(self, text: str) -> None:
        self._placeholder_active = True
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("1.0", text, ("placeholder",))
        self.text.configure(state="disabled")

    def _append_records(self, records: list[Mapping[str, Any]]) -> None:
        if not records:
            return
        self.text.configure(state="normal")
        if self._placeholder_active:
            self.text.delete("1.0", "end")
            self._placeholder_active = False
        for record in records:
            _, tag = action_label(record.get("action"))
            self.text.insert("end", format_thought(record) + "\n", (tag,))
        self.text.configure(state="disabled")
        self.text.see("end")

    def start(self) -> None:
        self.root.after(0, self._poll_log)

    def _poll_log(self) -> None:
        if self._closed:
            return
        try:
            records, reset, exists = self.tail.poll()
            if not exists:
                if self._missing is not True:
                    self._missing = True
                    self._show_placeholder(
                        "等待思路日志出现…\n" + str(self.log_path)
                    )
            else:
                self._missing = False
                if reset:
                    self._show_placeholder("思路日志已重置，等待新思路…")
                self._append_records(records)
        except Exception:  # noqa: BLE001 - 悬浮窗不得因读日志异常退出
            pass
        finally:
            if not self._closed:
                self.root.after(self.POLL_MS, self._poll_log)

    # ---- 控制条 ----
    def toggle_topmost(self) -> None:
        self._topmost = not self._topmost
        self.root.attributes("-topmost", self._topmost)
        self._update_pin_button()

    def cycle_alpha(self) -> None:
        value = self.ALPHA_LEVELS[self._alpha_index % len(self.ALPHA_LEVELS)]
        self._alpha_index += 1
        self.root.attributes("-alpha", value)

    def increase_font(self) -> None:
        self._font_size = min(20, self._font_size + 1)
        self.text.configure(font=(self.FONT_FAMILY, self._font_size))

    def decrease_font(self) -> None:
        self._font_size = max(8, self._font_size - 1)
        self.text.configure(font=(self.FONT_FAMILY, self._font_size))

    def clear_view(self) -> None:
        self._show_placeholder("屏幕已清空，新思路会继续显示。")

    def close(self) -> None:
        self._closed = True
        self.root.destroy()

    # ---- 拖动与缩放 ----
    def _start_move(self, event: Any) -> None:
        self._move_dx = event.x_root - self.root.winfo_x()
        self._move_dy = event.y_root - self.root.winfo_y()

    def _on_move(self, event: Any) -> None:
        if self._move_dx is None or self._move_dy is None:
            return
        x = event.x_root - self._move_dx
        y = event.y_root - self._move_dy
        self.root.geometry(f"+{x}+{y}")

    def _stop_move(self, _event: Any) -> None:
        self._move_dx = None
        self._move_dy = None

    def _start_resize(self, event: Any) -> None:
        self._resize_origin = (
            event.x_root,
            event.y_root,
            self.root.winfo_width(),
            self.root.winfo_height(),
        )

    def _on_resize(self, event: Any) -> None:
        if self._resize_origin is None:
            return
        start_x, start_y, start_w, start_h = self._resize_origin
        width = max(self.MIN_WIDTH, start_w + event.x_root - start_x)
        height = max(self.MIN_HEIGHT, start_h + event.y_root - start_y)
        self.root.geometry(f"{width}x{height}")

    def _stop_resize(self, _event: Any) -> None:
        self._resize_origin = None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Balatro 实时中文思路悬浮窗")
    parser.add_argument(
        "--log",
        default=None,
        help="JSONL 日志路径（默认 BALATRO_THOUGHT_LOG_PATH 或项目根 live_thoughts.jsonl）",
    )
    args = parser.parse_args(argv)

    mutex = acquire_overlay_mutex()
    if mutex is None:
        return 0
    if tk is None:
        print("[thought_overlay] 当前 Python 缺少 tkinter，无法启动悬浮窗", file=sys.stderr)
        release_overlay_mutex(mutex)
        return 1

    try:
        root = tk.Tk()
        root.withdraw()
        overlay = ThoughtOverlay(root, thought_log_path(args.log))
        root.deiconify()
        root.lift()
        overlay.start()
        root.mainloop()
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"[thought_overlay] 启动失败: {exc}", file=sys.stderr)
        return 1
    finally:
        release_overlay_mutex(mutex)


if __name__ == "__main__":
    raise SystemExit(main())
