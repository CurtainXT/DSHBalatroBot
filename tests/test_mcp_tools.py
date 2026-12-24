from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.client.transports import PythonStdioTransport
from fastmcp.exceptions import ToolError

import balatro_mcp
import thought_log
from balatro_mcp import create_server
from balatro_rpc import RPCServerError
from mock_rpc import MockRPC


PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXPECTED_TOOL_NAMES = {
    "get_state",
    "select_blind",
    "play_cards",
    "discard_cards",
    "reorder_jokers",
    "reorder_hand",
    "shop_action",
    "save_run_note",
    "read_run_notes",
    "start_run",
}
UTC_SECOND_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
ACTIVE_GAME_PHASES = (
    "BLIND_SELECT",
    "SELECTING_HAND",
    "ROUND_EVAL",
    "SHOP",
    "SMODS_BOOSTER_OPENED",
)


def _read_thought_records(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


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


class ThoughtAwareBackend(RecordingBackend):
    """在每次非只读写 RPC 发出前，记录当时思考日志里已有的条目。"""

    def __init__(self, log_path: Path) -> None:
        super().__init__()
        self.log_path = log_path
        self.thoughts_at_write: list[tuple[str, list[dict[str, Any]]]] = []

    async def call(
        self, method: str, params: dict[str, Any] | None = None
    ) -> Any:
        if method != "gamestate":
            self.thoughts_at_write.append(
                (method, _read_thought_records(self.log_path))
            )
        return await super().call(method, params)


class SlowMenuBackend(RecordingBackend):
    """menu 返回后先给出若干过期状态，验证 start_run 会轮询直到 MENU。"""

    def __init__(
        self, stale_reads: int = 1, initial_phase: str = "GAME_OVER"
    ) -> None:
        super().__init__()
        self.inner.phase = initial_phase
        self._stale_reads = 0
        self._stale_reads_after_menu = stale_reads

    async def call(
        self, method: str, params: dict[str, Any] | None = None
    ) -> Any:
        if method == "menu":
            result = await super().call(method, params)
            self._stale_reads = self._stale_reads_after_menu
            return result
        if method == "gamestate" and self._stale_reads > 0:
            self._stale_reads -= 1
            self.calls.append((method, None))
            payload = await self.inner.call(method, params)
            payload["state"] = "ROUND_EVAL"
            return payload
        return await super().call(method, params)


class ViewedBackErrorBackend(RecordingBackend):
    """模拟未打补丁的 BalatroBot start.lua 在 GAME_OVER→menu 后仍报 nil。"""

    def __init__(self) -> None:
        super().__init__()
        self.inner.phase = "GAME_OVER"

    async def call(
        self, method: str, params: dict[str, Any] | None = None
    ) -> Any:
        if method == "start":
            self.calls.append(
                (method, dict(params) if params is not None else None)
            )
            raise RPCServerError(
                "BalatroBot 拒绝了 start: [SMODS balatrobot "
                '"src/lua/endpoints/start.lua"]:116: attempt to index field '
                "'viewed_back' (a nil value)",
                code="INTERNAL_ERROR",
                rpc_code=-32000,
                data={"name": "INTERNAL_ERROR"},
                hint="BalatroBot 服务端返回内部错误。",
            )
        return await super().call(method, params)


@pytest.fixture(autouse=True)
def isolated_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    memory_path = tmp_path / "memory.json"
    monkeypatch.setenv("BALATRO_MEMORY_PATH", str(memory_path))
    monkeypatch.setenv(
        "BALATRO_THOUGHT_LOG_PATH", str(tmp_path / "live_thoughts.jsonl")
    )
    monkeypatch.setenv("BALATRO_AUTO_OVERLAY", "0")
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
    expect_no_rpc: bool = False,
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
    if expect_no_rpc:
        assert backend.calls == [], (
            f"{name}({arguments}) 在参数校验阶段不应发出任何 RPC: {backend.calls!r}"
        )
    else:
        assert backend.calls, "游戏工具在作出校验结论前应先读取 gamestate"
        assert all(method == "gamestate" for method, _ in backend.calls), (
            f"{name}({arguments}) 只应读取 gamestate: {backend.calls!r}"
        )
    return error


def test_full_mock_game_loop_and_notes(isolated_memory: Path) -> None:
    root_memory = PROJECT_ROOT / "memory.json"
    root_before = root_memory.read_bytes() if root_memory.exists() else None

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
    # 测试笔记只应写入 tmp_path；真实对局可能在根目录留有 memory.json，
    # 因此这里比较前后内容，测试不得新建、改动或删除该文件。
    assert isolated_memory.exists()
    root_after = root_memory.read_bytes() if root_memory.exists() else None
    assert root_after == root_before, "测试不应改动项目根目录的 memory.json"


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


def test_reorder_hand_valid_in_selecting_hand() -> None:
    async def scenario() -> None:
        backend = RecordingBackend()
        server = create_server(backend)
        async with Client(server) as client:
            backend.clear()
            state = await _ok_state(
                client,
                "reorder_hand",
                {"order": [1, 0, 2, 3, 4, 5, 6, 7]},
            )
            assert state["state"] == "SELECTING_HAND"
            assert [card["key"] for card in state["hand"]] == [
                "S_K",
                "S_A",
                "S_Q",
                "S_J",
                "S_T",
                "H_2",
                "D_3",
                "C_4",
            ]
            assert backend.calls == [
                ("gamestate", None),
                ("rearrange", {"hand": [1, 0, 2, 3, 4, 5, 6, 7]}),
            ]

    asyncio.run(scenario())


def test_reorder_hand_valid_in_booster_opened_phase() -> None:
    async def scenario() -> None:
        backend = RecordingBackend()
        server = create_server(backend)
        async with Client(server) as client:
            state = await _ok_state(
                client, "play_cards", {"indices": [0, 1, 2, 3, 4]}
            )
            assert state["state"] == "ROUND_EVAL"
            state = await _ok_state(
                client, "shop_action", {"action": "next_round"}
            )
            assert state["state"] == "SHOP"
            state = await _ok_state(
                client,
                "shop_action",
                {"action": "buy", "target_index": 4},
            )
            assert state["state"] == "SMODS_BOOSTER_OPENED"
            assert len(state["hand"]) == 5
            before_keys = [card["key"] for card in state["hand"]]

            backend.clear()
            order = [4, 3, 2, 1, 0]
            state = await _ok_state(
                client, "reorder_hand", {"order": order}
            )
            assert state["state"] == "SMODS_BOOSTER_OPENED"
            assert [card["key"] for card in state["hand"]] == list(
                reversed(before_keys)
            )
            assert backend.calls == [
                ("gamestate", None),
                ("rearrange", {"hand": order}),
            ]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "phase",
    ["BLIND_SELECT", "ROUND_EVAL", "SHOP", "MENU", "GAME_OVER"],
)
def test_reorder_hand_rejected_outside_allowed_phases(phase: str) -> None:
    async def scenario() -> None:
        backend = RecordingBackend()
        backend.inner.phase = phase
        server = create_server(backend)
        async with Client(server) as client:
            error = await _assert_blocked(
                client,
                backend,
                "reorder_hand",
                {"order": [0]},
                expected_code="INVALID_STATE",
                message_part="不能重排手牌",
            )
            assert "SELECTING_HAND" in error["message"]
            assert "SMODS_BOOSTER_OPENED" in error["message"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "order",
    [
        pytest.param([], id="empty-order"),
        pytest.param([0], id="stale-order"),
    ],
)
def test_reorder_hand_without_cards_is_not_allowed(order: list[int]) -> None:
    async def scenario() -> None:
        backend = RecordingBackend()
        backend.inner.hand.clear()
        server = create_server(backend)
        async with Client(server) as client:
            await _assert_blocked(
                client,
                backend,
                "reorder_hand",
                {"order": order},
                expected_code="NOT_ALLOWED",
                message_part="当前没有手牌可重排",
            )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "order",
    [
        pytest.param([0, 1, 2, 3, 4, 5, 6], id="too-short"),
        pytest.param([0, 0, 2, 3, 4, 5, 6, 7], id="duplicate"),
        pytest.param([0, 1, 2, 3, 4, 5, 6, 8], id="out-of-range"),
        pytest.param([0, 1, 2, 3, 4, 5, 6, 7, 8], id="too-long"),
        pytest.param([-1, 1, 2, 3, 4, 5, 6, 7], id="negative"),
    ],
)
def test_invalid_hand_permutation_is_rejected_without_writes(
    order: list[int],
) -> None:
    async def scenario() -> None:
        backend = RecordingBackend()
        server = create_server(backend)
        async with Client(server) as client:
            error = await _assert_blocked(
                client,
                backend,
                "reorder_hand",
                {"order": order},
                expected_code="BAD_REQUEST",
                message_part="order",
            )
            assert "手牌" in f"{error['message']} {error.get('hint', '')}"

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
        pytest.param(
            "reorder_hand",
            {"order": [0, "1", 2, 3, 4, 5, 6, 7]},
            id="hand-order-string",
        ),
        pytest.param("start_run", {"seed": 123}, id="start-seed-int"),
        pytest.param("start_run", {"deck": 1}, id="start-deck-int"),
        pytest.param("start_run", {"force": "yes"}, id="start-force-str"),
        pytest.param("start_run", {"force": 1}, id="start-force-int"),
        pytest.param(
            "play_cards", {"indices": [0], "thought": 123}, id="thought-int"
        ),
        pytest.param(
            "select_blind",
            {"action": "play", "thought": ["先看小盲"]},
            id="thought-list",
        ),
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


