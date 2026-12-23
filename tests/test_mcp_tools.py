from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.client.transports import PythonStdioTransport
from fastmcp.exceptions import ToolError

from balatro_mcp import create_server
from mock_rpc import MockRPC


PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXPECTED_TOOL_NAMES = {
    "get_state",
    "select_blind",
    "play_cards",
    "discard_cards",
    "reorder_jokers",
    "shop_action",
    "save_run_note",
    "read_run_notes",
}
UTC_SECOND_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


class RecordingBackend:
    """把 MockRPC 的真实行为包一层，同时记录所有 RPC 调用。"""

    def __init__(self) -> None:
        self.inner = MockRPC(seed=0)
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    async def call(
        self, method: str, params: dict[str, Any] | None = None
    ) -> Any:
        self.calls.append((method, dict(params) if params is not None else None))
        return await self.inner.call(method, params)

    def clear(self) -> None:
        self.calls.clear()

    def writes(self) -> list[tuple[str, dict[str, Any] | None]]:
        return [
            (method, params)
            for method, params in self.calls
            if method != "gamestate"
        ]


@pytest.fixture(autouse=True)
def isolated_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    memory_path = tmp_path / "memory.json"
    monkeypatch.setenv("BALATRO_MEMORY_PATH", str(memory_path))
    return memory_path


async def _ok_payload(
    client: Client, name: str, arguments: dict[str, Any] | None = None
) -> dict[str, Any]:
    result = await client.call_tool(name, arguments or {})
    payload = result.structured_content
    assert isinstance(payload, dict), f"{name} 未返回结构化字典: {payload!r}"
    assert payload.get("ok") is True, f"{name} 本应成功，实际: {payload!r}"
    return payload


async def _ok_state(
    client: Client, name: str, arguments: dict[str, Any] | None = None
) -> dict[str, Any]:
    payload = await _ok_payload(client, name, arguments)
    state = payload.get("state")
    assert isinstance(state, dict), f"{name} 成功返回缺少 state 字典: {payload!r}"
    return state


async def _error_payload(
    client: Client, name: str, arguments: dict[str, Any] | None = None
) -> dict[str, Any]:
    result = await client.call_tool(name, arguments or {})
    payload = result.structured_content
    assert isinstance(payload, dict), f"{name} 的失败返回不是结构化字典: {payload!r}"
    assert payload.get("ok") is False, f"{name} 本应返回错误信封: {payload!r}"
    error = payload.get("error")
    assert isinstance(error, dict), f"{name} 错误信封缺少 error 对象: {payload!r}"
    assert isinstance(error.get("code"), str)
    assert isinstance(error.get("message"), str) and error["message"]
    return error


async def _assert_blocked(
    client: Client,
    backend: RecordingBackend,
    name: str,
    arguments: dict[str, Any],
    *,
    expected_code: str = "BAD_REQUEST",
    message_part: str | None = None,
    hint_part: str | None = None,
) -> dict[str, Any]:
    """断言工具在本地校验阶段拒绝操作，且没有发出任何写 RPC。"""

    backend.clear()
    error = await _error_payload(client, name, arguments)
    assert error["code"] == expected_code, error
    if message_part is not None:
        assert message_part in error["message"], error
    if hint_part is not None:
        assert hint_part in error.get("hint", ""), error
    assert backend.writes() == [], f"{name}({arguments}) 不应发出写 RPC: {backend.calls!r}"
    assert backend.calls, "游戏工具在作出校验结论前应先读取 gamestate"
    assert all(method == "gamestate" for method, _ in backend.calls), (
        f"{name}({arguments}) 只应读取 gamestate: {backend.calls!r}"
    )
    return error


