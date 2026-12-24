"""轻量实时中文语音：Fish Audio 免费模型优先，edge-tts 默认兜底。

只有一个专属后台守护线程负责合成与播放；Windows 播放使用标准库 ctypes 调用
WinMM MCI，因此不需要 ffmpeg、pygame 等额外音频依赖。所有网络/播放异常只写
stderr，不会向悬浮窗主线程抛出。默认让已开声的当前句播完，只保留最新待播句；
设置 ``BALATRO_TTS_INTERRUPT=1`` 可恢复新句立即打断当前播放的行为。
"""

from __future__ import annotations

import asyncio
import ctypes
import os
import re
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

try:
    import edge_tts
except Exception:  # pragma: no cover - 缺少依赖时在语音线程中静默失败
    edge_tts = None  # type: ignore[assignment]

try:
    import httpx
except Exception:  # pragma: no cover - httpx 为主依赖，正常不会缺失
    httpx = None  # type: ignore[assignment]

try:
    from ctypes import wintypes

    winmm: Any = ctypes.windll.winmm
    winmm.mciSendStringW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        wintypes.UINT,
        wintypes.HWND,
    ]
    winmm.mciSendStringW.restype = wintypes.UINT
except Exception:  # pragma: no cover - 非 Windows 或无 WinMM 时播放失败只记 stderr
    winmm = None


FISH_TTS_URL = "https://api.fish.audio/v1/tts"
DEFAULT_FISH_MODEL = "s3-pro-free"
DEFAULT_FISH_VOICE_ID = "fe50cdf3040449298470d58ff0991e1d"  # 蓝色大肥鱼
ALTERNATE_FISH_VOICE_ID = "4414d91f86844e57ba5e511ccb78fa6d"
DEFAULT_FISH_SPEED = 1.15
DEFAULT_FISH_TIMEOUT = 6.0
DEFAULT_EDGE_VOICE = "zh-CN-XiaoyiNeural"
DEFAULT_EDGE_RATE = "+15%"
DEFAULT_EDGE_PITCH = "+10Hz"
DEFAULT_EDGE_BYPASS_PROXY = True
DEFAULT_EDGE_TIMEOUT = 8.0
EDGE_TTS_HOST = "speech.platform.bing.com"
DEFAULT_TTS_VOLUME = 80
DEFAULT_TTS_INTERRUPT = False
MIN_TTS_VOLUME = 0
MAX_TTS_VOLUME = 100
MCI_ALIAS = "balatro_tts"
PLAYBACK_POLL_SECONDS = 0.02
SHUTDOWN_JOIN_SECONDS = 1.5

_FALSE_VALUES = {"0", "false", "off"}
_TRUE_VALUES = {"1", "true", "yes", "on"}
_META_PREFIX_RE = re.compile(
    r"^\s*A\d+\s*[·•]\s*R\d+\s*(?:[·•]\s*)?"
    r"(?:\d{1,2}:\d{2}:\d{2})?\s*"
)
_TIME_PREFIX_RE = re.compile(r"^\s*\d{1,2}:\d{2}:\d{2}\s*")
_BRACKET_PREFIX_RE = re.compile(r"^\s*\[[^\]]*\]\s*")


class TTSBackendError(RuntimeError):
    """单次语音合成失败（用于触发 Fish → edge-tts 回退）。"""


class TTSPlaybackError(RuntimeError):
    """WinMM MCI 播放失败；由后台线程捕获并只记 stderr。"""


@dataclass(frozen=True)
class TTSSettings:
    enabled: bool = True
    volume: int = DEFAULT_TTS_VOLUME
    interrupt: bool = DEFAULT_TTS_INTERRUPT
    fish_api_key: str = ""
    fish_model: str = DEFAULT_FISH_MODEL
    fish_voice_id: str = DEFAULT_FISH_VOICE_ID
    fish_speed: float = DEFAULT_FISH_SPEED
    fish_timeout: float = DEFAULT_FISH_TIMEOUT
    edge_voice: str = DEFAULT_EDGE_VOICE
    edge_rate: str = DEFAULT_EDGE_RATE
    edge_pitch: str = DEFAULT_EDGE_PITCH
    edge_bypass_proxy: bool = DEFAULT_EDGE_BYPASS_PROXY
    edge_timeout: float = DEFAULT_EDGE_TIMEOUT


