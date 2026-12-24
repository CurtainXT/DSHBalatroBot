"""hand_eval.py 的牌型识别、保守估分、候选排序与牌堆摘要测试。"""

from __future__ import annotations

from typing import Any

import pytest

import hand_eval
from hand_eval import (
    BestPlay,
    HandEvaluation,
    best_plays,
    build_deck_summary,
    classify_hand,
    evaluate_hand,
    parse_card,
)


def C(
    rank: str | None,
    suit: str | None = "S",
    *,
    enhancement: str = "",
    edition: str = "",
    seal: str = "",
    debuff: bool = False,
) -> dict[str, Any]:
    return {
        "rank": rank,
        "suit": suit,
        "enhancement": enhancement,
        "edition": edition,
        "seal": seal,
        "debuff": debuff,
    }


def J(key: str, effect: str, *, debuff: bool = False) -> dict[str, Any]:
    return {"key": key, "effect": effect, "debuff": debuff}


@pytest.mark.parametrize(
    ("expected", "cards"),
    [
        ("High Card", [C("A", "S"), C("K", "H"), C("Q", "C"), C("J", "D"), C("9", "S")]),
        ("Pair", [C("A", "S"), C("A", "H"), C("K", "C"), C("Q", "D"), C("2", "S")]),
        ("Two Pair", [C("A", "S"), C("A", "H"), C("K", "C"), C("K", "D"), C("2", "S")]),
        ("Three of a Kind", [C("A", "S"), C("A", "H"), C("A", "C"), C("K", "D"), C("2", "S")]),
        ("Straight", [C("5", "S"), C("6", "H"), C("7", "C"), C("8", "D"), C("9", "S")]),
        ("Straight", [C("A", "S"), C("2", "H"), C("3", "C"), C("4", "D"), C("5", "S")]),
        ("Flush", [C("A", "S"), C("J", "S"), C("8", "S"), C("4", "S"), C("2", "S")]),
        ("Full House", [C("A", "S"), C("A", "H"), C("A", "C"), C("K", "D"), C("K", "S")]),
        ("Four of a Kind", [C("A", "S"), C("A", "H"), C("A", "C"), C("A", "D"), C("K", "C")]),
        ("Straight Flush", [C("5", "D"), C("6", "D"), C("7", "D"), C("8", "D"), C("9", "D")]),
        ("Straight Flush", [C("T", "S"), C("J", "S"), C("Q", "S"), C("K", "S"), C("A", "S")]),
        ("Five of a Kind", [C("A", "S"), C("A", "H"), C("A", "C"), C("A", "D"), C("A", "S")]),
        ("Flush House", [C("A", "S"), C("A", "S"), C("A", "S"), C("K", "S"), C("K", "S")]),
        ("Flush Five", [C("A", "S")] * 5),
    ],
)
def test_classify_standard_poker_hands(expected: str, cards: list[dict[str, Any]]) -> None:
    assert classify_hand(cards) == expected


def test_wild_stone_and_debuff_modify_hand_detection_and_scoring() -> None:
    wild_flush = [
        C("A", "S"),
        C("K", "S"),
        C("Q", "S"),
        C("J", "S"),
        C("2", "H", enhancement="Wild"),
    ]
    assert classify_hand(wild_flush) == "Flush"

    # 石头既不计入点数也不计入花色：这手不再构成葫芦，只是三条。
    with_stone = [
        C("A", "S"),
        C("A", "H"),
        C("A", "C"),
        C("K", "D"),
        C(None, None, enhancement="Stone"),
    ]
    assert classify_hand(with_stone) == "Three of a Kind"
    stone_eval = evaluate_hand(with_stone, [0, 1, 2, 3, 4])
    # 三条 30×3；三张 A 各 +11；石头始终计分 +50。
    assert stone_eval.est == (30 + 3 * 11 + 50) * 3 == 339

    # 被削弱的牌仍参与牌型构成，但不提供自身筹码/增强/版本。
    weakened_pair = [C("9", "S", debuff=True), C("9", "H")]
    assert classify_hand(weakened_pair) == "Pair"
    assert evaluate_hand(weakened_pair, [0, 1]).est == (10 + 9) * 2 == 38
    assert evaluate_hand(weakened_pair, [0, 1]).est < evaluate_hand(
        [C("9", "S"), C("9", "H")], [0, 1]
    ).est
    disabled = C(
        "9",
        "S",
        enhancement="Bonus",
        edition="Polychrome",
        seal="Red",
        debuff=True,
    )
    assert evaluate_hand([disabled], [0]).est == 5