def test_full_mock_game_loop_and_notes(isolated_memory: Path) -> None:
    async def scenario() -> None:
        backend = RecordingBackend()
        server = create_server(backend)

        async with Client(server) as client:
            # 1) 初始 SELECTING_HAND：检查局面判断必需的完整状态投影。
            state = await _ok_state(client, "get_state")
            assert state["state"] == "SELECTING_HAND"
            assert state["money"] == 20
            assert state["round_num"] == 1
            assert state["ante_num"] == 1
            assert state["current_blind"] == "small"
            assert state["blind_target"] == 300
            assert state["current_score"] == 0
            assert state["hands_left"] == 4
            assert state["discards_left"] == 3
            assert state["joker_limit"] == 5
            assert state["consumable_limit"] == 2
            assert state["hand_levels"] == {"Pair": 2}
            assert [card["key"] for card in state["hand"]] == [
                "S_A",
                "S_K",
                "S_Q",
                "S_J",
                "S_T",
                "H_2",
                "D_3",
                "C_4",
            ]
            assert [card["key"] for card in state["jokers"]] == [
                "j_joker",
                "j_blue_joker",
            ]
            assert [card["key"] for card in state["consumables"]] == [
                "c_magician",
                "c_hermit",
            ]
            assert (
                state["hand"][0]["enhancement"],
                state["hand"][0]["edition"],
                state["hand"][0]["seal"],
            ) == ("BONUS", "POLYCHROME", "RED")
            assert state["jokers"][0]["name"] == "Joker"
            assert state["jokers"][0]["effect"] == "+4 Mult"
            assert state["consumables"][0]["effect"]
            assert state["blinds"]["small"]["status"] == "CURRENT"
            assert state["blinds"]["big"]["status"] == "UPCOMING"
            assert state["blinds"]["boss"]["status"] == "UPCOMING"
            assert state["blinds"]["boss"]["effect"] == (
                "Discards 2 random cards per hand played"
            )

            # 2) 弃牌 → 出牌 → 胡牌结算。
            state = await _ok_state(
                client, "discard_cards", {"indices": [6, 7]}
            )
            assert state["state"] == "SELECTING_HAND"
            assert state["discards_left"] == 2
            assert len(state["hand"]) == 8
            assert [card["key"] for card in state["hand"][:5]] == [
                "S_A",
                "S_K",
                "S_Q",
                "S_J",
                "S_T",
            ]
            assert backend.calls[-1] == ("discard", {"cards": [6, 7]})

            state = await _ok_state(
                client, "play_cards", {"indices": [0, 1, 2, 3, 4]}
            )
            assert state["state"] == "ROUND_EVAL"
            assert state["current_blind"] == "small"
            assert state["blind_target"] == 300
            assert state["current_score"] >= 300
            assert state["hands_left"] == 3
            assert state["hand"] == []
            assert backend.calls[-1] == ("play", {"cards": [0, 1, 2, 3, 4]})

            # ROUND_EVAL + next_round 在边界上映射到 cash_out。
            state = await _ok_state(
                client, "shop_action", {"action": "next_round"}
            )
            assert state["state"] == "SHOP"
            assert state["money"] == 27
            assert state["round_num"] == 1
            assert state["blinds"]["small"]["status"] == "DEFEATED"
            assert state.get("current_blind") is None
            assert state["current_score"] >= 300
            assert backend.calls[-1] == ("cash_out", None)
            assert [
                (offer["kind"], offer["key"]) for offer in state["shop"]
            ] == [
                ("card", "j_abstract"),
                ("card", "j_scholar"),
                ("card", "c_strength"),
                ("voucher", "v_overstock"),
                ("pack", "p_arcana"),
                ("pack", "p_spectral"),
            ]
            assert [offer["price"] for offer in state["shop"]] == [
                5,
                5,
                3,
                10,
                4,
                4,
            ]
            arcana_offer = state["shop"][4]
            assert arcana_offer["name"]
            assert arcana_offer["effect"]
            assert arcana_offer.get("rank") is None
            joker_offer = state["shop"][0]
            assert joker_offer["effect"]

            # 3) 商店：优惠券 → 卖小丑牌 → reroll → 买小丑牌。
            state = await _ok_state(
                client, "shop_action", {"action": "buy", "target_index": 3}
            )
            assert state["state"] == "SHOP"
            assert state["money"] == 17
            assert "v_overstock" not in [offer["key"] for offer in state["shop"]]
            assert state["shop"][3]["key"] == "p_arcana"
            assert backend.calls[-1] == ("buy", {"voucher": 0})

            state = await _ok_state(
                client, "shop_action", {"action": "sell", "target_index": 0}
            )
            assert state["money"] == 19
            assert [card["key"] for card in state["jokers"]] == ["j_blue_joker"]
            assert backend.calls[-1] == ("sell", {"joker": 0})

            state = await _ok_state(
                client, "shop_action", {"action": "reroll"}
            )
            assert state["money"] == 14
            assert state["reroll_cost"] == 6
            assert [offer["key"] for offer in state["shop"]] == [
                "j_abstract",
                "j_scholar",
                "c_strength",
                "p_arcana",
                "p_spectral",
            ]
            assert backend.calls[-1] == ("reroll", None)

            state = await _ok_state(
                client, "shop_action", {"action": "buy", "target_index": 0}
            )
            assert state["money"] == 9
            assert [card["key"] for card in state["jokers"]] == [
                "j_blue_joker",
                "j_abstract",
            ]
            assert [offer["key"] for offer in state["shop"]] == [
                "j_scholar",
                "c_strength",
                "p_arcana",
                "p_spectral",
            ]
            assert backend.calls[-1] == ("buy", {"card": 0})

            # 4) 秘术包：选选项（不选牌），Hermit 加钱后回到 SHOP。
            state = await _ok_state(
                client, "shop_action", {"action": "buy", "target_index": 2}
            )
            assert state["state"] == "SMODS_BOOSTER_OPENED"
            assert state["money"] == 5
            assert state["shop"] == []
            assert [card["key"] for card in state["pack"]] == [
                "c_magician",
                "c_strength",
                "c_hermit",
            ]
            assert len(state["hand"]) == 5
            assert backend.calls[-1] == ("buy", {"pack": 0})

            state = await _ok_state(
                client,
                "shop_action",
                {"action": "use", "target_index": 2},
            )
            assert state["state"] == "SHOP"
            assert state["money"] == 10
            assert state["pack"] == []
            assert state["hand"] == []
            assert backend.calls[-1] == ("pack", {"card": 2})

            # 5) 幻灵包：带 card_indices 选 Aura，对指定手牌应用 POLYCHROME。
            state = await _ok_state(
                client, "shop_action", {"action": "buy", "target_index": 2}
            )
            assert state["state"] == "SMODS_BOOSTER_OPENED"
            assert state["money"] == 6
            assert [card["key"] for card in state["pack"]] == [
                "c_aura",
                "c_deja_vu",
                "c_trance",
            ]
            assert len(state["hand"]) == 5
            target_index = next(
                index
                for index, card in enumerate(backend.inner.hand)
                if card["modifier"].get("edition") != "POLYCHROME"
            )
            target_card = backend.inner.hand[target_index]
            old_key = target_card["key"]
            old_enhancement = target_card["modifier"].get("enhancement")
            old_seal = target_card["modifier"].get("seal")
            assert target_card["modifier"].get("edition") != "POLYCHROME"
            assert backend.calls[-1] == ("buy", {"pack": 0})

            state = await _ok_state(
                client,
                "shop_action",
                {
                    "action": "use",
                    "target_index": 0,
                    "card_indices": [target_index],
                },
            )
            assert state["state"] == "SHOP"
            assert state["money"] == 6
            assert state["pack"] == []
            assert state["hand"] == []
            assert target_card["key"] == old_key
            assert target_card["modifier"]["edition"] == "POLYCHROME"
            assert target_card["modifier"].get("enhancement") == old_enhancement
            assert target_card["modifier"].get("seal") == old_seal
            assert backend.calls[-1] == (
                "pack",
                {"card": 0, "targets": [target_index]},
            )

            # 6) SHOP 里使用不需要目标牌的初始 The Hermit，再进入大盲注。
            state = await _ok_state(
                client,
                "shop_action",
                {"action": "use", "target_index": 1},
            )
            assert state["state"] == "SHOP"
            assert state["money"] == 12
            assert [card["key"] for card in state["consumables"]] == [
                "c_magician"
            ]
            assert backend.calls[-1] == ("use", {"consumable": 1})

            state = await _ok_state(
                client, "shop_action", {"action": "next_round"}
            )
            assert state["state"] == "BLIND_SELECT"
            assert state["current_blind"] == "big"
            assert state["blind_target"] == 450
            assert state["round_num"] == 2
            assert state["ante_num"] == 1
            assert state["blinds"]["small"]["status"] == "DEFEATED"
            assert state["blinds"]["big"]["status"] == "SELECT"
            assert state["blinds"]["boss"]["status"] == "UPCOMING"
            assert state["blinds"]["big"]["name"] == "Big Blind"
            assert state["blinds"]["big"]["effect"]
            assert backend.calls[-1] == ("next_round", None)

            # 7) 跳过大盲 → Boss；Boss 不能跳过。
            state = await _ok_state(
                client, "select_blind", {"action": "skip"}
            )
            assert state["state"] == "BLIND_SELECT"
            assert state["current_blind"] == "boss"
            assert state["blind_target"] == 600
            assert state["blinds"]["big"]["status"] == "SKIPPED"
            assert state["blinds"]["boss"]["status"] == "SELECT"
            assert state["blinds"]["boss"]["name"] == "The Hook"
            assert state["blinds"]["boss"]["effect"] == (
                "Discards 2 random cards per hand played"
            )
            assert backend.calls[-1] == ("skip", None)

            await _assert_blocked(
                client,
                backend,
                "select_blind",
                {"action": "skip"},
                expected_code="NOT_ALLOWED",
                message_part="Boss 盲注不能跳过",
            )
            state = await _ok_state(client, "get_state")
            assert state["state"] == "BLIND_SELECT"
            assert state["blinds"]["boss"]["status"] == "SELECT"

            state = await _ok_state(
                client, "select_blind", {"action": "play"}
            )
            assert state["state"] == "SELECTING_HAND"
            assert state["current_blind"] == "boss"
            assert state["blind_target"] == 600
            assert state["current_score"] == 0
            assert state["money"] == 12
            assert len(state["hand"]) == 8
            assert backend.calls[-1] == ("select", None)

            # 8) Boss 战：使用带 card_indices 的消耗牌，然后击败 Boss。
            state = await _ok_state(
                client,
                "shop_action",
                {
                    "action": "use",
                    "target_index": 0,
                    "card_indices": [0, 1],
                },
            )
            assert state["state"] == "SELECTING_HAND"
            assert state["money"] == 12
            assert state["consumables"] == []
            assert state["hand"][0]["enhancement"] == "LUCKY"
            assert state["hand"][1]["enhancement"] == "LUCKY"
            assert backend.calls[-1] == (
                "use",
                {"consumable": 0, "cards": [0, 1]},
            )

            state = await _ok_state(
                client, "play_cards", {"indices": [0, 1, 2, 3, 4]}
            )
            assert state["state"] == "ROUND_EVAL"
            assert state["current_blind"] == "boss"
            assert state["blind_target"] == 600
            assert state["current_score"] >= 600
            assert state["hands_left"] == 3
            assert backend.calls[-1] == ("play", {"cards": [0, 1, 2, 3, 4]})

            state = await _ok_state(
                client, "shop_action", {"action": "next_round"}
            )
            assert state["state"] == "SHOP"
            assert state["money"] == 17
            assert state["round_num"] == 2
            assert state["blinds"]["small"]["status"] == "DEFEATED"
            assert state["blinds"]["big"]["status"] == "SKIPPED"
            assert state["blinds"]["boss"]["status"] == "DEFEATED"
            assert state.get("current_blind") is None
            assert backend.calls[-1] == ("cash_out", None)

            state = await _ok_state(
                client, "shop_action", {"action": "next_round"}
            )
            assert state["state"] == "BLIND_SELECT"
            assert state["current_blind"] == "small"
            assert state["ante_num"] == 2
            assert state["round_num"] == 3
            assert state["money"] == 17
            assert state["blinds"]["small"]["status"] == "SELECT"
            assert state["blinds"]["big"]["status"] == "UPCOMING"
            assert state["blinds"]["boss"]["status"] == "UPCOMING"
            assert state["blinds"]["small"]["score"] == 600
            assert backend.calls[-1] == ("next_round", None)

            # 9) 本地对局笔记：全程不应调用 RPC，顺序与文件落盘一致。
            backend.clear()
            first = "复盘：Boss 前保留弃牌次数"
            second = "第二条：优先购买过牌"
            payload = await _ok_payload(
                client, "save_run_note", {"note": f"  {first}  "}
            )
            assert payload["count"] == 1
            assert payload["note"]["note"] == first
            assert UTC_SECOND_RE.fullmatch(payload["note"]["created_at"])

            payload = await _ok_payload(
                client, "save_run_note", {"note": second}
            )
            assert payload["count"] == 2
            assert payload["note"]["note"] == second

            payload = await _ok_payload(client, "read_run_notes")
            assert payload["count"] == 2
            assert [entry["note"] for entry in payload["notes"]] == [
                first,
                second,
            ]
            assert all(
                UTC_SECOND_RE.fullmatch(entry["created_at"])
                for entry in payload["notes"]
            )
            disk = json.loads(isolated_memory.read_text(encoding="utf-8"))
            assert [entry["note"] for entry in disk["notes"]] == [first, second]

            before = isolated_memory.read_bytes()
            error = await _error_payload(
                client, "save_run_note", {"note": " \t\n  "}
            )
            assert error["code"] == "INVALID_NOTE"
            assert isolated_memory.read_bytes() == before
            assert backend.calls == []

    asyncio.run(scenario())
    # 测试笔记写入的是 tmp_path，不应产生项目根目录的 memory.json。
    assert isolated_memory.exists()
    assert not (PROJECT_ROOT / "memory.json").exists()