def test_start_run_from_menu_creates_fresh_run_and_is_playable() -> None:
    async def scenario() -> None:
        backend = RecordingBackend()
        server = create_server(backend)

        async with Client(server) as client:
            # 先把 Mock 从默认的 SELECTING_HAND 切到 MENU，再通过 MCP 工具开局。
            await backend.inner.call("menu")
            backend.clear()

            state = await _ok_state(client, "start_run")
            assert backend.calls == [
                ("gamestate", None),
                ("start", {"deck": "RED", "stake": "WHITE"}),
            ]
            assert state["state"] == "BLIND_SELECT"
            assert state["round_num"] == 0
            assert state["ante_num"] == 1
            assert state["money"] == 4
            assert state["deck"] == "RED"
            assert state["stake"] == "WHITE"
            assert state["current_blind"] == "small"
            assert state["blind_target"] == 300
            assert state["jokers"] == []
            assert state["consumables"] == []
            assert state["hand"] == []
            assert (await backend.inner.call("gamestate"))["seed"] == "MOCK-001"

            # 新开局应可直接继续进入盲注并开始选牌阶段。
            state = await _ok_state(client, "select_blind", {"action": "play"})
            assert state["state"] == "SELECTING_HAND"
            assert state["round_num"] == 1
            assert len(state["hand"]) == 8

            menu_state = await backend.inner.call("menu")
            assert menu_state["state"] == "MENU"
            backend.clear()

            state = await _ok_state(
                client,
                "start_run",
                {"deck": "BLUE", "stake": "RED", "seed": "SEED-42"},
            )
            assert backend.calls == [
                ("gamestate", None),
                (
                    "start",
                    {"deck": "BLUE", "stake": "RED", "seed": "SEED-42"},
                ),
            ]
            assert state["state"] == "BLIND_SELECT"
            assert state["round_num"] == 0
            assert state["money"] == 4
            assert state["deck"] == "BLUE"
            assert state["stake"] == "RED"
            assert state["current_blind"] == "small"
            assert state["blind_target"] == 300
            assert state["jokers"] == []
            assert state["consumables"] == []
            assert state["hand"] == []
            assert (await backend.inner.call("gamestate"))["seed"] == "SEED-42"

    asyncio.run(scenario())


