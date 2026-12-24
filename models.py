"""BalatroBot 原始状态模型，以及面向 MCP 客户端的精简状态视图。

Raw* 模型尽量宽容 BalatroBot 的稀疏 JSON（它只在部分字段有值时才输出字段），
并忽略未来新增字段。StateView 则只保留决策所需信息，字段名固定、适合直接输出
给模型或用户。
"""

from __future__ import annotations

from typing import Any, Literal, Mapping, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, field_validator

from joker_data import (
    JOKER_RARITIES,
    PLUS_MULT_JOKERS,
    XMULT_JOKERS,
    JokerRarity,
)
from hand_eval import (
    best_plays as compute_best_plays,
    build_deck_summary,
    is_psychic_boss,
    normalize_edition,
    normalize_enhancement,
    normalize_rank,
    normalize_seal,
)


def _text(value: str | None) -> str | None:
    """把空白字符串规范为 None，其余字符串仅去除首尾空白。"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# ---------------------------------------------------------------------------
# BalatroBot / gamestate 原始结构
# ---------------------------------------------------------------------------


class RawCardValue(BaseModel):
    model_config = ConfigDict(extra="ignore")

    suit: str | None = None
    rank: str | None = None
    effect: str | None = ""


class RawCardModifier(BaseModel):
    model_config = ConfigDict(extra="ignore")

    seal: str | None = None
    edition: str | None = None
    enhancement: str | None = None
    eternal: bool | None = False
    perishable: int | None = None
    rental: bool | None = False


class RawCardState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    debuff: bool | None = False
    hidden: bool | None = False
    highlight: bool | None = False


class RawCardCost(BaseModel):
    model_config = ConfigDict(extra="ignore")

    sell: int = 0
    buy: int = 0


class RawCard(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: int = 0
    key: str = ""
    set: str = ""
    label: str = ""
    value: RawCardValue = Field(default_factory=RawCardValue)
    modifier: RawCardModifier = Field(default_factory=RawCardModifier)
    state: RawCardState = Field(default_factory=RawCardState)
    cost: RawCardCost = Field(default_factory=RawCardCost)

    @field_validator("key", "set", "label", mode="before")
    @classmethod
    def _none_text_to_empty(cls, value: Any) -> Any:
        return "" if value is None else value

    @field_validator("value", "modifier", "state", "cost", mode="before")
    @classmethod
    def _none_model_to_empty(cls, value: Any) -> Any:
        if value is None or (isinstance(value, list) and not value):
            return {}
        return value


class RawArea(BaseModel):
    model_config = ConfigDict(extra="ignore")

    count: int = 0
    limit: int = 0
    highlighted_limit: int | None = None
    cards: list[RawCard] = Field(default_factory=list)

    @field_validator("cards", mode="before")
    @classmethod
    def _empty_object_to_list(cls, value: Any) -> Any:
        # Lua 的空表可能被序列化为 {} 或 []。
        if value is None or (isinstance(value, dict) and not value):
            return []
        return value


def _joker_rarity(key: str | None, card_set: str) -> JokerRarity | None:
    """只对 Joker 返回静态稀有度；普通扑克牌、消耗牌、优惠券等返回 None。"""
    if key is None:
        return None
    if not (key.startswith("j_") or card_set.strip().upper() == "JOKER"):
        return None
    return JOKER_RARITIES.get(key)


class RawRound(BaseModel):
    model_config = ConfigDict(extra="ignore")

    hands_left: int = 0
    hands_played: int = 0
    discards_left: int = 0
    discards_used: int = 0
    reroll_cost: int = 0
    chips: int | float = 0


class RawBlind(BaseModel):
    model_config = ConfigDict(extra="ignore")

    type: str = ""
    status: str = ""
    name: str = ""
    effect: str = ""
    score: int | float = 0
    tag_name: str = ""
    tag_effect: str = ""


class RawHandInfo(BaseModel):
    model_config = ConfigDict(extra="ignore")

    order: int = 0
    level: int = 1
    chips: int | float = 0
    mult: int | float = 0
    played: int = 0
    played_this_round: int = 0
    # 两种可能的结构（键值对列表或其它 JSON 表）都不影响 StateView，直接忽略细节。
    example: Any = None


class RawGameState(BaseModel):
    """BalatroBot ``gamestate`` 返回值的宽容解析模型。"""

    model_config = ConfigDict(extra="ignore")

    state: str
    round_num: int = 0
    ante_num: int = 0
    money: int = 0
    deck: str | None = None
    stake: str | None = None
    seed: str | None = None
    won: bool | None = False
    used_vouchers: dict[str, Any] = Field(default_factory=dict)
    hands: dict[str, RawHandInfo] = Field(default_factory=dict)
    round: RawRound = Field(default_factory=RawRound)
    blinds: dict[str, RawBlind] = Field(default_factory=dict)
    jokers: RawArea | None = None
    consumables: RawArea | None = None
    cards: RawArea | None = None
    hand: RawArea | None = None
    shop: RawArea | None = None
    vouchers: RawArea | None = None
    packs: RawArea | None = None
    pack: RawArea | None = None

    @field_validator(
        "jokers",
        "consumables",
        "cards",
        "hand",
        "shop",
        "vouchers",
        "packs",
        "pack",
        mode="before",
    )
    @classmethod
    def _area_empty_list_to_none(cls, value: Any) -> Any:
        if isinstance(value, list) and not value:
            return None
        return value

    @field_validator(
        "used_vouchers", "hands", "round", "blinds", mode="before"
    )
    @classmethod
    def _none_to_empty_mapping(cls, value: Any) -> Any:
        # Lua 空表既可能序列化成 {}，也可能被编码成 []。
        if value is None or (isinstance(value, list) and not value):
            return {}
        return value


# ---------------------------------------------------------------------------
# 商店候选统一映射（StateView 与后续传输/动作层共用）
# ---------------------------------------------------------------------------


class ShopRef(NamedTuple):
    """一个可购买项及其对应的 BalatroBot ``buy`` 参数索引。"""

    kind: Literal["card", "voucher", "pack"]
    kind_index: int
    card: RawCard


def shop_offers(raw: RawGameState) -> list[ShopRef]:
    """按 StateView.shop 的顺序展开商店候选。

    顺序：shop.cards -> vouchers.cards -> packs.cards。StateView.shop 的 ``i``
    是在这个展开列表里的连续索引；``kind_index`` 是传回 BalatroBot
    ``buy`` 时对应 ``card`` / ``voucher`` / ``pack`` 的 0-based 索引。
    """

    offers: list[ShopRef] = []
    for kind, area in (
        ("card", raw.shop),
        ("voucher", raw.vouchers),
        ("pack", raw.packs),
    ):
        if area is None:
            continue
        for kind_index, card in enumerate(area.cards):
            offers.append(ShopRef(kind, kind_index, card))  # type: ignore[arg-type]
    return offers


# ---------------------------------------------------------------------------
# 精简状态视图
# ---------------------------------------------------------------------------


class CardView(BaseModel):
    """手牌 / 小丑 / 消耗牌 / 开包候选共用的精简卡牌视图。"""

    i: int = Field(description="在所属列表中的 0-based 索引。")
    key: str | None = None
    name: str | None = None
    rank: str | None = None
    suit: str | None = None
    enhancement: str | None = None
    edition: str | None = None
    seal: str | None = None
    rarity: Literal["Common", "Uncommon", "Rare", "Legendary"] | None = Field(
        default=None, description="小丑牌稀有度；仅小丑牌输出，其余卡牌省略。"
    )
    eternal: bool | None = None
    perishable: int | None = Field(
        default=None, description="易腐：仅剩的正整数回合数。"
    )
    rental: bool | None = None
    debuff: bool | None = None
    effect: str | None = Field(
        default=None, description="游戏给出的效果说明；小丑会带当前数值状态。"
    )
    sell: int | None = None


class ShopOfferView(CardView):
    """StateView.shop 中一个统一编号的可购买项。"""

    kind: Literal["card", "voucher", "pack"]
    price: int = Field(description="当前购买价格（cost.buy）。")


class BlindView(BaseModel):
    name: str
    status: str
    score: int | float
    effect: str | None = None
    tag_name: str | None = None
    tag_effect: str | None = None


class BestPlayView(BaseModel):
    """一个候选出牌组合；est 是保守估算分数，不是游戏实际结算保证。"""

    indices: list[int]
    hand: str
    est: int
    clears: bool
    note: str | None = None


class DeckSummaryView(BaseModel):
    """剩余牌堆的极短摘要；只统计 raw.cards.cards 的明细。"""

    suits: dict[str, int]
    wild: int = 0
    faces: int = 0
    aces: int = 0
    top_ranks: dict[str, int] = Field(default_factory=dict)
    special: dict[str, int] | None = None


_POSITION_ALERT_STATES = frozenset(
    {"SELECTING_HAND", "SHOP", "SMODS_BOOSTER_OPENED"}
)
_FIRST_TRIGGER_JOKERS = frozenset({"j_hanging_chad", "j_photograph"})
_BOSS_LIMIT_HINTS: dict[str, str] = {
    "the psychic": "必须出满 5 张牌（少于 5 张得 0 分）",
    "the eye": "本回合不能重复使用同一种牌型",
    "the mouth": "本回合只能使用同一种牌型",
    "the needle": "只剩 1 手牌，必须一手过关",
    "the water": "弃牌次数为 0，不能弃牌",
    "the club": "所有梅花牌被削弱",
    "the goad": "所有黑桃牌被削弱",
    "the window": "所有方块牌被削弱",
    "the head": "所有红桃牌被削弱",
    "the plant": "所有人头牌被削弱",
    "the arm": "打出的牌型等级 -1",
    "the pillar": "本底注此前打出过的牌被削弱",
    "the flint": "基础筹码与倍率减半",
    "the manacle": "手牌上限 -1",
    "the house": "首手牌全部背面抽出，无法预知牌面",
    "the fish": "每次出牌后补抽的牌背面朝上",
    "the wheel": "抽到的牌约 1/7 背面朝上",
    "the tooth": "每打出一张牌失去 $1",
    "the mark": "所有人头牌背面朝上抽出",
    "the hook": "每次出牌随机弃掉 2 张手牌",
    "the ox": "打出最常用的牌型后金钱归零",
    "the wall": "目标分极高，需要更强爆发",
    "the violet vessel": "目标分极高，需要更强爆发",
    "the verdant leaf": "所有牌被削弱，卖出一张小丑后解除",
    "the crimson heart": "每次出牌随机禁用一张小丑",
}


def _boss_limit_alert(boss: BlindView) -> str:
    name = " ".join((boss.name or "").split())
    effect = " ".join((boss.effect or "").split())
    hint = _BOSS_LIMIT_HINTS.get(name.lower())
    if hint is None and is_psychic_boss(name):
        hint = _BOSS_LIMIT_HINTS["the psychic"]
    detail = hint or effect
    if name and detail:
        return f"Boss 限制: {name} — {detail}"
    if name:
        return f"Boss 限制: {name}"
    if detail:
        return f"Boss 限制: {detail}"
    return "Boss 限制: 当前为 Boss 盲注，出牌前先确认其效果"


def _build_alerts(
    *,
    state_name: str,
    ante_num: int,
    money: int,
    current_blind: str | None,
    hand: list[CardView],
    jokers: list[CardView],
    shop: list[ShopOfferView],
    blinds: dict[str, BlindView],
) -> list[str]:
    """生成一行动作提醒；没有命中项时调用方会把空列表转为 None。"""
    alerts: list[str] = []

    # 0) 已进入 Boss 回合：先把当前 Boss 的核心硬限制顶到第一条。
    if state_name == "SELECTING_HAND" and current_blind == "boss":
        boss = blinds.get("boss")
        if boss is not None:
            alerts.append(_boss_limit_alert(boss))

    # 1) 小丑站位（与 +Mult / xMult 计分顺序相关，仅提示、不阻止动作）。
    if state_name in _POSITION_ALERT_STATES and len(jokers) >= 2:
        xmult_seen = False
        order_inverted = False
        for joker in jokers:
            is_xmult = (joker.key or "") in XMULT_JOKERS or (
                joker.edition is not None
                and joker.edition.upper() == "POLYCHROME"
            )
            if xmult_seen and (joker.key or "") in PLUS_MULT_JOKERS:
                order_inverted = True
                break
            if is_xmult:
                xmult_seen = True
        if order_inverted:
            alerts.append(
                "小丑站位: ×Mult(xMult) 在 +Mult 左侧，请调整为 +Mult 在左、×Mult 在右"
            )
        if jokers[-1].key == "j_blueprint":
            alerts.append(
                "小丑站位: j_blueprint(Blueprint) 在最右侧，右边没有可复制的小丑，请调整位置"
            )
        if any(joker.key == "j_ceremonial" for joker in jokers[:-1]):
            alerts.append(
                "小丑站位: j_ceremonial(Ceremonial Dagger) 右侧有小丑，进入盲注前会吃掉它，请调整位置"
            )

    # 2) 棒球卡：持有或待购时都提示当前场上（已持有）的 Uncommon 小丑数量。
    has_baseball = any(joker.key == "j_baseball" for joker in jokers) or any(
        offer.key == "j_baseball" for offer in shop
    )
    if has_baseball:
        uncommon_count = sum(
            1 for joker in jokers if joker.rarity == "Uncommon"
        )
        alerts.append(f"棒球卡: 当前罕见小丑: {uncommon_count} 张")

    # 3) 进入 Boss 盲注前把名称与效果压成一条。
    if state_name == "BLIND_SELECT" and current_blind == "boss":
        boss = blinds.get("boss")
        if boss is not None:
            name = " ".join((boss.name or "").split())
            effect = " ".join((boss.effect or "").split())
            detail = " — ".join(part for part in (name, effect) if part)
            if detail:
                alerts.append(f"Boss 提醒: {detail}")

    # 4) 防憋钱：只在 SHOP 且严格大于 $45 时提示。
    if state_name == "SHOP" and money > 45:
        alerts.append(f"资金充裕（${money}）: 优先补齐战力或升级牌型，避免憋钱")

    # 5) 经济纪律：前中期未到 $25 利息线时别盲目重掷。
    if state_name == "SHOP" and ante_num <= 6 and money < 25:
        alerts.append(
            f"经济纪律: 未达 $25 满额利息线，非刚需过渡牌勿轻易重掷（当前 ${money}）"
        )

    # 6) 中后期缺少 xMult 乘区。
    if (
        state_name == "SHOP"
        and ante_num >= 4
        and not any((joker.key or "") in XMULT_JOKERS for joker in jokers)
    ):
        alerts.append(
            "乘区预警: 已到中后期且缺少 ×Mult 乘区，商店优先补乘倍小丑或玻璃/钢铁牌"
        )

    # 7) 依赖首张计分牌收益的小丑 + 高收益牌在手里时，提醒先调整手牌顺序。
    if state_name == "SELECTING_HAND" and any(
        (joker.key or "") in _FIRST_TRIGGER_JOKERS for joker in jokers
    ):
        has_priority_card = False
        for card in hand:
            enhancement = normalize_enhancement(card.enhancement)
            edition = normalize_edition(card.edition)
            seal = normalize_seal(card.seal)
            rank = normalize_rank(card.rank)
            if (
                enhancement == "GLASS"
                or edition in {"POLYCHROME", "HOLO", "FOIL"}
                or seal == "RED"
                or rank in {"J", "Q", "K"}
            ):
                has_priority_card = True
                break
        if has_priority_card:
            alerts.append(
                "手牌站位: 持有首张计分牌收益小丑（Hanging Chad/Photograph），可用 reorder_hand 把最核心高收益牌放到最左"
            )

    return alerts


def _modifier_fields(card: RawCard) -> dict[str, Any]:
    modifiers = card.modifier
    return {
        "enhancement": _text(modifiers.enhancement),
        "edition": _text(modifiers.edition),
        "seal": _text(modifiers.seal),
        "eternal": True if modifiers.eternal else None,
        "perishable": (
            modifiers.perishable
            if modifiers.perishable is not None and modifiers.perishable > 0
            else None
        ),
        "rental": True if modifiers.rental else None,
    }


def _debuff_field(card: RawCard) -> dict[str, Any]:
    return {"debuff": True if card.state.debuff else None}


def _hand_card_view(index: int, card: RawCard) -> CardView:
    rank = _text(card.value.rank)
    suit = _text(card.value.suit)
    data: dict[str, Any] = {
        "i": index,
        "key": _text(card.key),
        "rank": rank,
        "suit": suit,
        **_modifier_fields(card),
        **_debuff_field(card),
    }
    # 普通扑克牌用 rank+suit 即可；石头等无点数花色的牌补上名称方便识别。
    if rank is None and suit is None:
        data["name"] = _text(card.label)
    return CardView(**data)


def _owned_card_view(index: int, card: RawCard) -> CardView:
    key = _text(card.key)
    data: dict[str, Any] = {
        "i": index,
        "key": key,
        "name": _text(card.label) or key,
        "rarity": _joker_rarity(key, card.set),
        "effect": _text(card.value.effect),
        **_modifier_fields(card),
        **_debuff_field(card),
        "sell": card.cost.sell,
    }
    return CardView(**data)


def _pack_card_view(index: int, card: RawCard) -> CardView:
    key = _text(card.key)
    data: dict[str, Any] = {
        "i": index,
        "key": key,
        "name": _text(card.label) or key,
        "rarity": _joker_rarity(key, card.set),
        "rank": _text(card.value.rank),
        "suit": _text(card.value.suit),
        "effect": _text(card.value.effect),
        **_modifier_fields(card),
        **_debuff_field(card),
    }
    return CardView(**data)


class StateView(BaseModel):
    """供决策使用的精简状态。

    - ``hand`` / ``jokers`` / ``consumables`` / ``pack`` 中每张牌的 ``i`` 是所属
      列表里的 0-based 索引，可直接用于对应的对局操作。
    - ``shop`` 是购买用统一候选列表：商店卡牌、优惠券、卡包依次展开，``i`` 用于
      ``buy``；具体类型见 ``kind``。
    - ``hand_levels`` 只列出已升级（等级 > 1）的牌型，未列出者均为 1 级。
    - ``blinds`` 始终包含 small / big / boss 三个键；Boss 的 ``name`` 与
      ``effect`` 即 Boss 名称和效果描述，小型/大型盲注的 ``tag_name`` /
      ``tag_effect`` 表示跳过奖励。
    - ``alerts`` 只在命中站位、棒球卡、Boss 或资金提醒时出现；它不改变任何
      动作是否被允许，调用方应优先处理这些提醒再决定下一步。
    """

    state: str
    round_num: int = 0
    ante_num: int = 0
    money: int = 0
    deck: str | None = None
    stake: str | None = None
    deck_size: int | None = Field(
        default=None,
        description="当前牌堆张数（raw.cards.count，不含手牌与弃牌区）；无 cards 时省略。",
    )
    deck_summary: DeckSummaryView | None = Field(
        default=None,
        description="SELECTING_HAND/SHOP/SMODS_BOOSTER_OPENED 阶段剩余牌堆的极短摘要；仅有 raw.cards 明细时输出。",
    )
    won: bool | None = None
    current_blind: Literal["small", "big", "boss"] | None = Field(
        default=None,
        description=(
            "BLIND_SELECT 时为 SELECT 的盲注；对局中为 CURRENT 的盲注；"
            "ROUND_EVAL 结算时为刚击败的盲注。"
        ),
    )
    blind_target: int | float | None = Field(
        default=None, description="当前（或正在选择的）盲注目标分。"
    )
    current_score: int | float = Field(
        default=0, description="当前盲注已得分（round.chips）。"
    )
    hands_left: int = 0
    discards_left: int = 0
    reroll_cost: int | None = None
    joker_limit: int | None = Field(
        default=None, description="小丑牌槽位上限（raw.jokers.limit）。"
    )
    consumable_limit: int | None = Field(
        default=None, description="消耗牌槽位上限（raw.consumables.limit）。"
    )
    hand: list[CardView] = Field(default_factory=list)
    jokers: list[CardView] = Field(default_factory=list)
    consumables: list[CardView] = Field(default_factory=list)
    pack: list[CardView] = Field(default_factory=list)
    shop: list[ShopOfferView] = Field(default_factory=list)
    blinds: dict[str, BlindView] = Field(default_factory=dict)
    hand_levels: dict[str, int] = Field(default_factory=dict)
    best_plays: list[BestPlayView] | None = Field(
        default=None,
        description="仅 SELECTING_HAND：前 4 个最有价值的合法候选出牌组合；est 为保守估算分数，不是实际结算保证。",
    )
    alerts: list[str] | None = Field(
        default=None, description="当前值得优先处理的一行提醒；没有提醒时省略。"
    )

    @classmethod
    def from_raw(
        cls, raw: RawGameState | Mapping[str, Any]
    ) -> "StateView":
        if not isinstance(raw, RawGameState):
            raw = RawGameState.model_validate(raw)

        # 真实 BalatroBot 的 blinds 键可能是 SMALL/BIG/BOSS，也可能是小写；
        # 统一规范化为小写，保证 StateView.blinds 的键稳定。
        blinds_by_lower = {k.lower(): v for k, v in raw.blinds.items()}
        ordered_blinds: list[tuple[str, RawBlind]] = []
        for key in ("small", "big", "boss"):
            if key in blinds_by_lower:
                ordered_blinds.append((key, blinds_by_lower[key]))
        for key, value in raw.blinds.items():
            lowered = key.lower()
            if lowered not in {"small", "big", "boss"}:
                ordered_blinds.append((lowered, value))

        blind_views: dict[str, BlindView] = {}
        for key, blind in ordered_blinds:
            blind_views[key] = BlindView(
                name=blind.name,
                status=blind.status,
                score=blind.score,
                effect=_text(blind.effect),
                tag_name=_text(blind.tag_name),
                tag_effect=_text(blind.tag_effect),
            )

        state_name = raw.state
        current_blind: str | None = None
        if state_name in {"BLIND_SELECT", "SELECTING_HAND", "ROUND_EVAL", "GAME_OVER"}:
            for key, blind in ordered_blinds:
                if blind.status.upper() == "CURRENT":
                    current_blind = key
                    break
            if current_blind is None and state_name == "BLIND_SELECT":
                for key, blind in ordered_blinds:
                    if blind.status.upper() == "SELECT":
                        current_blind = key
                        break
            # 打赢盲注后，BalatroBot 会把状态从 CURRENT 改成 DEFEATED。
            # 同一底注内早先击败的小盲/大盲也会保留 DEFEATED，因此结算界面
            # 取进度最靠后的已击败盲注，才是刚打完的那一个。
            if current_blind is None and state_name == "ROUND_EVAL":
                for key, blind in reversed(ordered_blinds):
                    if blind.status.upper() == "DEFEATED":
                        current_blind = key
                        break

        blind_target: int | float | None = None
        if current_blind is not None:
            blind_target = blind_views[current_blind].score

        hand_cards = raw.hand.cards if raw.hand is not None else []
        joker_cards = raw.jokers.cards if raw.jokers is not None else []
        consumable_cards = (
            raw.consumables.cards if raw.consumables is not None else []
        )
        pack_cards = raw.pack.cards if raw.pack is not None else []

        shop: list[ShopOfferView] = []
        for unified_index, offer in enumerate(shop_offers(raw)):
            card = offer.card
            key = _text(card.key)
            shop.append(
                ShopOfferView(
                    i=unified_index,
                    kind=offer.kind,
                    key=key,
                    name=_text(card.label) or key,
                    rank=_text(card.value.rank),
                    suit=_text(card.value.suit),
                    rarity=_joker_rarity(key, card.set),
                    price=card.cost.buy,
                    effect=_text(card.value.effect),
                    **_modifier_fields(card),
                    **_debuff_field(card),
                )
            )

        hand_levels = {
            name: info.level
            for name, info in raw.hands.items()
            if info.level > 1
        }

        hand_views = [
            _hand_card_view(index, card)
            for index, card in enumerate(hand_cards)
        ]
        joker_views = [
            _owned_card_view(index, card)
            for index, card in enumerate(joker_cards)
        ]
        consumable_views = [
            _owned_card_view(index, card)
            for index, card in enumerate(consumable_cards)
        ]
        pack_views = [
            _pack_card_view(index, card)
            for index, card in enumerate(pack_cards)
        ]

        best_play_views: list[BestPlayView] | None = None
        if state_name == "SELECTING_HAND":
            need: int | float | None = None
            if blind_target is not None:
                need = max(0, blind_target - raw.round.chips)
            boss_name = (
                blind_views["boss"].name
                if current_blind == "boss" and "boss" in blind_views
                else None
            )
            evaluations = compute_best_plays(
                hand_views,
                hand_levels=hand_levels,
                jokers=joker_views,
                need=need,
                boss_name=boss_name,
                limit=4,
            )
            best_play_views = [
                BestPlayView(
                    indices=list(item.indices),
                    hand=item.hand,
                    est=item.est,
                    clears=item.clears,
                    note=item.note,
                )
                for item in evaluations
            ]

        deck_summary_view: DeckSummaryView | None = None
        if (
            state_name in {"SELECTING_HAND", "SHOP", "SMODS_BOOSTER_OPENED"}
            and raw.cards is not None
        ):
            summary = build_deck_summary(raw.cards.cards)
            if summary is not None:
                deck_summary_view = DeckSummaryView(**summary)

        alerts = _build_alerts(
            state_name=state_name,
            ante_num=raw.ante_num,
            money=raw.money,
            current_blind=current_blind,
            hand=hand_views,
            jokers=joker_views,
            shop=shop,
            blinds=blind_views,
        )

        return cls(
            state=state_name,
            round_num=raw.round_num,
            ante_num=raw.ante_num,
            money=raw.money,
            deck=_text(raw.deck),
            stake=_text(raw.stake),
            deck_size=raw.cards.count if raw.cards is not None else None,
            deck_summary=deck_summary_view,
            won=True if raw.won else None,
            current_blind=current_blind,  # type: ignore[arg-type]
            blind_target=blind_target,
            current_score=raw.round.chips,
            hands_left=raw.round.hands_left,
            discards_left=raw.round.discards_left,
            reroll_cost=(
                raw.round.reroll_cost if raw.round.reroll_cost > 0 else None
            ),
            joker_limit=(
                raw.jokers.limit if raw.jokers is not None else None
            ),
            consumable_limit=(
                raw.consumables.limit
                if raw.consumables is not None
                else None
            ),
            hand=hand_views,
            jokers=joker_views,
            consumables=consumable_views,
            pack=pack_views,
            shop=shop,
            blinds=blind_views,
            hand_levels=hand_levels,
            best_plays=best_play_views,
            alerts=alerts or None,
        )

    def to_dict(self) -> dict[str, Any]:
        """输出可直接 JSON 序列化、省略空值字段的字典。"""
        return self.model_dump(mode="json", exclude_none=True)
