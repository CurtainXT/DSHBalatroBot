"""Balatro MCP Server：stdio 传输，供 DSH（或其它 MCP 客户端）调用。

所有对局操作都先通过 ``RPCBackend.call("gamestate")`` 读取最新状态，在本地
完成阶段、索引和排列校验后才发送写请求；成功时返回精简的 ``StateView``。
工具不向客户端抛异常或堆栈，只返回 ``{ok: true, ...}`` 或
``{ok: false, error: {...}}``。
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from fastmcp import FastMCP
from pydantic import ValidationError

from balatro_rpc import BalatroRPCError, RPCBackend, create_rpc
from models import RawGameState, StateView, shop_offers
from run_notes import (
    RunNotesError,
    append_note as persist_note,
    read_notes as load_notes,
)


logger = logging.getLogger("balatrobot_mcp")

MAX_SELECTED_CARDS = 5
ACTIVE_STATES = {"SELECTING_HAND", "SHOP", "SMODS_BOOSTER_OPENED"}


class ActionError(Exception):
    """可直接返回给 MCP 客户端的业务校验错误。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint

    def to_dict(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.hint:
            error["hint"] = self.hint
        return error


class StateFormatError(Exception):
    """上游返回的 gamestate 与预期的 BalatroBot 结构不符。"""


def _validation_summary(exc: ValidationError) -> str:
    parts: list[str] = []
    errors = exc.errors(include_url=False)
    for item in errors[:3]:
        location = ".".join(str(part) for part in item.get("loc", ())) or "<root>"
        parts.append(f"{location}: {item.get('msg', 'invalid')}")
    if len(errors) > 3:
        parts.append(f"另有 {len(errors) - 3} 项")
    return "; ".join(parts) or "结构校验失败"


def _raw_and_view(payload: Any) -> tuple[RawGameState, StateView]:
    if isinstance(payload, RawGameState):
        raw = payload
    elif isinstance(payload, Mapping):
        try:
            raw = RawGameState.model_validate(payload)
        except ValidationError as exc:
            raise StateFormatError(
                f"gamestate 返回结构无效（{_validation_summary(exc)}）"
            ) from exc
    else:
        raise StateFormatError(
            f"gamestate 返回应为对象，实际为 {type(payload).__name__}"
        )
    try:
        view = StateView.from_raw(raw)
    except ValidationError as exc:
        raise StateFormatError(
            f"gamestate 无法转换为精简状态（{_validation_summary(exc)}）"
        ) from exc
    return raw, view


def _state_response(view: StateView) -> dict[str, Any]:
    return {"ok": True, "state": view.to_dict()}


def _error_response(error: dict[str, Any]) -> dict[str, Any]:
    return {"ok": False, "error": error}


def _handle_exception(exc: BaseException, *, operation: str) -> dict[str, Any]:
    if isinstance(exc, ActionError):
        return _error_response(exc.to_dict())
    if isinstance(exc, BalatroRPCError):
        return _error_response(exc.to_dict())
    if isinstance(exc, RunNotesError):
        return _error_response(exc.to_dict())
    if isinstance(exc, StateFormatError):
        return _error_response(
            {
                "code": "RPC_INVALID_RESPONSE",
                "message": str(exc),
                "hint": (
                    "请核对 BalatroBot 版本；若操作已经送达游戏，"
                    "先调用 get_state 确认状态再决定是否重试。"
                ),
            }
        )
    logger.exception("Unexpected error during %s", operation)
    return _error_response(
        {
            "code": "INTERNAL_ERROR",
            "message": f"{operation} 发生内部错误，未返回堆栈信息。",
            "hint": (
                "请查看 MCP Server 的 stderr 日志；"
                "若操作可能已送达游戏，先调用 get_state 核对状态。"
            ),
        }
    )


async def _fetch_state(backend: RPCBackend) -> tuple[RawGameState, StateView]:
    payload = await backend.call("gamestate")
    return _raw_and_view(payload)


async def _call_and_view(
    backend: RPCBackend,
    method: str,
    params: Mapping[str, Any] | None = None,
) -> StateView:
    payload = await backend.call(method, params)
    _, view = _raw_and_view(payload)
    return view


def _range_hint(total: int) -> str:
    if total <= 0:
        return "当前没有有效索引"
    if total == 1:
        return "有效索引: 0"
    return f"有效索引: 0..{total - 1}"


def _require_target_index(
    target_index: int | None,
    *,
    total: int,
    label: str,
) -> int:
    if target_index is None:
        raise ActionError(
            "BAD_REQUEST",
            f"{label}需要提供 target_index",
            hint=_range_hint(total),
        )
    if (
        isinstance(target_index, bool)
        or not isinstance(target_index, int)
        or target_index < 0
        or target_index >= total
    ):
        raise ActionError(
            "BAD_REQUEST",
            f"{label}的 target_index={target_index!r} 越界或不是合法整数",
            hint=_range_hint(total),
        )
    return target_index


def _reject_target_index(target_index: int | None, *, action: str) -> None:
    if target_index is not None:
        raise ActionError(
            "BAD_REQUEST",
            f"shop_action({action!r}) 不接受 target_index",
        )


def _reject_card_indices(
    card_indices: list[int] | None, *, action: str
) -> None:
    if card_indices is not None:
        raise ActionError(
            "BAD_REQUEST",
            f"shop_action({action!r}) 不接受 card_indices",
        )


def _validate_hand_selection(
    indices: Sequence[int],
    hand_size: int,
    *,
    label: str = "indices",
) -> list[int]:
    if isinstance(indices, (str, bytes)) or not isinstance(indices, Sequence):
        raise ActionError("BAD_REQUEST", f"{label} 必须是整数列表")
    if len(indices) == 0:
        raise ActionError("BAD_REQUEST", f"{label} 不能为空，至少选择 1 张手牌")
    if len(indices) > MAX_SELECTED_CARDS:
        raise ActionError(
            "BAD_REQUEST",
            f"{label} 最多选择 {MAX_SELECTED_CARDS} 张手牌，收到 {len(indices)} 张",
        )
    normalized: list[int] = []
    seen: set[int] = set()
    for value in indices:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ActionError(
                "BAD_REQUEST", f"{label} 只能包含整数，收到 {value!r}"
            )
        if value < 0 or value >= hand_size:
            raise ActionError(
                "BAD_REQUEST",
                f"手牌索引越界: {value}",
                hint=f"当前手牌共 {hand_size} 张，" + _range_hint(hand_size),
            )
        if value in seen:
            raise ActionError(
                "BAD_REQUEST", f"{label} 包含重复的手牌索引: {value}"
            )
        seen.add(value)
        normalized.append(value)
    return normalized


def _validate_order(order: Sequence[int], joker_count: int) -> list[int]:
    if isinstance(order, (str, bytes)) or not isinstance(order, Sequence):
        raise ActionError("BAD_REQUEST", "order 必须是整数列表")
    if len(order) != joker_count:
        raise ActionError(
            "BAD_REQUEST",
            f"order 长度必须等于小丑牌数量 {joker_count}，收到 {len(order)}",
            hint=f"order 必须是 0..{joker_count - 1} 的完整排列"
            if joker_count
            else "当前没有小丑牌，order 必须为空列表 []",
        )
    normalized: list[int] = []
    seen: set[int] = set()
    for value in order:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ActionError(
                "BAD_REQUEST", f"order 只能包含整数，收到 {value!r}"
            )
        normalized.append(value)
        seen.add(value)
    expected = set(range(joker_count))
    if seen != expected or len(seen) != len(order):
        raise ActionError(
            "BAD_REQUEST",
            f"order 必须是 0..{joker_count - 1} 的完整排列，收到 {normalized}",
            hint=(
                "顺序表示新位置对应的旧索引：例如 [1, 0] 表示交换前两张小丑牌；"
                "不能重复、遗漏或越界。"
            ),
        )
    return normalized


def create_server(
    backend: RPCBackend | None = None,
    *,
    notes_path: str | os.PathLike[str] | None = None,
) -> FastMCP:
    """组装并返回注册了 8 个工具的 FastMCP Server。"""

    rpc = backend if backend is not None else create_rpc()
    server = FastMCP(
        name="balatrobot-mcp",
        instructions=(
            "Balatro 对局控制。先用 get_state 读取精简状态；所有列表索引均为 "
            "0-based。写操作会再次读取最新状态校验阶段/索引，成功后返回新状态。"
            "需要目标手牌的消耗牌或开包选项使用 shop_action 的 card_indices。"
        ),
        strict_input_validation=True,
    )

    @server.tool(
        name="get_state",
        description=(
            "读取 Balatro 当前局势的精简 StateView（手牌/小丑/消耗牌/商店/盲注"
            "目标分/当前得分等）。只读，不会改变游戏状态。"
        ),
    )
    async def get_state() -> dict[str, Any]:
        try:
            _, view = await _fetch_state(rpc)
            return _state_response(view)
        except Exception as exc:  # noqa: BLE001 - 工具边界统一转成错误信封
            return _handle_exception(exc, operation="get_state")

    @server.tool(
        name="select_blind",
        description=(
            "在 BLIND_SELECT 阶段选择 blind：action='play' 进入当前盲注并开始"
            "选牌；action='skip' 跳过当前非 Boss 盲注并留在选择界面。"
        ),
    )
    async def select_blind(
        action: Literal["play", "skip"],
    ) -> dict[str, Any]:
        try:
            if action not in {"play", "skip"}:
                raise ActionError(
                    "BAD_REQUEST", "action 必须是 'play' 或 'skip'"
                )
            _, view = await _fetch_state(rpc)
            if view.state != "BLIND_SELECT":
                raise ActionError(
                    "INVALID_STATE",
                    f"当前状态 {view.state} 不能选择盲注，需要 BLIND_SELECT",
                    hint="先完成当前回合，或从 ROUND_EVAL/SHOP 推进到盲注选择。",
                )
            if action == "skip":
                if view.current_blind == "boss":
                    raise ActionError(
                        "NOT_ALLOWED",
                        "Boss 盲注不能跳过，请选择 play",
                    )
                new_view = await _call_and_view(rpc, "skip")
            else:
                new_view = await _call_and_view(rpc, "select")
            return _state_response(new_view)
        except Exception as exc:  # noqa: BLE001
            return _handle_exception(exc, operation="select_blind")

    @server.tool(
        name="play_cards",
        description=(
            "在 SELECTING_HAND 阶段打出手牌。indices 是当前 hand 的 0-based 索引，"
            "1~5 张、不可重复；成功后返回出牌后的新状态（可能进入 ROUND_EVAL 或 "
            "GAME_OVER）。"
        ),
    )
    async def play_cards(indices: list[int]) -> dict[str, Any]:
        try:
            _, view = await _fetch_state(rpc)
            if view.state != "SELECTING_HAND":
                raise ActionError(
                    "INVALID_STATE",
                    f"当前状态 {view.state} 不能出牌，需要 SELECTING_HAND",
                )
            selected = _validate_hand_selection(indices, len(view.hand))
            new_view = await _call_and_view(rpc, "play", {"cards": selected})
            return _state_response(new_view)
        except Exception as exc:  # noqa: BLE001
            return _handle_exception(exc, operation="play_cards")

    @server.tool(
        name="discard_cards",
        description=(
            "在 SELECTING_HAND 阶段弃掉手牌并补牌。indices 是当前 hand 的 0-based "
            "索引，1~5 张、不可重复；返回弃牌后的新状态。"
        ),
    )
    async def discard_cards(indices: list[int]) -> dict[str, Any]:
        try:
            _, view = await _fetch_state(rpc)
            if view.state != "SELECTING_HAND":
                raise ActionError(
                    "INVALID_STATE",
                    f"当前状态 {view.state} 不能弃牌，需要 SELECTING_HAND",
                )
            selected = _validate_hand_selection(indices, len(view.hand))
            if view.discards_left <= 0:
                raise ActionError(
                    "NOT_ALLOWED", "本回合已没有弃牌次数（discards_left=0）"
                )
            new_view = await _call_and_view(rpc, "discard", {"cards": selected})
            return _state_response(new_view)
        except Exception as exc:  # noqa: BLE001
            return _handle_exception(exc, operation="discard_cards")

    @server.tool(
        name="reorder_jokers",
        description=(
            "重排小丑牌顺序（会影响计分）。order 是新排列对应的旧 0-based 索引，"
            "必须恰为 0..len(jokers)-1 的完整排列，例如 [1,0] 表示交换前两张。"
            "可在 SELECTING_HAND、SHOP 或开卡包阶段使用。"
        ),
    )
    async def reorder_jokers(order: list[int]) -> dict[str, Any]:
        try:
            _, view = await _fetch_state(rpc)
            if view.state not in ACTIVE_STATES:
                raise ActionError(
                    "INVALID_STATE",
                    f"当前状态 {view.state} 不能重排小丑牌，需要 "
                    "SELECTING_HAND、SHOP 或 SMODS_BOOSTER_OPENED",
                )
            if len(view.jokers) == 0:
                raise ActionError("NOT_ALLOWED", "当前没有小丑牌可重排")
            normalized = _validate_order(order, len(view.jokers))
            new_view = await _call_and_view(
                rpc, "rearrange", {"jokers": normalized}
            )
            return _state_response(new_view)
        except Exception as exc:  # noqa: BLE001
            return _handle_exception(exc, operation="reorder_jokers")

    @server.tool(
        name="shop_action",
        description=(
            "执行商店/牌局推进操作。action='buy'：SHOP 阶段；target_index 是 "
            "StateView.shop 的统一 0-based 索引（卡片→优惠券→卡包）。"
            "action='sell'：SELECTING_HAND/SHOP 阶段；target_index 先小丑牌后消耗牌。"
            "action='reroll'：SHOP 阶段，不接受任何索引。"
            "action='use'：SELECTING_HAND/SHOP 阶段使用消耗牌（target_index 为 "
            "consumables 索引）；SMODS_BOOSTER_OPENED 阶段则选择开包选项 "
            "（target_index 为 pack 索引）。需要目标手牌时在 card_indices 传入 "
            "当前 hand 的 1~5 个 0-based 索引（绝不传牌名）；不需要时不传。"
            "action='next_round'：SHOP→next_round；ROUND_EVAL→cash_out；"
            "开包阶段→跳过剩余选项（pack skip=true）；不接受 target_index/card_indices。"
        ),
    )
    async def shop_action(
        action: Literal["buy", "sell", "reroll", "use", "next_round"],
        target_index: int | None = None,
        card_indices: list[int] | None = None,
    ) -> dict[str, Any]:
        try:
            raw, view = await _fetch_state(rpc)

            if action == "buy":
                _reject_card_indices(card_indices, action="buy")
                if view.state != "SHOP":
                    raise ActionError(
                        "INVALID_STATE",
                        f"当前状态 {view.state} 不能购买，需要 SHOP",
                    )
                offers = shop_offers(raw)
                index = _require_target_index(
                    target_index, total=len(offers), label="商店购买"
                )
                offer = offers[index]
                new_view = await _call_and_view(
                    rpc, "buy", {offer.kind: offer.kind_index}
                )
                return _state_response(new_view)

            if action == "sell":
                _reject_card_indices(card_indices, action="sell")
                if view.state not in {"SELECTING_HAND", "SHOP"}:
                    raise ActionError(
                        "INVALID_STATE",
                        f"当前状态 {view.state} 不能出售，需要 SELECTING_HAND 或 SHOP",
                    )
                joker_count = len(view.jokers)
                total_owned = joker_count + len(view.consumables)
                index = _require_target_index(
                    target_index, total=total_owned, label="出售"
                )
                if index < joker_count:
                    params: dict[str, Any] = {"joker": index}
                else:
                    params = {"consumable": index - joker_count}
                new_view = await _call_and_view(rpc, "sell", params)
                return _state_response(new_view)

            if action == "reroll":
                _reject_target_index(target_index, action="reroll")
                _reject_card_indices(card_indices, action="reroll")
                if view.state != "SHOP":
                    raise ActionError(
                        "INVALID_STATE",
                        f"当前状态 {view.state} 不能重掷商店，需要 SHOP",
                    )
                new_view = await _call_and_view(rpc, "reroll")
                return _state_response(new_view)

            if action == "use":
                if view.state == "SMODS_BOOSTER_OPENED":
                    index = _require_target_index(
                        target_index,
                        total=len(view.pack),
                        label="卡包选项",
                    )
                    params = {"card": index}
                    if card_indices is not None:
                        targets = _validate_hand_selection(
                            card_indices,
                            len(view.hand),
                            label="card_indices",
                        )
                        params["targets"] = targets
                    new_view = await _call_and_view(rpc, "pack", params)
                    return _state_response(new_view)

                if view.state in {"SELECTING_HAND", "SHOP"}:
                    index = _require_target_index(
                        target_index,
                        total=len(view.consumables),
                        label="消耗牌",
                    )
                    params = {"consumable": index}
                    if card_indices is not None:
                        if view.state != "SELECTING_HAND":
                            raise ActionError(
                                "INVALID_STATE",
                                "需要目标手牌的消耗牌只能在 SELECTING_HAND 阶段使用",
                                hint="请先 select_blind('play') 或下一回合再使用。",
                            )
                        params["cards"] = _validate_hand_selection(
                            card_indices,
                            len(view.hand),
                            label="card_indices",
                        )
                    new_view = await _call_and_view(rpc, "use", params)
                    return _state_response(new_view)

                raise ActionError(
                    "INVALID_STATE",
                    f"当前状态 {view.state} 不能使用消耗牌或选择卡包选项",
                )

            if action == "next_round":
                _reject_target_index(target_index, action="next_round")
                _reject_card_indices(card_indices, action="next_round")
                if view.state == "SHOP":
                    new_view = await _call_and_view(rpc, "next_round")
                elif view.state == "ROUND_EVAL":
                    new_view = await _call_and_view(rpc, "cash_out")
                elif view.state == "SMODS_BOOSTER_OPENED":
                    new_view = await _call_and_view(rpc, "pack", {"skip": True})
                else:
                    raise ActionError(
                        "INVALID_STATE",
                        f"当前状态 {view.state} 不能推进：next_round 需要 SHOP、"
                        "ROUND_EVAL 或 SMODS_BOOSTER_OPENED",
                    )
                return _state_response(new_view)

            raise ActionError(
                "BAD_REQUEST",
                f"未知 shop_action: {action!r}",
            )
        except Exception as exc:  # noqa: BLE001
            return _handle_exception(exc, operation="shop_action")

    @server.tool(
        name="save_run_note",
        description=(
            "保存一条跨局可读的对局笔记（死因、关键决策、策略教训等）到本地 "
            "memory.json，自动附加 UTC 时间戳。note 为 1~4000 字符的非空字符串。"
        ),
    )
    async def save_run_note(note: str) -> dict[str, Any]:
        try:
            entry, count = persist_note(note, path=notes_path)
            return {"ok": True, "count": count, "note": entry}
        except Exception as exc:  # noqa: BLE001
            return _handle_exception(exc, operation="save_run_note")

    @server.tool(
        name="read_run_notes",
        description=(
            "读取本地 memory.json 中保存的全部对局笔记（按追加顺序，含 UTC 时间戳"
            "与总条数）。只读；文件不存在时返回空列表。"
        ),
    )
    async def read_run_notes() -> dict[str, Any]:
        try:
            notes = load_notes(path=notes_path)
            return {"ok": True, "count": len(notes), "notes": notes}
        except Exception as exc:  # noqa: BLE001
            return _handle_exception(exc, operation="read_run_notes")

    return server


def main() -> None:
    """以 stdio 启动 MCP Server；stdout 只用于协议，日志写入 stderr。"""

    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    server = create_server()
    server.run(transport="stdio", show_banner=False)


if __name__ == "__main__":
    main()
