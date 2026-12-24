"""models.py 的空表兼容、数值类型和 StateView 投影边界测试。"""

from __future__ import annotations

from typing import Any

import pytest

from models import (
    RawArea,
    RawCard,
    RawCardCost,
    RawCardModifier,
    RawCardState,
    RawCardValue,
    RawGameState,
    RawRound,
    StateView,
)


@pytest.mark.parametrize("empty_table", [None, []], ids=["none", "empty_list"])
def test_game_state_normalizes_empty_top_level_tables(empty_table: Any) -> None:
    raw = RawGameState.model_validate(
        {
            "state": "SELECTING_HAND",
            "used_vouchers": empty_table,
            "hands": empty_table,
            "round": empty_table,
            "blinds": empty_table,
            "jokers": empty_table,
            "consumables": empty_table,
            "cards": empty_table,
            "hand": empty_table,
            "shop": empty_table,
            "vouchers": empty_table,
            "packs": empty_table,
            "pack": empty_table,
        }
    )

    assert raw.used_vouchers == {}
    assert raw.hands == {}
    assert raw.round == RawRound()
    assert raw.blinds == {}
    assert raw.jokers is None
    assert raw.consumables is None
    assert raw.cards is None
    assert raw.hand is None
    assert raw.shop is None
    assert raw.vouchers is None
    assert raw.packs is None
    assert raw.pack is None

    view = StateView.from_raw(raw)
    assert view.state == "SELECTING_HAND"
    assert view.joker_limit is None
    assert view.consumable_limit is None


@pytest.mark.parametrize("empty_table", [None, []], ids=["none", "empty_list"])
def test_raw_card_normalizes_nested_empty_tables(empty_table: Any) -> None:
    card = RawCard.model_validate(
        {
            "id": 3,
            "key": "c_test",
            "set": "TAROT",
            "label": "Test Card",
            "value": empty_table,
            "modifier": empty_table,
            "state": empty_table,
            "cost": empty_table,
        }
    )

    assert card.value == RawCardValue()
    assert card.modifier == RawCardModifier()
    assert card.state == RawCardState()
    assert card.cost == RawCardCost()


@pytest.mark.parametrize("cards_value", [None, {}], ids=["none", "empty_object"])
def test_raw_area_cards_accepts_none_and_empty_object(cards_value: Any) -> None:
    area = RawArea.model_validate(
        {"count": 0, "limit": 5, "highlighted_limit": None, "cards": cards_value}
    )

    assert area.cards == []
    assert area.count == 0
    assert area.limit == 5


def test_large_float_scores_are_accepted_and_preserved() -> None:
    current_score = 12_345_678_901.25
    target_score = 9_007_199_254_740.5
    hand_chips = 5_432_109_876_543.75
    hand_mult = 1_024.5
    raw = RawGameState.model_validate(
        {
            "state": "SELECTING_HAND",
            "round": {"chips": current_score, "hands_left": 2},
            "blinds": {
                "boss": {
                    "type": "BOSS",
                    "status": "CURRENT",
                    "name": "The Wall",
                    "effect": "Very large target",
                    "score": target_score,
                }
            },
            "hands": {
                "Pair": {
                    "order": 1,
                    "level": 3,
                    "chips": hand_chips,
                    "mult": hand_mult,
                }
            },
        }
    )

    assert raw.round.chips == current_score
    assert isinstance(raw.round.chips, float)
    assert raw.blinds["boss"].score == target_score
    assert isinstance(raw.blinds["boss"].score, float)
    assert raw.hands["Pair"].chips == hand_chips
    assert isinstance(raw.hands["Pair"].chips, float)
    assert raw.hands["Pair"].mult == hand_mult
    assert isinstance(raw.hands["Pair"].mult, float)

    view = StateView.from_raw(raw)
    assert view.current_score == current_score
    assert view.blind_target == target_score
    assert view.current_blind == "boss"
    assert view.hand_levels == {"Pair": 3}
    dumped = view.to_dict()
    assert dumped["current_score"] == current_score
    assert dumped["blind_target"] == target_score


def test_state_view_exposes_joker_and_consumable_limits() -> None:
    raw = RawGameState.model_validate(
        {
            "state": "SELECTING_HAND",
            "jokers": {"count": 0, "limit": 5, "cards": []},
            "consumables": {"count": 0, "limit": 2, "cards": []},
        }
    )

    view = StateView.from_raw(raw)
    assert view.joker_limit == 5
    assert view.consumable_limit == 2
    dumped = view.to_dict()
    assert dumped["joker_limit"] == 5
    assert dumped["consumable_limit"] == 2

    missing = StateView.from_raw(RawGameState(state="SELECTING_HAND"))
    assert missing.joker_limit is None
    assert missing.consumable_limit is None
    assert "joker_limit" not in missing.to_dict()
    assert "consumable_limit" not in missing.to_dict()