def test_reorder_jokers_valid_and_zero_joker_guard() -> None:
    async def scenario() -> None:
        backend = RecordingBackend()
        server = create_server(backend)
        async with Client(server) as client:
            state = await _ok_state(
                client, "reorder_jokers", {"order": [1, 0]}
            )
            assert [card["key"] for card in state["jokers"]] == [
                "j_blue_joker",
                "j_joker",
            ]
            assert state["state"] == "SELECTING_HAND"
            assert [card["key"] for card in state["hand"][:5]] == [
                "S_A",
                "S_K",
                "S_Q",
                "S_J",
                "S_T",
            ]
            assert backend.calls[-1] == ("rearrange", {"jokers": [1, 0]})

        empty = RecordingBackend()
        empty.inner.jokers.clear()
        empty_server = create_server(empty)
        async with Client(empty_server) as empty_client:
            error = await _assert_blocked(
                empty_client,
                empty,
                "reorder_jokers",
                {"order": []},
                expected_code="NOT_ALLOWED",
                message_part="当前没有小丑牌可重排",
            )
            assert error["code"] == "NOT_ALLOWED"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "indices",
    [
        pytest.param([], id="empty"),
        pytest.param([0, 0], id="duplicate"),
        pytest.param([-1], id="negative"),
        pytest.param([8], id="out-of-range"),
        pytest.param([0, 1, 2, 3, 4, 5], id="more-than-five"),
    ],
)
def test_invalid_hand_selection_is_rejected_without_writes(
    indices: list[int],
) -> None:
    async def scenario() -> None:
        backend = RecordingBackend()
        server = create_server(backend)
        async with Client(server) as client:
            for tool_name in ("play_cards", "discard_cards"):
                error = await _assert_blocked(
                    client,
                    backend,
                    tool_name,
                    {"indices": indices},
                    expected_code="BAD_REQUEST",
                )
                assert error["message"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "order",
    [
        pytest.param([0], id="too-short"),
        pytest.param([0, 0], id="duplicate"),
        pytest.param([0, 2], id="out-of-range"),
        pytest.param([0, 1, 2], id="too-long"),
    ],
)
def test_invalid_joker_permutation_is_rejected_without_writes(
    order: list[int],
) -> None:
    async def scenario() -> None:
        backend = RecordingBackend()
        server = create_server(backend)
        async with Client(server) as client:
            error = await _assert_blocked(
                client,
                backend,
                "reorder_jokers",
                {"order": order},
                expected_code="BAD_REQUEST",
                message_part="order",
            )
            assert error["message"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        pytest.param("play_cards", {"indices": ["0"]}, id="string-index"),
        pytest.param("play_cards", {"indices": [1.0]}, id="float-index"),
        pytest.param("discard_cards", {"indices": [True]}, id="bool-index"),
        pytest.param("select_blind", {"action": "cheat"}, id="bad-literal"),
        pytest.param(
            "shop_action", {"action": "buy", "target_index": "0"}, id="string-target"
        ),
        pytest.param("reorder_jokers", {"order": [0, "1"]}, id="string-order"),
    ],
)
def test_strict_input_validation_rejects_wrong_types_before_rpc(
    tool_name: str, arguments: dict[str, Any]
) -> None:
    async def scenario() -> None:
        backend = RecordingBackend()
        server = create_server(backend)
        async with Client(server) as client:
            with pytest.raises(ToolError):
                await client.call_tool(tool_name, arguments)
        assert backend.calls == [], (
            f"{tool_name}({arguments}) 在输入校验失败时不应触达 RPC"
        )

    asyncio.run(scenario())


