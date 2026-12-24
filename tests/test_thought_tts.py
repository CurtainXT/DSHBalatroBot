from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import thought_log
import thought_overlay
import thought_tts


@pytest.fixture(autouse=True)
def isolate_tts_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """每个测试都不触碰真实 TTS、网络或扬声器。"""

    monkeypatch.setenv("BALATRO_TTS_ENABLED", "0")
    monkeypatch.setenv("BALATRO_TYPEWRITER_MS", "0")
    monkeypatch.delenv("FISH_API_KEY", raising=False)


def _wait_until(predicate: Any, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("等待条件超时")


def _install_fake_edge(
    monkeypatch: pytest.MonkeyPatch,
    *,
    audio: bytes = b"ID3-EDGE-AUDIO",
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    class FakeCommunicate:
        def __init__(
            self,
            text: str,
            voice: str,
            *,
            rate: str | None = None,
            pitch: str | None = None,
        ) -> None:
            calls.append(
                {"text": text, "voice": voice, "rate": rate, "pitch": pitch}
            )

        async def save(self, path: str) -> None:
            Path(path).write_bytes(audio)

    monkeypatch.setattr(
        thought_tts, "edge_tts", SimpleNamespace(Communicate=FakeCommunicate)
    )
    return calls


def test_overlay_never_speaks_history_but_speaks_new_thought_with_cleaned_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qt_app: Any
) -> None:
    done = threading.Event()
    synth_calls: list[str] = []
    played: list[bytes] = []

    def fake_synthesize(
        text: str, output_path: str | Path, settings: Any = None
    ) -> None:
        synth_calls.append(text)
        Path(output_path).write_bytes(f"audio:{text}".encode("utf-8"))

    monkeypatch.setattr(thought_tts, "synthesize_edge", fake_synthesize)
    log_path = tmp_path / "live_thoughts.jsonl"
    assert thought_log.append_thought(
        "select_blind", "历史旧句", ante=1, round_num=1, path=log_path
    )
    tts = thought_tts.ThoughtTTS(
        thought_tts.TTSSettings(enabled=True, fish_api_key=""),
        temp_dir=tmp_path,
    )

    def fake_play(
        path: Path, seq: int, text: str, stop_seq: int | None = None
    ) -> None:
        played.append(path.read_bytes())
        done.set()

    tts._play_file = fake_play  # type: ignore[method-assign]
    overlay = thought_overlay.ThoughtOverlay(qt_app, log_path, tts=tts)
    try:
        overlay._poll_log()
        qt_app.processEvents()
        time.sleep(0.08)
        assert synth_calls == [], "启动时已有的历史记录绝不朗读"
        assert "历史旧句" in overlay.visible_text()

        assert thought_log.append_thought(
            "play_cards",
            "A2·R3 · 新句子第一行\n新句子第二行",
            ante=2,
            round_num=3,
            path=log_path,
        )
        overlay._poll_log()
        qt_app.processEvents()
        assert done.wait(3.0), "启动后新增的 thought 没有进入语音"
        _wait_until(lambda: len(played) == 1)
        assert synth_calls == ["新句子第一行 新句子第二行"]
        assert played == ["audio:新句子第一行 新句子第二行".encode("utf-8")]
    finally:
        tts.close()
        if not overlay._closed:
            overlay.close()


def test_load_settings_defaults_and_enabled_values() -> None:
    settings = thought_tts.load_settings({})
    assert settings.enabled is True
    assert settings.volume == 80
    assert settings.fish_api_key == ""
    assert settings.fish_model == "s3-pro-free"
    assert settings.fish_voice_id == "fe50cdf3040449298470d58ff0991e1d"
    assert settings.fish_speed == pytest.approx(1.15)
    assert settings.fish_timeout == pytest.approx(6.0)
    assert settings.edge_voice == "zh-CN-XiaoyiNeural"
    assert settings.edge_rate == "+15%"
    assert settings.edge_pitch == "+10Hz"
    assert settings.edge_bypass_proxy is True
    assert settings.edge_timeout == pytest.approx(8.0)

    for value in ("0", "false", "OFF", " off "):
        assert thought_tts.load_settings(
            {"BALATRO_TTS_ENABLED": value}
        ).enabled is False
    assert thought_tts.load_settings({"BALATRO_TTS_ENABLED": "1"}).enabled is True
    for value in ("0", "false", "OFF", " off "):
        assert thought_tts.load_settings(
            {"BALATRO_EDGE_BYPASS_PROXY": value}
        ).edge_bypass_proxy is False
    for value in ("1", "true", "on", ""):
        assert thought_tts.load_settings(
            {"BALATRO_EDGE_BYPASS_PROXY": value}
        ).edge_bypass_proxy is True

    configured = thought_tts.load_settings(
        {
            "FISH_API_KEY": "k",
            "FISH_AUDIO_VOICE_ID": "4414d91f86844e57ba5e511ccb78fa6d",
            "FISH_AUDIO_SPEED": "1.3",
            "BALATRO_EDGE_VOICE": "zh-CN-YunxiNeural",
            "BALATRO_EDGE_RATE": "+0%",
            "BALATRO_EDGE_PITCH": "+0Hz",
            "BALATRO_EDGE_BYPASS_PROXY": "0",
            "BALATRO_EDGE_TIMEOUT": "4.5",
        }
    )
    assert configured.fish_model == "s3-pro-free", "默认绝不自动切到付费模型"
    assert configured.fish_voice_id == "4414d91f86844e57ba5e511ccb78fa6d"
    assert configured.fish_speed == pytest.approx(1.3)
    assert configured.edge_voice == "zh-CN-YunxiNeural"
    assert configured.edge_rate == "+0%"
    assert configured.edge_pitch == "+0Hz"
    assert configured.edge_bypass_proxy is False
    assert configured.edge_timeout == pytest.approx(4.5)


def test_load_settings_volume_clamps_and_falls_back_on_invalid_value(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert thought_tts.load_settings({}).volume == 80
    for raw, expected in (
        ("0", 0),
        ("1", 1),
        ("100", 100),
        (" 55 ", 55),
        ("101", 100),
        ("999", 100),
        ("-1", 0),
        ("-999", 0),
        ("", 80),
        ("   ", 80),
    ):
        assert (
            thought_tts.load_settings({"BALATRO_TTS_VOLUME": raw}).volume
            == expected
        )
    assert capsys.readouterr().err == ""

    invalid = thought_tts.load_settings({"BALATRO_TTS_VOLUME": "loud"})
    assert invalid.volume == 80
    error = capsys.readouterr().err
    assert "BALATRO_TTS_VOLUME" in error
    assert "默认值 80" in error

    assert thought_tts.load_settings({"BALATRO_TTS_VOLUME": "95"}).volume == 95


def test_load_settings_interrupt_defaults_false_and_accepts_truthy_values() -> None:
    assert thought_tts.load_settings({}).interrupt is False
    for value in ("1", "true", "TRUE", "yes", " on "):
        assert thought_tts.load_settings(
            {"BALATRO_TTS_INTERRUPT": value}
        ).interrupt is True
    for value in ("0", "false", "off", "", "   ", "no", "random"):
        assert thought_tts.load_settings(
            {"BALATRO_TTS_INTERRUPT": value}
        ).interrupt is False


def test_load_settings_edge_timeout_uses_positive_float_or_falls_back(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert thought_tts.load_settings({}).edge_timeout == pytest.approx(8.0)
    assert thought_tts.load_settings(
        {"BALATRO_EDGE_TIMEOUT": " 3.5 "}
    ).edge_timeout == pytest.approx(3.5)
    assert thought_tts.load_settings(
        {"BALATRO_EDGE_TIMEOUT": "   "}
    ).edge_timeout == pytest.approx(8.0)
    assert capsys.readouterr().err == ""

    assert thought_tts.load_settings(
        {"BALATRO_EDGE_TIMEOUT": "oops"}
    ).edge_timeout == pytest.approx(8.0)
    error = capsys.readouterr().err
    assert "BALATRO_EDGE_TIMEOUT" in error
    assert "默认值 8.0" in error

    for raw in ("0", "-2.5"):
        assert thought_tts.load_settings(
            {"BALATRO_EDGE_TIMEOUT": raw}
        ).edge_timeout == pytest.approx(8.0)
    error = capsys.readouterr().err
    assert "BALATRO_EDGE_TIMEOUT" in error
    assert "必须为正数" in error


def test_synthesize_edge_bypasses_proxy_only_during_synthesis_and_restores_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = thought_tts.EDGE_TTS_HOST
    output = tmp_path / "edge.mp3"
    seen: list[str | None] = []

    def current_no_proxy() -> str | None:
        # Windows 的 os.environ 不区分大小写；POSIX 下 no_proxy 优先。
        return os.environ.get("no_proxy") or os.environ.get("NO_PROXY")

    class FakeCommunicate:
        def __init__(
            self,
            text: str,
            voice: str,
            *,
            rate: str | None = None,
            pitch: str | None = None,
        ) -> None:
            pass

        async def save(self, path: str) -> None:
            seen.append(current_no_proxy())
            Path(path).write_bytes(b"ID3-EDGE-PROXY-TEST")

    monkeypatch.setattr(
        thought_tts, "edge_tts", SimpleNamespace(Communicate=FakeCommunicate)
    )

    def run(enabled: bool = True) -> None:
        seen.clear()
        thought_tts.synthesize_edge(
            "代理旁路测试",
            output,
            thought_tts.TTSSettings(edge_bypass_proxy=enabled),
        )

    with monkeypatch.context() as env_patch:
        env_patch.delenv("NO_PROXY", raising=False)
        env_patch.delenv("no_proxy", raising=False)
        run()
        assert seen == [host]
        assert os.environ.get("NO_PROXY") is None
        assert os.environ.get("no_proxy") is None

    with monkeypatch.context() as env_patch:
        env_patch.delenv("no_proxy", raising=False)
        env_patch.setenv("NO_PROXY", "example.com,.internal")
        run()
        assert seen == [f"example.com,.internal,{host}"]
        assert os.environ.get("NO_PROXY") == "example.com,.internal"

    with monkeypatch.context() as env_patch:
        env_patch.delenv("NO_PROXY", raising=False)
        env_patch.setenv("no_proxy", "localhost")
        run()
        assert seen == [f"localhost,{host}"]
        assert os.environ.get("no_proxy") == "localhost"

    with monkeypatch.context() as env_patch:
        env_patch.setenv("NO_PROXY", "example.com")
        env_patch.setenv("no_proxy", "localhost")
        run()
        assert seen == [f"localhost,{host}"]
        assert current_no_proxy() == "localhost"

    for existing in (f"example.com,{host}", "*"):
        with monkeypatch.context() as env_patch:
            env_patch.delenv("no_proxy", raising=False)
            env_patch.setenv("NO_PROXY", existing)
            run()
            assert seen == [existing]
            assert os.environ.get("NO_PROXY") == existing

    with monkeypatch.context() as env_patch:
        env_patch.delenv("no_proxy", raising=False)
        env_patch.setenv("NO_PROXY", "example.com")
        run(enabled=False)
        assert seen == ["example.com"]
        assert os.environ.get("NO_PROXY") == "example.com"

    class ExplodingCommunicate(FakeCommunicate):
        async def save(self, path: str) -> None:
            seen.append(current_no_proxy())
            raise RuntimeError("edge boom")

    monkeypatch.setattr(
        thought_tts,
        "edge_tts",
        SimpleNamespace(Communicate=ExplodingCommunicate),
    )
    with monkeypatch.context() as env_patch:
        env_patch.delenv("no_proxy", raising=False)
        env_patch.setenv("NO_PROXY", "example.com")
        with pytest.raises(RuntimeError, match="edge boom"):
            run()
        assert seen == [f"example.com,{host}"]
        assert os.environ.get("NO_PROXY") == "example.com"


def test_volume_api_clamps_and_is_thread_safe() -> None:
    tts = thought_tts.ThoughtTTS(
        thought_tts.TTSSettings(enabled=False, fish_api_key="", volume=250)
    )
    try:
        assert tts.volume == 100
        assert tts.enabled is False
        assert tts.set_volume(-20) == 0
        assert tts.volume == 0
        assert tts.set_volume(1000) == 100
        assert tts.adjust_volume(-15) == 85
        assert tts.adjust_volume(100) == 100
        assert tts.adjust_volume(-500) == 0

        tts.set_volume(40)
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                for _ in range(10):
                    tts.adjust_volume(1)
            except BaseException as exc:  # pragma: no cover - 失败时便于诊断
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=3.0)
            assert not thread.is_alive()
        assert errors == []
        assert tts.volume == 80
        assert tts.enabled is False, "调音量不得覆盖当前静音状态"
    finally:
        tts.close()


def test_clean_thought_strips_meta_prefix_and_newlines() -> None:
    assert (
        thought_tts.clean_thought("A3·R4 · 12:00:00 保留同花，\n先打低点数牌")
        == "保留同花， 先打低点数牌"
    )
    assert thought_tts.clean_thought("[12:00:00] 买下优惠券") == "买下优惠券"
    assert thought_tts.clean_thought("  第一行\r\n第二行\t第三行  ") == "第一行 第二行 第三行"
    assert thought_tts.clean_thought("   \n\t") == ""
    assert thought_tts.clean_thought(None) == ""


def test_no_fish_key_uses_edge_tts_with_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    edge_calls = _install_fake_edge(monkeypatch)

    class ForbiddenHttpClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise AssertionError("没有 Fish Key 时不应创建 httpx 请求")

    monkeypatch.setattr(
        thought_tts, "httpx", SimpleNamespace(Client=ForbiddenHttpClient)
    )
    settings = thought_tts.load_settings({})
    tts = thought_tts.ThoughtTTS(
        thought_tts.TTSSettings(
            enabled=False,
            fish_api_key=settings.fish_api_key,
            fish_model=settings.fish_model,
            fish_voice_id=settings.fish_voice_id,
            fish_speed=settings.fish_speed,
            fish_timeout=settings.fish_timeout,
            edge_voice=settings.edge_voice,
            edge_rate=settings.edge_rate,
            edge_pitch=settings.edge_pitch,
        ),
        temp_dir=tmp_path,
    )
    path = tts._synthesize("你好，世界", 1)
    try:
        assert path is not None
        assert path.read_bytes() == b"ID3-EDGE-AUDIO"
        assert edge_calls == [
            {
                "text": "你好，世界",
                "voice": "zh-CN-XiaoyiNeural",
                "rate": "+15%",
                "pitch": "+10Hz",
            }
        ]
    finally:
        if path is not None:
            tts._cleanup_temp(path)


def test_fish_key_uses_s3_pro_free_request_and_returns_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    class FakeResponse:
        status_code = 200
        content = b"FISH-MP3-AUDIO"

    class FakeClient:
        def __init__(self, timeout: float) -> None:
            calls.append({"timeout": timeout})

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def post(
            self,
            url: str,
            *,
            headers: dict[str, str],
            json: dict[str, Any],
        ) -> FakeResponse:
            calls.append({"url": url, "headers": headers, "json": json})
            return FakeResponse()

    monkeypatch.setattr(
        thought_tts, "httpx", SimpleNamespace(Client=FakeClient)
    )
    settings = thought_tts.load_settings({"FISH_API_KEY": "free-key"})
    audio = thought_tts.synthesize_fish("蓝色大肥鱼播报", settings)

    assert audio == b"FISH-MP3-AUDIO"
    assert calls[0] == {"timeout": pytest.approx(6.0)}
    request = calls[1]
    assert request["url"] == "https://api.fish.audio/v1/tts"
    assert request["headers"] == {
        "Authorization": "Bearer free-key",
        "Content-Type": "application/json",
        "model": "s3-pro-free",
    }
    assert request["json"] == {
        "text": "蓝色大肥鱼播报",
        "reference_id": "fe50cdf3040449298470d58ff0991e1d",
        "format": "mp3",
        "latency": "low",
        "prosody": {"speed": 1.15},
    }


def test_fish_failure_falls_back_to_edge_tts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fish_calls: list[dict[str, Any]] = []

    class FakeResponse:
        status_code = 429
        content = b""

    class FakeClient:
        def __init__(self, timeout: float) -> None:
            pass

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def post(
            self,
            url: str,
            *,
            headers: dict[str, str],
            json: dict[str, Any],
        ) -> FakeResponse:
            fish_calls.append({"url": url, "headers": headers, "json": json})
            return FakeResponse()

    monkeypatch.setattr(
        thought_tts, "httpx", SimpleNamespace(Client=FakeClient)
    )
    edge_calls = _install_fake_edge(monkeypatch, audio=b"ID3-EDGE-FALLBACK")
    settings = thought_tts.TTSSettings(
        enabled=True, fish_api_key="free-key"
    )
    tts = thought_tts.ThoughtTTS(settings, temp_dir=tmp_path)
    tts._request_seq = 1  # 模拟语音线程处理当前请求；静音时不会回退。
    path = tts._synthesize("走一下兜底", 1)
    try:
        assert path is not None
        assert path.read_bytes() == b"ID3-EDGE-FALLBACK"
        assert len(fish_calls) == 1
        assert fish_calls[0]["url"] == thought_tts.FISH_TTS_URL
        assert fish_calls[0]["headers"]["model"] == "s3-pro-free"
        assert edge_calls == [
            {
                "text": "走一下兜底",
                "voice": "zh-CN-XiaoyiNeural",
                "rate": "+15%",
                "pitch": "+10Hz",
            }
        ]
        err = capsys.readouterr().err
        assert "HTTP 429" in err
        assert "回退 edge-tts" in err
    finally:
        if path is not None:
            tts._cleanup_temp(path)
        tts.close()


def test_latest_speech_overwrites_stale_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_started = threading.Event()
    release_first = threading.Event()
    done = threading.Event()
    synth_calls: list[str] = []
    played: list[bytes] = []

    def fake_synthesize(
        text: str, output_path: str | Path, settings: Any = None
    ) -> None:
        synth_calls.append(text)
        if text == "第一句":
            first_started.set()
            assert release_first.wait(5.0), "测试门闩未释放"
        Path(output_path).write_bytes(f"audio:{text}".encode("utf-8"))

    monkeypatch.setattr(thought_tts, "synthesize_edge", fake_synthesize)
    settings = thought_tts.TTSSettings(
        enabled=True, fish_api_key="", interrupt=True
    )
    tts = thought_tts.ThoughtTTS(settings, temp_dir=tmp_path)

    def fake_play(
        path: Path, seq: int, text: str, stop_seq: int | None = None
    ) -> None:
        played.append(path.read_bytes())
        done.set()

    tts._play_file = fake_play  # type: ignore[method-assign]
    try:
        tts.speak("第一句")
        assert first_started.wait(2.0), "语音线程未开始处理第一句"
        tts.speak("旧二")
        tts.speak("最新三")
        release_first.set()
        assert done.wait(3.0), "最新一句没有播放"
        _wait_until(lambda: len(played) == 1)
        time.sleep(0.08)
        assert synth_calls == ["第一句", "最新三"]
        assert played == ["audio:最新三".encode("utf-8")]
    finally:
        release_first.set()
        tts.close()


class FakeWinMM:
    def __init__(
        self,
        *,
        fail_setaudio: bool = False,
        duration_text: str = "1200",
        fail_time_format: bool = False,
        fail_duration_query: bool = False,
        auto_stop_polls: int | None = None,
    ) -> None:
        self.commands: list[str] = []
        self.playing = threading.Event()
        self._lock = threading.Lock()
        self.fail_setaudio = fail_setaudio
        self.duration_text = duration_text
        self.fail_time_format = fail_time_format
        self.fail_duration_query = fail_duration_query
        self.auto_stop_polls = auto_stop_polls
        self.mode_polls = 0
        self.play_count = 0
        self.natural_stops = 0

    def mciSendStringW(
        self,
        command: str,
        buffer: Any,
        buffer_length: int,
        hwnd: Any,
    ) -> int:
        with self._lock:
            self.commands.append(command)
        if command.startswith("play "):
            self.playing.set()
            self.play_count += 1
            self.mode_polls = 0
        if command.startswith("setaudio ") and self.fail_setaudio:
            return 263
        if command == "set balatro_tts time format milliseconds":
            return 263 if self.fail_time_format else 0
        if command == "status balatro_tts length":
            if self.fail_duration_query:
                return 263
            if buffer is not None:
                buffer.value = self.duration_text
            return 0
        if command == "status balatro_tts mode":
            if self.auto_stop_polls is not None:
                self.mode_polls += 1
                if self.mode_polls >= self.auto_stop_polls:
                    self.natural_stops += 1
                    if buffer is not None:
                        buffer.value = "stopped"
                    return 0
            if buffer is not None:
                buffer.value = "playing"
            return 0
        if command.startswith("status ") and buffer is not None:
            buffer.value = "playing"
        return 0

    def mciGetErrorStringW(
        self, code: int, buffer: Any, buffer_length: int
    ) -> int:
        if buffer is not None:
            buffer.value = f"fake error {code}"
        return 1


def _write_fake_edge_file(
    text: str, output_path: str | Path, settings: Any = None
) -> None:
    Path(output_path).write_bytes(b"ID3-MCI-TEST")


def _snapshot_commands(fake_winmm: FakeWinMM) -> list[str]:
    with fake_winmm._lock:
        return list(fake_winmm.commands)


def test_playback_default_finishes_current_sentence_then_speaks_latest_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_winmm = FakeWinMM(auto_stop_polls=20)
    monkeypatch.setattr(thought_tts, "winmm", fake_winmm)
    synth_calls: list[str] = []

    def fake_synthesize(
        text: str, output_path: str | Path, settings: Any = None
    ) -> None:
        synth_calls.append(text)
        Path(output_path).write_bytes(f"ID3:{text}".encode("utf-8"))

    monkeypatch.setattr(thought_tts, "synthesize_edge", fake_synthesize)
    tts = thought_tts.ThoughtTTS(
        thought_tts.TTSSettings(enabled=True, fish_api_key=""), temp_dir=tmp_path
    )
    assert tts.settings.interrupt is False
    try:
        tts.speak("第一句")
        assert fake_winmm.playing.wait(2.0), "首句播放没有启动"
        _wait_until(lambda: fake_winmm.play_count == 1)

        tts.speak("过时的第二句")
        tts.speak("过时的第三句")
        tts.speak("最后新句")
        time.sleep(0.08)
        # 默认模式不得立刻停掉首句；假 MCI 仍在轮询 playing。
        assert fake_winmm.natural_stops == 0
        assert fake_winmm.play_count == 1
        assert "stop balatro_tts" not in _snapshot_commands(fake_winmm)

        _wait_until(lambda: fake_winmm.play_count == 2, timeout=3.0)
        # 第二句开播时，第一句必须是通过自然 stopped 结束的（而非被提前 stop）。
        assert fake_winmm.natural_stops == 1
        assert synth_calls == ["第一句", "最后新句"]
        assert len(list(tmp_path.glob("*.mp3"))) == 1

        _wait_until(lambda: fake_winmm.natural_stops == 2, timeout=3.0)
        _wait_until(lambda: not list(tmp_path.glob("*.mp3")), timeout=2.0)
        assert synth_calls == ["第一句", "最后新句"]
        assert fake_winmm.play_count == 2
    finally:
        tts.close()


def test_interrupt_true_stops_current_playback_when_new_sentence_arrives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_winmm = FakeWinMM()
    monkeypatch.setattr(thought_tts, "winmm", fake_winmm)
    synth_calls: list[str] = []
    played_texts: list[bytes] = []

    def fake_synthesize(
        text: str, output_path: str | Path, settings: Any = None
    ) -> None:
        synth_calls.append(text)
        Path(output_path).write_bytes(f"ID3:{text}".encode("utf-8"))

    monkeypatch.setattr(thought_tts, "synthesize_edge", fake_synthesize)
    original_play_file = thought_tts.ThoughtTTS._play_file

    def recording_play_file(
        self: thought_tts.ThoughtTTS,
        path: Path,
        seq: int,
        text: str,
        stop_seq: int | None = None,
    ) -> None:
        played_texts.append(path.read_bytes())
        original_play_file(self, path, seq, text, stop_seq)

    monkeypatch.setattr(thought_tts.ThoughtTTS, "_play_file", recording_play_file)
    tts = thought_tts.ThoughtTTS(
        thought_tts.TTSSettings(
            enabled=True, fish_api_key="", interrupt=True
        ),
        temp_dir=tmp_path,
    )
    try:
        tts.speak("第一句")
        assert fake_winmm.playing.wait(2.0), "首句播放没有启动"
        _wait_until(lambda: fake_winmm.play_count == 1)

        tts.speak("第二句")
        _wait_until(lambda: fake_winmm.play_count == 2, timeout=2.0)
        # interrupt=True：首句没有自然 stopped 就被新句立刻打断并切到第二句。
        assert fake_winmm.natural_stops == 0
        assert synth_calls == ["第一句", "第二句"]
        assert played_texts == [b"ID3:\xe7\xac\xac\xe4\xb8\x80\xe5\x8f\xa5", b"ID3:\xe7\xac\xac\xe4\xba\x8c\xe5\x8f\xa5"]
        assert len(list(tmp_path.glob("*.mp3"))) == 1
    finally:
        tts.close()


def test_default_mode_does_not_discard_sentence_being_synthesized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_synth_started = threading.Event()
    release_first = threading.Event()
    latest_played = threading.Event()
    synth_calls: list[str] = []
    played: list[str] = []
    done_events: list[tuple[Any, str]] = []

    def fake_synthesize(
        text: str, output_path: str | Path, settings: Any = None
    ) -> None:
        synth_calls.append(text)
        if text == "第一句":
            first_synth_started.set()
            assert release_first.wait(5.0), "测试门闩未释放"
        Path(output_path).write_bytes(f"audio:{text}".encode("utf-8"))

    monkeypatch.setattr(thought_tts, "synthesize_edge", fake_synthesize)
    tts = thought_tts.ThoughtTTS(
        thought_tts.TTSSettings(enabled=True, fish_api_key="", interrupt=False),
        temp_dir=tmp_path,
        on_playback_done=lambda token, reason: done_events.append(
            (token, reason)
        ),
    )

    def fake_play(
        path: Path, seq: int, text: str, stop_seq: int | None = None
    ) -> None:
        played.append(text)
        if text == "最后一句":
            latest_played.set()

    tts._play_file = fake_play  # type: ignore[method-assign]
    try:
        tts.speak("第一句", token="t1")
        assert first_synth_started.wait(2.0), "首句没有开始合成"
        # 第一句还在合成时不断推进请求序号；默认模式不应因此丢掉已出队的首句。
        tts.speak("第二句", token="t2")
        tts.speak("第三句", token="t3")
        tts.speak("最后一句", token="t4")
        release_first.set()
        assert latest_played.wait(3.0), "最新一句没有播放"
        _wait_until(lambda: len(played) == 2)
        _wait_until(lambda: ("t4", "completed") in done_events)
        time.sleep(0.08)
        assert synth_calls == ["第一句", "最后一句"]
        assert played == ["第一句", "最后一句"]
        assert done_events == [
            ("t2", "superseded"),
            ("t3", "superseded"),
            ("t1", "completed"),
            ("t4", "completed"),
        ]
        assert not list(tmp_path.glob("*.mp3"))
    finally:
        release_first.set()
        tts.close()


def test_edge_timeout_aborts_hung_synthesis_and_continues_with_next_sentence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first_started = threading.Event()
    calls: list[str] = []
    done_events: list[tuple[Any, str]] = []

    class HangingThenFastCommunicate:
        def __init__(
            self,
            text: str,
            voice: str,
            *,
            rate: str | None = None,
            pitch: str | None = None,
        ) -> None:
            self.text = text
            calls.append(text)
            if text == "卡住的一句":
                first_started.set()

        async def save(self, path: str) -> None:
            if self.text == "卡住的一句":
                await asyncio.sleep(2.0)
            Path(path).write_bytes(b"ID3-TIMEOUT-RECOVERY")

    monkeypatch.setattr(
        thought_tts,
        "edge_tts",
        SimpleNamespace(Communicate=HangingThenFastCommunicate),
    )
    fake_winmm = FakeWinMM(auto_stop_polls=4)
    monkeypatch.setattr(thought_tts, "winmm", fake_winmm)
    tts = thought_tts.ThoughtTTS(
        thought_tts.TTSSettings(
            enabled=True, fish_api_key="", edge_timeout=0.08
        ),
        temp_dir=tmp_path,
        on_playback_done=lambda token, reason: done_events.append(
            (token, reason)
        ),
    )
    try:
        tts.speak("卡住的一句", token="slow-1")
        assert first_started.wait(2.0), "卡住的合成没有开始"
        started = time.monotonic()
        tts.speak("下一句", token="slow-2")
        assert fake_winmm.playing.wait(2.0), "超时后没有继续播放下一句"
        assert time.monotonic() - started < 1.5
        _wait_until(lambda: fake_winmm.natural_stops == 1, timeout=3.0)
        _wait_until(lambda: ("slow-2", "completed") in done_events)
        assert done_events[:2] == [
            ("slow-1", "error"),
            ("slow-2", "completed"),
        ]
        _wait_until(lambda: not list(tmp_path.glob("*.mp3")), timeout=2.0)
        assert calls == ["卡住的一句", "下一句"]
        assert tts._thread is not None and tts._thread.is_alive()
        error = capsys.readouterr().err
        assert "edge-tts 合成失败" in error
        assert "超时" in error
        commands = _snapshot_commands(fake_winmm)
        assert commands.count("play balatro_tts") == 1
    finally:
        tts.close()


def test_playback_callbacks_deliver_token_start_and_completed_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_winmm = FakeWinMM(auto_stop_polls=4, duration_text="900")
    monkeypatch.setattr(thought_tts, "winmm", fake_winmm)
    monkeypatch.setattr(thought_tts, "synthesize_edge", _write_fake_edge_file)
    events: list[tuple[Any, ...]] = []
    tts = thought_tts.ThoughtTTS(
        thought_tts.TTSSettings(enabled=True, fish_api_key="", volume=80),
        temp_dir=tmp_path,
        on_playback_start=lambda token, text, duration_ms: events.append(
            ("start", token, text, duration_ms)
        ),
        on_playback_done=lambda token, reason: events.append(
            ("done", token, reason)
        ),
    )
    try:
        tts.speak("完成回调测试", token="rec-ok")
        _wait_until(
            lambda: ("done", "rec-ok", "completed") in events, timeout=3.0
        )
        assert events[:2] == [
            ("start", "rec-ok", "完成回调测试", 900),
            ("done", "rec-ok", "completed"),
        ]
        _wait_until(lambda: not list(tmp_path.glob("*.mp3")), timeout=2.0)
    finally:
        tts.close()


def test_mci_volume_is_applied_before_play_and_updated_mid_playback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_winmm = FakeWinMM()
    monkeypatch.setattr(thought_tts, "winmm", fake_winmm)
    monkeypatch.setattr(thought_tts, "synthesize_edge", _write_fake_edge_file)
    tts = thought_tts.ThoughtTTS(
        thought_tts.TTSSettings(enabled=True, fish_api_key="", volume=80),
        temp_dir=tmp_path,
    )
    try:
        tts.speak("音量测试")
        assert fake_winmm.playing.wait(2.0), "播放没有启动"
        _wait_until(lambda: "play balatro_tts" in _snapshot_commands(fake_winmm))

        commands = _snapshot_commands(fake_winmm)
        open_index = next(
            index
            for index, command in enumerate(commands)
            if command.startswith("open ")
        )
        play_index = commands.index("play balatro_tts")
        first_volume_index = commands.index(
            "setaudio balatro_tts volume to 800"
        )
        assert open_index < first_volume_index < play_index

        assert tts.set_volume(55) == 55
        _wait_until(
            lambda: "setaudio balatro_tts volume to 550"
            in _snapshot_commands(fake_winmm)
        )
        assert tts.adjust_volume(-10) == 45
        _wait_until(
            lambda: "setaudio balatro_tts volume to 450"
            in _snapshot_commands(fake_winmm)
        )
        assert tts.adjust_volume(1000) == 100
        _wait_until(
            lambda: "setaudio balatro_tts volume to 1000"
            in _snapshot_commands(fake_winmm)
        )
        assert tts.set_volume(-5) == 0
        _wait_until(
            lambda: "setaudio balatro_tts volume to 0"
            in _snapshot_commands(fake_winmm)
        )

        commands = _snapshot_commands(fake_winmm)
        assert commands.count("play balatro_tts") == 1
        assert len([c for c in commands if c.startswith("open ")]) == 1
        volumes = [
            command
            for command in commands
            if command.startswith("setaudio ")
        ]
        assert volumes == [
            "setaudio balatro_tts volume to 800",
            "setaudio balatro_tts volume to 550",
            "setaudio balatro_tts volume to 450",
            "setaudio balatro_tts volume to 1000",
            "setaudio balatro_tts volume to 0",
        ]
        play_index = commands.index("play balatro_tts")
        for later_volume in volumes[1:]:
            assert commands.index(later_volume) > play_index
    finally:
        tts.close()


def test_setaudio_failure_is_logged_and_does_not_block_playback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_winmm = FakeWinMM(fail_setaudio=True)
    monkeypatch.setattr(thought_tts, "winmm", fake_winmm)
    monkeypatch.setattr(thought_tts, "synthesize_edge", _write_fake_edge_file)
    tts = thought_tts.ThoughtTTS(
        thought_tts.TTSSettings(enabled=True, fish_api_key="", volume=80),
        temp_dir=tmp_path,
    )
    try:
        tts.speak("失败不阻断")
        assert fake_winmm.playing.wait(2.0), "setaudio 失败不应阻止 play"
        _wait_until(lambda: "play balatro_tts" in _snapshot_commands(fake_winmm))
        commands = _snapshot_commands(fake_winmm)
        assert commands.index(
            "setaudio balatro_tts volume to 800"
        ) < commands.index("play balatro_tts")
        first_error = capsys.readouterr().err
        assert "MCI setaudio 失败" in first_error

        assert tts.set_volume(50) == 50
        _wait_until(
            lambda: "setaudio balatro_tts volume to 500"
            in _snapshot_commands(fake_winmm)
        )
        time.sleep(0.05)
        commands = _snapshot_commands(fake_winmm)
        assert commands.count("play balatro_tts") == 1
        assert tts._thread is not None and tts._thread.is_alive()
        assert "MCI setaudio 失败" in capsys.readouterr().err
    finally:
        tts.close()


def test_playback_start_callback_reports_duration_after_play(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_winmm = FakeWinMM(duration_text="1650")
    monkeypatch.setattr(thought_tts, "winmm", fake_winmm)
    monkeypatch.setattr(thought_tts, "synthesize_edge", _write_fake_edge_file)
    observed: list[tuple[Any, str, int | None, list[str]]] = []
    tts = thought_tts.ThoughtTTS(
        thought_tts.TTSSettings(enabled=True, fish_api_key="", volume=80),
        temp_dir=tmp_path,
    )

    # 支持实例化后设置回调。
    tts.on_playback_start = (
        lambda token, text, duration_ms: observed.append(
            (token, text, duration_ms, _snapshot_commands(fake_winmm))
        )
    )
    try:
        tts.speak("声画同步测试", token="rec-1")
        assert fake_winmm.playing.wait(2.0), "播放没有启动"
        _wait_until(lambda: len(observed) == 1)
        token, text, duration_ms, commands_at_start = observed[0]
        assert token == "rec-1"
        assert text == "声画同步测试"
        assert duration_ms == 1650
        assert "play balatro_tts" in commands_at_start

        commands = _snapshot_commands(fake_winmm)
        open_index = next(
            index
            for index, command in enumerate(commands)
            if command.startswith("open ")
        )
        volume_index = commands.index("setaudio balatro_tts volume to 800")
        format_index = commands.index(
            "set balatro_tts time format milliseconds"
        )
        length_index = commands.index("status balatro_tts length")
        play_index = commands.index("play balatro_tts")
        assert open_index < volume_index < format_index < length_index < play_index
        assert len([c for c in commands if c.startswith("open ")]) == 1
    finally:
        tts.close()


@pytest.mark.parametrize(
    "fake_kwargs",
    [
        {"fail_time_format": True},
        {"fail_duration_query": True},
        {"duration_text": "not-a-number"},
        {"duration_text": ""},
        {"duration_text": "-1"},
    ],
)
def test_duration_query_failure_reports_none_and_does_not_block_playback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_kwargs: dict[str, Any],
) -> None:
    fake_winmm = FakeWinMM(**fake_kwargs)
    monkeypatch.setattr(thought_tts, "winmm", fake_winmm)
    monkeypatch.setattr(thought_tts, "synthesize_edge", _write_fake_edge_file)
    observed: list[tuple[Any, str, int | None]] = []
    tts = thought_tts.ThoughtTTS(
        thought_tts.TTSSettings(enabled=True, fish_api_key=""),
        temp_dir=tmp_path,
        on_playback_start=lambda token, text, duration_ms: observed.append(
            (token, text, duration_ms)
        ),
    )
    try:
        tts.speak("时长查询失败也不阻断", token="rec-2")
        assert fake_winmm.playing.wait(2.0), "时长查询失败不应阻断 play"
        _wait_until(lambda: len(observed) == 1)
        assert observed == [("rec-2", "时长查询失败也不阻断", None)]
        commands = _snapshot_commands(fake_winmm)
        assert (
            commands.index("set balatro_tts time format milliseconds")
            < commands.index("play balatro_tts")
        )
        assert commands.count("play balatro_tts") == 1
        assert tts._thread is not None and tts._thread.is_alive()
    finally:
        tts.close()
        capsys.readouterr()


def test_playback_callback_exception_is_logged_without_stopping_playback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_winmm = FakeWinMM()
    monkeypatch.setattr(thought_tts, "winmm", fake_winmm)
    monkeypatch.setattr(thought_tts, "synthesize_edge", _write_fake_edge_file)
    calls = 0

    def broken_callback(
        token: Any, text: str, duration_ms: int | None
    ) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("回调故障")

    tts = thought_tts.ThoughtTTS(
        thought_tts.TTSSettings(enabled=True, fish_api_key=""),
        temp_dir=tmp_path,
        on_playback_start=broken_callback,
    )
    try:
        tts.speak("回调异常不阻断", token="rec-3")
        assert fake_winmm.playing.wait(2.0)
        _wait_until(lambda: calls == 1)
        _wait_until(
            lambda: "status balatro_tts mode"
            in _snapshot_commands(fake_winmm)
        )
        assert "on_playback_start 回调异常" in capsys.readouterr().err
        assert tts._thread is not None and tts._thread.is_alive()
        assert _snapshot_commands(fake_winmm).count("play balatro_tts") == 1
    finally:
        tts.close()


def test_mute_stops_current_playback_and_cleans_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_winmm = FakeWinMM()
    monkeypatch.setattr(thought_tts, "winmm", fake_winmm)
    monkeypatch.setattr(thought_tts, "synthesize_edge", _write_fake_edge_file)
    done_events: list[tuple[Any, str]] = []
    tts = thought_tts.ThoughtTTS(
        thought_tts.TTSSettings(enabled=True, fish_api_key=""),
        temp_dir=tmp_path,
        on_playback_done=lambda token, reason: done_events.append(
            (token, reason)
        ),
    )
    try:
        tts.speak("开始播放", token="mute-active")
        assert fake_winmm.playing.wait(2.0), "播放没有启动"
        tts.speak("静音后不应播出", token="mute-pending")

        started = time.monotonic()
        assert tts.toggle() is False
        assert time.monotonic() - started < 0.5
        _wait_until(
            lambda: any(
                command == "close balatro_tts"
                for command in fake_winmm.commands
            )
        )
        assert "stop balatro_tts" in fake_winmm.commands
        assert fake_winmm.commands[0].startswith("open ")
        assert fake_winmm.commands[0].endswith(" alias balatro_tts")
        assert "play balatro_tts" in fake_winmm.commands
        _wait_until(
            lambda: {("mute-active", "stopped"), ("mute-pending", "stopped")}
            <= set(done_events)
        )
        _wait_until(lambda: not list(tmp_path.glob("*.mp3")))
    finally:
        tts.close()


def test_close_interrupts_playback_and_joins_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_winmm = FakeWinMM()
    monkeypatch.setattr(thought_tts, "winmm", fake_winmm)
    monkeypatch.setattr(thought_tts, "synthesize_edge", _write_fake_edge_file)
    done_events: list[tuple[Any, str]] = []
    tts = thought_tts.ThoughtTTS(
        thought_tts.TTSSettings(enabled=True, fish_api_key=""),
        temp_dir=tmp_path,
        on_playback_done=lambda token, reason: done_events.append(
            (token, reason)
        ),
    )
    try:
        tts.speak("关闭即打断", token="close-active")
        assert fake_winmm.playing.wait(2.0), "播放没有启动"
        started = time.monotonic()
        tts.close()
        assert time.monotonic() - started < 1.0
        assert tts._thread is not None and not tts._thread.is_alive()
        assert "stop balatro_tts" in fake_winmm.commands
        assert "close balatro_tts" in fake_winmm.commands
        assert ("close-active", "stopped") in done_events
        _wait_until(lambda: not list(tmp_path.glob("*.mp3")))
    finally:
        tts.close()
