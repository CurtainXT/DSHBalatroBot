"""本地扑克牌型识别与保守估分，供 StateView.best_plays 使用。

这里不是完整的 Balatro 计分引擎，而是帮助决策的保守估算：

- 完整枚举 1–5 张手牌组合；Wild 可补任意花色，Stone 不参与点数/花色判定；
- Debuff 牌仍参与牌型构成，但不提供自身筹码、增强、版本和重触发；
- 只计入无随机性的固定牌面效果、可直接解析且无条件的 Joker 数值效果；
- 条件型/复制型等无法可靠静态判断的 Joker 不计入，避免虚高分数。

估分从 1 级牌型底分开始（可用 hand_levels 提供已升级牌型的等级），按
“1 级底分 → 计分牌从左到右（红蜡封重触发）→ 未打出钢铁牌 → Joker（按当前
顺序）”结算；最后四舍五入为整数。实际游戏还可能受随机效果、Boss 修正、牌组
与更多未建模 Joker 影响，所以结果字段命名为 est（估算值）。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from itertools import combinations
import re
from typing import Any, Mapping, Sequence

from joker_data import PLUS_MULT_JOKERS, XMULT_JOKERS


SUIT_CODES: tuple[str, ...] = ("S", "H", "C", "D")
RANK_STRENGTH: dict[str, int] = {
    "2": 2,
    "3": 3,
    "4": 4,
    "5": 5,
    "6": 6,
    "7": 7,
    "8": 8,
    "9": 9,
    "T": 10,
    "J": 11,
    "Q": 12,
    "K": 13,
    "A": 14,
}
RANK_CHIPS: dict[str, int] = {
    "2": 2,
    "3": 3,
    "4": 4,
    "5": 5,
    "6": 6,
    "7": 7,
    "8": 8,
    "9": 9,
    "T": 10,
    "J": 10,
    "Q": 10,
    "K": 10,
    "A": 11,
}
FACE_RANKS: frozenset[str] = frozenset({"J", "Q", "K"})

# (1 级基础筹码, 1 级基础倍率, 每升 1 级增加的筹码, 每升 1 级增加的倍率)
HAND_LEVEL_TABLE: dict[str, tuple[int, int, int, int]] = {
    "High Card": (5, 1, 10, 1),
    "Pair": (10, 2, 15, 1),
    "Two Pair": (20, 2, 20, 1),
    "Three of a Kind": (30, 3, 20, 2),
    "Straight": (30, 4, 30, 3),
    "Flush": (35, 4, 15, 2),
    "Full House": (40, 4, 25, 2),
    "Four of a Kind": (60, 7, 30, 3),
    "Straight Flush": (100, 8, 40, 4),
    "Five of a Kind": (120, 12, 35, 3),
    "Flush House": (140, 14, 40, 4),
    "Flush Five": (160, 16, 50, 3),
}

_SUIT_NAMES = {
    "S": "S",
    "SPADE": "S",
    "SPADES": "S",
    "H": "H",
    "HEART": "H",
    "HEARTS": "H",
    "C": "C",
    "CLUB": "C",
    "CLUBS": "C",
    "D": "D",
    "DIAMOND": "D",
    "DIAMONDS": "D",
}
_RANK_NAMES = {
    "2": "2",
    "3": "3",
    "4": "4",
    "5": "5",
    "6": "6",
    "7": "7",
    "8": "8",
    "9": "9",
    "T": "T",
    "10": "T",
    "TEN": "T",
    "J": "J",
    "JACK": "J",
    "Q": "Q",
    "QUEEN": "Q",
    "K": "K",
    "KING": "K",
    "A": "A",
    "ACE": "A",
}

_ENHANCEMENT_SPECIAL_KEYS = {
    "BONUS": "bonus",
    "MULT": "mult",
    "WILD": "wild",
    "GLASS": "glass",
    "STEEL": "steel",
    "STONE": "stone",
    "GOLD": "gold",
    "LUCKY": "lucky",
}
_EDITION_SPECIAL_KEYS = {
    "FOIL": "foil",
    "HOLO": "holo",
    "POLYCHROME": "polychrome",
    "NEGATIVE": "negative",
}
_SEAL_SPECIAL_KEYS = {
    "RED": "red_seal",
    "BLUE": "blue_seal",
    "GOLD": "gold_seal",
    "PURPLE": "purple_seal",
}

_HIGH_VALUE_ENHANCEMENTS = frozenset({"BONUS", "MULT", "GLASS", "STONE"})
_HIGH_VALUE_EDITIONS = frozenset({"FOIL", "HOLO", "POLYCHROME"})
_X_SCORE_EDITIONS = frozenset({"POLYCHROME"})

_PSYCHIC_NOTE = "The Psychic 要求出满 5 张"
_GLASS_NOTE = "含玻璃牌，有碎裂风险"


def normalize_suit(value: Any) -> str | None:
    if value is None:
        return None
    key = str(value).strip().upper()
    return _SUIT_NAMES.get(key) or (key if key in SUIT_CODES else None)


def normalize_rank(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    key = str(value).strip().upper()
    return _RANK_NAMES.get(key)


def normalize_enhancement(value: Any) -> str:
    if value is None:
        return ""
    key = str(value).strip().upper()
    if key.endswith(" CARD") and len(key) > 5:
        key = key[:-5].strip()
    return key


def normalize_edition(value: Any) -> str:
    if value is None:
        return ""
    key = str(value).strip().upper()
    if key in {"HOLOGRAPHIC", "HOLOGRAM"}:
        return "HOLO"
    return key


def normalize_seal(value: Any) -> str:
    if value is None:
        return ""
    key = str(value).strip().upper()
    if key.endswith(" SEAL") and len(key) > 5:
        key = key[:-5].strip()
    return key


def _get_field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def _is_raw_card_shape(value: Any) -> bool:
    if isinstance(value, Mapping):
        return any(key in value for key in ("value", "modifier", "state"))
    return hasattr(value, "value") and hasattr(value, "modifier")


@dataclass(frozen=True)
class PlayCard:
    """估分用的最小卡牌视图。"""

    index: int
    rank: str | None
    suit: str | None
    enhancement: str = ""
    edition: str = ""
    seal: str = ""
    debuff: bool = False


def parse_card(value: Any, index: int | None = None) -> PlayCard:
    """把 RawCard / CardView / dict 归一为 PlayCard。"""

    if isinstance(value, PlayCard):
        return PlayCard(
            index=value.index if index is None else int(index),
            rank=value.rank,
            suit=value.suit,
            enhancement=value.enhancement,
            edition=value.edition,
            seal=value.seal,
            debuff=value.debuff,
        )

    if index is None:
        own_index = _get_field(value, "i", None)
        if own_index is None:
            own_index = _get_field(value, "index", 0)
        index = int(own_index or 0)

    if _is_raw_card_shape(value):
        card_value = _get_field(value, "value")
        modifier = _get_field(value, "modifier")
        card_state = _get_field(value, "state")
        rank_value = _get_field(card_value, "rank") if card_value is not None else None
        suit_value = _get_field(card_value, "suit") if card_value is not None else None
        enhancement_value = (
            _get_field(modifier, "enhancement") if modifier is not None else None
        )
        edition_value = (
            _get_field(modifier, "edition") if modifier is not None else None
        )
        seal_value = _get_field(modifier, "seal") if modifier is not None else None
        debuff_value = (
            _get_field(card_state, "debuff", False)
            if card_state is not None
            else False
        )
    else:
        rank_value = _get_field(value, "rank")
        suit_value = _get_field(value, "suit")
        enhancement_value = _get_field(value, "enhancement")
        edition_value = _get_field(value, "edition")
        seal_value = _get_field(value, "seal")
        debuff_value = _get_field(value, "debuff", False)

    enhancement = normalize_enhancement(enhancement_value)
    edition = normalize_edition(edition_value)
    seal = normalize_seal(seal_value)
    rank = normalize_rank(rank_value)
    suit = normalize_suit(suit_value)
    if enhancement == "STONE":
        rank = None
        suit = None
    return PlayCard(
        index=int(index),
        rank=rank,
        suit=suit,
        enhancement=enhancement,
        edition=edition,
        seal=seal,
        debuff=bool(debuff_value),
    )


def _parse_joker(value: Any) -> tuple[str, str, bool]:
    key = str(_get_field(value, "key", "") or "")
    if _is_raw_card_shape(value):
        raw_value = _get_field(value, "value")
        raw_state = _get_field(value, "state")
        effect = (
            str(_get_field(raw_value, "effect", "") or "")
            if raw_value is not None
            else ""
        )
        debuff = bool(
            _get_field(raw_state, "debuff", False)
            if raw_state is not None
            else False
        )
    else:
        effect = str(_get_field(value, "effect", "") or "")
        debuff = bool(_get_field(value, "debuff", False))
    return key, effect, debuff


def _parse_effect_bonus(effect: str) -> tuple[float, float, float | None]:
    """从 Joker effect 中解析无条件可确认的数值。

    返回 (chips, mult, xmult)；未解析到时为 (0, 0, None)。优先接受游戏已算出
    当前值的括号形式（例如 "+3 Mult for each Joker card (+9 Mult)"），否则只
    接受整段 effect 恰为 "+N Chips" / "+N Mult" / "×N Mult" 的无条件写法。
    """

    text = " ".join(str(effect or "").split())
    if not text:
        return 0.0, 0.0, None

    resolved = re.search(
        r"\(\s*([+×xX*])\s*(\d+(?:\.\d+)?)\s*(Chips|Mult)\s*\)",
        text,
        flags=re.IGNORECASE,
    )
    if resolved is not None:
        sign, number, unit = resolved.groups()
        value = float(number)
        if unit.lower() == "chips":
            return (value, 0.0, None) if sign == "+" else (0.0, 0.0, None)
        if sign == "+":
            return 0.0, value, None
        return 0.0, 0.0, value

    stripped = text.rstrip(" .")
    plus = re.fullmatch(
        r"([+-])\s*(\d+(?:\.\d+)?)\s*(Chips|Mult)", stripped, flags=re.IGNORECASE
    )
    if plus is not None:
        sign, number, unit = plus.groups()
        if sign != "+":
            return 0.0, 0.0, None
        value = float(number)
        if unit.lower() == "chips":
            return value, 0.0, None
        return 0.0, value, None

    times = re.fullmatch(
        r"[×xX*]\s*(\d+(?:\.\d+)?)\s*Mult", stripped, flags=re.IGNORECASE
    )
    if times is not None:
        return 0.0, 0.0, float(times.group(1))
    return 0.0, 0.0, None


# 静态分类无法说明数值时，唯一有明确通用倍率的一张小丑。
_KNOWN_STATIC_XMULT = {"j_cavendish": 3.0}


def _joker_effects(joker: Any) -> list[tuple[str, float]]:
    key, effect, debuff = _parse_joker(joker)
    if debuff:
        return []
    chips, mult, xmult = _parse_effect_bonus(effect)
    if key in XMULT_JOKERS:
        if xmult is not None and xmult > 1:
            return [("xmult", xmult)]
        if key in _KNOWN_STATIC_XMULT:
            return [("xmult", _KNOWN_STATIC_XMULT[key])]
        return []
    if key in PLUS_MULT_JOKERS:
        if mult > 0:
            return [("mult", mult)]
        return []
    # 其余小丑没有 xmult / +mult 的静态分类，只接受明确的直接数值解析。
    effects: list[tuple[str, float]] = []
    if chips > 0:
        effects.append(("chips", chips))
    if mult > 0:
        effects.append(("mult", mult))
    if xmult is not None and xmult > 1:
        effects.append(("xmult", xmult))
    return effects


def _rank_groups(nonstone: Sequence[tuple[int, PlayCard]]) -> dict[str, list[int]]:
    groups: dict[str, list[int]] = {}
    for position, card in nonstone:
        key = card.rank if card.rank is not None else f"?{position}"
        groups.setdefault(key, []).append(position)
    return groups


def _classify_and_mask(
    selected: Sequence[PlayCard],
) -> tuple[str, set[int]]:
    nonstone = [
        (position, card)
        for position, card in enumerate(selected)
        if card.enhancement != "STONE"
    ]
    groups = _rank_groups(nonstone)
    group_sizes = sorted((len(group) for group in groups.values()), reverse=True)
    card_count = len(nonstone)

    is_flush = card_count == 5 and any(
        all(
            card.enhancement == "WILD" or card.suit == suit
            for _, card in nonstone
        )
        for suit in SUIT_CODES
    )
    is_straight = False
    straight_ranks = [
        RANK_STRENGTH[card.rank]
        for _, card in nonstone
        if card.rank in RANK_STRENGTH
    ]
    if card_count == 5 and len(groups) == 5 and len(straight_ranks) == 5:
        values = set(straight_ranks)
        is_straight = max(values) - min(values) == 4 or values == {14, 2, 3, 4, 5}

    has_five = bool(group_sizes) and group_sizes[0] == 5
    has_full_house = (
        len(group_sizes) >= 2 and group_sizes[0] == 3 and group_sizes[1] == 2
    )
    if is_flush and has_five:
        hand = "Flush Five"
    elif is_flush and has_full_house:
        hand = "Flush House"
    elif has_five:
        hand = "Five of a Kind"
    elif is_flush and is_straight:
        hand = "Straight Flush"
    elif group_sizes and group_sizes[0] >= 4:
        hand = "Four of a Kind"
    elif has_full_house:
        hand = "Full House"
    elif is_flush:
        hand = "Flush"
    elif is_straight:
        hand = "Straight"
    elif group_sizes and group_sizes[0] == 3:
        hand = "Three of a Kind"
    elif len(group_sizes) >= 2 and group_sizes[0] == 2 and group_sizes[1] == 2:
        hand = "Two Pair"
    elif group_sizes and group_sizes[0] == 2:
        hand = "Pair"
    else:
        hand = "High Card"

    scoring: set[int] = set()
    if hand in {
        "Straight",
        "Flush",
        "Straight Flush",
        "Full House",
        "Flush House",
        "Flush Five",
        "Five of a Kind",
    }:
        if hand == "Full House":
            scoring = {
                position
                for group in groups.values()
                if len(group) >= 2
                for position in group
            }
        else:
            scoring = {position for position, _ in nonstone}
    elif hand == "High Card":
        ranked = [
            (RANK_STRENGTH[rank], positions)
            for rank, positions in groups.items()
            if rank in RANK_STRENGTH
        ]
        if ranked:
            scoring = set(max(ranked, key=lambda pair: pair[0])[1])
    elif hand in {"Pair", "Two Pair"}:
        scoring = {
            position
            for group in groups.values()
            if len(group) == 2
            for position in group
        }
    elif hand == "Three of a Kind":
        scoring = {
            position
            for group in groups.values()
            if len(group) >= 3
            for position in group
        }
    elif hand == "Four of a Kind":
        scoring = {
            position
            for group in groups.values()
            if len(group) >= 4
            for position in group
        }

    # 石头牌始终参与计分（不参与上方的牌型/点数/花色判定）。
    scoring.update(
        position
        for position, card in enumerate(selected)
        if card.enhancement == "STONE"
    )
    return hand, scoring


def classify_hand(cards: Sequence[Any]) -> str:
    """返回所选牌的最佳牌型名（如 ``Pair``、``Flush Five``）。"""

    parsed = [
        card if isinstance(card, PlayCard) else parse_card(card, index)
        for index, card in enumerate(cards)
    ]
    return _classify_and_mask(parsed)[0]


def _apply_scoring_trigger(
    card: PlayCard, chips: float, mult: float
) -> tuple[float, float]:
    if card.debuff:
        return chips, mult
    if card.rank in RANK_CHIPS:
        chips += RANK_CHIPS[card.rank]
    if card.enhancement == "BONUS":
        chips += 30
    elif card.enhancement == "MULT":
        mult += 4
    elif card.enhancement == "GLASS":
        mult *= 2
    elif card.enhancement == "STONE":
        chips += 50
    if card.edition == "FOIL":
        chips += 50
    elif card.edition == "HOLO":
        mult += 10
    elif card.edition == "POLYCHROME":
        mult *= 1.5
    return chips, mult


def is_psychic_boss(boss_name: str | None) -> bool:
    return bool(boss_name and "psychic" in str(boss_name).strip().lower())


@dataclass(frozen=True)
class HandEvaluation:
    hand: str
    est: int
    clears: bool
    note: str | None = None
    glass_used: int = 0
    high_value_used: int = 0


@dataclass(frozen=True)
class BestPlay:
    indices: tuple[int, ...]
    hand: str
    est: int
    clears: bool
    note: str | None = None


@dataclass(frozen=True)
class _EvalContext:
    cards: tuple[PlayCard, ...]
    hand_levels: Mapping[str, int]
    joker_effects: tuple[tuple[str, float], ...]
    need: int | float | None
    boss_name: str | None


def _build_context(
    hand_cards: Sequence[Any],
    hand_levels: Mapping[str, int] | None,
    jokers: Sequence[Any],
    need: int | float | None,
    boss_name: str | None,
) -> _EvalContext:
    cards = tuple(parse_card(card, index) for index, card in enumerate(hand_cards))
    effects: list[tuple[str, float]] = []
    for joker in jokers:
        effects.extend(_joker_effects(joker))
    return _EvalContext(
        cards=cards,
        hand_levels=dict(hand_levels or {}),
        joker_effects=tuple(effects),
        need=need,
        boss_name=boss_name,
    )


def _evaluate_indexed(
    context: _EvalContext, indices: Sequence[int]
) -> HandEvaluation:
    selected = [context.cards[index] for index in indices]
    hand, scoring = _classify_and_mask(selected)

    glass_used = sum(
        1
        for card in selected
        if not card.debuff and card.enhancement == "GLASS"
    )
    high_value_used = sum(
        1
        for card in selected
        if not card.debuff
        and (
            card.enhancement in _HIGH_VALUE_ENHANCEMENTS
            or card.edition in _HIGH_VALUE_EDITIONS
            or card.seal == "RED"
        )
    )
    notes: list[str] = []
    psychic_zero = is_psychic_boss(context.boss_name) and len(indices) < 5
    if psychic_zero:
        notes.append(_PSYCHIC_NOTE)
    if glass_used:
        notes.append(_GLASS_NOTE)
    note = "；".join(notes) if notes else None
    if psychic_zero:
        return HandEvaluation(
            hand=hand,
            est=0,
            clears=False,
            note=note,
            glass_used=glass_used,
            high_value_used=high_value_used,
        )

    base_chips, base_mult, gain_chips, gain_mult = HAND_LEVEL_TABLE[hand]
    level = max(1, int(context.hand_levels.get(hand, 1) or 1))
    chips = float(base_chips + gain_chips * (level - 1))
    mult = float(base_mult + gain_mult * (level - 1))

    for position, card in enumerate(selected):
        if position not in scoring:
            continue
        triggers = 2 if card.seal == "RED" and not card.debuff else 1
        for _ in range(triggers):
            chips, mult = _apply_scoring_trigger(card, chips, mult)

    selected_set = set(indices)
    for position, card in enumerate(context.cards):
        if position in selected_set:
            continue
        if card.enhancement != "STEEL" or card.debuff:
            continue
        mult *= 1.5
        if card.seal == "RED":
            mult *= 1.5

    for kind, value in context.joker_effects:
        if kind == "chips":
            chips += value
        elif kind == "mult":
            mult += value
        elif kind == "xmult":
            mult *= value

    est = int(round(chips * mult))
    clears = context.need is not None and est >= context.need
    return HandEvaluation(
        hand=hand,
        est=est,
        clears=clears,
        note=note,
        glass_used=glass_used,
        high_value_used=high_value_used,
    )


def evaluate_hand(
    hand_cards: Sequence[Any],
    selected_indices: Sequence[int],
    *,
    hand_levels: Mapping[str, int] | None = None,
    jokers: Sequence[Any] = (),
    need: int | float | None = None,
    boss_name: str | None = None,
) -> HandEvaluation:
    """估分一个具体出牌组合；indices 是当前手牌中的 0-based 索引。"""

    indices = sorted(int(index) for index in selected_indices)
    if not 1 <= len(indices) <= 5:
        raise ValueError("selected_indices 必须包含 1–5 张手牌")
    if len(set(indices)) != len(indices):
        raise ValueError("selected_indices 不能包含重复索引")
    if any(index < 0 or index >= len(hand_cards) for index in indices):
        raise ValueError("selected_indices 越界")
    context = _build_context(
        hand_cards, hand_levels, jokers, need, boss_name
    )
    return _evaluate_indexed(context, indices)


def best_plays(
    hand_cards: Sequence[Any],
    *,
    hand_levels: Mapping[str, int] | None = None,
    jokers: Sequence[Any] = (),
    need: int | float | None = None,
    boss_name: str | None = None,
    limit: int = 4,
) -> list[BestPlay]:
    """枚举 1–5 张组合，去重并返回最有价值的前 limit 个候选。"""

    context = _build_context(hand_cards, hand_levels, jokers, need, boss_name)
    count = len(context.cards)
    if count == 0 or limit <= 0:
        return []

    best_by_hand: dict[str, tuple[HandEvaluation, tuple[int, ...]]] = {}
    for size in range(1, min(5, count) + 1):
        for indices in combinations(range(count), size):
            evaluation = _evaluate_indexed(context, indices)
            previous = best_by_hand.get(evaluation.hand)
            candidate_key = (
                evaluation.est,
                -evaluation.glass_used,
                -evaluation.high_value_used,
                -size,
                tuple(-index for index in indices),
            )
            if previous is None:
                best_by_hand[evaluation.hand] = (evaluation, indices)
                continue
            before_eval, before_indices = previous
            before_key = (
                before_eval.est,
                -before_eval.glass_used,
                -before_eval.high_value_used,
                -len(before_indices),
                tuple(-index for index in before_indices),
            )
            if candidate_key > before_key:
                best_by_hand[evaluation.hand] = (evaluation, indices)

    ranked: list[tuple[tuple[Any, ...], HandEvaluation, tuple[int, ...]]] = []
    for evaluation, indices in best_by_hand.values():
        if evaluation.clears:
            key: tuple[Any, ...] = (
                0,
                evaluation.glass_used,
                evaluation.high_value_used,
                -evaluation.est,
                len(indices),
                evaluation.hand,
                indices,
            )
        else:
            key = (
                1,
                -evaluation.est,
                evaluation.glass_used,
                len(indices),
                evaluation.hand,
                indices,
            )
        ranked.append((key, evaluation, indices))
    ranked.sort(key=lambda item: item[0])

    return [
        BestPlay(
            indices=indices,
            hand=evaluation.hand,
            est=evaluation.est,
            clears=evaluation.clears,
            note=evaluation.note,
        )
        for _, evaluation, indices in ranked[:limit]
    ]


def build_deck_summary(cards: Sequence[Any]) -> dict[str, Any] | None:
    """从 raw.cards.cards 提炼剩余牌堆摘要；没有明细则返回 None。"""

    if not cards:
        return None
    suits = {code: 0 for code in SUIT_CODES}
    wild = 0
    ranks: Counter[str] = Counter()
    special: Counter[str] = Counter()

    for index, value in enumerate(cards):
        card = parse_card(value, index)
        if card.enhancement:
            special[
                _ENHANCEMENT_SPECIAL_KEYS.get(
                    card.enhancement, card.enhancement.lower()
                )
            ] += 1
        if card.edition:
            special[
                _EDITION_SPECIAL_KEYS.get(card.edition, card.edition.lower())
            ] += 1
        if card.seal:
            special[
                _SEAL_SPECIAL_KEYS.get(card.seal, f"{card.seal.lower()}_seal")
            ] += 1

        if card.enhancement == "STONE":
            continue
        if card.enhancement == "WILD":
            wild += 1
        elif card.suit in suits:
            suits[card.suit] += 1
        if card.rank in RANK_STRENGTH:
            ranks[card.rank] += 1

    ordered_ranks = sorted(
        ranks.items(),
        key=lambda item: (-item[1], -RANK_STRENGTH[item[0]], item[0]),
    )[:3]
    summary: dict[str, Any] = {
        "suits": suits,
        "wild": wild,
        "faces": sum(ranks[rank] for rank in FACE_RANKS),
        "aces": ranks.get("A", 0),
        "top_ranks": {rank: count for rank, count in ordered_ranks},
    }
    if special:
        summary["special"] = dict(sorted(special.items()))
    return summary


__all__ = [
    "BestPlay",
    "FACE_RANKS",
    "HAND_LEVEL_TABLE",
    "HandEvaluation",
    "PlayCard",
    "RANK_CHIPS",
    "RANK_STRENGTH",
    "SUIT_CODES",
    "best_plays",
    "build_deck_summary",
    "classify_hand",
    "evaluate_hand",
    "is_psychic_boss",
    "normalize_edition",
    "normalize_enhancement",
    "normalize_rank",
    "normalize_seal",
    "normalize_suit",
    "parse_card",
]
