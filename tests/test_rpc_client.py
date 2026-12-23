from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from balatro_rpc import (
    BalatroRPC,
    RPCConnectionError,
    RPCProtocolError,
    RPCServerError,
    RPCTimeoutError,
    create_rpc,
)
from mock_rpc import MockRPC
from models import RawGameState


def _success(
    request: httpx.Request, result: Any, *, status_code: int = 200
) -> httpx.Response:
    body = json.loads(request.content)
    return httpx.Response(
        status_code,
        json={"jsonrpc": "2.0", "id": body["id"], "result": result},
        request=request,
    )


def _make_rpc(
    handler: Any, **overrides: Any
) -> BalatroRPC:
    options: dict[str, Any] = {
        "timeout": 0.05,
        "read_retries": 0,
        "write_retries": 0,
        "retry_backoff": 0.0,
    }
    options.update(overrides)
    return BalatroRPC(
        "http://mock-balatro:12346",
        transport=httpx.MockTransport(handler),
        **options,
    )


def test_normal_calls_send_jsonrpc_and_return_results() -> None:
    recorded: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        recorded.append(
            {
                "method": request.method,
                "path": request.url.path,
                "host": request.url.host,
                "port": request.url.port,
                "headers": dict(request.headers),
                "body": body,
            }
        )
        method = body["method"]
        if method == "health":
            result: Any = {"status": "ok", "version": "test"}
        elif method == "gamestate":
            result = {"state": "SELECTING_HAND", "money": 20}
        elif method == "play":
            result = {"state": "ROUND_EVAL", "round_num": 1}
        else:  # pragma: no cover - 防御测试本身写错
            raise AssertionError(f"unexpected method {method}")
        return _success(request, result)

    async def scenario() -> None:
        rpc = _make_rpc(handler, timeout=1.0)
        health = await rpc.health()
        state = await rpc.gamestate()
        result = await rpc.call("play", {"cards": [0, 1]})

        assert health == {"status": "ok", "version": "test"}
        assert isinstance(state, RawGameState)
        assert state.state == "SELECTING_HAND"
        assert state.money == 20
        assert result == {"state": "ROUND_EVAL", "round_num": 1}

    asyncio.run(scenario())

    assert len(recorded) == 3
    assert [item["method"] for item in recorded] == ["POST"] * 3
    assert [(item["host"], item["port"], item["path"]) for item in recorded] == [
        ("mock-balatro", 12346, "/")
    ] * 3
    bodies = [item["body"] for item in recorded]
    assert [body["jsonrpc"] for body in bodies] == ["2.0"] * 3
    assert [body["id"] for body in bodies] == [1, 2, 3]
    assert [body["method"] for body in bodies] == ["health", "gamestate", "play"]
    assert "params" not in bodies[0]
    assert "params" not in bodies[1]
    assert bodies[2]["params"] == {"cards": [0, 1]}
    assert recorded[0]["headers"]["accept"] == "application/json"
    assert "application/json" in recorded[0]["headers"]["content-type"]


def test_read_timeout_is_retried_then_succeeds() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("read timed out", request=request)
        return _success(request, {"state": "SELECTING_HAND", "money": 20})

    async def scenario() -> None:
        rpc = _make_rpc(handler, timeout=0.05, read_retries=1)
        result = await rpc.call("gamestate")
        assert result == {"state": "SELECTING_HAND", "money": 20}

    asyncio.run(scenario())
    assert calls == 2


def test_read_timeout_exhausts_retry_budget() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("still timing out", request=request)

    async def scenario() -> None:
        rpc = _make_rpc(handler, timeout=0.05, read_retries=2)
        with pytest.raises(RPCTimeoutError) as exc_info:
            await rpc.call("gamestate")
        error = exc_info.value
        assert error.code == "RPC_TIMEOUT"
        assert "gamestate" in error.message
        assert "超时" in error.message
        assert "操作是否已执行未知" not in error.message
        assert error.to_dict()["code"] == "RPC_TIMEOUT"

    asyncio.run(scenario())
    assert calls == 3


def test_write_connect_error_is_retried_then_succeeds() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("connection refused", request=request)
        return _success(request, {"state": "BLIND_SELECT"})

    async def scenario() -> None:
        rpc = _make_rpc(handler, write_retries=1)
        result = await rpc.call("select")
        assert result == {"state": "BLIND_SELECT"}

    asyncio.run(scenario())
    assert calls == 2


