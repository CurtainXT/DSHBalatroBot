"""BalatroBot 的异步 JSON-RPC 2.0 客户端与统一错误模型。

传输约定：
- 向 ``BALATROBOT_URL``（默认 http://127.0.0.1:12346）的 ``/`` POST JSON-RPC 2.0。
- 读操作（health / gamestate / rpc.discover）可安全重试；写操作只在明确尚未
  建立连接时重试，超时或连接中断后绝不盲目重放，先让调用方读取状态确认。
- 所有对 BalatroBot 的业务错误都转换成 :class:`BalatroRPCError` 的子类，
  保留服务端原始 message、JSON-RPC code 与 ``data.name``，并附带中文可执行提示。
"""

from __future__ import annotations

import asyncio
import itertools
import os
from typing import Any, Mapping, Protocol, runtime_checkable

import httpx

from models import RawGameState


DEFAULT_RPC_URL = "http://127.0.0.1:12346"
DEFAULT_TIMEOUT = 30.0
DEFAULT_READ_RETRIES = 2
DEFAULT_WRITE_RETRIES = 1

READ_ONLY_METHODS = frozenset({"health", "gamestate", "rpc.discover"})

_RPC_CODE_NAMES: dict[int, str] = {
    -32700: "PARSE_ERROR",
    -32600: "INVALID_REQUEST",
    -32601: "METHOD_NOT_FOUND",
    -32602: "INVALID_PARAMS",
    -32603: "INTERNAL_ERROR",
    -32000: "INTERNAL_ERROR",
    -32001: "BAD_REQUEST",
    -32002: "INVALID_STATE",
    -32003: "NOT_ALLOWED",
}

_ERROR_HINTS: dict[str, str] = {
    "INVALID_STATE": "当前游戏阶段不允许该操作；请先调用 get_state 查看 state，再选择对应动作。",
    "BAD_REQUEST": "请求参数无效；请检查索引是否越界、选牌数量/是否重复，以及目标牌是否符合要求。",
    "NOT_ALLOWED": "游戏规则不允许该操作（例如余额不足、槽位已满，或 Boss 盲注不能跳过）。",
    "INTERNAL_ERROR": "BalatroBot 服务端返回内部错误；可先调用 get_state 确认状态，必要时保存并重启游戏。",
    "METHOD_NOT_FOUND": "BalatroBot 不支持该 RPC 方法；请确认 BalatroBot 版本与调用名称。",
    "INVALID_PARAMS": "RPC 参数结构不符合 BalatroBot 要求；请检查参数名与类型。",
}


class BalatroRPCError(Exception):
    """所有 BalatroBot 调用错误的基类。"""

    default_code = "RPC_ERROR"
    default_hint: str | None = None

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        rpc_code: int | None = None,
        data: Any = None,
        hint: str | None = None,
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message.strip() or "BalatroBot RPC 调用失败"
        self.code = code or self.default_code
        self.rpc_code = rpc_code
        self.data = data
        self.hint = hint if hint is not None else self.default_hint
        self.http_status = http_status

    def to_dict(self) -> dict[str, Any]:
        """供 MCP 工具格式化错误时使用的稳定结构。"""
        result: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.rpc_code is not None:
            result["rpc_code"] = self.rpc_code
        if self.data is not None:
            result["data"] = self.data
        if self.hint:
            result["hint"] = self.hint
        if self.http_status is not None:
            result["http_status"] = self.http_status
        return result

    def __str__(self) -> str:
        return self.message


class RPCConnectionError(BalatroRPCError):
    default_code = "RPC_UNAVAILABLE"
    default_hint = (
        "请确认 Balatro 游戏已启动并启用了 BalatroBot 模组，且 BALATROBOT_URL "
        "指向正确地址；也可以设置 MOCK_MODE=1 使用离线 mock。"
    )


class RPCTimeoutError(BalatroRPCError):
    default_code = "RPC_TIMEOUT"
    default_hint = (
        "请确认游戏未卡死或暂停在动画/菜单中，并可尝试调大 BALATROBOT_TIMEOUT。"
    )


class RPCProtocolError(BalatroRPCError):
    default_code = "RPC_PROTOCOL_ERROR"
    default_hint = (
        "请确认 BALATROBOT_URL 指向 BalatroBot 的 JSON-RPC 服务（不是其它网页），"
        "并检查游戏/模组日志中的响应错误。"
    )


class RPCServerError(BalatroRPCError):
    """BalatroBot 按 JSON-RPC error 返回的业务错误。"""

    default_code = "RPC_ERROR"


@runtime_checkable
class RPCBackend(Protocol):
    """真实 RPC 与 MockRPC 共有的最小异步接口。"""

    async def call(
        self, method: str, params: Mapping[str, Any] | None = None
    ) -> Any:  # pragma: no cover - 协议声明
        ...


