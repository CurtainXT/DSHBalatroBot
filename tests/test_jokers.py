"""joker_data 完整性，以及 StateView 的 rarity/alerts 回归测试。"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from joker_data import (
    JOKER_RARITIES,
    PLUS_MULT_JOKERS,
    POSITION_SENSITIVE_JOKERS,
    RARITY_BY_ID,
    XMULT_JOKERS,
)
from models import StateView

EXPECTED_RARITIES = {
    "j_joker": "Common",
    "j_smiley": "Common",
    "j_superposition": "Common",
    "j_red_card": "Common",
    "j_splash": "Common",
    "j_cavendish": "Common",
    "j_baseball": "Rare",
    "j_blueprint": "Rare",
    "j_baron": "Rare",
    "j_perkeo": "Legendary",
}


def _card(
    key: str,
    *,
    label: str | None = None,
    set_: str = "JOKER",
    edition: str | None = None,
    rank: str | None = None,
    suit: str | None = None,
) -> dict[str, Any]:
    value: dict[str, Any] = {"effect": ""}
    if rank is not None or suit is not None:
        value.update(rank=rank, suit=suit)
    data: dict[str, Any] = {
        "key": key,
        "set": set_,
        "label": key if label is None else label,
        "value": value,
        "cost": {"sell": 1, "buy": 2},
    }
    if edition is not None:
        data["modifier"] = {"edition": edition}
    return data


def _jokers(*cards: dict[str, Any]) -> dict[str, Any]:
    return {"count": len(cards), "limit": 5, "cards": list(cards)}


def _raw_state(**overrides: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "state": "SELECTING_HAND",
        "round_num": 1,
        "ante_num": 1,
        "money": 10,
        "deck": "RED",
        "stake": "WHITE",
        "round": {
            "hands_left": 4,
            "discards_left": 3,
            "chips": 0,
            "reroll_cost": 5,
        },
        "blinds": {
            "small": {
                "type": "SMALL_BLIND",
                "status": "CURRENT",
                "name": "Small Blind",
                "score": 300,
                "effect": "No special effect",
            },
            "big": {
                "type": "BIG_BLIND",
                "status": "UPCOMING",
                "name": "Big Blind",
                "score": 450,
                "effect": "No special effect",
            },
            "boss": {
                "type": "BOSS_BLIND",
                "status": "UPCOMING",
                "name": "The Hook",
                "effect": "Discards 2 random cards per hand played",
                "score": 600,
            },
        },
        "jokers": {"count": 0, "limit": 5, "cards": []},
        "consumables": {"count": 0, "limit": 2, "cards": []},
        "hand": {"count": 0, "limit": 8, "highlighted_limit": 5, "cards": []},
    }
    state.update(overrides)
    return state


def _view(**overrides: Any) -> StateView:
    return StateView.from_raw(_raw_state(**overrides))


def _blinds(
    *,
    small: str = "CURRENT",
    big: str = "UPCOMING",
    boss: str = "UPCOMING",
) -> dict[str, Any]:
    return {
        "small": {
            "type": "SMALL_BLIND",
            "status": small,
            "name": "Small Blind",
            "score": 300,
            "effect": "No special effect",
        },
        "big": {
            "type": "BIG_BLIND",
            "status": big,
            "name": "Big Blind",
            "score": 450,
            "effect": "No special effect",
        },
        "boss": {
            "type": "BOSS_BLIND",
            "status": boss,
            "name": "The Hook",
            "effect": "Discards 2 random cards per hand played",
            "score": 600,
        },
    }


def test_joker_rarities_cover_all_150_entries_with_expected_distribution() -> None:
    assert len(JOKER_RARITIES) == 150
    counts = {rarity: 0 for rarity in RARITY_BY_ID.values()}
    for key, rarity in JOKER_RARITIES.items():
        assert key.startswith("j_")
        assert rarity in counts
        counts[rarity] += 1

    assert counts == {
        "Common": 61,
        "Uncommon": 64,
        "Rare": 20,
        "Legendary": 5,
    }
    canonical = json.dumps(
        JOKER_RARITIES, sort_keys=True, separators=(",", ":")
    ).encode()
    assert (
        hashlib.sha256(canonical).hexdigest()
        == "03e8ddfdcc76235931fdbfcaf8729d9e4274e6ac2bfdf05d97aea68bf2a6b47f"
    )


@pytest.mark.parametrize(("key", "expected"), sorted(EXPECTED_RARITIES.items()))
def test_key_joker_rarities(key: str, expected: str) -> None:
    assert JOKER_RARITIES[key] == expected


def test_joker_classification_sets_are_valid_and_disjoint() -> None:
    keys = set(JOKER_RARITIES)
    assert XMULT_JOKERS <= keys
    assert PLUS_MULT_JOKERS <= keys
    assert POSITION_SENSITIVE_JOKERS == {
        "j_blueprint",
        "j_brainstorm",
        "j_ceremonial",
    }
    assert not (XMULT_JOKERS & PLUS_MULT_JOKERS)
    assert {"j_baron", "j_steel_joker", "j_blackboard", "j_baseball"} <= (
        XMULT_JOKERS
    )
    assert {"j_joker", "j_abstract", "j_red_card", "j_ceremonial"} <= (
        PLUS_MULT_JOKERS
    )


def test_state_view_exposes_rarity_only_for_jokers() -> None:
    raw = _raw_state(
        state="SHOP",
        jokers=_jokers(
            _card("j_joker", label="Joker"),
            _card("j_baron", label="Baron"),
            _card("j_perkeo", label="Perkeo"),
        ),
        consumables={
            "limit": 2,
            "cards": [_card("c_magician", set_="TAROT", label="The Magician")],
        },
        hand={
            "cards": [
                _card(
                    "S_A",
                    set_="DEFAULT",
                    label="Ace of Spades",
                    rank="Ace",
                    suit="Spades",
                )
            ]
        },
        shop={
            "cards": [
                _card("j_baseball", label="Baseball Card"),
                _card(
                    "H_K",
                    set_="DEFAULT",
                    label="King of Hearts",
                    rank="King",
                    suit="Hearts",
                ),
            ]
        },
        pack={"cards": [_card("j_constellation", label="Constellation")]},
    )
    view = StateView.from_raw(raw)

    assert [joker.rarity for joker in view.jokers] == [
        "Common",
        "Rare",
        "Legendary",
    ]
    assert view.consumables[0].rarity is None
    assert view.hand[0].rarity is None
    assert view.shop[0].rarity == "Rare"
    assert view.shop[1].rarity is None
    assert view.pack[0].rarity == "Uncommon"

    dumped = view.to_dict()
    assert [joker["rarity"] for joker in dumped["jokers"]] == [
        "Common",
        "Rare",
        "Legendary",
    ]
    assert "rarity" not in dumped["consumables"][0]
    assert "rarity" not in dumped["hand"][0]
    assert dumped["shop"][0]["rarity"] == "Rare"
    assert "rarity" not in dumped["shop"][1]
    assert dumped["pack"][0]["rarity"] == "Uncommon"


def test_no_alerts_is_none_and_omitted_from_serialization() -> None:
    view = _view()

    assert view.alerts is None
    assert "alerts" not in view.to_dict()


@pytest.mark.parametrize(
    "state_name", ["SELECTING_HAND", "SHOP", "SMODS_BOOSTER_OPENED"]
)
def test_alerts_warn_when_xmult_is_left_of_additive_mult(state_name: str) -> None:
    view = _view(
        state=state_name,
        jokers=_jokers(_card("j_baron"), _card("j_joker")),
    )

    assert view.alerts is not None
    assert any(
        "+Mult" in alert and "×Mult" in alert for alert in view.alerts
    )


def test_alerts_do_not_warn_when_additive_mult_is_left_of_xmult() -> None:
    view = _view(jokers=_jokers(_card("j_joker"), _card("j_baron")))

    assert view.alerts is None


@pytest.mark.parametrize("edition", ["POLYCHROME", "polychrome"])
def test_alerts_treat_polychrome_joker_as_xmult_for_ordering(edition: str) -> None:
    view = _view(
        jokers=_jokers(
            _card("j_smiley", edition=edition),
            _card("j_joker"),
        )
    )

    assert view.alerts is not None
    assert any("×Mult" in alert for alert in view.alerts)

    right_side = _view(
        jokers=_jokers(
            _card("j_joker"),
            _card("j_smiley", edition=edition),
        )
    )
    assert right_side.alerts is None


@pytest.mark.parametrize(
    ("state_name", "cards"),
    [
        ("BLIND_SELECT", [_card("j_baron"), _card("j_joker")]),
        ("ROUND_EVAL", [_card("j_baron"), _card("j_joker")]),
        ("SELECTING_HAND", [_card("j_blueprint")]),
        ("SELECTING_HAND", [_card("j_ceremonial")]),
    ],
)
def test_position_alerts_need_active_state_and_at_least_two_jokers(
    state_name: str, cards: list[dict[str, Any]]
) -> None:
    view = _view(state=state_name, jokers=_jokers(*cards))

    assert view.alerts is None


def test_alerts_warn_when_blueprint_is_rightmost() -> None:
    rightmost = _view(
        jokers=_jokers(_card("j_joker"), _card("j_blueprint"))
    )
    assert rightmost.alerts is not None
    assert len(rightmost.alerts) == 1
    assert "j_blueprint" in rightmost.alerts[0]

    not_rightmost = _view(
        jokers=_jokers(_card("j_blueprint"), _card("j_joker"))
    )
    assert not_rightmost.alerts is None


def test_alerts_warn_when_ceremonial_has_a_joker_to_its_right() -> None:
    dangerous = _view(
        jokers=_jokers(_card("j_ceremonial"), _card("j_joker"))
    )
    assert dangerous.alerts is not None
    assert any("j_ceremonial" in alert for alert in dangerous.alerts)

    safe = _view(
        jokers=_jokers(_card("j_joker"), _card("j_ceremonial"))
    )
    assert safe.alerts is None

    both = _view(
        jokers=_jokers(
            _card("j_baron"), _card("j_ceremonial"), _card("j_joker")
        )
    )
    assert both.alerts is not None
    assert len(both.alerts) == 2
    assert any("×Mult" in alert for alert in both.alerts)
    assert any("j_ceremonial" in alert for alert in both.alerts)


def test_alerts_report_uncommon_count_when_baseball_is_held_or_in_shop() -> None:
    held = _view(
        jokers=_jokers(
            _card("j_baseball"),
            _card("j_constellation"),
            _card("j_superposition"),
            _card("j_joker"),
        )
    )
    assert held.alerts is not None
    assert any("当前罕见小丑: 1 张" in alert for alert in held.alerts)

    in_shop = _view(
        state="SHOP",
        jokers=_jokers(_card("j_constellation"), _card("j_steel_joker")),
        shop={"cards": [_card("j_baseball", label="Baseball Card")]},
    )
    assert in_shop.alerts is not None
    assert any("当前罕见小丑: 2 张" in alert for alert in in_shop.alerts)

    without_baseball = _view(
        jokers=_jokers(_card("j_baron"), _card("j_joker"))
    )
    assert without_baseball.alerts is not None
    assert not any("当前罕见小丑" in alert for alert in without_baseball.alerts)


def test_alerts_include_boss_name_and_effect_when_boss_is_approaching() -> None:
    selecting_boss = _view(
        state="SELECTING_HAND",
        blinds=_blinds(small="DEFEATED", big="DEFEATED", boss="CURRENT"),
    )
    assert selecting_boss.current_blind == "boss"
    assert selecting_boss.alerts is not None
    assert len(selecting_boss.alerts) == 1
    assert "The Hook" in selecting_boss.alerts[0]
    assert selecting_boss.alerts[0].startswith("Boss 限制: The Hook")
    assert "随机弃掉 2 张手牌" in selecting_boss.alerts[0]

    choosing_boss = _view(
        state="BLIND_SELECT",
        blinds=_blinds(small="SKIPPED", big="UPCOMING", boss="SELECT"),
    )
    assert choosing_boss.current_blind == "boss"
    assert choosing_boss.alerts is not None
    assert any(
        "The Hook" in alert and "Discards 2 random" in alert
        for alert in choosing_boss.alerts
    )

    round_eval = _view(
        state="ROUND_EVAL",
        blinds=_blinds(small="DEFEATED", big="DEFEATED", boss="DEFEATED"),
    )
    assert round_eval.current_blind == "boss"
    assert round_eval.alerts is None

    choosing_small = _view(
        state="BLIND_SELECT",
        blinds=_blinds(small="SELECT", big="UPCOMING", boss="UPCOMING"),
    )
    assert choosing_small.alerts is None


@pytest.mark.parametrize(
    ("state_name", "money", "expected"),
    [
        ("SHOP", 45, None),
        ("SHOP", 46, "$46"),
        ("SELECTING_HAND", 100, None),
        ("BLIND_SELECT", 100, None),
    ],
)
def test_alerts_money_reminder_is_only_for_rich_shop_states(
    state_name: str, money: int, expected: str | None
) -> None:
    view = _view(state=state_name, money=money)

    if expected is None:
        assert view.alerts is None
    else:
        assert view.alerts is not None
        assert len(view.alerts) == 1
        assert "资金充裕" in view.alerts[0]
        assert expected in view.alerts[0]


def test_alerts_combine_in_stable_order_and_are_serialized() -> None:
    view = _view(
        state="SHOP",
        money=50,
        jokers=_jokers(
            _card("j_baron"),
            _card("j_joker"),
            _card("j_baseball"),
            _card("j_blueprint"),
        ),
    )

    assert view.alerts is not None
    assert len(view.alerts) == 4
    assert "×Mult" in view.alerts[0]
    assert "j_blueprint" in view.alerts[1]
    assert "当前罕见小丑: 0 张" in view.alerts[2]
    assert "资金充裕" in view.alerts[3]
    assert all("\n" not in alert and alert for alert in view.alerts)
    assert view.to_dict()["alerts"] == view.alerts