def test_start_run_from_game_over_returns_to_menu_then_starts() -> None:
    async def scenario() -> None:
        backend = RecordingBackend()
        backend.inner.phase = "GAME_OVER"
        server = create_server(backend)

        async with Client(server) as client:
            started_at = time.monotonic()
            state = await _ok_state(
                client,
                "start_run",
                {"deck": "ABANDONED", "stake": "GOLD", "seed": "OVER-1"},
            )
            elapsed = time.monotonic() - started_at
            assert elapsed >= 0.45, "GAME_OVER→menu 后应先等待约 0.5 秒再 start"
            assert backend.calls == [
                ("gamestate", None),
                ("menu", None),
                ("gamestate", None),
                ("gamestate", None),
                (
                    "start",
                    {"deck": "ABANDONED", "stake": "GOLD", "seed": "OVER-1"},
                ),
            ]
            assert state["state"] == "BLIND_SELECT"
            assert state["round_num"] == 0
            assert state["ante_num"] == 1
            assert state["money"] == 4
            assert state["deck"] == "ABANDONED"
            assert state["stake"] == "GOLD"
            assert state["current_blind"] == "small"
            assert state["blind_target"] == 300
            assert state["jokers"] == []
            assert state["consumables"] == []
            assert state["hand"] == []
            assert (await backend.inner.call("gamestate"))["seed"] == "OVER-1"

    asyncio.run(scenario())