def test_write_timeout_is_not_retried_and_flags_uncertain_outcome() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("write timed out", request=request)

    async def scenario() -> None:
        rpc = _make_rpc(handler, timeout=1.5, write_retries=3)
        with pytest.raises(RPCTimeoutError) as exc_info:
            await rpc.call("play", {"cards": [0, 1]})
        error = exc_info.value
        assert error.code == "RPC_TIMEOUT"
        assert "play" in error.message
        assert "1.5s" in error.message
        assert "操作是否已执行未知" in error.message
        assert "get_state" in error.message
        assert "traceback" not in error.message.lower()

    asyncio.run(scenario())
    assert calls == 1


def test_read_connection_error_maps_to_rpc_unavailable() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("connection refused", request=request)

    async def scenario() -> None:
        rpc = _make_rpc(handler, read_retries=1)
        with pytest.raises(RPCConnectionError) as exc_info:
            await rpc.health()
        error = exc_info.value
        assert error.code == "RPC_UNAVAILABLE"
        assert "无法连接 BalatroBot" in error.message
        assert "mock-balatro:12346" in error.message
        assert "connection refused" in error.message

    asyncio.run(scenario())
    assert calls == 2


def test_write_connection_drop_is_not_retried_and_flags_uncertain_outcome() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.RemoteProtocolError(
            "peer closed connection without sending complete message body",
            request=request,
        )

    async def scenario() -> None:
        rpc = _make_rpc(handler, write_retries=3)
        with pytest.raises(RPCConnectionError) as exc_info:
            await rpc.call("select")
        error = exc_info.value
        assert error.code == "RPC_UNAVAILABLE"
        assert "连接中断" in error.message
        assert "peer closed connection" in error.message
        assert "操作是否已执行未知" in error.message
        assert "get_state" in error.message
        assert "traceback" not in error.message.lower()

    asyncio.run(scenario())
    assert calls == 1


def test_non_json_response_maps_to_protocol_error() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            502,
            text="<html>Bad Gateway</html>",
            headers={"Content-Type": "text/html"},
            request=request,
        )

    async def scenario() -> None:
        rpc = _make_rpc(handler, read_retries=3)
        with pytest.raises(RPCProtocolError) as exc_info:
            await rpc.call("gamestate")
        error = exc_info.value
        assert error.code == "RPC_PROTOCOL_ERROR"
        assert "非 JSON 响应" in error.message
        assert "HTTP 502" in error.message
        assert "method=gamestate" in error.message
        assert "Bad Gateway" in error.message
        assert error.http_status is None

    asyncio.run(scenario())
    # JSON 解析失败发生在收到 HTTP 响应之后，不应触发传输层重试。
    assert calls == 1


@pytest.mark.parametrize(
    ("kind", "expected_part", "mentions_method"),
    [
        ("not_object", "不是对象", True),
        ("missing_result", "缺少 result", True),
        ("wrong_version", "jsonrpc 版本无效", False),
        ("wrong_id", "响应 id 不匹配", False),
        ("http_status", "HTTP 500", True),
    ],
)
def test_malformed_jsonrpc_envelope_maps_to_protocol_error(
    kind: str, expected_part: str, mentions_method: bool
) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = json.loads(request.content)
        if kind == "not_object":
            return httpx.Response(200, json=["unexpected"], request=request)
        if kind == "missing_result":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "foo": "bar"},
                request=request,
            )
        if kind == "wrong_version":
            return httpx.Response(
                200,
                json={"jsonrpc": "1.0", "id": body["id"], "result": {}},
                request=request,
            )
        if kind == "wrong_id":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": 987654, "result": {}},
                request=request,
            )
        return httpx.Response(
            500,
            json={"foo": "bar"},
            request=request,
        )

    async def scenario() -> None:
        rpc = _make_rpc(handler, read_retries=2)
        with pytest.raises(RPCProtocolError) as exc_info:
            await rpc.call("gamestate")
        error = exc_info.value
        assert error.code == "RPC_PROTOCOL_ERROR"
        assert expected_part in error.message
        if mentions_method:
            assert "method=gamestate" in error.message

    asyncio.run(scenario())
    assert calls == 1