def test_base_score_hand_levels_and_need_clears_threshold() -> None:
    pair = [C("5", "S"), C("5", "H")]
    default = evaluate_hand(pair, [0, 1])
    assert default.hand == "Pair"
    assert default.est == (10 + 5 + 5) * 2 == 40
    assert default.clears is False

    upgraded = evaluate_hand(pair, [0, 1], hand_levels={"Pair": 2})
    assert upgraded.est == (25 + 5 + 5) * 3 == 105

    single = evaluate_hand([C("9", "S")], [0])
    assert single.est == 14
    assert evaluate_hand([C("9", "S")], [0], need=14).clears is True
    assert evaluate_hand([C("9", "S")], [0], need=15).clears is False


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"enhancement": "Bonus"}, 44),
        ({"enhancement": "Mult"}, 70),
        ({"enhancement": "Glass"}, 28),
        ({"edition": "Foil"}, 64),
        ({"edition": "Holographic"}, 154),
        ({"edition": "Polychrome"}, 21),
        ({"seal": "Red"}, 23),
        ({"enhancement": "Bonus", "seal": "Red"}, 83),
        ({"enhancement": "Glass", "seal": "Red"}, 92),
    ],
)
def test_card_enhancement_edition_and_red_seal_estimates(
    kwargs: dict[str, Any], expected: int
) -> None:
    card = C("9", "S", **kwargs)
    result = evaluate_hand([card], [0])
    assert result.est == expected
    assert result.hand == "High Card"


def test_stone_single_and_glass_risk_note() -> None:
    stone_only = C(None, None, enhancement="Stone")
    assert classify_hand([stone_only]) == "High Card"
    assert evaluate_hand([stone_only], [0]).est == 55

    glass = C("9", "S", enhancement="Glass")
    result = evaluate_hand([glass], [0])
    assert result.glass_used == 1
    assert result.note is not None and "玻璃" in result.note


def test_held_steel_and_red_seal_retrigger() -> None:
    pair = [C("9", "S"), C("9", "H")]
    steel_only = evaluate_hand(
        pair + [C("8", "C", enhancement="Steel")], [0, 1]
    )
    assert steel_only.est == 28 * 2 * 1.5 == 84

    steel_red = evaluate_hand(
        pair
        + [
            C("8", "C", enhancement="Steel"),
            C("T", "D", enhancement="Steel", seal="Red"),
        ],
        [0, 1],
    )
    assert steel_red.est == int(28 * 2 * 1.5 * 1.5 * 1.5) == 189

    debuffed_steel = evaluate_hand(
        pair + [C("8", "C", enhancement="Steel", debuff=True)], [0, 1]
    )
    assert debuffed_steel.est == 28 * 2 == 56


def test_static_joker_effects_parse_and_respect_order() -> None:
    hand = [C("9", "S")]
    assert evaluate_hand(hand, [0]).est == 14
    assert evaluate_hand(hand, [0], jokers=[J("j_joker", "+4 Mult")]).est == 70
    assert (
        evaluate_hand(
            hand,
            [0],
            jokers=[J("j_abstract", "+3 Mult for each Joker card (+9 Mult)")],
        ).est
        == 140
    )
    assert (
        evaluate_hand(hand, [0], jokers=[J("j_blue_joker", "+88 Chips")]).est
        == 102
    )
    assert (
        evaluate_hand(hand, [0], jokers=[J("j_cavendish", "×3 Mult")]).est
        == 42
    )
    # 条件型、无法静态确认的 ×Mult 不计入，避免虚高估分。
    assert (
        evaluate_hand(
            hand,
            [0],
            jokers=[J("j_baron", "Each King held in hand gives ×1.5 Mult")],
        ).est
        == 14
    )
    # 小丑效果按持有顺序累计：+Mult 在 ×Mult 左侧与右侧结果不同。
    plus_then_x = [J("j_joker", "+4 Mult"), J("j_cavendish", "×3 Mult")]
    x_then_plus = list(reversed(plus_then_x))
    assert evaluate_hand(hand, [0], jokers=plus_then_x).est == 14 * 5 * 3 == 210
    assert evaluate_hand(hand, [0], jokers=x_then_plus).est == 14 * (3 + 4) == 98
    assert (
        evaluate_hand(
            hand, [0], jokers=[J("j_joker", "+4 Mult", debuff=True)]
        ).est
        == 14
    )