def test_start_run_from_game_over_polls_until_gamestate_reaches_menu() -> None:
    async def scenario() -> None:
        backend = SlowMenuBackend(stale_reads=1)
        server = create_server(backend)

        async with Client(server) as client:
            state = await _ok_state(
                client,
                "start_run",
                {"deck": "BLUE", "stake": "RED"},
            )
            assert state["state"] == "BLIND_SELECT"
            assert state["deck"] == "BLUE"
            assert state["stake"] == "RED"
            assert backend.calls == [
                ("gamestate", None),
                ("menu", None),
                ("gamestate", None),
                ("gamestate", None),
                ("gamestate", None),
                ("start", {"deck": "BLUE", "stake": "RED"}),
            ]

    asyncio.run(scenario())


def test_start_run_game_over_menu_timeout_does_not_send_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(balatro_mcp, "START_MENU_TIMEOUT_SECONDS", 0.03)
        monkeypatch.setattr(balatro_mcp, "START_MENU_POLL_INTERVAL", 0.005)
        monkeypatch.setattr(balatro_mcp, "START_MENU_SETTLE_SECONDS", 0.01)
        backend = SlowMenuBackend(stale_reads=10_000)
        server = create_server(backend)

        async with Client(server) as client:
            error = await _error_payload(client, "start_run", {})
            assert error["code"] == "INVALID_STATE"
            assert "仍未进入 MENU" in error["message"]
            methods = [method for method, _ in backend.calls]
            assert methods[:2] == ["gamestate", "menu"]
            assert "start" not in methods

    asyncio.run(scenario())


def test_start_run_viewed_back_lua_error_returns_diagnostic() -> None:
    async def scenario() -> None:
        backend = ViewedBackErrorBackend()
        server = create_server(backend)

        async with Client(server) as client:
            error = await _error_payload(client, "start_run", {"deck": "BLUE"})
            assert error["code"] == "UPSTREAM_INCOMPATIBLE"
            assert "viewed_back" in error["message"]
            hint = error.get("hint", "")
            assert "start.lua" in hint
            assert "Back(deck_data)" in hint
            assert "重启" in hint
            assert [method for method, _ in backend.calls] == [
                "gamestate",
                "menu",
                "gamestate",
                "gamestate",
                "start",
            ]

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ACTIVE_GAME_PHASES)
@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param({}, id="default-force"),
        pytest.param({"force": False}, id="explicit-false"),
    ],
)
def test_start_run_rejects_active_game_phases_without_writes(
    phase: str, arguments: dict[str, Any]
) -> None:
    async def scenario() -> None:
        backend = RecordingBackend()
        backend.inner.phase = phase
        server = create_server(backend)

        async with Client(server) as client:
            error = await _assert_blocked(
                client,
                backend,
                "start_run",
                arguments,
                expected_code="INVALID_STATE",
                message_part="不能开新局",
            )
            assert "force=True" in error.get("hint", "")
            assert "手动退出到主菜单" in error.get("hint", "")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("phase", "arguments", "message_part"),
    [
        pytest.param("MENU", {"deck": "red"}, "deck", id="menu-deck-lowercase"),
        pytest.param("MENU", {"deck": "PANEL"}, "deck", id="menu-deck-unknown"),
        pytest.param("MENU", {"stake": "gold"}, "stake", id="menu-stake-lowercase"),
        pytest.param("MENU", {"stake": "PLATINUM"}, "stake", id="menu-stake-unknown"),
        pytest.param("MENU", {"seed": ""}, "seed", id="menu-seed-empty"),
        pytest.param(
            "MENU", {"seed": " \t\n "}, "seed", id="menu-seed-whitespace"
        ),
        pytest.param(
            "GAME_OVER", {"seed": ""}, "seed", id="game-over-seed-empty"
        ),
        pytest.param(
            "SHOP", {"force": True, "deck": "red"}, "deck", id="force-deck-lowercase"
        ),
        pytest.param(
            "SHOP", {"force": True, "deck": "PANEL"}, "deck", id="force-deck-unknown"
        ),
        pytest.param(
            "SHOP",
            {"force": True, "stake": "PLATINUM"},
            "stake",
            id="force-stake-unknown",
        ),
        pytest.param(
            "SHOP", {"force": True, "seed": ""}, "seed", id="force-seed-empty"
        ),
        pytest.param(
            "ROUND_EVAL",
            {"force": True, "seed": "\t \n"},
            "seed",
            id="force-seed-whitespace",
        ),
    ],
)
def test_start_run_invalid_arguments_are_rejected_before_any_rpc(
    phase: str, arguments: dict[str, Any], message_part: str
) -> None:
    async def scenario() -> None:
        backend = RecordingBackend()
        if phase == "MENU":
            await backend.inner.call("menu")
        else:
            backend.inner.phase = phase
        backend.clear()
        server = create_server(backend)

        async with Client(server) as client:
            error = await _assert_blocked(
                client,
                backend,
                "start_run",
                arguments,
                expected_code="BAD_REQUEST",
                message_part=message_part,
                expect_no_rpc=True,
            )
            if message_part == "seed":
                assert "随机种子" in error.get("hint", "")

    asyncio.run(scenario())