def _log(message: str) -> None:
    print(f"[thought_tts] {message}", file=sys.stderr, flush=True)


def _env_text(env: Mapping[str, str], name: str, default: str) -> str:
    value = env.get(name)
    if value is None:
        return default
    stripped = value.strip()
    return stripped if stripped else default


def _env_float(env: Mapping[str, str], name: str, default: float) -> float:
    value = env.get(name)
    if value is None or not value.strip():
        return default
    try:
        parsed = float(value.strip())
    except ValueError:
        _log(f"{name} 不是有效数字，使用默认值 {default}")
        return default
    if not (parsed > 0):
        _log(f"{name} 必须为正数，使用默认值 {default}")
        return default
    return parsed


def _env_enabled(env: Mapping[str, str], name: str, default: bool = True) -> bool:
    value = env.get(name)
    if value is None:
        return default
    return value.strip().lower() not in _FALSE_VALUES


def _env_interrupt(env: Mapping[str, str], name: str, default: bool = False) -> bool:
    value = env.get(name)
    if value is None:
        return default
    return value.strip().lower() in _TRUE_VALUES


def _clamp_volume(value: Any) -> int:
    try:
        numeric = int(value)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_TTS_VOLUME
    return max(MIN_TTS_VOLUME, min(MAX_TTS_VOLUME, numeric))


def _env_volume(env: Mapping[str, str], name: str, default: int) -> int:
    value = env.get(name)
    if value is None or not value.strip():
        return default
    try:
        parsed = int(value.strip())
    except ValueError:
        _log(f"{name} 不是有效整数，使用默认值 {default}")
        return default
    return max(MIN_TTS_VOLUME, min(MAX_TTS_VOLUME, parsed))


def load_settings(environ: Mapping[str, str] | None = None) -> TTSSettings:
    """从环境变量读取语音配置；没有配置 Fish Key 时只使用 edge-tts。"""

    env = os.environ if environ is None else environ
    return TTSSettings(
        enabled=_env_enabled(env, "BALATRO_TTS_ENABLED", True),
        volume=_env_volume(env, "BALATRO_TTS_VOLUME", DEFAULT_TTS_VOLUME),
        interrupt=_env_interrupt(
            env, "BALATRO_TTS_INTERRUPT", DEFAULT_TTS_INTERRUPT
        ),
        fish_api_key=_env_text(env, "FISH_API_KEY", ""),
        fish_model=_env_text(env, "FISH_AUDIO_MODEL", DEFAULT_FISH_MODEL),
        fish_voice_id=_env_text(
            env, "FISH_AUDIO_VOICE_ID", DEFAULT_FISH_VOICE_ID
        ),
        fish_speed=_env_float(env, "FISH_AUDIO_SPEED", DEFAULT_FISH_SPEED),
        fish_timeout=_env_float(env, "FISH_AUDIO_TIMEOUT", DEFAULT_FISH_TIMEOUT),
        edge_voice=_env_text(env, "BALATRO_EDGE_VOICE", DEFAULT_EDGE_VOICE),
        edge_rate=_env_text(env, "BALATRO_EDGE_RATE", DEFAULT_EDGE_RATE),
        edge_pitch=_env_text(env, "BALATRO_EDGE_PITCH", DEFAULT_EDGE_PITCH),
        edge_bypass_proxy=_env_enabled(
            env, "BALATRO_EDGE_BYPASS_PROXY", DEFAULT_EDGE_BYPASS_PROXY
        ),
        edge_timeout=_env_float(
            env, "BALATRO_EDGE_TIMEOUT", DEFAULT_EDGE_TIMEOUT
        ),
    )


