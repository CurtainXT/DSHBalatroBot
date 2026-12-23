"""无需游戏即可联调的 BalatroBot MockRPC 实现。

这是一个确定性的内存小状态机，覆盖常用的完整流程：

    SELECTING_HAND --play/use--> ROUND_EVAL --cash_out--> SHOP
    SHOP --next_round--> BLIND_SELECT --select--> SELECTING_HAND
    SHOP --buy pack--> SMODS_BOOSTER_OPENED --pack/use target--> SHOP

同时支持 discard / rearrange / sell / reroll / skip 等操作。初始阶段是
``SELECTING_HAND``，手牌与小丑牌刻意包含增强、版本、蜡封、动态效果数值，
初始消耗牌中既有需要 ``card_indices`` 的 The Magician，也有不需要目标牌的
The Hermit；商店中同时有普通卡、优惠券与可开包的卡包。
另外实现 ``menu`` 与 ``start``：可将任意阶段切回主菜单，并在 MENU 按
``start.lua`` 的枚举参数开始一局全新的 mock 对局。
"""

from __future__ import annotations

import asyncio
import copy
import random
from collections import Counter
from typing import Any, Mapping

from balatro_rpc import _ERROR_HINTS, RPCServerError


SUITS = ("H", "D", "C", "S")
RANKS = ("2", "3", "4", "5", "6", "7", "8", "9", "T", "J", "Q", "K", "A")
SUIT_NAMES = {"H": "Hearts", "D": "Diamonds", "C": "Clubs", "S": "Spades"}
RANK_NAMES = {
    "2": "2",
    "3": "3",
    "4": "4",
    "5": "5",
    "6": "6",
    "7": "7",
    "8": "8",
    "9": "9",
    "T": "10",
    "J": "Jack",
    "Q": "Queen",
    "K": "King",
    "A": "Ace",
}
RANK_CHIP_VALUES = {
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

RPC_CODES = {
    "INTERNAL_ERROR": -32000,
    "BAD_REQUEST": -32001,
    "INVALID_STATE": -32002,
    "NOT_ALLOWED": -32003,
    "METHOD_NOT_FOUND": -32601,
}

_HAND_ORDER = (
    "High Card",
    "Pair",
    "Two Pair",
    "Three of a Kind",
    "Straight",
    "Flush",
    "Full House",
    "Four of a Kind",
    "Straight Flush",
)

_HAND_BASE: dict[str, tuple[int, float]] = {
    "High Card": (5, 1),
    "Pair": (10, 2),
    "Two Pair": (20, 2),
    "Three of a Kind": (30, 3),
    "Straight": (30, 4),
    "Flush": (35, 4),
    "Full House": (40, 4),
    "Four of a Kind": (60, 7),
    "Straight Flush": (100, 8),
}

# 消耗牌所需目标手牌数量（含端点）；不在表内的 c_hermit 不需要目标。
_TARGET_RULES: dict[str, tuple[int, int]] = {
    "c_magician": (1, 2),
    "c_strength": (1, 2),
    "c_aura": (1, 1),
    "c_deja_vu": (1, 1),
    "c_trance": (1, 1),
}

_CONSUMABLE_SPECS: dict[str, tuple[str, str, str, int, int]] = {
    # key: (label, set, effect, owned_sell, shop_buy)
    "c_magician": (
        "The Magician",
        "TAROT",
        "Enhances up to 2 selected cards to Lucky Cards",
        1,
        3,
    ),
    "c_hermit": (
        "The Hermit",
        "TAROT",
        "Doubles your money (adds max $20)",
        2,
        3,
    ),
    "c_strength": (
        "Strength",
        "TAROT",
        "Increases rank of up to 2 selected cards by 1",
        1,
        3,
    ),
    "c_aura": (
        "Aura",
        "SPECTRAL",
        "Add a Polychrome Edition to 1 selected card",
        1,
        4,
    ),
    "c_deja_vu": (
        "Deja Vu",
        "SPECTRAL",
        "Add a Red Seal to 1 selected card",
        1,
        4,
    ),
    "c_trance": (
        "Trance",
        "SPECTRAL",
        "Add a Blue Seal to 1 selected card",
        1,
        4,
    ),
}

_JOKER_SPECS: dict[str, tuple[str, str, int, int]] = {
    # key: (label, effect, owned_sell, shop_buy)
    "j_joker": ("Joker", "+4 Mult", 2, 4),
    "j_blue_joker": ("Blue Joker", "+0 Chips", 3, 5),
    "j_abstract": (
        "Abstract Joker",
        "+3 Mult for each Joker card",
        2,
        5,
    ),
    "j_scholar": (
        "Scholar",
        "Played Ace cards give +20 Chips and +4 Mult when scored",
        2,
        5,
    ),
}

_PACK_SPECS: dict[str, tuple[str, str, int]] = {
    "p_arcana": ("Arcana Pack", "Choose 1 of 3 Tarot cards", 4),
    "p_spectral": ("Spectral Pack", "Choose 1 of 3 Spectral cards", 4),
}

_PACK_CONTENTS: dict[str, tuple[str, ...]] = {
    "p_arcana": ("c_magician", "c_strength", "c_hermit"),
    "p_spectral": ("c_aura", "c_deja_vu", "c_trance"),
}

START_DECK_ENUMS = (
    "RED",
    "BLUE",
    "YELLOW",
    "GREEN",
    "BLACK",
    "MAGIC",
    "NEBULA",
    "GHOST",
    "ABANDONED",
    "CHECKERED",
    "ZODIAC",
    "PAINTED",
    "ANAGLYPH",
    "PLASMA",
    "ERRATIC",
)
START_STAKE_ENUMS = (
    "WHITE",
    "RED",
    "GREEN",
    "BLACK",
    "BLUE",
    "PURPLE",
    "ORANGE",
    "GOLD",
)


class MockRPC:
    """与 BalatroRPC 接口兼容的确定性内存后端。"""

    def __init__(self, seed: int | None = 0) -> None:
        self.seed = seed
        self._lock = asyncio.Lock()
        self._reset_state(
            phase="SELECTING_HAND",
            round_num=1,
            money=20,
            deck_name="RED",
            stake="WHITE",
            seed_label="MOCK-001",
            demo_loadout=True,
        )

    def _reset_state(
        self,
        *,
        phase: str,
        round_num: int,
        money: int,
        deck_name: str,
        stake: str,
        seed_label: str,
        demo_loadout: bool,
    ) -> None:
        """重置为一局全新的内存状态；``menu``/``start`` 与初始化共用。"""

        self._rng = random.Random(self.seed)
        self._next_id = 1

        self.phase = phase
        self.round_num = round_num
        self.ante_num = 1
        self.money = money
        self.deck_name = deck_name
        self.stake = stake
        self.seed_label = seed_label
        self.won = False
        self.used_vouchers: dict[str, str] = {}

        self.hands = {}
        for name in _HAND_ORDER:
            chips, mult = _HAND_BASE[name]
            self.hands[name] = {
                "order": _HAND_ORDER.index(name) + 1,
                "level": 1,
                "chips": chips,
                "mult": int(mult),
                "played": 0,
                "played_this_round": 0,
                "example": [],
            }
        # 让 StateView.hand_levels 初始就有非默认等级可验证。
        self.hands["Pair"].update(level=2, chips=25, mult=3)

        self._all_cards = self._build_deck()
        self._draw_pile: list[dict[str, Any]] = []
        self._discard_pile: list[dict[str, Any]] = []
        self.hand: list[dict[str, Any]] = []
        self.jokers: list[dict[str, Any]] = []
        self.consumables: list[dict[str, Any]] = []
        self._shop_cards: list[dict[str, Any]] = []
        self._vouchers: list[dict[str, Any]] = []
        self._packs: list[dict[str, Any]] = []
        self.pack_cards: list[dict[str, Any]] = []
        self.pack_kind: str | None = None
        self._pack_choices_left = 0

        self.hands_left = 4 if phase == "SELECTING_HAND" else 0
        self.hands_played = 0
        self.discards_left = 3 if phase == "SELECTING_HAND" else 0
        self.discards_used = 0
        self.reroll_cost = 5
        self.chips = 0

        self.blinds = self._make_blinds(self.ante_num)
        if phase == "SELECTING_HAND":
            self.blinds["small"]["status"] = "CURRENT"

        if demo_loadout:
            self.jokers = [
                self._new_joker("j_joker"),
                self._new_joker("j_blue_joker"),
            ]
            self.consumables = [
                self._new_consumable("c_magician"),
                self._new_consumable("c_hermit"),
            ]
            self._new_shop()
        if phase == "SELECTING_HAND":
            self._reset_round_deck()

    def _enter_menu(self) -> None:
        """切回主菜单对应的空白状态；保留当前 deck/stake 选择便于查看。"""

        self._reset_state(
            phase="MENU",
            round_num=0,
            money=0,
            deck_name=self.deck_name,
            stake=self.stake,
            seed_label="MOCK-MENU",
            demo_loadout=False,
        )

    # ------------------------------------------------------------------
    # 构造卡牌与初始场景
    # ------------------------------------------------------------------

    def _make_card(
        self,
        key: str,
        set_name: str,
        label: str,
        *,
        suit: str | None = None,
        rank: str | None = None,
        effect: str = "",
        sell: int = 0,
        buy: int = 0,
        enhancement: str | None = None,
        edition: str | None = None,
        seal: str | None = None,
        eternal: bool = False,
        perishable: int | None = None,
        rental: bool = False,
        debuff: bool = False,
    ) -> dict[str, Any]:
        card = {
            "id": self._next_id,
            "key": key,
            "set": set_name,
            "label": label,
            "value": {"suit": suit, "rank": rank, "effect": effect},
            "modifier": {
                "seal": seal,
                "edition": edition,
                "enhancement": enhancement,
                "eternal": eternal,
                "perishable": perishable,
                "rental": rental,
            },
            "state": {"debuff": debuff, "hidden": False, "highlight": False},
            "cost": {"sell": sell, "buy": buy},
        }
        self._next_id += 1
        return card

    def _new_playing_card(self, suit: str, rank: str) -> dict[str, Any]:
        return self._make_card(
            f"{suit}_{rank}",
            "DEFAULT",
            f"{RANK_NAMES[rank]} of {SUIT_NAMES[suit]}",
            suit=suit,
            rank=rank,
            sell=1,
            buy=0,
        )

    def _build_deck(self) -> list[dict[str, Any]]:
        deck: list[dict[str, Any]] = []
        for suit in SUITS:
            for rank in RANKS:
                deck.append(self._new_playing_card(suit, rank))
        by_key = {card["key"]: card for card in deck}

        # 初始 8 张手牌：前 5 张是同花顺，同时展示增强/版本/蜡封各字段。
        by_key["S_A"]["modifier"].update(
            enhancement="BONUS", edition="POLYCHROME", seal="RED"
        )
        by_key["S_K"]["modifier"].update(enhancement="MULT", edition="HOLO")
        by_key["S_Q"]["modifier"]["enhancement"] = "GLASS"
        by_key["S_J"]["modifier"]["seal"] = "GOLD"
        by_key["S_T"]["modifier"]["seal"] = "BLUE"
        for key in ("S_A", "S_K", "S_Q"):
            by_key[key]["set"] = "ENHANCED"

        front_keys = ["S_A", "S_K", "S_Q", "S_J", "S_T", "H_2", "D_3", "C_4"]
        front = [by_key[key] for key in front_keys]
        rest = [card for card in deck if card["key"] not in set(front_keys)]
        self._rng.shuffle(rest)
        return front + rest

    def _new_joker(self, key: str, *, in_shop: bool = False) -> dict[str, Any]:
        label, effect, owned_sell, shop_buy = _JOKER_SPECS[key]
        return self._make_card(
            key,
            "JOKER",
            label,
            effect=effect,
            sell=(max(1, shop_buy // 2) if in_shop else owned_sell),
            buy=shop_buy if in_shop else 0,
        )

    def _new_consumable(
        self, key: str, *, in_shop: bool = False
    ) -> dict[str, Any]:
        label, set_name, effect, owned_sell, shop_buy = _CONSUMABLE_SPECS[key]
        return self._make_card(
            key,
            set_name,
            label,
            effect=effect,
            sell=(max(1, shop_buy // 2) if in_shop else owned_sell),
            buy=shop_buy if in_shop else 0,
        )

    def _new_voucher(self) -> dict[str, Any]:
        return self._make_card(
            "v_overstock",
            "VOUCHER",
            "Overstock",
            effect="+1 card slot in shop",
            sell=0,
            buy=10,
        )

    def _new_pack(self, key: str) -> dict[str, Any]:
        label, effect, price = _PACK_SPECS[key]
        return self._make_card(key, "BOOSTER", label, effect=effect, sell=0, buy=price)

    def _new_shop(self) -> None:
        """重新生成整个商店（进入商店/现金结算时）。"""
        self._shop_cards = [
            self._new_joker("j_abstract", in_shop=True),
            self._new_joker("j_scholar", in_shop=True),
            self._new_consumable("c_strength", in_shop=True),
        ]
        self._vouchers = [self._new_voucher()]
        self._packs = [self._new_pack("p_arcana"), self._new_pack("p_spectral")]
        self.reroll_cost = 5

    def _make_blinds(self, ante: int) -> dict[str, dict[str, Any]]:
        factor = 2 ** max(0, ante - 1)
        return {
            "small": {
                "type": "SMALL",
                "status": "SELECT",
                "name": "Small Blind",
                "effect": "No special effect",
                "score": 300 * factor,
                "tag_name": "Uncommon Tag",
                "tag_effect": "Shop has a free Uncommon Joker",
            },
            "big": {
                "type": "BIG",
                "status": "UPCOMING",
                "name": "Big Blind",
                "effect": "No special effect",
                "score": 450 * factor,
                "tag_name": "Charm Tag",
                "tag_effect": "Shop has a free Mega Arcana Pack",
            },
            "boss": {
                "type": "BOSS",
                "status": "UPCOMING",
                "name": "The Hook",
                "effect": "Discards 2 random cards per hand played",
                "score": 600 * factor,
                "tag_name": "",
                "tag_effect": "",
            },
        }

    # ------------------------------------------------------------------
    # 状态快照
    # ------------------------------------------------------------------

    def _raw_card(self, card: dict[str, Any]) -> dict[str, Any]:
        raw = copy.deepcopy(card)
        key = raw.get("key")
        if key == "j_blue_joker":
            raw["value"]["effect"] = f"+{2 * len(self._draw_pile)} Chips"
        elif key == "j_abstract":
            bonus = 3 * len(self.jokers)
            raw["value"]["effect"] = (
                f"+3 Mult for each Joker card (+{bonus} Mult)"
            )
        return raw

    def _area(
        self,
        cards: list[dict[str, Any]],
        limit: int,
        *,
        highlighted_limit: int | None = None,
    ) -> dict[str, Any]:
        area: dict[str, Any] = {
            "count": len(cards),
            "limit": limit,
            "cards": [self._raw_card(card) for card in cards],
        }
        if highlighted_limit is not None:
            area["highlighted_limit"] = highlighted_limit
        return area

    def _snapshot(self) -> dict[str, Any]:
        snapshot: dict[str, Any] = {
            "state": self.phase,
            "round_num": self.round_num,
            "ante_num": self.ante_num,
            "money": self.money,
            "deck": self.deck_name,
            "stake": self.stake,
            "seed": self.seed_label,
            "won": self.won,
            "used_vouchers": dict(self.used_vouchers),
            "hands": copy.deepcopy(self.hands),
            "round": {
                "hands_left": self.hands_left,
                "hands_played": self.hands_played,
                "discards_left": self.discards_left,
                "discards_used": self.discards_used,
                "reroll_cost": self.reroll_cost,
                "chips": self.chips,
            },
            "blinds": copy.deepcopy(self.blinds),
            "jokers": self._area(self.jokers, 5),
            "consumables": self._area(self.consumables, 2),
            "cards": self._area(self._draw_pile, 0),
        }
        if self.phase in {"SELECTING_HAND", "SMODS_BOOSTER_OPENED"} and self.hand:
            snapshot["hand"] = self._area(self.hand, 8, highlighted_limit=5)
        if self.phase == "SHOP":
            snapshot["shop"] = self._area(self._shop_cards, 2)
            snapshot["vouchers"] = self._area(self._vouchers, 1)
            snapshot["packs"] = self._area(self._packs, 2)
        if self.phase == "SMODS_BOOSTER_OPENED":
            snapshot["pack"] = self._area(self.pack_cards, 0)
        return snapshot

    # ------------------------------------------------------------------
    # 牌堆与手牌辅助
    # ------------------------------------------------------------------

    def _reset_round_deck(self) -> None:
        """从固定牌表重置牌堆并摸到 8 张手牌。

        _all_cards 的前 8 张始终是展示用牌组，剩余牌在初始化时仅洗一次，
        所以同一 MockRPC 实例每次新回合看到的手牌顺序相同、可复现。
        """
        self._draw_pile = list(self._all_cards)
        self._discard_pile = []
        self.hand = []
        self._draw_to_hand(8)

    def _draw_to_hand(self, target_size: int = 8) -> None:
        while len(self.hand) < target_size and self._draw_pile:
            self.hand.append(self._draw_pile.pop(0))

    def _clear_hand_to_discard(self) -> None:
        self._discard_pile.extend(self.hand)
        self.hand = []

    def _take_from_hand(self, indices: list[int]) -> list[dict[str, Any]]:
        selected = [self.hand[index] for index in sorted(indices)]
        for index in sorted(indices, reverse=True):
            del self.hand[index]
        return selected

    # ------------------------------------------------------------------
    # 错误与校验辅助
    # ------------------------------------------------------------------

    def _fail(self, method: str, code_name: str, message: str) -> None:
        raise RPCServerError(
            f"BalatroBot 拒绝了 {method}: {message}",
            code=code_name,
            rpc_code=RPC_CODES.get(code_name),
            data={"name": code_name},
            hint=_ERROR_HINTS.get(code_name),
        )

    def _require_state(self, method: str, allowed: set[str]) -> None:
        if self.phase not in allowed:
            allowed_text = " / ".join(sorted(allowed))
            self._fail(
                method,
                "INVALID_STATE",
                f"当前状态是 {self.phase}，只允许在 {allowed_text} 使用",
            )

    @staticmethod
    def _is_int(value: Any) -> bool:
        return isinstance(value, int) and not isinstance(value, bool)

    def _only_keys(
        self, method: str, params: Mapping[str, Any], allowed: set[str]
    ) -> None:
        extra = set(params) - allowed
        if extra:
            self._fail(
                method,
                "BAD_REQUEST",
                "不支持的参数: " + ", ".join(sorted(map(str, extra))),
            )

    def _no_params(self, method: str, params: Mapping[str, Any]) -> None:
        if params:
            self._only_keys(method, params, set())

    def _index(
        self, method: str, value: Any, length: int, name: str
    ) -> int:
        if not self._is_int(value) or not (0 <= value < length):
            self._fail(
                method,
                "BAD_REQUEST",
                f"{name} 必须是 0..{length - 1} 的整数索引（当前共 {length} 项），收到 {value!r}",
            )
        return int(value)

    def _indices(
        self,
        method: str,
        value: Any,
        length: int,
        name: str,
        *,
        allow_empty: bool = False,
    ) -> list[int]:
        if not isinstance(value, list):
            self._fail(method, "BAD_REQUEST", f"{name} 必须是整数索引数组")
        if not value and not allow_empty:
            self._fail(method, "BAD_REQUEST", f"{name} 不能为空")
        result: list[int] = []
        for item in value:
            if not self._is_int(item) or not (0 <= item < length):
                self._fail(
                    method,
                    "BAD_REQUEST",
                    f"{name} 中的 {item!r} 不是有效的 0-based 索引（当前共 {length} 项）",
                )
            result.append(int(item))
        if len(set(result)) != len(result):
            self._fail(method, "BAD_REQUEST", f"{name} 不能包含重复索引")
        return result

    def _hand_selection(
        self, method: str, value: Any, max_count: int = 5
    ) -> list[int]:
        if not isinstance(value, list):
            self._fail(method, "BAD_REQUEST", "cards 必须是 0-based 手牌索引数组")
        if not value:
            self._fail(method, "BAD_REQUEST", "cards 至少选择 1 张手牌")
        if len(value) > max_count:
            self._fail(
                method, "BAD_REQUEST", f"cards 最多选择 {max_count} 张，收到 {len(value)} 张"
            )
        return self._indices(method, value, len(self.hand), "cards")

    def _validate_targets(
        self, method: str, key: str, raw_targets: Any
    ) -> list[int]:
        rule = _TARGET_RULES.get(key)
        if rule is None:
            if raw_targets not in (None, []):
                self._fail(method, "BAD_REQUEST", f"{key} 不需要目标手牌")
            return []
        if raw_targets is None:
            self._fail(
                method, "BAD_REQUEST", f"{key} 需要 {rule[0]}..{rule[1]} 张目标手牌"
            )
        targets = self._indices(
            method, raw_targets, len(self.hand), "cards/targets", allow_empty=False
        )
        minimum, maximum = rule
        if not minimum <= len(targets) <= maximum:
            if minimum == maximum:
                need = f"{minimum} 张"
            else:
                need = f"{minimum}..{maximum} 张"
            self._fail(
                method,
                "BAD_REQUEST",
                f"{key} 需要 {need}目标手牌，实际给了 {len(targets)} 张",
            )
        return targets

    # ------------------------------------------------------------------
    # 消耗牌 / 卡包效果
    # ------------------------------------------------------------------

    def _apply_consumable_effect(
        self, method: str, key: str, targets: list[int]
    ) -> None:
        if key == "c_magician":
            for index in targets:
                card = self.hand[index]
                card["modifier"]["enhancement"] = "LUCKY"
                card["set"] = "ENHANCED"
            return
        if key == "c_strength":
            for index in targets:
                card = self.hand[index]
                suit = card["value"].get("suit")
                rank = card["value"].get("rank")
                if suit not in SUIT_NAMES or rank not in RANK_NAMES:
                    self._fail(method, "BAD_REQUEST", "Strength 的目标牌没有可提升的点数")
                next_rank = RANKS[(RANKS.index(rank) + 1) % len(RANKS)]
                card["value"]["rank"] = next_rank
                card["key"] = f"{suit}_{next_rank}"
                card["label"] = f"{RANK_NAMES[next_rank]} of {SUIT_NAMES[suit]}"
            return
        if key == "c_hermit":
            self.money += min(self.money, 20)
            return
        if key == "c_aura":
            for index in targets:
                self.hand[index]["modifier"]["edition"] = "POLYCHROME"
            return
        if key == "c_deja_vu":
            for index in targets:
                self.hand[index]["modifier"]["seal"] = "RED"
            return
        if key == "c_trance":
            for index in targets:
                self.hand[index]["modifier"]["seal"] = "BLUE"
            return
        self._fail(method, "BAD_REQUEST", f"MockRPC 未实现消耗牌 {key} 的效果")

    def _open_pack(self, pack: dict[str, Any]) -> None:
        kind = pack["key"]
        self.pack_kind = kind
        self.pack_cards = [
            self._new_consumable(key)
            for key in _PACK_CONTENTS.get(kind, ())
        ]
        self._pack_choices_left = 2 if "mega" in kind else 1
        self.phase = "SMODS_BOOSTER_OPENED"
        # 开包时展示 5 张手牌供塔罗/幻灵牌选目标（与游戏里开包时的选牌区对应）。
        self._discard_pile.extend(self.hand)
        self.hand = []
        self._draw_to_hand(5)

    def _close_pack(self) -> None:
        self._discard_pile.extend(self.hand)
        self.hand = []
        self.pack_cards = []
        self.pack_kind = None
        self._pack_choices_left = 0
        self.phase = "SHOP"

    # ------------------------------------------------------------------
    # 计分辅助
    # ------------------------------------------------------------------

    def _classify_hand(
        self, selected: list[dict[str, Any]]
    ) -> tuple[str, int, float]:
        ranks = [card["value"].get("rank") for card in selected]
        suits = [card["value"].get("suit") for card in selected]
        counts = Counter(rank for rank in ranks if rank in RANK_NAMES)
        values = sorted(counts.values(), reverse=True)
        is_flush = len(selected) == 5 and len(set(suits)) == 1 and suits[0] in SUIT_NAMES
        is_straight = False
        if len(selected) == 5 and len(counts) == 5:
            indices = sorted(RANKS.index(rank) for rank in counts)
            is_straight = indices[-1] - indices[0] == 4
            if not is_straight and set(counts) == {"2", "3", "4", "5", "A"}:
                is_straight = True

        if is_flush and is_straight:
            name = "Straight Flush"
        elif 4 in values:
            name = "Four of a Kind"
        elif 3 in values and 2 in values:
            name = "Full House"
        elif is_flush:
            name = "Flush"
        elif is_straight:
            name = "Straight"
        elif 3 in values:
            name = "Three of a Kind"
        elif values.count(2) >= 2:
            name = "Two Pair"
        elif 2 in values:
            name = "Pair"
        else:
            name = "High Card"
        base_chips, base_mult = _HAND_BASE[name]
        level = self.hands[name]["level"]
        return name, base_chips + 15 * (level - 1), base_mult + (level - 1)

    def _score_play(self, selected: list[dict[str, Any]]) -> int:
        name, chips, mult = self._classify_hand(selected)

        for card in selected:
            rank = card["value"].get("rank")
            if rank in RANK_CHIP_VALUES:
                chips += RANK_CHIP_VALUES[rank]
            modifier = card["modifier"]
            enhancement = modifier.get("enhancement")
            if enhancement == "BONUS":
                chips += 30
            elif enhancement == "MULT":
                mult += 4
            elif enhancement == "GLASS":
                mult *= 2
            elif enhancement == "STONE":
                chips += 50
            edition = modifier.get("edition")
            if edition == "FOIL":
                chips += 50
            elif edition == "HOLO":
                mult += 10
            elif edition == "POLYCHROME":
                mult *= 1.5

        for joker in self.jokers:
            key = joker["key"]
            if key == "j_joker":
                mult += 4
            elif key == "j_blue_joker":
                chips += 2 * len(self._draw_pile)
            elif key == "j_abstract":
                mult += 3 * len(self.jokers)
            elif key == "j_scholar":
                aces = sum(
                    1 for card in selected if card["value"].get("rank") == "A"
                )
                chips += 20 * aces
                mult += 4 * aces

        self.hands[name]["played"] += 1
        self.hands[name]["played_this_round"] += 1
        return int(round(chips * mult))

    # ------------------------------------------------------------------
    # RPC 方法
    # ------------------------------------------------------------------

    def _rpc_play(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        self._require_state(method, {"SELECTING_HAND"})
        self._only_keys(method, params, {"cards"})
        indices = self._hand_selection(method, params.get("cards"))
        selected = self._take_from_hand(indices)
        self._discard_pile.extend(selected)

        gained = self._score_play(selected)
        self.chips += gained
        self.hands_left -= 1
        self.hands_played += 1

        blind_key = next(
            (
                key
                for key, blind in self.blinds.items()
                if blind["status"] == "CURRENT"
            ),
            None,
        )
        target = self.blinds[blind_key]["score"] if blind_key else 0
        if self.chips >= target:
            if blind_key:
                self.blinds[blind_key]["status"] = "DEFEATED"
            self._clear_hand_to_discard()
            self.phase = "ROUND_EVAL"
        elif self.hands_left <= 0:
            self._clear_hand_to_discard()
            self.phase = "GAME_OVER"
        else:
            self._draw_to_hand(8)
        return self._snapshot()

    def _rpc_discard(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        self._require_state(method, {"SELECTING_HAND"})
        self._only_keys(method, params, {"cards"})
        indices = self._hand_selection(method, params.get("cards"))
        if self.discards_left <= 0:
            self._fail(method, "NOT_ALLOWED", "没有剩余的弃牌次数")
        selected = self._take_from_hand(indices)
        self._discard_pile.extend(selected)
        self.discards_left -= 1
        self.discards_used += 1
        self._draw_to_hand(8)
        return self._snapshot()

    def _rpc_select(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        self._require_state(method, {"BLIND_SELECT"})
        self._no_params(method, params)
        blind_key = next(
            (
                key
                for key in ("small", "big", "boss")
                if self.blinds[key]["status"] == "SELECT"
            ),
            None,
        )
        if blind_key is None:
            self._fail(method, "INVALID_STATE", "当前没有处于 SELECT 状态的盲注")
        self.blinds[blind_key]["status"] = "CURRENT"
        # start.lua 的新局 round_num 从 0 开始；首次选盲注后与真机一致进入第 1 回合。
        self.round_num = max(1, self.round_num)
        self.phase = "SELECTING_HAND"
        self.hands_left = 4
        self.hands_played = 0
        self.discards_left = 3
        self.discards_used = 0
        self.reroll_cost = 5
        self.chips = 0
        for info in self.hands.values():
            info["played_this_round"] = 0
        self._reset_round_deck()
        return self._snapshot()

    def _rpc_skip(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        self._require_state(method, {"BLIND_SELECT"})
        self._no_params(method, params)
        blind_key = next(
            (
                key
                for key in ("small", "big", "boss")
                if self.blinds[key]["status"] == "SELECT"
            ),
            None,
        )
        if blind_key is None:
            self._fail(method, "INVALID_STATE", "当前没有处于 SELECT 状态的盲注")
        if self.blinds[blind_key]["type"] == "BOSS":
            self._fail(method, "NOT_ALLOWED", "Boss 盲注不能跳过")
        self.blinds[blind_key]["status"] = "SKIPPED"
        order = ["small", "big", "boss"]
        after = order[order.index(blind_key) + 1 :]
        for next_key in after:
            if self.blinds[next_key]["status"] == "UPCOMING":
                self.blinds[next_key]["status"] = "SELECT"
                break
        return self._snapshot()

    def _rpc_rearrange(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        self._require_state(
            method, {"SELECTING_HAND", "SHOP", "SMODS_BOOSTER_OPENED"}
        )
        self._only_keys(method, params, {"hand", "jokers", "consumables"})
        chosen = [key for key in ("hand", "jokers", "consumables") if params.get(key) is not None]
        if len(chosen) != 1:
            self._fail(
                method,
                "BAD_REQUEST",
                "必须且只能提供 hand / jokers / consumables 之一",
            )
        key = chosen[0]
        if key == "hand" and self.phase not in {"SELECTING_HAND", "SMODS_BOOSTER_OPENED"}:
            self._fail(method, "INVALID_STATE", "当前阶段不能重排手牌")
        target: list[dict[str, Any]] = getattr(self, key)
        value = params[key]
        if not isinstance(value, list):
            self._fail(method, "BAD_REQUEST", f"{key} 必须是完整排列数组")
        if len(value) != len(target):
            self._fail(
                method,
                "BAD_REQUEST",
                f"{key} 排列长度必须等于当前数量 {len(target)}，收到 {len(value)}",
            )
        if any(not self._is_int(item) for item in value) or sorted(value) != list(range(len(target))):
            self._fail(
                method,
                "BAD_REQUEST",
                f"{key} 必须是 0..{len(target) - 1} 的无重复完整排列",
            )
        reordered = [target[index] for index in value]
        setattr(self, key, reordered)
        return self._snapshot()

    def _exactly_one(
        self,
        method: str,
        params: Mapping[str, Any],
        names: tuple[str, ...],
    ) -> str:
        chosen = [name for name in names if params.get(name) is not None]
        if len(chosen) != 1:
            self._fail(
                method,
                "BAD_REQUEST",
                "必须且只能提供 " + " / ".join(names) + " 之一",
            )
        return chosen[0]

    def _rpc_buy(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        self._require_state(method, {"SHOP"})
        self._only_keys(method, params, {"card", "voucher", "pack"})
        kind = self._exactly_one(method, params, ("card", "voucher", "pack"))
        if kind == "card":
            source = self._shop_cards
            name = "shop card"
        elif kind == "voucher":
            source = self._vouchers
            name = "voucher"
        else:
            source = self._packs
            name = "pack"
        index = self._index(method, params[kind], len(source), name)
        card = source[index]
        price = card["cost"]["buy"]
        if self.money < price:
            self._fail(method, "NOT_ALLOWED", f"余额不足：需要 ${price}，当前 ${self.money}")

        if kind == "card":
            key = card["key"]
            if key.startswith("j_"):
                if len(self.jokers) >= 5:
                    self._fail(method, "NOT_ALLOWED", "小丑牌槽位已满（5/5）")
                source.pop(index)
                self.money -= price
                card["cost"]["buy"] = 0
                self.jokers.append(card)
            elif key.startswith("c_"):
                if len(self.consumables) >= 2:
                    self._fail(method, "NOT_ALLOWED", "消耗牌槽位已满（2/2）")
                source.pop(index)
                self.money -= price
                card["cost"]["buy"] = 0
                self.consumables.append(card)
            else:
                self._fail(method, "BAD_REQUEST", f"MockRPC 无法购买商店卡牌 {key}")
        elif kind == "voucher":
            source.pop(index)
            self.money -= price
            self.used_vouchers[card["key"]] = card["label"]
        else:
            source.pop(index)
            self.money -= price
            self._open_pack(card)
        return self._snapshot()

    def _rpc_sell(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        self._require_state(method, {"SELECTING_HAND", "SHOP"})
        self._only_keys(method, params, {"joker", "consumable"})
        kind = self._exactly_one(method, params, ("joker", "consumable"))
        if kind == "joker":
            target = self.jokers
            index = self._index(method, params["joker"], len(target), "joker")
        else:
            target = self.consumables
            index = self._index(
                method, params["consumable"], len(target), "consumable"
            )
        card = target.pop(index)
        self.money += card["cost"]["sell"]
        return self._snapshot()

    def _rpc_use(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        self._require_state(method, {"SELECTING_HAND", "SHOP"})
        self._only_keys(method, params, {"consumable", "cards"})
        if "consumable" not in params:
            self._fail(method, "BAD_REQUEST", "缺少 consumable 索引")
        index = self._index(
            method, params["consumable"], len(self.consumables), "consumable"
        )
        card = self.consumables[index]
        key = card["key"]
        if _TARGET_RULES.get(key) is not None and self.phase != "SELECTING_HAND":
            self._fail(
                method,
                "INVALID_STATE",
                f"{card['label']} 需要在 SELECTING_HAND 的手牌中选择目标",
            )
        targets = self._validate_targets(method, key, params.get("cards"))
        self._apply_consumable_effect(method, key, targets)
        del self.consumables[index]
        return self._snapshot()

    def _rpc_pack(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        self._require_state(method, {"SMODS_BOOSTER_OPENED"})
        self._only_keys(method, params, {"card", "targets", "skip"})
        skip_value = params.get("skip")
        if skip_value is not None and not isinstance(skip_value, bool):
            self._fail(method, "BAD_REQUEST", "skip 必须是布尔值")
        card_value = params.get("card")
        if (card_value is not None) and skip_value is True:
            self._fail(method, "BAD_REQUEST", "card 与 skip: true 只能提供一个")
        if card_value is None and skip_value is not True:
            self._fail(method, "BAD_REQUEST", "必须提供 card 索引或 skip: true")
        if skip_value is True:
            if params.get("targets") is not None:
                self._fail(method, "BAD_REQUEST", "skip 不能配合 targets 使用")
            self._close_pack()
            return self._snapshot()
        index = self._index(method, card_value, len(self.pack_cards), "pack card")
        chosen = self.pack_cards[index]
        key = chosen["key"]
        targets = self._validate_targets(method, key, params.get("targets"))
        self._apply_consumable_effect(method, key, targets)
        del self.pack_cards[index]
        self._pack_choices_left -= 1
        if self._pack_choices_left <= 0 or not self.pack_cards:
            self._close_pack()
        return self._snapshot()

    def _rpc_reroll(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        self._require_state(method, {"SHOP"})
        self._no_params(method, params)
        if self.money < self.reroll_cost:
            self._fail(
                method,
                "NOT_ALLOWED",
                f"余额不足：重掷需要 ${self.reroll_cost}，当前 ${self.money}",
            )
        self.money -= self.reroll_cost
        self.reroll_cost += 1
        self._shop_cards = [
            self._new_joker("j_abstract", in_shop=True),
            self._new_joker("j_scholar", in_shop=True),
            self._new_consumable("c_strength", in_shop=True),
        ]
        return self._snapshot()

    def _rpc_cash_out(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        self._require_state(method, {"ROUND_EVAL"})
        self._no_params(method, params)
        interest = min(self.money // 5, 5)
        hand_bonus = self.hands_left
        self.money += interest + hand_bonus
        self.hands_left = 0
        self.discards_left = 0
        self._new_shop()
        self.phase = "SHOP"
        return self._snapshot()

    def _rpc_next_round(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        self._require_state(method, {"SHOP"})
        self._no_params(method, params)
        if self.blinds["boss"]["status"] == "DEFEATED":
            self.ante_num += 1
            self.blinds = self._make_blinds(self.ante_num)
        else:
            advanced = False
            for key in ("small", "big", "boss"):
                if self.blinds[key]["status"] == "UPCOMING":
                    self.blinds[key]["status"] = "SELECT"
                    advanced = True
                    break
            if not advanced:
                self._fail(method, "INVALID_STATE", "没有可进入的下一个盲注")
        self.round_num += 1
        self.hands_left = 0
        self.hands_played = 0
        self.discards_left = 0
        self.discards_used = 0
        self.reroll_cost = 5
        self.chips = 0
        for info in self.hands.values():
            info["played_this_round"] = 0
        self.phase = "BLIND_SELECT"
        return self._snapshot()

    def _rpc_menu(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        self._no_params(method, params)
        self._enter_menu()
        return self._snapshot()

    def _rpc_start(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        self._require_state(method, {"MENU"})
        self._only_keys(method, params, {"deck", "stake", "seed"})
        if "deck" not in params:
            self._fail(method, "BAD_REQUEST", "缺少必填参数: deck")
        if "stake" not in params:
            self._fail(method, "BAD_REQUEST", "缺少必填参数: stake")
        deck = params["deck"]
        stake = params["stake"]
        seed = params.get("seed")
        if not isinstance(deck, str) or deck not in START_DECK_ENUMS:
            self._fail(
                method,
                "BAD_REQUEST",
                "Invalid deck enum. Must be one of: "
                + ", ".join(START_DECK_ENUMS)
                + f". Got: {deck}",
            )
        if not isinstance(stake, str) or stake not in START_STAKE_ENUMS:
            self._fail(
                method,
                "BAD_REQUEST",
                "Invalid stake enum. Must be one of: "
                + ", ".join(START_STAKE_ENUMS)
                + f". Got: {stake}",
            )
        if seed is not None and not isinstance(seed, str):
            self._fail(method, "BAD_REQUEST", "seed 必须是字符串")

        self._reset_state(
            phase="BLIND_SELECT",
            round_num=0,
            money=4,
            deck_name=deck,
            stake=stake,
            seed_label=seed if seed is not None else "MOCK-001",
            demo_loadout=False,
        )
        return self._snapshot()

    async def call(
        self, method: str, params: Mapping[str, Any] | None = None
    ) -> Any:
        if not isinstance(method, str) or not method.strip():
            raise ValueError("RPC method 必须是非空字符串")
        if params is not None and not isinstance(params, Mapping):
            self._fail(method, "BAD_REQUEST", "params 必须是 JSON 对象")
        arguments: dict[str, Any] = dict(params or {})

        async with self._lock:
            if method == "health":
                self._no_params(method, arguments)
                return {"status": "ok"}
            if method == "gamestate":
                self._no_params(method, arguments)
                return self._snapshot()
            if method == "rpc.discover":
                self._no_params(method, arguments)
                return {
                    "openrpc": "1.2.6",
                    "info": {"title": "BalatroBot MockRPC", "version": "mock"},
                    "methods": [],
                }
            if method == "menu":
                return self._rpc_menu(method, arguments)
            if method == "start":
                return self._rpc_start(method, arguments)
            if method == "play":
                return self._rpc_play(method, arguments)
            if method == "discard":
                return self._rpc_discard(method, arguments)
            if method == "select":
                return self._rpc_select(method, arguments)
            if method == "skip":
                return self._rpc_skip(method, arguments)
            if method == "rearrange":
                return self._rpc_rearrange(method, arguments)
            if method == "buy":
                return self._rpc_buy(method, arguments)
            if method == "sell":
                return self._rpc_sell(method, arguments)
            if method == "use":
                return self._rpc_use(method, arguments)
            if method == "pack":
                return self._rpc_pack(method, arguments)
            if method == "reroll":
                return self._rpc_reroll(method, arguments)
            if method == "cash_out":
                return self._rpc_cash_out(method, arguments)
            if method == "next_round":
                return self._rpc_next_round(method, arguments)
            self._fail(method, "METHOD_NOT_FOUND", f"未知 RPC 方法 {method}")


__all__ = ["MockRPC", "SUITS", "RANKS", "RANK_NAMES", "SUIT_NAMES"]