def test_start_run_validation_precedes_menu_in_game_over() -> None:
    async def scenario() -> None:
        backend = RecordingBackend()
        backend.inner.phase = "GAME_OVER"
        server = create_server(backend)

        async with Client(server) as client:
            await _assert_blocked(
                client,
                backend,
                "start_run",
                {"stake": "PLATINUM"},
                expected_code="BAD_REQUEST",
                message_part="stake",
                expect_no_rpc=True,
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ACTIVE_GAME_PHASES)
def test_mock_menu_resets_any_active_phase_to_menu(phase: str) -> None:
    async def scenario() -> None:
        rpc = MockRPC(seed=0)
        rpc.phase = phase
        rpc.money = 42
        rpc.round_num = 3
        rpc.ante_num = 2
        rpc.chips = 123

        state = await rpc.call("menu")
        assert state["state"] == "MENU"
        assert state["round_num"] == 0
        assert state["money"] == 0
        for key in ("hand", "jokers", "consumables", "shop", "pack"):
            area = state.get(key, [])
            cards = area.get("cards", []) if isinstance(area, dict) else area
            assert cards == [], f"menu 后 {key} 未清空: {area!r}"

        # menu 在 MENU 也应是幂等的，仍返回 MENU。
        assert (await rpc.call("menu"))["state"] == "MENU"

    asyncio.run(scenario())


def test_start_run_force_from_menu_still_starts_directly() -> None:
    async def scenario() -> None:
        backend = RecordingBackend()
        await backend.inner.call("menu")
        backend.clear()
        server = create_server(backend)

        async with Client(server) as client:
            state = await _ok_state(
                client,
                "start_run",
                {"deck": "YELLOW", "force": True},
            )
            assert backend.calls == [
                ("gamestate", None),
                ("start", {"deck": "YELLOW", "stake": "WHITE"}),
            ]
            assert state["state"] == "BLIND_SELECT"
            assert state["deck"] == "YELLOW"
            assert state["stake"] == "WHITE"

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ACTIVE_GAME_PHASES)
def test_start_run_force_restarts_from_active_phase(phase: str) -> None:
    async def scenario() -> None:
        backend = RecordingBackend()
        backend.inner.phase = phase
        backend.clear()
        server = create_server(backend)

        async with Client(server) as client:
            started_at = time.monotonic()
            state = await _ok_state(
                client,
                "start_run",
                {
                    "deck": "BLUE",
                    "stake": "RED",
                    "seed": "FORCE-1",
                    "force": True,
                },
            )
            elapsed = time.monotonic() - started_at
            assert elapsed >= 0.45, "force 重开也应等待主菜单稳定约 0.5 秒"
            assert backend.calls == [
                ("gamestate", None),
                ("menu", None),
                ("gamestate", None),
                ("gamestate", None),
                (
                    "start",
                    {"deck": "BLUE", "stake": "RED", "seed": "FORCE-1"},
                ),
            ]
            assert state["state"] == "BLIND_SELECT"
            assert state["round_num"] == 0
            assert state["ante_num"] == 1
            assert state["money"] == 4
            assert state["deck"] == "BLUE"
            assert state["stake"] == "RED"
            assert state["current_blind"] == "small"
            assert state["blind_target"] == 300
            assert state["jokers"] == []
            assert state["consumables"] == []
            assert state["hand"] == []
            assert (await backend.inner.call("gamestate"))["seed"] == "FORCE-1"

    asyncio.run(scenario())


