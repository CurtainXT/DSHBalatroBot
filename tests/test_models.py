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


def _raw_play_card(
    rank: str | None = "2",
    suit: str | None = "Spades",
    *,
    enhancement: str | None = None,
    edition: str | None = None,
    seal: str | None = None,
    debuff: bool = False,
) -> dict[str, Any]:
    return {
        "id": 0,
        "key": f"raw_{rank}_{suit}",
        "set": "DEFAULT",
        "label": "",
        "value": {"rank": rank, "suit": suit, "effect": ""},
        "modifier": {
            "enhancement": enhancement,
            "edition": edition,
            "seal": seal,
        },
        "state": {"debuff": debuff},
        "cost": {},
    }


def _raw_joker(key: str) -> dict[str, Any]:
    return {
        "id": 0,
        "key": key,
        "set": "JOKER",
        "label": key,
        "value": {"effect": ""},
        "cost": {"sell": 2},
    }


def _selecting_view(
    hand: list[dict[str, Any]],
    *,
    joker_keys: list[str] | None = None,
    blinds: dict[str, dict[str, Any]] | None = None,
    ante_num: int = 1,
    money: int = 10,
) -> StateView:
    jokers = [_raw_joker(key) for key in (joker_keys or [])]
    return StateView.from_raw(
        {
            "state": "SELECTING_HAND",
            "ante_num": ante_num,
            "money": money,
            "hand": {
                "count": len(hand),
                "limit": 8,
                "highlighted_limit": 5,
                "cards": hand,
            },
            "jokers": {"count": len(jokers), "limit": 5, "cards": jokers},
            "blinds": blinds or {},
        }
    )


def test_state_view_exposes_best_plays_and_compact_deck_summary() -> None:
    cards = [
        _raw_play_card("Ace", "Spades"),
        _raw_play_card("Ace", "Hearts"),
        _raw_play_card("King", "Clubs"),
        _raw_play_card("Queen", "Clubs"),
        _raw_play_card("2", "Diamonds"),
    ]
    view = _selecting_view(cards, ante_num=1, money=10)
    assert view.best_plays is not None
    assert 1 <= len(view.best_plays) <= 4
    assert all(1 <= len(play.indices) <= 5 for play in view.best_plays)
    dumped = view.to_dict()
    assert "best_plays" in dumped
    assert set(dumped["best_plays"][0]) <= {"indices", "hand", "est", "clears", "note"}

    raw = RawGameState.model_validate(
        {
            "state": "SELECTING_HAND",
            "cards": {
                "count": 6,
                "limit": 0,
                "cards": [
                    _raw_play_card(
                        "Ace",
                        "Spades",
                        enhancement="Glass Card",
                        seal="Red Seal",
                    ),
                    _raw_play_card("King", "Hearts", enhancement="Steel Card"),
                    _raw_play_card("Queen", "Hearts", edition="Polychrome"),
                    _raw_play_card("7", "Clubs"),
                    _raw_play_card("7", "Diamonds"),
                    _raw_play_card(
                        "4", "Spades", enhancement="Wild Card"
                    ),
                ],
            },
        }
    )
    summary_view = StateView.from_raw(raw)
    assert summary_view.deck_size == 6
    assert summary_view.deck_summary is not None
    summary = summary_view.to_dict()["deck_summary"]
    # Wild Card 计入 wild 计数，不重复计入原始花色分布。
    assert summary["suits"] == {"S": 1, "H": 2, "C": 1, "D": 1}
    assert summary["wild"] == 1
    assert summary["aces"] == 1
    assert summary["faces"] == 2
    assert "special" in summary
    assert summary["special"]["glass"] == 1
    assert summary["special"]["red_seal"] == 1

    # 非 SELECTING_HAND 不输出 best_plays；SHOP / 开包阶段与 SELECTING_HAND 都有牌堆摘要。
    for state_name in ("SHOP", "SMODS_BOOSTER_OPENED"):
        raw = RawGameState.model_validate(
            {
                "state": state_name,
                "cards": {"count": 1, "limit": 0, "cards": [_raw_play_card("9")]},
            }
        )
        stage_view = StateView.from_raw(raw)
        assert "best_plays" not in stage_view.to_dict()
        assert stage_view.deck_summary is not None
        assert stage_view.deck_summary.suits["S"] == 1

    for state_name in ("BLIND_SELECT", "ROUND_EVAL"):
        raw = RawGameState.model_validate(
            {
                "state": state_name,
                "cards": {"count": 1, "limit": 0, "cards": [_raw_play_card("9")]},
            }
        )
        stage_view = StateView.from_raw(raw)
        assert "best_plays" not in stage_view.to_dict()
        assert "deck_summary" not in stage_view.to_dict()

    # count 仍是牌堆张数，但 raw.cards.cards 没有明细时不生成 deck_summary。
    empty_detail = StateView.from_raw(
        RawGameState.model_validate(
            {"state": "SHOP", "cards": {"count": 44, "limit": 0, "cards": []}}
        )
    )
    assert empty_detail.deck_size == 44
    assert empty_detail.deck_summary is None
    assert "deck_summary" not in empty_detail.to_dict()
    missing_cards = StateView.from_raw(RawGameState(state="SHOP"))
    assert "deck_size" not in missing_cards.to_dict()
    assert "deck_summary" not in missing_cards.to_dict()