def tts_enabled(environ: Mapping[str, str] | None = None) -> bool:
    return _env_enabled(os.environ if environ is None else environ, "BALATRO_TTS_ENABLED")


def clean_thought(text: Any) -> str:
    """只保留 thought 正文：去除时间戳/Ante/Round 前缀、换行和多余空白。"""

    if not isinstance(text, str):
        return ""
    cleaned = text.replace("\r", " ").replace("\n", " ")
    cleaned = _BRACKET_PREFIX_RE.sub("", cleaned)
    cleaned = _TIME_PREFIX_RE.sub("", cleaned)
    cleaned = _META_PREFIX_RE.sub("", cleaned)
    cleaned = _TIME_PREFIX_RE.sub("", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def synthesize_fish(
    text: str, settings: TTSSettings | None = None
) -> bytes:
    """调用 Fish Audio 免费 TTS，返回 MP3 字节；失败抛出异常交给调用方回退。"""

    active = settings or load_settings()
    if not active.fish_api_key:
        raise TTSBackendError("未配置 FISH_API_KEY")
    if httpx is None:
        raise TTSBackendError("httpx 不可用")
    headers = {
        "Authorization": f"Bearer {active.fish_api_key}",
        "Content-Type": "application/json",
        "model": active.fish_model,
    }
    payload = {
        "text": text,
        "reference_id": active.fish_voice_id,
        "format": "mp3",
        "latency": "low",
        "prosody": {"speed": active.fish_speed},
    }
    with httpx.Client(timeout=active.fish_timeout) as client:
        response = client.post(FISH_TTS_URL, headers=headers, json=payload)
    status = int(getattr(response, "status_code", 0) or 0)
    if status != 200:
        raise TTSBackendError(f"Fish Audio HTTP {status}")
    content = getattr(response, "content", b"")
    if not isinstance(content, (bytes, bytearray)) or not content:
        raise TTSBackendError("Fish Audio 返回空音频")
    return bytes(content)


def _no_proxy_contains(host: str, no_proxy: str) -> bool:
    target = host.strip().lower()
    for raw_entry in no_proxy.split(","):
        entry = raw_entry.strip().lstrip(".").lower()
        if not entry:
            continue
        if entry == "*" or target == entry or target.endswith("." + entry):
            return True
    return False


@contextmanager
def _edge_direct_no_proxy(enabled: bool) -> Iterator[None]:
    """Edge 合成期间把微软语音域名加入 NO_PROXY，结束后恢复原环境。

    aiohttp 的 trust_env 会读取 Windows 的注册表系统代理；本机 Clash 代理会让
    Edge TTS 的首包延迟从约 1 秒增加到 6–9 秒。只绕过这一个域名，不改
    Fish Audio 等其他请求，也不改动用户持久化的代理配置。
    """

    if not enabled:
        yield
        return
    names = ("NO_PROXY", "no_proxy")
    originals = {name: os.environ.get(name) for name in names}
    touched: dict[str, str] = {}
    try:
        for name in names:
            current = originals[name]
            if current is None or _no_proxy_contains(EDGE_TTS_HOST, current):
                continue
            addition = (
                EDGE_TTS_HOST
                if not current.strip()
                else f"{current.rstrip()},{EDGE_TTS_HOST}"
            )
            os.environ[name] = addition
            touched[name] = addition
        if originals["NO_PROXY"] is None and originals["no_proxy"] is None:
            os.environ["NO_PROXY"] = EDGE_TTS_HOST
            touched["NO_PROXY"] = EDGE_TTS_HOST
        yield
    finally:
        for name, addition in touched.items():
            if os.environ.get(name) == addition:
                original = originals[name]
                if original is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = original


def synthesize_edge(
    text: str,
    output_path: str | os.PathLike[str],
    settings: TTSSettings | None = None,
) -> None:
    """用 edge-tts 合成到 output_path；由专属后台线程通过 asyncio.run 调用。"""

    active = settings or load_settings()
    if edge_tts is None:
        raise TTSBackendError("edge-tts 未安装")

    async def _save() -> None:
        communicate = edge_tts.Communicate(
            text,
            active.edge_voice,
            rate=active.edge_rate,
            pitch=active.edge_pitch,
        )
        await communicate.save(str(output_path))

    async def _save_with_timeout() -> None:
        await asyncio.wait_for(_save(), timeout=active.edge_timeout)

    try:
        with _edge_direct_no_proxy(active.edge_bypass_proxy):
            asyncio.run(_save_with_timeout())
    except asyncio.TimeoutError as exc:
        raise TTSBackendError(
            f"edge-tts 合成超时（>{active.edge_timeout:g} 秒）"
        ) from exc


class ThoughtTTS:
    """单线程语音合成/播放器；默认当前句播完再播最新待播句，静音/关闭立即停止。"""

    def __init__(
        self,
        settings: TTSSettings | None = None,
        *,
        temp_dir: str | os.PathLike[str] | None = None,
        on_playback_start: Callable[[Any, str, int | None], None] | None = None,
        on_playback_done: Callable[[Any, str], None] | None = None,
    ) -> None:
        self.settings = settings or load_settings()
        self._enabled = bool(self.settings.enabled)
        self._volume = _clamp_volume(self.settings.volume)
        self._temp_dir = Path(temp_dir) if temp_dir is not None else None
        self.on_playback_start = on_playback_start
        self.on_playback_done = on_playback_done
        self._condition = threading.Condition()
        self._pending_text: str | None = None
        self._pending_token: Any = None
        self._active_token: Any = None
        self._request_seq = 0
        self._stop_seq = 0
        self._closing = False
        self._thread: threading.Thread | None = None
        self._mci_open = False
        with self._condition:
            if self._enabled:
                self._ensure_thread_locked()

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def volume(self) -> int:
        with self._condition:
            return self._volume

    def _set_volume_locked(self, value: Any) -> int:
        self._volume = _clamp_volume(value)
        self._condition.notify_all()
        return self._volume

    def set_volume(self, value: int) -> int:
        """设置 0–100 的播放音量；只改数值，不改变静音状态。"""

        with self._condition:
            return self._set_volume_locked(value)

    def adjust_volume(self, delta: int) -> int:
        """在当前音量上增减并钳制到 0–100；静音状态保持不变。"""

        with self._condition:
            return self._set_volume_locked(self._volume + delta)

    def _ensure_thread_locked(self) -> None:
        if self._closing:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        thread = threading.Thread(
            target=self._run,
            name="balatro-thought-tts",
            daemon=True,
        )
        self._thread = thread
        thread.start()

    def speak(self, text: Any, token: Any = None) -> None:
        """只保留最新 1 条待播正文；同线程空闲时立即开始合成。

        ``token`` 会原样回传给开播/结束回调，用于让字幕精确绑定到正在
        朗读的那条记录。被新请求覆盖、尚未出队的旧待播会收到
        ``on_playback_done(旧 token, "superseded")``。
        """

        cleaned = clean_thought(text)
        if not cleaned:
            return
        superseded = False
        superseded_token: Any = None
        with self._condition:
            if self._closing or not self._enabled:
                return
            self._ensure_thread_locked()
            if self._pending_text is not None:
                superseded = True
                superseded_token = self._pending_token
            self._pending_text = cleaned
            self._pending_token = token
            self._request_seq += 1
            self._condition.notify_all()
        if superseded:
            self._notify_playback_done(superseded_token, "superseded")

    def _set_enabled_locked(self, enabled: bool, displaced: list[Any]) -> bool:
        if self._closing:
            return False
        self._enabled = bool(enabled)
        if not self._enabled:
            if self._pending_text is not None:
                displaced.append(self._pending_token)
            self._pending_text = None
            self._pending_token = None
            self._request_seq += 1
            self._stop_seq += 1
            self._condition.notify_all()
        else:
            self._ensure_thread_locked()
            self._condition.notify_all()
        return self._enabled

    def set_enabled(self, enabled: bool) -> bool:
        """静音立即清空待播并作废当前句；开启后新思路才会再播。"""

        displaced: list[Any] = []
        with self._condition:
            result = self._set_enabled_locked(enabled, displaced)
        for token in displaced:
            self._notify_playback_done(token, "stopped")
        return result

    def toggle(self) -> bool:
        displaced: list[Any] = []
        with self._condition:
            result = self._set_enabled_locked(not self._enabled, displaced)
        for token in displaced:
            self._notify_playback_done(token, "stopped")
        return result

    def close(self) -> None:
        """打断当前播放并通知后台守护线程退出，短暂等待其清理。"""

        pending_token: Any = None
        had_pending = False
        with self._condition:
            self._closing = True
            self._enabled = False
            had_pending = self._pending_text is not None
            pending_token = self._pending_token
            self._pending_text = None
            self._pending_token = None
            self._request_seq += 1
            self._stop_seq += 1
            self._condition.notify_all()
            thread = self._thread
        if had_pending:
            self._notify_playback_done(pending_token, "stopped")
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=SHUTDOWN_JOIN_SECONDS)
            if thread.is_alive():
                _log("语音后台线程未在等待时间内退出")

    # ------------------------------------------------------------------ 后台线程
    def _is_current(self, seq: int) -> bool:
        with self._condition:
            return (
                not self._closing
                and self._enabled
                and self._request_seq == seq
            )

    def _is_active(self, stop_seq: int) -> bool:
        with self._condition:
            return (
                not self._closing
                and self._enabled
                and self._stop_seq == stop_seq
            )

    def _synthesis_should_continue(self, seq: int, stop_seq: int) -> bool:
        if self.settings.interrupt:
            return self._is_current(seq)
        return self._is_active(stop_seq)

    def _playback_should_continue(self, seq: int, stop_seq: int) -> bool:
        return self._synthesis_should_continue(seq, stop_seq)

    def _abort_reason(self, seq: int, stop_seq: int) -> str | None:
        if not self._is_active(stop_seq):
            return "stopped"
        if self.settings.interrupt and not self._is_current(seq):
            return "superseded"
        return None

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._closing and (
                    not self._enabled or self._pending_text is None
                ):
                    self._condition.wait()
                if self._closing:
                    return
                if not self._enabled or self._pending_text is None:
                    continue
                text = self._pending_text
                token = self._pending_token
                self._pending_text = None
                self._pending_token = None
                seq = self._request_seq
                stop_seq = self._stop_seq
                self._active_token = token
            path: Path | None = None
            reason: str | None = None
            try:
                path = self._synthesize(text, seq, stop_seq)
                if path is None:
                    reason = self._abort_reason(seq, stop_seq) or "error"
                elif not self._synthesis_should_continue(seq, stop_seq):
                    reason = self._abort_reason(seq, stop_seq) or "superseded"
                else:
                    reason = self._play_file(path, seq, text, stop_seq)
                    if not reason:
                        reason = self._abort_reason(seq, stop_seq) or "completed"
            except Exception as exc:  # noqa: BLE001 - 后台语音绝不能崩主程序
                _log(f"语音处理异常：{exc}")
                reason = self._abort_reason(seq, stop_seq) or "error"
            finally:
                if path is not None:
                    self._cleanup_temp(path)
                with self._condition:
                    if self._active_token is token:
                        self._active_token = None
                self._notify_playback_done(token, reason or "error")

    def _make_temp_path(self) -> Path:
        fd, raw_path = tempfile.mkstemp(
            prefix="balatro_tts_",
            suffix=".mp3",
            dir=str(self._temp_dir) if self._temp_dir is not None else None,
        )
        os.close(fd)
        return Path(raw_path)

    def _cleanup_temp(self, path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            _log(f"清理临时音频失败：{exc}")

    def _synthesize(
        self, text: str, seq: int, stop_seq: int | None = None
    ) -> Path | None:
        if stop_seq is None:
            with self._condition:
                stop_seq = self._stop_seq
        path = self._make_temp_path()
        keep = False
        try:
            if self.settings.fish_api_key:
                try:
                    audio = synthesize_fish(text, self.settings)
                    path.write_bytes(audio)
                    keep = True
                    return path
                except Exception as exc:  # noqa: BLE001 - 本次静默回退 edge-tts
                    _log(f"Fish Audio 合成失败，本次回退 edge-tts：{exc}")
                    if not self._synthesis_should_continue(seq, stop_seq):
                        return None
            try:
                synthesize_edge(text, path, self.settings)
                if not path.exists() or path.stat().st_size <= 0:
                    raise TTSBackendError("edge-tts 未生成音频")
                keep = True
                return path
            except Exception as exc:  # noqa: BLE001 - 播放失败只记 stderr
                _log(f"edge-tts 合成失败：{exc}")
                return None
        finally:
            if not keep:
                self._cleanup_temp(path)

    # ------------------------------------------------------------------ WinMM MCI
    def _mci_send(self, command: str, buffer: Any = None) -> int:
        if winmm is None:
            raise TTSPlaybackError("Windows WinMM MCI 不可用")
        if buffer is None:
            result = winmm.mciSendStringW(command, None, 0, None)
        else:
            result = winmm.mciSendStringW(command, buffer, len(buffer), None)
        return int(result or 0)

    def _mci_error_text(self, code: int) -> str:
        getter = getattr(winmm, "mciGetErrorStringW", None)
        if getter is not None:
            try:
                buffer = ctypes.create_unicode_buffer(256)
                if getter(code, buffer, len(buffer)):
                    text = str(buffer.value).strip()
                    if text:
                        return text
            except Exception:
                pass
        return f"错误码 {code}"

    def _mci_mode(self) -> str:
        buffer = ctypes.create_unicode_buffer(64)
        code = self._mci_send(f"status {MCI_ALIAS} mode", buffer)
        if code != 0:
            raise TTSPlaybackError(
                f"status 失败：{self._mci_error_text(code)}"
            )
        return str(buffer.value).strip().lower()

    def _mci_apply_volume(self, volume: int) -> None:
        mci_volume = _clamp_volume(volume) * 10
        command = f"setaudio {MCI_ALIAS} volume to {mci_volume}"
        try:
            code = self._mci_send(command)
            if code != 0:
                _log(f"MCI setaudio 失败：{self._mci_error_text(code)}")
        except Exception as exc:  # noqa: BLE001 - 音量失败不能打断播放
            _log(f"MCI setaudio 失败：{exc}")

    def _query_duration_ms(self) -> int | None:
        """在 MCI 已 open 的前提下查询音频时长；任何失败都只记日志并返回 None。"""

        try:
            format_code = self._mci_send(
                f"set {MCI_ALIAS} time format milliseconds"
            )
            if format_code != 0:
                _log(f"MCI 时长格式设置失败：{self._mci_error_text(format_code)}")
                return None
            buffer = ctypes.create_unicode_buffer(64)
            length_code = self._mci_send(
                f"status {MCI_ALIAS} length", buffer
            )
            if length_code != 0:
                _log(f"MCI 时长查询失败：{self._mci_error_text(length_code)}")
                return None
            raw_length = str(buffer.value).strip()
            if not raw_length:
                return None
            duration_ms = int(raw_length)
            if duration_ms < 0:
                _log(f"MCI 返回了无效时长：{raw_length!r}")
                return None
            return duration_ms
        except Exception as exc:  # noqa: BLE001 - 时长未知不能阻断播放
            _log(f"MCI 时长查询失败：{exc}")
            return None

    def _notify_playback_start(
        self, token: Any, text: str, duration_ms: int | None
    ) -> None:
        callback = getattr(self, "on_playback_start", None)
        if not callable(callback):
            return
        try:
            callback(token, text, duration_ms)
        except Exception as exc:  # noqa: BLE001 - 用户回调异常不能影响播放
            _log(f"on_playback_start 回调异常：{exc}")

    def _notify_playback_done(self, token: Any, reason: str) -> None:
        callback = getattr(self, "on_playback_done", None)
        if not callable(callback):
            return
        try:
            callback(token, reason)
        except Exception as exc:  # noqa: BLE001 - 用户回调异常不能影响播放
            _log(f"on_playback_done 回调异常：{exc}")

    def _stop_and_close_mci(self) -> None:
        if not self._mci_open:
            return
        self._mci_open = False
        for command in (f"stop {MCI_ALIAS}", f"close {MCI_ALIAS}"):
            try:
                code = self._mci_send(command)
                if code != 0:
                    _log(f"MCI {command.split()[0]} 失败：{self._mci_error_text(code)}")
            except Exception as exc:  # noqa: BLE001 - 清理阶段不能抛出
                _log(f"清理 MCI 失败：{exc}")

    def _play_file(
        self, path: Path, seq: int, text: str, stop_seq: int | None = None
    ) -> str:
        if stop_seq is None:
            with self._condition:
                stop_seq = self._stop_seq
        abort = self._abort_reason(seq, stop_seq)
        if abort:
            return abort
        open_command = f'open "{path}" type mpegvideo alias {MCI_ALIAS}'
        code = self._mci_send(open_command)
        if code != 0:
            raise TTSPlaybackError(
                f"open 失败：{self._mci_error_text(code)}"
            )
        self._mci_open = True
        try:
            abort = self._abort_reason(seq, stop_seq)
            if abort:
                return abort
            applied_volume = self.volume
            self._mci_apply_volume(applied_volume)
            duration_ms = self._query_duration_ms()
            code = self._mci_send(f"play {MCI_ALIAS}")
            if code != 0:
                raise TTSPlaybackError(
                    f"play 失败：{self._mci_error_text(code)}"
                )
            self._notify_playback_start(self._active_token, text, duration_ms)
            while True:
                abort = self._abort_reason(seq, stop_seq)
                if abort:
                    return abort
                current_volume = self.volume
                if current_volume != applied_volume:
                    self._mci_apply_volume(current_volume)
                    applied_volume = current_volume
                mode = self._mci_mode()
                if mode == "stopped":
                    return "completed"
                if mode not in {"playing", "paused", "seeking", "not ready"}:
                    _log(f"MCI 返回未知播放模式：{mode!r}")
                    return "completed"
                time.sleep(PLAYBACK_POLL_SECONDS)
        finally:
            self._stop_and_close_mci()


__all__ = [
    "ALTERNATE_FISH_VOICE_ID",
    "DEFAULT_EDGE_PITCH",
    "DEFAULT_EDGE_RATE",
    "DEFAULT_EDGE_TIMEOUT",
    "DEFAULT_EDGE_VOICE",
    "DEFAULT_EDGE_BYPASS_PROXY",
    "DEFAULT_FISH_MODEL",
    "DEFAULT_FISH_SPEED",
    "DEFAULT_FISH_TIMEOUT",
    "DEFAULT_FISH_VOICE_ID",
    "DEFAULT_TTS_VOLUME",
    "DEFAULT_TTS_INTERRUPT",
    "MAX_TTS_VOLUME",
    "MIN_TTS_VOLUME",
    "EDGE_TTS_HOST",
    "FISH_TTS_URL",
    "TTSSettings",
    "ThoughtTTS",
    "clean_thought",
    "load_settings",
    "synthesize_edge",
    "synthesize_fish",
    "tts_enabled",
]