def test_start_run_force_from_active_phase_polls_until_menu() -> None:
    async def scenario() -> None:
        backend = SlowMenuBackend(stale_reads=2, initial_phase="SHOP")
        server = create_server(backend)

        async with Client(server) as client:
            state = await _ok_state(
                client,
                "start_run",
                {"force": True, "deck": "MAGIC"},
            )
            assert state["state"] == "BLIND_SELECT"
            assert state["deck"] == "MAGIC"
            assert backend.calls == [
                ("gamestate", None),
                ("menu", None),
                ("gamestate", None),
                ("gamestate", None),
                ("gamestate", None),
                ("gamestate", None),
                ("start", {"deck": "MAGIC", "stake": "WHITE"}),
            ]

    asyncio.run(scenario())


def test_start_run_force_menu_timeout_does_not_send_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(balatro_mcp, "START_MENU_TIMEOUT_SECONDS", 0.03)
        monkeypatch.setattr(balatro_mcp, "START_MENU_POLL_INTERVAL", 0.005)
        monkeypatch.setattr(balatro_mcp, "START_MENU_SETTLE_SECONDS", 0.01)
        backend = SlowMenuBackend(stale_reads=10_000, initial_phase="SHOP")
        server = create_server(backend)

        async with Client(server) as client:
            error = await _error_payload(
                client, "start_run", {"force": True}
            )
            assert error["code"] == "INVALID_STATE"
            assert "仍未进入 MENU" in error["message"]
            methods = [method for method, _ in backend.calls]
            assert methods[:2] == ["gamestate", "menu"]
            assert "start" not in methods

    asyncio.run(scenario())


def test_get_state_triggers_overlay_once_after_successful_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("BALATRO_AUTO_OVERLAY", "1")
    monkeypatch.setattr(thought_log, "_auto_overlay_attempted", False)
    popen_calls: list[list[str]] = []
    monkeypatch.setattr(thought_log, "overlay_instance_exists", lambda: False)
    monkeypatch.setattr(
        thought_log, "overlay_python_executable", lambda: r"C:\fake\pythonw.exe"
    )
    monkeypatch.setattr(
        thought_log.subprocess,
        "Popen",
        lambda args, **kwargs: popen_calls.append(list(args)) or object(),
    )
    backend = RecordingBackend()
    server = create_server(backend)

    async def scenario() -> None:
        async with Client(server) as client:
            await _ok_payload(client, "save_run_note", {"note": "备注不拉起悬浮窗"})
            assert popen_calls == []
            await _ok_payload(client, "get_state")
            assert len(popen_calls) == 1
            await _ok_payload(client, "get_state")
            await _ok_payload(
                client,
                "play_cards",
                {"indices": [0, 1], "thought": "试出两张牌"},
            )
            assert len(popen_calls) == 1

    asyncio.run(scenario())


def test_server_instructions_and_action_tool_thought_schemas() -> None:
    backend = RecordingBackend()
    server = create_server(backend)
    instructions = server.instructions
    assert isinstance(instructions, str)
    for phrase in (
        "state.alerts",
        "start_run 禁止传 seed",
        "每次调用动作工具必须传 thought",
        "自然口语中文",
        "mcp__balatro__*",
        "compress",
    ):
        assert phrase in instructions
    for phrase in (
        "自然口语中文",
        "20-45字",
        "D_Q/S_T/C_A/j_xxx",
        "严禁",
        "四千分",
    ):
        assert phrase in balatro_mcp.THOUGHT_FIELD_DESCRIPTION
    assert instructions.rstrip().endswith(
        "默认仅在 MENU 或 GAME_OVER 时可用 start_run 开新局；"
        "对局进行中传 force=True 才会主动弃局重开。"
    )

    action_tools = {
        "select_blind",
        "play_cards",
        "discard_cards",
        "reorder_jokers",
        "reorder_hand",
        "shop_action",
        "start_run",
    }

    async def scenario() -> None:
        async with Client(server) as client:
            tools = await client.list_tools()
            assert {tool.name for tool in tools} == EXPECTED_TOOL_NAMES
            for tool in tools:
                properties = tool.input_schema.get("properties", {})
                if tool.name in action_tools:
                    thought = properties["thought"]
                    assert thought["type"] == "string"
                    assert thought["default"] == ""
                    assert (
                        thought["description"]
                        == balatro_mcp.THOUGHT_FIELD_DESCRIPTION
                    )
                    assert "thought" not in tool.input_schema.get("required", [])
                else:
                    assert "thought" not in properties

    asyncio.run(scenario())