def _env_value(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def mock_mode_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """读取 ``MOCK_MODE``；1/true/yes/on 为开启，其余为关闭。"""
    raw = _env_value(environ).get("MOCK_MODE", "")
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(
    name: str, default: float, environ: Mapping[str, str] | None = None
) -> float:
    raw = _env_value(environ).get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _env_int(
    name: str, default: int, environ: Mapping[str, str] | None = None
) -> int:
    raw = _env_value(environ).get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


def _server_error_from_payload(
    error: Any,
    *,
    method: str,
    http_status: int | None = None,
) -> RPCServerError:
    """把 JSON-RPC error 对象转成保留原始信息的 RPCServerError。"""
    if not isinstance(error, Mapping):
        return RPCServerError(
            f"BalatroBot 在调用 {method} 时返回了无法识别的错误: {error}",
            code="RPC_ERROR",
            http_status=http_status,
        )

    raw_code = error.get("code")
    rpc_code = raw_code if isinstance(raw_code, int) else None
    raw_message = error.get("message")
    message = (
        raw_message.strip()
        if isinstance(raw_message, str) and raw_message.strip()
        else "BalatroBot 返回未知错误"
    )
    data = error.get("data")

    name: str | None = None
    if isinstance(data, Mapping):
        candidate = data.get("name")
        if isinstance(candidate, str) and candidate.strip():
            name = candidate.strip()
    if name is None and rpc_code is not None:
        name = _RPC_CODE_NAMES.get(rpc_code)
    if name is None:
        name = "RPC_ERROR"
    name = name.upper()

    return RPCServerError(
        f"BalatroBot 拒绝了 {method}: {message}",
        code=name,
        rpc_code=rpc_code,
        data=data,
        hint=_ERROR_HINTS.get(name),
        http_status=http_status,
    )


class BalatroRPC:
    """BalatroBot JSON-RPC 2.0 异步客户端。"""

    def __init__(
        self,
        url: str | None = None,
        *,
        timeout: float | None = None,
        read_retries: int | None = None,
        write_retries: int | None = None,
        retry_backoff: float = 0.25,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        configured_url = (
            url if url is not None else os.environ.get("BALATROBOT_URL")
        ) or DEFAULT_RPC_URL
        self.url = configured_url.strip().rstrip("/")
        if not self.url.lower().startswith(("http://", "https://")):
            raise ValueError(
                "BALATROBOT_URL 必须以 http:// 或 https:// 开头，"
                f"当前值: {configured_url!r}"
            )
        # 与官方文档的 POST http://host:port/ 一致。
        self.endpoint = self.url + "/"

        env_timeout = _env_float("BALATROBOT_TIMEOUT", DEFAULT_TIMEOUT)
        self.timeout = float(timeout if timeout is not None else env_timeout)
        if self.timeout <= 0:
            raise ValueError("BALATROBOT_TIMEOUT/timeout 必须大于 0")

        env_read_retries = _env_int("BALATROBOT_RETRIES", DEFAULT_READ_RETRIES)
        self.read_retries = (
            read_retries if read_retries is not None else env_read_retries
        )
        self.write_retries = (
            write_retries if write_retries is not None else DEFAULT_WRITE_RETRIES
        )
        if self.read_retries < 0 or self.write_retries < 0:
            raise ValueError("read_retries/write_retries 不能为负数")
        self.retry_backoff = max(0.0, float(retry_backoff))
        self._transport = transport
        self._request_ids = itertools.count(1)

    async def call(
        self, method: str, params: Mapping[str, Any] | None = None
    ) -> Any:
        """调用一个 BalatroBot JSON-RPC 方法并返回 ``result``。"""
        if not isinstance(method, str) or not method.strip():
            raise ValueError("RPC method 必须是非空字符串")
        if params is not None and not isinstance(params, Mapping):
            raise TypeError("RPC params 必须是 mapping 或 None")

        attempts_allowed = (
            self.read_retries
            if method in READ_ONLY_METHODS
            else self.write_retries
        )
        attempt = 0
        while True:
            request_id = next(self._request_ids)
            payload: dict[str, Any] = {
                "jsonrpc": "2.0",
                "method": method,
                "id": request_id,
            }
            if params:
                payload["params"] = dict(params)

            try:
                async with httpx.AsyncClient(
                    timeout=self.timeout, transport=self._transport
                ) as client:
                    response = await client.post(
                        self.endpoint,
                        json=payload,
                        headers={"Accept": "application/json"},
                    )
            except httpx.HTTPError as exc:
                if attempt < attempts_allowed and self._is_retryable(
                    method, exc
                ):
                    await self._backoff(attempt)
                    attempt += 1
                    continue
                raise self._translate_transport_error(method, exc) from exc

            return self._parse_response(response, request_id=request_id, method=method)

    def _is_retryable(self, method: str, exc: httpx.HTTPError) -> bool:
        if method in READ_ONLY_METHODS:
            # 读操作幂等：超时、连接重置等都可安全重试。
            return isinstance(exc, httpx.TransportError)
        # 写操作可能已有副作用：只有连接尚未建立时的错误才可重试。
        return isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))

    async def _backoff(self, attempt: int) -> None:
        delay = self.retry_backoff * (2**attempt)
        if delay > 0:
            await asyncio.sleep(delay)

    def _translate_transport_error(
        self, method: str, exc: httpx.HTTPError
    ) -> BalatroRPCError:
        is_write = method not in READ_ONLY_METHODS
        uncertain = is_write and not isinstance(
            exc, (httpx.ConnectError, httpx.ConnectTimeout)
        )
        if isinstance(exc, httpx.TimeoutException):
            if uncertain:
                message = (
                    f"调用 BalatroBot 的 {method} 超时（{self.timeout:g}s）；"
                    "操作是否已执行未知，请先调用 get_state 确认后再决定是否重试。"
                )
            else:
                message = (
                    f"调用 BalatroBot 的 {method} 超时（{self.timeout:g}s），"
                    f"地址 {self.endpoint}。"
                )
            return RPCTimeoutError(message)

        if isinstance(
            exc, (httpx.ConnectError, httpx.ConnectTimeout)
        ):
            detail = str(exc).strip() or exc.__class__.__name__
            return RPCConnectionError(
                f"无法连接 BalatroBot（{self.endpoint}）: {detail}"
            )

        detail = str(exc).strip() or exc.__class__.__name__
        if uncertain:
            message = (
                f"调用 BalatroBot 的 {method} 时连接中断：{detail}。"
                "操作是否已执行未知，请先调用 get_state 确认后再决定是否重试。"
            )
        else:
            message = f"调用 BalatroBot 的 {method} 时网络异常：{detail}"
        return RPCConnectionError(message)

    def _parse_response(
        self, response: httpx.Response, *, request_id: int, method: str
    ) -> Any:
        status = response.status_code
        try:
            payload = response.json()
        except ValueError as exc:
            snippet = " ".join(response.text.strip().split())[:200]
            suffix = f": {snippet}" if snippet else ""
            raise RPCProtocolError(
                f"BalatroBot 返回了非 JSON 响应（HTTP {status}，method={method}）{suffix}"
            ) from exc

        if not isinstance(payload, dict):
            raise RPCProtocolError(
                f"BalatroBot 返回的 JSON-RPC 响应不是对象（HTTP {status}，method={method}）"
            )

        if payload.get("error") is not None:
            raise _server_error_from_payload(
                payload["error"], method=method, http_status=status
            )

        if status >= 400:
            raise RPCProtocolError(
                f"BalatroBot 返回 HTTP {status}（method={method}），响应中没有 JSON-RPC error"
            )

        if payload.get("jsonrpc") not in (None, "2.0"):
            raise RPCProtocolError(
                f"BalatroBot 响应 jsonrpc 版本无效: {payload.get('jsonrpc')!r}"
            )
        if payload.get("id") != request_id:
            raise RPCProtocolError(
                f"BalatroBot 响应 id 不匹配（请求 {request_id}，响应 {payload.get('id')!r}）"
            )
        if "result" not in payload:
            raise RPCProtocolError(
                f"BalatroBot 响应缺少 result 字段（method={method}）"
            )
        return payload["result"]

    async def health(self) -> dict[str, Any]:
        result = await self.call("health")
        if not isinstance(result, Mapping):
            raise RPCProtocolError("BalatroBot health 响应结构无效：期望 JSON 对象")
        return dict(result)

    async def gamestate(self) -> RawGameState:
        result = await self.call("gamestate")
        if not isinstance(result, Mapping):
            raise RPCProtocolError("BalatroBot gamestate 响应结构无效：期望 JSON 对象")
        try:
            return RawGameState.model_validate(result)
        except ValueError as exc:
            raise RPCProtocolError(
                f"BalatroBot gamestate 响应未通过结构校验: {exc}"
            ) from exc


def create_rpc(
    *,
    mock: bool | None = None,
    seed: int | None = 0,
    **kwargs: Any,
) -> RPCBackend:
    """按 ``MOCK_MODE`` 创建后端；``MOCK_MODE=1`` 时返回离线 MockRPC。"""
    use_mock = mock_mode_enabled() if mock is None else mock
    if use_mock:
        from mock_rpc import MockRPC

        return MockRPC(seed=seed)
    return BalatroRPC(**kwargs)


__all__ = [
    "BalatroRPC",
    "BalatroRPCError",
    "DEFAULT_READ_RETRIES",
    "DEFAULT_RPC_URL",
    "DEFAULT_TIMEOUT",
    "DEFAULT_WRITE_RETRIES",
    "READ_ONLY_METHODS",
    "RPCBackend",
    "RPCConnectionError",
    "RPCProtocolError",
    "RPCServerError",
    "RPCTimeoutError",
    "create_rpc",
    "mock_mode_enabled",
]