def test_state_view_exposes_deck_size_from_cards_count() -> None:
    raw = RawGameState.model_validate(
        {
            "state": "SELECTING_HAND",
            "cards": {"count": 44, "limit": 0, "cards": []},
        }
    )

    view = StateView.from_raw(raw)
    assert view.deck_size == 44
    assert view.to_dict()["deck_size"] == 44

    missing = StateView.from_raw(RawGameState(state="SELECTING_HAND"))
    assert missing.deck_size is None
    assert "deck_size" not in missing.to_dict()


def test_shop_card_offer_exposes_rank_and_suit() -> None:
    raw = RawGameState.model_validate(
        {
            "state": "SHOP",
            "shop": {
                "count": 1,
                "limit": 2,
                "cards": [
                    {
                        "id": 7,
                        "key": "H_K",
                        "set": "DEFAULT",
                        "label": "King of Hearts",
                        "value": {
                            "rank": "King",
                            "suit": "Hearts",
                            "effect": "",
                        },
                        "cost": {"buy": 7, "sell": 3},
                    }
                ],
            },
        }
    )

    view = StateView.from_raw(raw)
    assert len(view.shop) == 1
    offer = view.shop[0]
    assert offer.i == 0
    assert offer.kind == "card"
    assert offer.key == "H_K"
    assert offer.name == "King of Hearts"
    assert offer.rank == "King"
    assert offer.suit == "Hearts"
    assert offer.price == 7

    dumped = view.to_dict()["shop"][0]
    assert dumped["rank"] == "King"
    assert dumped["suit"] == "Hearts"


def test_used_vouchers_preserves_non_string_values() -> None:
    vouchers: dict[str, Any] = {
        "v_overstock": {"label": "Overstock", "level": 2},
        "v_seed_money": 123,
        "v_grabber": True,
        "v_blank": None,
        "v_entries": ["a", "b"],
    }
    raw = RawGameState(state="SHOP", used_vouchers=vouchers)

    assert raw.used_vouchers == vouchers
    assert raw.used_vouchers["v_overstock"]["level"] == 2
    assert StateView.from_raw(raw).state == "SHOP"


def _round_eval_view(statuses: dict[str, str]) -> StateView:
    scores = {"small": 300, "big": 450, "boss": 600}
    types = {"small": "SMALL_BLIND", "big": "BIG_BLIND", "boss": "BOSS_BLIND"}
    blinds = {
        key: {
            "type": types[key],
            "status": status,
            "name": key.title(),
            "effect": "No special effect",
            "score": scores[key],
        }
        for key, status in statuses.items()
    }
    raw = RawGameState.model_validate({"state": "ROUND_EVAL", "blinds": blinds})
    return StateView.from_raw(raw)


@pytest.mark.parametrize(
    ("statuses", "expected_blind", "expected_target"),
    [
        (
            {"small": "DEFEATED", "big": "UPCOMING", "boss": "UPCOMING"},
            "small",
            300,
        ),
        (
            {"small": "DEFEATED", "big": "DEFEATED", "boss": "UPCOMING"},
            "big",
            450,
        ),
        (
            {"small": "DEFEATED", "big": "DEFEATED", "boss": "DEFEATED"},
            "boss",
            600,
        ),
        (
            {"small": "UPCOMING", "big": "UPCOMING", "boss": "UPCOMING"},
            None,
            None,
        ),
    ],
    ids=["small_defeated", "big_defeated", "boss_defeated", "none_defeated"],
)
def test_round_eval_backtracks_latest_defeated_blind(
    statuses: dict[str, str],
    expected_blind: str | None,
    expected_target: int | None,
) -> None:
    view = _round_eval_view(statuses)

    assert view.current_blind == expected_blind
    assert view.blind_target == expected_target


def test_uppercase_blind_keys_are_ordered_and_backtracked() -> None:
    raw = RawGameState.model_validate(
        {
            "state": "ROUND_EVAL",
            "blinds": {
                "BOSS": {
                    "type": "BOSS",
                    "status": "DEFEATED",
                    "name": "The Wall",
                    "effect": "Very large blind",
                    "score": 600,
                },
                "SMALL": {
                    "type": "SMALL",
                    "status": "DEFEATED",
                    "name": "Small Blind",
                    "score": 300,
                },
                "BIG": {
                    "type": "BIG",
                    "status": "DEFEATED",
                    "name": "Big Blind",
                    "score": 450,
                },
            },
        }
    )

    view = StateView.from_raw(raw)
    assert list(view.blinds) == ["small", "big", "boss"]
    assert view.current_blind == "boss"
    assert view.blind_target == 600