def test_discard_without_remaining_discards_is_rejected_without_writes() -> None:
    async def scenario() -> None:
        backend = RecordingBackend()
        backend.inner.discards_left = 0
        server = create_server(backend)
        async with Client(server) as client:
            state = await _ok_state(client, "get_state")
            assert state["discards_left"] == 0
            await _assert_blocked(
                client,
                backend,
                "discard_cards",
                {"indices": [0]},
                expected_code="NOT_ALLOWED",
            )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("tool_name", "arguments", "phase", "expected_code"),
    [
        pytest.param(
            "select_blind",
            {"action": "play"},
            "SELECTING_HAND",
            "INVALID_STATE",
            id="select-during-hand-selection",
        ),
        pytest.param(
            "play_cards",
            {"indices": [0]},
            "SHOP",
            "INVALID_STATE",
            id="play-during-shop",
        ),
        pytest.param(
            "shop_action",
            {"action": "buy", "target_index": 0},
            "SELECTING_HAND",
            "INVALID_STATE",
            id="buy-during-hand-selection",
        ),
        pytest.param(
            "shop_action",
            {"action": "reroll"},
            "SELECTING_HAND",
            "INVALID_STATE",
            id="reroll-during-hand-selection",
        ),
        pytest.param(
            "shop_action",
            {"action": "use", "target_index": 0, "card_indices": [0]},
            "ROUND_EVAL",
            "INVALID_STATE",
            id="use-during-round-eval",
        ),
        pytest.param(
            "reorder_jokers",
            {"order": [0, 1]},
            "ROUND_EVAL",
            "INVALID_STATE",
            id="reorder-during-round-eval",
        ),
        pytest.param(
            "shop_action",
            {"action": "buy", "target_index": 99},
            "SHOP",
            "BAD_REQUEST",
            id="shop-buy-out-of-range",
        ),
        pytest.param(
            "shop_action",
            {"action": "sell", "target_index": 99},
            "SHOP",
            "BAD_REQUEST",
            id="shop-sell-out-of-range",
        ),
        pytest.param(
            "shop_action",
            {"action": "buy", "target_index": 0, "card_indices": [0]},
            "SHOP",
            "BAD_REQUEST",
            id="buy-extra-card-indices",
        ),
        pytest.param(
            "shop_action",
            {"action": "reroll", "target_index": 0},
            "SHOP",
            "BAD_REQUEST",
            id="reroll-extra-target-index",
        ),
        pytest.param(
            "shop_action",
            {"action": "reroll", "card_indices": [0]},
            "SHOP",
            "BAD_REQUEST",
            id="reroll-extra-card-indices",
        ),
        pytest.param(
            "shop_action",
            {"action": "next_round", "target_index": 0},
            "SHOP",
            "BAD_REQUEST",
            id="next-round-extra-target-index",
        ),
        pytest.param(
            "shop_action",
            {"action": "next_round", "card_indices": [0]},
            "SHOP",
            "BAD_REQUEST",
            id="next-round-extra-card-indices",
        ),
    ],
)
def test_illegal_phase_and_extra_shop_arguments_never_write(
    tool_name: str,
    arguments: dict[str, Any],
    phase: str,
    expected_code: str,
) -> None:
    async def scenario() -> None:
        backend = RecordingBackend()
        backend.inner.phase = phase
        server = create_server(backend)
        async with Client(server) as client:
            error = await _assert_blocked(
                client,
                backend,
                tool_name,
                arguments,
                expected_code=expected_code,
            )
            assert error["message"]

    asyncio.run(scenario())