def test_thought_is_logged_before_each_write_rpc(tmp_path: Path) -> None:
    log_path = tmp_path / "live_thoughts.jsonl"
    backend = ThoughtAwareBackend(log_path)
    server = create_server(backend)

    steps: list[tuple[str, dict[str, Any], str, str]] = [
        (
            "reorder_jokers",
            {"order": [1, 0]},
            "交换小丑顺序，让倍率先结算",
            "reorder_jokers",
        ),
        (
            "play_cards",
            {"indices": [0, 1, 2, 3, 4]},
            "直接打出皇家同花顺",
            "play_cards",
        ),
        (
            "shop_action",
            {"action": "next_round"},
            "结算进入商店",
            "shop:next_round",
        ),
        (
            "shop_action",
            {"action": "buy", "target_index": 3},
            "先买优惠券",
            "shop:buy",
        ),
        (
            "shop_action",
            {"action": "sell", "target_index": 0},
            "卖掉较弱小丑",
            "shop:sell",
        ),
        (
            "shop_action",
            {"action": "reroll"},
            "重掷商店",
            "shop:reroll",
        ),
        (
            "shop_action",
            {"action": "buy", "target_index": 3},
            "买下秘术包",
            "shop:buy",
        ),
        (
            "shop_action",
            {"action": "use", "target_index": 2},
            "用隐士牌加钱",
            "shop:use",
        ),
        (
            "shop_action",
            {"action": "next_round"},
            "前往大盲",
            "shop:next_round",
        ),
        (
            "select_blind",
            {"action": "play"},
            "选择大盲",
            "select_blind",
        ),
        (
            "reorder_hand",
            {"order": [7, 6, 5, 4, 3, 2, 1, 0]},
            "倒转手牌",
            "reorder_hand",
        ),
        (
            "discard_cards",
            {"indices": [0, 1]},
            "弃掉两张废牌",
            "discard_cards",
        ),
    ]

    async def scenario() -> None:
        async with Client(server) as client:
            await _ok_state(client, "get_state")
            assert not log_path.exists()
            for name, arguments, thought, expected_action in steps:
                payload = await _ok_payload(
                    client, name, {**arguments, "thought": thought}
                )
                assert payload["ok"] is True
                assert payload["state"]["state"]
            maybe_round_two = await _ok_state(
                client, "get_state"
            )
            assert maybe_round_two["round_num"] == 2

    asyncio.run(scenario())

    records = _read_thought_records(log_path)
    assert [record["action"] for record in records] == [
        step[3] for step in steps
    ]
    assert [record["thought"] for record in records] == [
        step[2] for step in steps
    ]
    assert [record["ante"] for record in records] == [1] * len(steps)
    assert [record["round"] for record in records] == [1] * 9 + [2] * 3
    for record in records:
        assert re.match(r"^\d{2}:\d{2}:\d{2}$", record["ts"])

    expected_methods = [
        "rearrange",
        "play",
        "cash_out",
        "buy",
        "sell",
        "reroll",
        "buy",
        "pack",
        "next_round",
        "select",
        "rearrange",
        "discard",
    ]
    assert [method for method, _ in backend.thoughts_at_write] == expected_methods
    for index, (method, snapshot) in enumerate(
        backend.thoughts_at_write, start=1
    ):
        assert len(snapshot) == index, (
            f"{method} 发出前应已写入第 {index} 条 thought，实际 {len(snapshot)} 条"
        )
        assert snapshot[-1] == records[index - 1]


def test_blank_or_omitted_thought_does_not_write_log(tmp_path: Path) -> None:
    log_path = tmp_path / "live_thoughts.jsonl"
    backend = RecordingBackend()
    server = create_server(backend)

    async def scenario() -> None:
        async with Client(server) as client:
            state = await _ok_state(
                client,
                "play_cards",
                {"indices": [0, 1, 2, 3, 4], "thought": "  \n\t "},
            )
            assert state["state"] == "ROUND_EVAL"
            assert not log_path.exists()
            state = await _ok_state(
                client, "shop_action", {"action": "next_round"}
            )
            assert state["state"] == "SHOP"
            assert not log_path.exists()

    asyncio.run(scenario())