def test_selecting_hand_boss_limit_alert_is_first_and_hides_duplicate_preview() -> None:
    blinds = {
        "boss": {
            "type": "BOSS",
            "status": "CURRENT",
            "name": "The Psychic",
            "effect": "Must play 5 cards",
            "score": 600,
        }
    }
    view = _selecting_view(
        [_raw_play_card("King", "Spades")],
        joker_keys=["j_hanging_chad"],
        blinds=blinds,
        ante_num=2,
        money=10,
    )
    alerts = view.alerts or []
    assert alerts
    assert alerts[0].startswith("Boss 限制:")
    assert "The Psychic" in alerts[0]
    assert "5 张" in alerts[0]
    assert not any(alert.startswith("Boss 提醒") for alert in alerts)
    # 其他提醒仍保留在 Boss 限制之后。
    assert any("reorder_hand" in alert for alert in alerts[1:])

    # 进入 SELECTING_HAND 的 Boss 告警把限制细节置顶。
    for name, effect, fragment in [
        ("The Eye", "No repeat hand types this round", "不能重复"),
        ("The Needle", "Start with 1 hand", "只剩 1 手"),
        ("The Club", "All Club cards are debuffed", "梅花"),
        ("The Arm", "Decrease level of played poker hand", "等级 -1"),
        ("Unknown Boss", "A custom rule for this table", "A custom rule"),
    ]:
        blinds["boss"]["name"] = name
        blinds["boss"]["effect"] = effect
        current = _selecting_view(
            [_raw_play_card("2", "Hearts")], blinds=blinds
        )
        assert current.alerts is not None
        assert current.alerts[0].startswith("Boss 限制:")
        assert fragment in current.alerts[0]

    # BLIND_SELECT 仍保留旧的 Boss 预告格式。
    preview = StateView.from_raw(
        {
            "state": "BLIND_SELECT",
            "blinds": {
                "boss": {
                    "type": "BOSS",
                    "status": "SELECT",
                    "name": "The Psychic",
                    "effect": "Must play 5 cards",
                    "score": 600,
                }
            },
        }
    )
    assert preview.alerts is not None
    assert any(alert.startswith("Boss 提醒:") for alert in preview.alerts)


@pytest.mark.parametrize(
    ("ante_num", "money", "expected"),
    [
        (1, 0, True),
        (3, 10, True),
        (6, 24, True),
        (6, 25, False),
        (7, 10, False),
    ],
)
def test_shop_economy_discipline_alert(
    ante_num: int, money: int, expected: bool
) -> None:
    view = StateView.from_raw(
        {"state": "SHOP", "ante_num": ante_num, "money": money}
    )
    alerts = view.alerts or []
    assert any("未达 $25 满额利息线" in alert for alert in alerts) is expected
    if expected:
        assert any("非刚需过渡牌勿轻易重掷" in alert for alert in alerts)


def test_shop_xmult_warning_uses_static_joker_classification() -> None:
    def shop_alerts(ante_num: int, joker_keys: list[str]) -> list[str]:
        jokers = [_raw_joker(key) for key in joker_keys]
        view = StateView.from_raw(
            {
                "state": "SHOP",
                "ante_num": ante_num,
                "money": 30,
                "jokers": {
                    "count": len(jokers),
                    "limit": 5,
                    "cards": jokers,
                },
            }
        )
        return view.alerts or []

    assert any("缺少 ×Mult 乘区" in a for a in shop_alerts(4, []))
    assert any("缺少 ×Mult 乘区" in a for a in shop_alerts(4, ["j_abstract"]))
    assert not any("缺少 ×Mult 乘区" in a for a in shop_alerts(4, ["j_cavendish"]))
    assert not any("缺少 ×Mult 乘区" in a for a in shop_alerts(3, []))


@pytest.mark.parametrize(
    ("joker_key", "card_kwargs", "expected"),
    [
        ("j_hanging_chad", {"rank": "King"}, True),
        ("j_photograph", {"enhancement": "Glass Card"}, True),
        ("j_hanging_chad", {"edition": "Foil"}, True),
        ("j_hanging_chad", {}, False),
    ],
)
def test_selecting_hand_first_trigger_joker_reorder_alert(
    joker_key: str, card_kwargs: dict[str, Any], expected: bool
) -> None:
    if not card_kwargs:
        card = _raw_play_card("2", "Spades")
    elif "rank" in card_kwargs:
        card = _raw_play_card(card_kwargs["rank"], "Spades")
    else:
        card = _raw_play_card("2", "Spades", **card_kwargs)
    view = _selecting_view([card], joker_keys=[joker_key])
    alerts = view.alerts or []
    assert any("reorder_hand" in alert for alert in alerts) is expected

    # 没有依赖首张计分牌的小丑时，即使手里有人头牌也不提示。
    without_joker = _selecting_view([_raw_play_card("King", "Spades")], joker_keys=[])
    assert not any(
        "reorder_hand" in alert for alert in (without_joker.alerts or [])
    )