def test_best_plays_returns_unique_hand_types_and_sorted_estimates() -> None:
    hand = [
        C("T", "S"),
        C("T", "H"),
        C("T", "C"),
        C("T", "D"),
        C("K", "S"),
        C("K", "H"),
        C("2", "C"),
        C("3", "D"),
    ]
    plays = best_plays(hand, need=1)
    assert 1 <= len(plays) <= 4
    assert len({play.hand for play in plays}) == len(plays)
    for play in plays:
        assert isinstance(play, BestPlay)
        assert list(play.indices) == sorted(play.indices)
        detail = evaluate_hand(hand, play.indices, need=1)
        assert isinstance(detail, HandEvaluation)
        assert (play.hand, play.est, play.clears, play.note) == (
            detail.hand,
            detail.est,
            detail.clears,
            detail.note,
        )

    def order_key(play: BestPlay) -> tuple[Any, ...]:
        detail = evaluate_hand(hand, play.indices, need=1)
        if play.clears:
            return (
                0,
                detail.glass_used,
                detail.high_value_used,
                -play.est,
                len(play.indices),
                play.hand,
                play.indices,
            )
        return (1, -play.est, detail.glass_used, len(play.indices), play.hand)

    assert [order_key(play) for play in plays] == sorted(
        order_key(play) for play in plays
    )
    assert best_plays([], need=1) == []


def test_best_plays_prefers_non_glass_clear_then_glass_estimate_with_note() -> None:
    hand = [
        C("9", "S", enhancement="Glass"),
        C("T", "S"),
        C("J", "S"),
        C("Q", "S"),
        C("K", "S"),
        C("K", "H"),
    ]
    plays = best_plays(hand, need=30)
    assert plays
    # 一对 K 无玻璃、无高价值牌且能过关，应排在分数更高但消耗玻璃的顺子之前。
    assert plays[0].hand == "Pair"
    assert plays[0].indices == (4, 5)
    assert plays[0].clears is True and plays[0].note is None
    straight_flush = next(p for p in plays if p.hand == "Straight Flush")
    assert straight_flush.clears is True
    assert straight_flush.est > plays[0].est
    assert straight_flush.note is not None and "玻璃" in straight_flush.note
    assert plays.index(plays[0]) < plays.index(straight_flush)


def test_best_plays_respects_the_psychic_five_card_rule() -> None:
    hand = [
        C("A", "S"),
        C("A", "H"),
        C("A", "C"),
        C("K", "C"),
        C("K", "D"),
    ]
    plays = best_plays(hand, need=200, boss_name="The Psychic")
    assert plays
    assert plays[0].hand == "Full House"
    assert len(plays[0].indices) == 5 and plays[0].clears is True
    for play in plays:
        if len(play.indices) < 5:
            assert play.est == 0
            assert play.clears is False
            assert play.note is not None and "Psychic" in play.note
    for play in plays:
        if play.clears:
            assert len(play.indices) == 5
    # 非 Boss 时两张 A 的 Pair 可以正常估分。
    assert evaluate_hand(hand, [0, 1], need=20).est > 0


def test_build_deck_summary_counts_suits_ranks_and_nonzero_special() -> None:
    cards = [
        C("A", "S", enhancement="Glass", seal="Red"),
        C("K", "H", enhancement="Steel"),
        C("Q", "H", edition="Polychrome"),
        C("7", "C"),
        C("7", "D"),
        C("7", "D"),
        C("4", "S", enhancement="Wild"),
        C(None, None, enhancement="Stone"),
        C("3", "S", seal="Blue"),
    ]
    summary = build_deck_summary(cards)
    assert summary is not None
    assert summary["suits"] == {"S": 2, "H": 2, "C": 1, "D": 2}
    assert summary["wild"] == 1
    assert summary["faces"] == 2
    assert summary["aces"] == 1
    assert summary["top_ranks"] == {"7": 3, "A": 1, "K": 1}
    assert summary["special"] == {
        "blue_seal": 1,
        "glass": 1,
        "polychrome": 1,
        "red_seal": 1,
        "steel": 1,
        "stone": 1,
        "wild": 1,
    }

    plain = build_deck_summary([C("2", "S")])
    assert plain == {
        "suits": {"S": 1, "H": 0, "C": 0, "D": 0},
        "wild": 0,
        "faces": 0,
        "aces": 0,
        "top_ranks": {"2": 1},
    }
    assert "special" not in plain
    assert build_deck_summary([]) is None


def test_parse_card_accepts_raw_gamestate_shape_and_rejects_bad_selection() -> None:
    raw = {
        "key": "H_K",
        "value": {"rank": "King", "suit": "Hearts"},
        "modifier": {"enhancement": "Bonus Card", "edition": "Holographic", "seal": "Red Seal"},
        "state": {"debuff": False},
    }
    parsed = parse_card(raw, 2)
    assert (parsed.index, parsed.rank, parsed.suit) == (2, "K", "H")
    assert (parsed.enhancement, parsed.edition, parsed.seal) == (
        "BONUS",
        "HOLO",
        "RED",
    )
    with pytest.raises(ValueError):
        evaluate_hand([C("A", "S")], [])
    with pytest.raises(ValueError):
        evaluate_hand([C("A", "S")], [0, 0])