def test_sell_without_jokers_maps_to_consumables_and_blocks_out_of_range() -> None:
    async def scenario() -> None:
        backend = RecordingBackend()
        backend.inner.jokers.clear()
        server = create_server(backend)
        async with Client(server) as client:
            state = await _ok_state(client, "get_state")
            assert state["jokers"] == []
            assert [card["key"] for card in state["consumables"]] == [
                "c_magician",
                "c_hermit",
            ]

            state = await _ok_state(
                client, "shop_action", {"action": "sell", "target_index": 0}
            )
            assert state["money"] == 21
            assert state["jokers"] == []
            assert [card["key"] for card in state["consumables"]] == [
                "c_hermit"
            ]
            assert backend.calls[-1] == ("sell", {"consumable": 0})

            # 现在只余 1 张消耗牌；索引 1 必须被拒绝且不能再发写 RPC。
            await _assert_blocked(
                client,
                backend,
                "shop_action",
                {"action": "sell", "target_index": 1},
                expected_code="BAD_REQUEST",
                message_part="越界",
            )

            # 既无小丑牌也无消耗牌时，卖 0 号同样必须在本地拦截。
            backend.inner.consumables.clear()
            await _assert_blocked(
                client,
                backend,
                "shop_action",
                {"action": "sell", "target_index": 0},
                expected_code="BAD_REQUEST",
            )

    asyncio.run(scenario())


def test_stdio_subprocess_lists_all_tools_and_calls_get_state(
    isolated_memory: Path,
) -> None:
    async def scenario() -> None:
        transport = PythonStdioTransport(
            script_path=str(PROJECT_ROOT / "balatro_mcp.py"),
            env={
                "MOCK_MODE": "1",
                "BALATRO_MEMORY_PATH": str(isolated_memory),
            },
            cwd=str(PROJECT_ROOT),
            keep_alive=False,
        )
        async with Client(transport) as client:
            tools = await client.list_tools()
            tool_names = {tool.name for tool in tools}
            assert tool_names == EXPECTED_TOOL_NAMES
            assert len(tools) == 8

            result = await client.call_tool("get_state", {})
            payload = result.structured_content
            assert isinstance(payload, dict)
            assert payload.get("ok") is True
            state = payload["state"]
            assert state["state"] == "SELECTING_HAND"
            assert state["money"] == 20
            assert state["blind_target"] == 300
            assert state["joker_limit"] == 5
            assert state["consumable_limit"] == 2
            assert len(state["hand"]) == 8

        assert not (PROJECT_ROOT / "memory.json").exists()

    asyncio.run(scenario())