def test_blocked_actions_do_not_write_thought(tmp_path: Path) -> None:
    log_path = tmp_path / "live_thoughts.jsonl"
    backend = RecordingBackend()
    server = create_server(backend)

    async def scenario() -> None:
        async with Client(server) as client:
            await _assert_blocked(
                client,
                backend,
                "play_cards",
                {"indices": [99], "thought": "这张不该写入日志"},
                expected_code="BAD_REQUEST",
                message_part="越界",
            )
            assert not log_path.exists()
            await _assert_blocked(
                client,
                backend,
                "start_run",
                {"force": False, "thought": "局内默认不该写入日志"},
                expected_code="INVALID_STATE",
            )
            assert not log_path.exists()

    asyncio.run(scenario())


def test_thought_write_failure_does_not_block_action(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    blocker = tmp_path / "not_a_directory"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv(
        "BALATRO_THOUGHT_LOG_PATH", str(blocker / "live_thoughts.jsonl")
    )
    backend = RecordingBackend()
    server = create_server(backend)

    async def scenario() -> None:
        async with Client(server) as client:
            state = await _ok_state(
                client,
                "play_cards",
                {
                    "indices": [0, 1, 2, 3, 4],
                    "thought": "日志写失败也要完成出牌",
                },
            )
            assert state["state"] == "ROUND_EVAL"
            assert backend.calls[-1] == (
                "play",
                {"cards": [0, 1, 2, 3, 4]},
            )

    asyncio.run(scenario())
    assert "[thought_log] 无法写入思考日志" in capsys.readouterr().err


def test_stdio_subprocess_lists_all_tools_and_calls_get_state(
    isolated_memory: Path,
    tmp_path: Path,
) -> None:
    root_memory = PROJECT_ROOT / "memory.json"
    root_before = root_memory.read_bytes() if root_memory.exists() else None
    root_thoughts = PROJECT_ROOT / "live_thoughts.jsonl"
    root_thoughts_before = (
        root_thoughts.read_bytes() if root_thoughts.exists() else None
    )
    thought_path = tmp_path / "stdio_live_thoughts.jsonl"

    async def scenario() -> None:
        transport = PythonStdioTransport(
            script_path=str(PROJECT_ROOT / "balatro_mcp.py"),
            env={
                "MOCK_MODE": "1",
                "BALATRO_MEMORY_PATH": str(isolated_memory),
                "BALATRO_THOUGHT_LOG_PATH": str(thought_path),
                "BALATRO_AUTO_OVERLAY": "0",
            },
            cwd=str(PROJECT_ROOT),
            keep_alive=False,
        )
        async with Client(transport) as client:
            tools = await client.list_tools()
            tool_names = {tool.name for tool in tools}
            assert tool_names == EXPECTED_TOOL_NAMES
            assert len(tools) == 10

            start_run_tool = next(tool for tool in tools if tool.name == "start_run")
            start_run_schema = start_run_tool.input_schema
            assert start_run_schema["properties"]["deck"]["default"] == "RED"
            assert start_run_schema["properties"]["stake"]["default"] == "WHITE"
            assert "seed" in start_run_schema["properties"]
            assert start_run_schema["properties"]["force"]["default"] is False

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

            reordered = await client.call_tool(
                "reorder_hand",
                {"order": [7, 6, 5, 4, 3, 2, 1, 0]},
            )
            reordered_payload = reordered.structured_content
            assert isinstance(reordered_payload, dict)
            assert reordered_payload.get("ok") is True
            reordered_state = reordered_payload["state"]
            assert reordered_state["state"] == "SELECTING_HAND"
            assert [card["key"] for card in reordered_state["hand"]] == [
                "C_4",
                "D_3",
                "H_2",
                "S_T",
                "S_J",
                "S_Q",
                "S_K",
                "S_A",
            ]
            assert not thought_path.exists(), "空 thought 不应在 stdio 子进程写日志"

    asyncio.run(scenario())

    root_after = root_memory.read_bytes() if root_memory.exists() else None
    assert root_after == root_before, "stdio 测试不应改动项目根目录的 memory.json"
    root_thoughts_after = (
        root_thoughts.read_bytes() if root_thoughts.exists() else None
    )
    assert root_thoughts_after == root_thoughts_before, (
        "stdio 测试不应改动项目根目录的 live_thoughts.jsonl"
    )