@pytest.mark.parametrize(
    ("error_payload", "expected_code", "expected_hint_part"),
    [
        (
            {
                "code": -32001,
                "message": "Hand index out of range",
                "data": {"name": "BAD_REQUEST", "detail": "index=9"},
            },
            "BAD_REQUEST",
            "请求参数无效",
        ),
        (
            {"code": -32002, "message": "Not in SELECTING_HAND"},
            "INVALID_STATE",
            "当前游戏阶段不允许该操作",
        ),
        (
            {"code": -32003, "message": "Cannot skip boss blind"},
            "NOT_ALLOWED",
            "游戏规则不允许该操作",
        ),
        ({"code": -32601, "message": "Method not found"}, "METHOD_NOT_FOUND", None),
        ({"code": -32099, "message": "Unknown upstream error"}, "RPC_ERROR", None),
        (
            {
                "code": -32001,
                "message": "Custom upstream failure",
                "data": {"name": "CUSTOM_FAILURE"},
            },
            "CUSTOM_FAILURE",
            None,
        ),
    ],
)
def test_jsonrpc_error_payload_is_mapped(
    error_payload: dict[str, Any],
    expected_code: str,
    expected_hint_part: str | None,
) -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        return httpx.Response(
            400,
            json={"jsonrpc": "2.0", "id": body["id"], "error": error_payload},
            request=request,
        )

    async def scenario() -> None:
        rpc = _make_rpc(handler, write_retries=2)
        with pytest.raises(RPCServerError) as exc_info:
            await rpc.call("play", {"cards": [9]})
        error = exc_info.value
        assert error.code == expected_code
        assert error.rpc_code == error_payload["code"]
        assert error.message == (
            f"BalatroBot 拒绝了 play: {error_payload['message']}"
        )
        assert error.http_status == 400
        if "data" in error_payload:
            assert error.data == error_payload["data"]
        else:
            assert error.data is None
        if expected_hint_part is not None:
            assert error.hint is not None
            assert expected_hint_part in error.hint

        error_dict = error.to_dict()
        assert error_dict["code"] == expected_code
        assert error_dict["rpc_code"] == error_payload["code"]
        assert error_dict["http_status"] == 400
        assert "traceback" not in error_dict["message"].lower()
        if "data" in error_payload:
            assert error_dict["data"] == error_payload["data"]
        else:
            assert "data" not in error_dict

    asyncio.run(scenario())
    # JSON-RPC 业务错误是已收到明确响应，不应重试写操作。
    assert len(seen) == 1
    assert seen[0]["method"] == "play"
    assert seen[0]["params"] == {"cards": [9]}


def test_health_and_gamestate_reject_wrong_result_shapes() -> None:
    def bad_list_handler(request: httpx.Request) -> httpx.Response:
        return _success(request, ["not", "an", "object"])

    def bad_state_handler(request: httpx.Request) -> httpx.Response:
        return _success(request, {"state": 123})

    async def scenario() -> None:
        bad_list = _make_rpc(bad_list_handler)
        with pytest.raises(RPCProtocolError) as exc_info:
            await bad_list.health()
        assert "health 响应结构无效" in exc_info.value.message

        with pytest.raises(RPCProtocolError) as exc_info:
            await bad_list.gamestate()
        assert "gamestate 响应结构无效" in exc_info.value.message

        bad_state = _make_rpc(bad_state_handler)
        with pytest.raises(RPCProtocolError) as exc_info:
            await bad_state.gamestate()
        error = exc_info.value
        assert error.code == "RPC_PROTOCOL_ERROR"
        assert "未通过结构校验" in error.message

    asyncio.run(scenario())


def test_create_rpc_selects_backend_by_mock_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOCK_MODE", "1")
    assert isinstance(create_rpc(), MockRPC)

    def handler(request: httpx.Request) -> httpx.Response:
        return _success(request, {"status": "ok"})

    monkeypatch.setenv("MOCK_MODE", "0")
    real = create_rpc(transport=httpx.MockTransport(handler))
    assert isinstance(real, BalatroRPC)
    assert asyncio.run(real.health()) == {"status": "ok"}

    monkeypatch.setenv("MOCK_MODE", "1")
    forced_real = create_rpc(
        mock=False, transport=httpx.MockTransport(handler)
    )
    assert isinstance(forced_real, BalatroRPC)
