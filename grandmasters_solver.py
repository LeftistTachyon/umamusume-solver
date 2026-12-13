"""Sampled receding-horizon planner for Grandmasters exports (Python 3.10+)."""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import sys
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from grandmasters_reader import (
    CAMP_REST_GAINS,
    CAMP_REST_NAME,
    FACILITY_THRESHOLDS,
    FRAGMENTS,
    GODDESS_COLORS,
    GODDESS_NAMES,
    PROGENITOR_FOLLOWUPS,
    PROGENITOR_OUTINGS,
    STAT_FIELDS,
    iter_snapshots,
    watch_snapshots,
)

STATS = tuple(STAT_FIELDS)
TRACKS = (*STATS, "skill_points")
COLORS = ("red", "blue", "yellow")
FINALE = 78
FINISH = FINALE + 1
STAT_SOFT_CAP = 1200
TARGETS = dict(zip(STATS, (1500, 800, 1200, 600, 1100), strict=True))
# GameWith's published sample, including the separate Night Owl outcome.
REST = ((975, 70, False), (2226, 50, False), (492, 30, False), (140, 30, True))
# Kamigame's 100-outing sample, summarized by Uma Musume Hub.
RECREATION = ((40, 0, 2), (46, 10, 1), (13, 20, 1), (1, 30, 1))
INSIGHT_TRAIN = (0, 5, 8, 11, 13, 15)
RED_DISCOUNT = (0, 0.10, 0.15, 0.18, 0.20, 0.23)
BLUE_EVENT_BONUS = (0, 0.20, 0.25, 0.30, 0.33, 0.35)
# Each row is the level-1 through level-5 base; final row is red Wisdom.
# Values checked against the Grandmasters table and umaSim GmStore data.
BASE = {
    "speed": (
        (10, 3, -19),
        (11, 3, -20),
        (12, 3, -21),
        (13, 4, -23),
        (14, 5, -25),
        (15, 6, -25),
    ),
    "stamina": (
        (8, 6, -20),
        (9, 6, -21),
        (10, 6, -22),
        (11, 7, -24),
        (12, 8, -26),
        (13, 9, -26),
    ),
    "power": (
        (9, 4, -20),
        (10, 4, -21),
        (11, 4, -22),
        (12, 5, -24),
        (13, 6, -26),
        (14, 7, -26),
    ),
    "guts": (
        (9, 2, 3, -20),
        (10, 2, 3, -21),
        (11, 2, 3, -22),
        (12, 3, 3, -24),
        (13, 3, 4, -26),
        (14, 4, 5, -26),
    ),
    "wit": ((8, 2, 5), (9, 2, 5), (10, 2, 5), (11, 3, 5), (12, 4, 5), (13, 5, 5)),
}
SECONDARY = {
    "speed": ("power",),
    "stamina": ("guts",),
    "power": ("stamina",),
    "guts": ("speed", "power"),
    "wit": ("speed",),
}
YEAR_END = {24: (1, 10, 50), 48: (2, 15, 60), 72: (3, 20, 70)}
JUNIOR_END = min(YEAR_END)
FINALE_REWARD = (20, 80)
RACE_CHECKPOINTS = (*YEAR_END, FINALE)
PURE_PASSION = 102
PROGENITORS = 30137
OUTING_HINTS = {
    9040: ((200362, 1), (201592, 1)),
    9041: ((200682, 1), (200992, 1)),
    9042: ((200742, 1), (201702, 1)),
    5: ((202551, 3),),
}


@dataclass(frozen=True)
class State:
    turn: int
    stats: tuple[int, ...]
    sp: int
    energy: int
    max_energy: int
    mood: int
    fans: int
    bonds: tuple[int, ...]
    facility: tuple[int, ...]
    fragments: tuple[int, ...] = ()
    # Ordered (slot, fragment ID, flat stat/SP gain).
    crystals: tuple[tuple[int, int, int], ...] = ()
    levels: tuple[int, ...] = (0, 0, 0)
    ready: str | None = None
    active: str | None = None
    conditions: frozenset = frozenset()
    hints: tuple = ()
    outing_used: frozenset = frozenset()
    dead_chains: frozenset = frozenset()
    fan_shortfall: int = 0
    learned_skill_count: int = 0
    passion_turns: int = 0
    group_outings_unlocked: bool = False


@dataclass(frozen=True)
class Outcome:
    weight: float
    gains: dict
    fragments: tuple[int, ...] = ()
    bonds: tuple[tuple[int, int], ...] = ()
    effects: tuple[dict, ...] = ()
    facility: str | None = None
    outing: int | None = None


@dataclass(frozen=True)
class Action:
    name: str
    outcomes: tuple[Outcome, ...]
    turn_cost: int = 1
    absorb: str | None = None


@dataclass(frozen=True)
class Model:
    cards: tuple[dict, ...]
    slots: tuple[int, ...]
    caps: tuple[int, ...]
    growth: dict
    targets: dict
    weights: dict
    races: dict
    outings: tuple[dict, ...]
    race_bonus: float
    sp_weight: float
    surplus_weight: float
    hint_weight: float
    unknown_cards: tuple[int, ...]
    event_probabilities: dict
    chain_value: dict
    practice_perfect_tail_value: float
    junior_bond_weight: float
    junior_red_weight: float
    junior_extra_turns: int
    progenitors_slot: int | None
    progenitors_unlock_bond: int
    progenitors_unlock_chance: float
    progenitors_fragment_chance: float
    progenitors_passion_chance: float


def clamp(value, low, high):
    return max(low, min(high, value))


def camp(turn):
    return 37 <= turn <= 40 or 61 <= turn <= 64


def fragment_ids(offers):
    return tuple(
        item["spirit_id"]
        for item in offers
        if item["spirit_id"] in FRAGMENTS
        for _ in range(item["count"])
    )


def fragment_color(piece):
    return FRAGMENTS[piece][0]


def points_bonus(fragments, slot):
    width = 2 if slot <= 12 else 4
    index = (slot - (9 if width == 2 else 13)) * width
    return 2 + (
        fragment_color(fragments[index])
        != fragment_color(fragments[index + width // 2])
    )


def initial_state(snapshot, rng):
    tree = snapshot["insight"]
    fragments = tuple(
        piece["spirit_id"]
        for piece in tree["fragments"]
        if piece["spirit_id"] in FRAGMENTS
    )
    crystals = tuple(
        (node["slot"], node["spirit_id"], points_bonus(fragments, node["slot"]))
        for layer in ("crystals", "merged_crystals")
        for node in tree[layer]
        if node["spirit_id"] in FRAGMENTS
        and len(fragments)
        >= (node["slot"] - (8 if layer == "crystals" else 12))
        * (2 if layer == "crystals" else 4)
    )
    by_goddess = {
        GODDESS_COLORS.get(row["chara_id"]): row["venus_level"]
        for row in tree["goddess_levels"] or []
    }
    levels = tuple(clamp(by_goddess.get(color, 0), 0, 5) for color in COLORS)
    active = next(
        (
            GODDESS_COLORS[e["chara_id"]]
            for e in tree["active_effects"] or []
            if e["chara_id"] in GODDESS_COLORS
        ),
        None,
    )
    ready = (
        (tree["completed_wisdom"] or {}).get("color") if tree["wisdom_ready"] else None
    )
    facility = tuple(
        (
            rng.randint(max(0, 12 * (entry["level"] - 1)), entry["next_level_at"] - 1)
            if entry.get("next_level_at") is not None
            else 48
        )
        for name in STATS
        for entry in (
            snapshot["facility_progress"].get(name, {"level": 1, "next_level_at": 12}),
        )
    )
    used = {
        row["group_member_id"]
        for row in snapshot["recreation"]["supports"]
        if row.get("group_member_id") and (row.get("story_step") or 0) > 0
    }
    followups = snapshot["recreation"].get("followup_reward_reference") or {}
    used.update(range(4, 4 + clamp(followups.get("story_step") or 0, 0, 2)))
    hints = tuple(
        sorted(
            (hint_id(row), row.get("level", 1))
            for row in snapshot["skill_hints"] or []
            if "skill_id" in row or (row.get("rarity") in (1, 2) and "group_id" in row)
        )
    )
    conditions = frozenset(snapshot["condition_ids"] or [])
    return State(
        snapshot["turn"],
        tuple(snapshot["stats"][k] for k in STATS),
        snapshot["skill_points"],
        snapshot["energy"],
        snapshot["max_energy"],
        snapshot["motivation"],
        snapshot.get("fans") or 0,
        tuple(snapshot["bonds_by_partner"].get(i, 0) for i in range(1, 7)),
        facility,
        fragments,
        crystals,
        levels,
        ready,
        active,
        conditions,
        hints,
        frozenset(used),
        learned_skill_count=len(snapshot.get("skills") or []),
        # The snapshot shows that Passion is active, but gives no remaining duration.
        passion_turns=int(PURE_PASSION in conditions),
        group_outings_unlocked=bool(followups.get("outing_flag") or used),
    )


def hint_id(row):
    if "skill_id" in row:
        return row["skill_id"]
    return row["group_id"] * 10 + (1 if row["rarity"] == 2 else 2)


def card_effects(row, catalog):
    card = catalog.get(str(row["support_card_id"]), {})
    by_limit_break = card.get("by_limit_break", {})
    return {**card, **by_limit_break.get(str(row.get("limit_break_count")), {})}


@lru_cache(maxsize=1)
def built_in_catalogs():
    folder = Path(__file__).with_name("data")
    return {
        "cards": json.loads((folder / "support_cards.json").read_text(encoding="utf-8")),
        "trainees": json.loads((folder / "trainees.json").read_text(encoding="utf-8")),
    }


def merge_catalogs(base, overlay):
    # A card entry includes its base effects and limit-break overrides as a unit.
    # Trainee overlays can supply just growth while retaining a curated calendar.
    cards = {**base.get("cards", {}), **overlay.get("cards", {})}
    trainees = dict(base.get("trainees", {}))
    for card_id, trainee in overlay.get("trainees", {}).items():
        trainees[card_id] = {**trainees.get(card_id, {}), **trainee}
    return {"cards": cards, "trainees": trainees}


def make_model(snapshot, config):
    catalogs = merge_catalogs(built_in_catalogs(), config)
    trainee = catalogs["trainees"].get(str(snapshot["card_id"]), {})
    races = trainee.get("races", {})
    route = config.get("trainee_route")
    if route is not None:
        routes = trainee.get("race_routes", {})
        if route not in routes:
            raise ValueError(f'Unknown trainee route {route!r} for card {snapshot["card_id"]}')
        races = {**races, **routes[route]}
    card_catalog = catalogs["cards"]
    rows = snapshot["support_cards"] or []
    card_ids = [row["support_card_id"] for row in rows]
    targets = config.get("targets", TARGETS)
    weights = {k: config.get("stat_weights", {}).get(k, 1.0) for k in STATS}
    if set(targets) != set(STATS) or any(
        type(v) is not int or v < 0 for v in targets.values()
    ):
        raise ValueError("targets must contain five nonnegative integer stat minimums")
    sp_weight = config.get("sp_weight", 0.65)
    surplus_weight = config.get("surplus_weight", 0.0)
    hint_weight = config.get("hint_weight", 1.0)
    junior_bond_weight = config.get("junior_bond_weight", 0.65)
    junior_red_weight = config.get("junior_red_weight", 0.25)
    junior_extra_turns = config.get("junior_extra_turns", 8)
    unlock_bond = config.get("progenitors_unlock_bond", 60)
    unlock_chance = config.get("progenitors_unlock_chance", 0.25)
    fragment_chance = config.get("progenitors_fragment_chance", 0.40)
    passion_chance = config.get("progenitors_passion_chance", 0.25)
    if any(
        not math.isfinite(x) or x < 0
        for x in (
            *weights.values(),
            sp_weight,
            surplus_weight,
            hint_weight,
            junior_bond_weight,
        )
    ):
        raise ValueError("utility weights must be finite and nonnegative")
    if not 0 <= junior_red_weight <= 1:
        raise ValueError("junior_red_weight must be between 0 and 1")
    if type(junior_extra_turns) is not int or not 0 <= junior_extra_turns < JUNIOR_END:
        raise ValueError("junior_extra_turns must be an integer between 0 and 23")
    if type(unlock_bond) is not int or not 0 <= unlock_bond <= 100:
        raise ValueError("progenitors_unlock_bond must be an integer between 0 and 100")
    if any(
        not 0 <= chance <= 1
        for chance in (unlock_chance, fragment_chance, passion_chance)
    ):
        raise ValueError("Progenitors event chances must be between 0 and 1")
    cards = tuple(card_effects(row, card_catalog) for row in rows)
    outings = [
        x
        for x in snapshot["recreation"]["supports"]
        if x["support_card_id"] != PROGENITORS
        and x["outing_flag"]
        and x["reward_reference"]
    ]
    progenitors_slot = next(
        (row["position"] for row in rows if row["support_card_id"] == PROGENITORS), None
    )
    if progenitors_slot is not None:
        outings.extend(
            {
                "support_slot": progenitors_slot,
                "group_member_id": member,
                "group_member_name": GODDESS_NAMES[member],
                "reward_reference": ref,
            }
            for member, ref in PROGENITOR_OUTINGS.items()
        )
        outings.extend(
            {**event, "support_slot": progenitors_slot}
            for event in PROGENITOR_FOLLOWUPS
        )
    return Model(
        cards,
        tuple(row["position"] for row in rows),
        tuple(snapshot["stat_caps"][k] for k in STATS),
        config.get("growth", trainee.get("growth", {})),
        targets,
        weights,
        {int(k): v for k, v in config.get("races", races).items()},
        tuple(outings),
        config.get("race_bonus", sum(card.get("race_bonus", 0) for card in cards)),
        sp_weight,
        surplus_weight,
        hint_weight,
        tuple(dict.fromkeys(i for i in card_ids if str(i) not in card_catalog)),
        config.get("event_probabilities", {}),
        {int(k): v for k, v in config.get("chain_value", {}).items()},
        config.get("practice_perfect_tail_value", 0.0),
        junior_bond_weight,
        junior_red_weight,
        junior_extra_turns,
        progenitors_slot,
        unlock_bond,
        unlock_chance,
        fragment_chance,
        passion_chance,
    )


def wisdom_candidates(colors):
    left, right = colors[0], colors[4]
    if left == right:
        return (left,)
    diff = colors.count(left) - colors.count(right)
    if diff == 0:
        return (left, right)
    return (left if diff > 0 else right,)


def wisdom_color(fragments, rng):
    candidates = wisdom_candidates(tuple(map(fragment_color, fragments)))
    return candidates[0] if len(candidates) == 1 else rng.choice(candidates)


def grow_tree(old, crystals, offers, rng):
    pieces = old
    nodes = {slot: (piece, value) for slot, piece, value in crystals}
    ready = None
    for piece in offers[: 8 - len(old)]:
        pieces += (piece,)
        size = len(pieces)
        if size % 2 == 0:
            slot = 8 + size // 2
            children = pieces[-2:]
            nodes[slot] = combine(*children, rng)
        if size % 4 == 0:
            slot = 12 + size // 4
            right = 8 + size // 2
            if (
                right - 1 not in nodes
            ):  # Some live revisions precede crystal materialization.
                nodes[right - 1] = combine(*pieces[-4:-2], rng)
            nodes[slot] = combine(nodes[right - 1][0], nodes[right][0], rng)
        if size == 8:
            ready = wisdom_color(pieces, rng)
    return pieces, tuple((k, *v) for k, v in sorted(nodes.items())), ready


def combine(left, right, rng):
    color, lt = FRAGMENTS[left]
    other, rt = FRAGMENTS[right]
    kind = lt if rng.random() < 0.8 else rt
    return 1 + 8 * COLORS.index(color) + TRACKS.index(kind), 2 + (color != other)


def activate(s, color):
    if color is None:
        return s
    levels = list(s.levels)
    i = COLORS.index(color)
    levels[i] = min(5, levels[i] + 1)
    return replace(
        s,
        active=color,
        ready=None,
        levels=tuple(levels),
        energy=min(s.max_energy, s.energy + 50) if color == "red" else s.energy,
        mood=5 if color == "red" else s.mood,
    )


def apply(s, action, outcome, model, rng):
    s = activate(s, action.absorb)
    gains = outcome.gains.copy()
    bonds = list(s.bonds)
    points = list(s.facility)
    hints = dict(s.hints)
    dead_chains = s.dead_chains
    conditions = set(s.conditions)
    passion_turns = max(0, s.passion_turns - action.turn_cost)
    for slot, value in outcome.bonds:
        if 1 <= slot <= len(bonds):
            bonds[slot - 1] = clamp(bonds[slot - 1] + value, 0, 100)
    for effect in outcome.effects:
        kind = effect["kind"]
        if kind == "gain_condition":
            conditions.add(effect["condition_id"])
            if effect["condition_id"] == 10:
                conditions.discard("practice_poor")
        elif kind == "skill_hint":
            key = effect["skill_id"]
            hints[key] = clamp(hints.get(key, 0) + effect["levels"], 0, 5)
        elif kind == "end_support_chain":
            dead_chains |= {effect["support_card_id"]}
        elif kind == "cure_negative":
            conditions.difference_update(("night_owl", "practice_poor"))
        elif kind == "condition":
            conditions.add(effect["name"])
        elif kind == "pure_passion":
            passion_turns = 3
    pieces, crystals, ready = s.fragments, s.crystals, s.ready
    if outcome.facility and not camp(s.turn):
        points[STATS.index(outcome.facility)] += 2
    if s.active is not None and action.turn_cost:
        pieces, crystals, ready = (), (), None
    elif outcome.fragments:
        for piece in outcome.fragments[: 8 - len(pieces)]:
            kind = FRAGMENTS[piece][1]
            if kind in STATS:
                points[STATS.index(kind)] += 1
        pieces, crystals, new_ready = grow_tree(
            pieces, crystals, outcome.fragments, rng
        )
        ready = new_ready or ready

    if action.turn_cost and s.turn in YEAR_END:
        year, base_stat, sp = YEAR_END[s.turn]
        ratio = (1 + model.race_bonus / 100) * (1.35 if s.active == "red" else 1)
        for idx, key in enumerate(STATS):
            gains[key] = gains.get(key, 0) + int(base_stat * ratio)
            points[idx] += 8
        red = (20, 30, 45)[year - 1] if s.levels[0] >= year else 0
        gains["skill_points"] = gains.get("skill_points", 0) + int((sp + red) * ratio)
        if s.levels[2] >= year:
            for _ in range(year):
                key = rng.choice(STATS)
                gains[key] += int(10 * ratio)
    if action.turn_cost and s.turn == FINALE - 1 and max(s.levels) >= 4:
        # Those Who Ran Before, choosing a Goddess with Insight level 4 or 5.
        for key, value in zip(STATS, s.stats, strict=True):
            prior = gains.get(key, 0)
            gains[key] = prior + half_gain(value + prior, 10)
        gains["skill_points"] = gains.get("skill_points", 0) + 40
    if action.turn_cost and ("night_owl" in s.conditions) and rng.random() < 0.25:
        gains["energy"] = gains.get("energy", 0) - 10
        if rng.random() < 0.23:
            gains["motivation"] = gains.get("motivation", 0) - 1
    max_energy = s.max_energy + gains.get("max_energy", 0)
    fans = s.fans + gains.get("fans", 0)
    fan_floor = (
        model.races.get(s.turn, {}).get("fan_floor", 0) if action.turn_cost else 0
    )
    return replace(
        s,
        turn=s.turn + action.turn_cost,
        stats=tuple(
            clamp(current + gains.get(key, 0), 1, cap)
            for key, current, cap in zip(STATS, s.stats, model.caps, strict=True)
        ),
        sp=s.sp + gains.get("skill_points", 0),
        mood=clamp(s.mood + gains.get("motivation", 0), 1, 5),
        energy=clamp(s.energy + gains.get("energy", 0), 0, max_energy),
        max_energy=max_energy,
        fans=fans,
        fan_shortfall=s.fan_shortfall + max(0, fan_floor - fans),
        bonds=tuple(bonds),
        facility=tuple(min(48, value) for value in points),
        fragments=pieces,
        crystals=crystals,
        ready=ready,
        active=None if action.turn_cost else s.active,
        conditions=frozenset(conditions),
        hints=tuple(sorted(hints.items())),
        dead_chains=dead_chains,
        outing_used=s.outing_used | ({outcome.outing} if outcome.outing else set()),
        passion_turns=passion_turns,
    )


def camp_rest(offer):
    return Action(CAMP_REST_NAME, (Outcome(1, CAMP_REST_GAINS, offer),))


def rest(s, offer):
    if camp(s.turn):
        return camp_rest(offer)
    return Action(
        "Rest",
        tuple(
            Outcome(
                n / 3833,
                {"energy": energy},
                offer,
                effects=({"kind": "condition", "name": "night_owl"},) if night else (),
            )
            for n, energy, night in REST
        ),
    )


def recreation(offer):
    return Action(
        "Trainee Recreation",
        tuple(
            Outcome(n / 100, {"energy": energy, "motivation": mood}, offer)
            for n, energy, mood in RECREATION
        ),
    )


def training(name, delta, risk, offer, bonds):
    success = Outcome(1 - risk, delta, offer, bonds, facility=name)
    fail = {"energy": delta.get("energy", 0)}
    if name != "wit":
        fail.update({name: -5, "motivation": -1})
    # Simplified ordinary failure. Current-board failure probability comes from the export.
    return Action(name.title(), (success, Outcome(risk, fail)) if risk else (success,))


def race(s, model, offer):
    ratio = (1 + model.race_bonus / 100) * (1.35 if s.active == "red" else 1)
    if s.turn == FINALE:
        base_stat, sp = FINALE_REWARD
        gains = {
            key: half_gain(value, int(base_stat * ratio))
            for key, value in zip(STATS, s.stats, strict=True)
        }
        gains["skill_points"] = int(sp * ratio)
        return Action("Grandmasters", (Outcome(1, gains),))
    spec = model.races.get(s.turn, {})
    label = spec.get("name", "Race (generic win)")
    # The optional-race stat allocation is a uniform uncertainty model.
    all_stats = spec.get("all_stats", 0)
    single = spec.get("single_stat", 10)
    base = {key: int(all_stats * ratio) for key in STATS if all_stats}
    base.update(
        skill_points=int(spec.get("sp", 45) * ratio),
        energy=spec.get("energy", 0 if spec.get("mandatory") else -15),
        fans=spec.get("fans", 0),
    )
    if not single:
        return Action(label, (Outcome(1, base, offer),))
    return Action(
        label,
        tuple(
            Outcome(
                0.2, dict(base, **{key: base.get(key, 0) + int(single * ratio)}), offer
            )
            for key in STATS
        ),
    )


def outing_actions(s, model, offer):
    for row in model.outings:
        if (
            row["support_slot"] == model.progenitors_slot
            and not s.group_outings_unlocked
        ):
            continue
        outing = row.get("outing_number") or row.get("group_member_id")
        if not outing or outing in s.outing_used:
            continue
        if outing == 4 and not GODDESS_NAMES.keys() <= s.outing_used:
            continue
        if outing == 5 and 4 not in s.outing_used:
            continue
        ref = row.get("reward_reference", row)
        effects = [
            {"kind": "skill_hint", "skill_id": skill, "levels": level}
            for skill, level in OUTING_HINTS.get(outing, ())
        ]
        if ref.get("cures_negative_conditions"):
            effects.append({"kind": "cure_negative"})
        if ref.get("condition") == "Pure Passion":
            effects.append({"kind": "pure_passion"})
        choices = ref.get("choices")
        label = row.get("group_member_name") or ref["event"]
        for index, delta in enumerate(choices or (ref.get("deltas"),), 1):
            gains = delta.copy()
            bond = gains.pop("bond", 0)
            yield Action(
                f"{label} (choice {index})" if choices else label,
                (
                    Outcome(
                        1,
                        gains,
                        offer,
                        ((row["support_slot"], bond),),
                        effects=tuple(effects),
                        outing=outing,
                    ),
                ),
            )


def support_bonds(slots, hinted=()):
    return tuple(
        (slot, 7 + (5 if slot in hinted else 0)) for slot in slots if 1 <= slot <= 6
    )


def half_gain(value, gain):
    ordinary = min(max(0, STAT_SOFT_CAP - value), gain)
    return ordinary + (gain - ordinary) // 2


def base_training(s, model, name, members):
    index = STATS.index(name)
    level = 5 if camp(s.turn) else 1 + s.facility[index] // 12
    base_level = 6 if s.active == "red" else level
    main, *other, energy = BASE[name][base_level - 1]
    base = dict(zip((name, *SECONDARY[name]), (main, *other), strict=True))
    base["skill_points"] = 5
    flat = dict.fromkeys(TRACKS, 0)
    train_effect = 0
    mood_effect = 0
    friendship = 1.0
    rainbow = False
    for index in members:
        card = model.cards[index]
        slot = model.slots[index]
        for key, val in card.get("flat", {}).items():
            flat[key] += val
        max_bond = s.bonds[slot - 1] == 100
        train_effect += card.get("training", 0) + card.get("level_training", 0) * level
        # Without a skill-effect catalog, learned skills proxy for speed skills.
        train_effect += card.get("speed_skill_training", 0) * min(
            5, s.learned_skill_count
        )
        mood_effect += card.get("mood", 0) + (
            card.get("max_bond_mood", 0) if max_bond else 0
        )
        if max_bond:
            flat["skill_points"] += card.get("max_bond_sp", 0)
        joins_friendship = (
            s.active == "yellow"
            and (not card.get("friend", False) or card.get("group", False))
            or card.get("group", False)
            and s.passion_turns > 0
            or s.bonds[slot - 1] >= 80
            and card.get("type") == name
        )
        if joins_friendship:
            rainbow = True
            friendship *= 1 + card.get("friendship", 0) / 100
            friendship *= 1 + card.get("unique_friendship", 0) / 100
            if max_bond:
                friendship *= 1 + card.get("max_bond_friendship", 0) / 100
            if name == "wit":
                energy += card.get("wit_recovery", 0)
    tree_bonus = dict.fromkeys(TRACKS, 0)
    for piece, value in [(p, 1) for p in s.fragments] + [
        (p, v) for _, p, v in s.crystals
    ]:
        tree_bonus[FRAGMENTS[piece][1]] += value
    mood = 1 + 0.10 * (s.mood - 3) * (1 + mood_effect / 100)
    common = friendship * mood * (1 + train_effect / 100) * (1 + 0.05 * len(members))
    insight = sum(INSIGHT_TRAIN[i] for i in s.levels)
    gains = {}
    for key, amount in base.items():
        raw = (amount + flat[key]) * common * (1 + model.growth.get(key, 0) / 100)
        standard = min(100, math.floor(raw + 1e-9))
        scenario = tree_bonus[key] + (standard + tree_bonus[key]) * insight // 100
        if key in STATS:
            # The export rounds the home and scenario gains independently.
            current = s.stats[STATS.index(key)]
            standard = half_gain(current, standard)
            scenario = half_gain(current + standard, scenario)
        gains[key] = standard + scenario
    if energy < 0:
        energy = math.ceil(energy * (1 - RED_DISCOUNT[s.levels[0]]))
    gains["energy"] = energy
    # Explicit v1 failure curve for unobserved boards, calibrated separately from game previews.
    reserve = s.energy + min(0, energy)
    risk = clamp((40 - reserve) * 0.012, 0, 0.95)
    if name == "wit":
        risk *= 0.65
    risk = clamp(risk - (0.02 if 10 in s.conditions else 0), 0, 1)
    return gains, risk, rainbow


def draw_offer(s, rng, facility=None, double=0):
    if len(s.fragments) >= 8 or s.turn < 3 or s.active:
        return ()
    color = rng.randrange(3)
    weights = [1] * 6
    if facility is not None:
        for key in (facility, *SECONDARY[facility], "skill_points"):
            weights[TRACKS.index(key)] = 4
    kind = rng.choices(range(6), weights)[0]
    n = 2 if len(s.fragments) <= 6 and rng.random() < double else 1
    return (1 + 8 * color + kind,) * n


def sampled_board(s, model, rng):
    if s.turn == FINALE:
        actions = [race(s, model, ())]
        if s.ready:
            actions.extend(
                with_activation((race(activate(s, s.ready), model, ()),), s.ready)
            )
        return actions
    # 100 each, 50 absent, and specialty priority modifies the preferred weight.
    placements = {name: [] for name in STATS}
    for idx, card in enumerate(model.cards):
        weights = [100] * 5 + [50 if not card.get("friend") else 100]
        specialty = card.get("type")
        if specialty in placements:
            weights[STATS.index(specialty)] = (100 + card.get("priority", 0)) * (
                1 + card.get("unique_priority", 0) / 100
            )
        name = rng.choices((*STATS, None), weights)[0]
        if name is not None:
            placements[name].append(idx)
    offers = {name: rng.randrange(2**32) for name in (*STATS, "rest", "outing", "race")}
    actions = []
    for color in (None, s.ready) if s.ready else (None,):
        now = activate(s, color)
        options = []
        spec = model.races.get(now.turn, {})
        if spec.get("mandatory"):
            options.append(
                race(
                    now, model, draw_offer(now, random.Random(offers["race"]), double=1)
                )
            )
        else:
            for name, members in placements.items():
                delta, risk, rainbow = base_training(now, model, name, members)
                chance = (0.45 if name == "wit" else 1) if rainbow else 0
                offer = draw_offer(now, random.Random(offers[name]), name, chance)
                options.append(
                    training(
                        name,
                        delta,
                        risk,
                        offer,
                        support_bonds(model.slots[i] for i in members),
                    )
                )
            options.append(
                rest(now, draw_offer(now, random.Random(offers["rest"]), double=0.19))
            )
            offer = draw_offer(now, random.Random(offers["outing"]), double=0.24)
            if not camp(now.turn):
                options.append(recreation(offer))
                options.extend(outing_actions(now, model, offer))
            if spec.get("optional"):
                options.append(
                    race(
                        now,
                        model,
                        draw_offer(now, random.Random(offers["race"]), double=0.20),
                    )
                )
        actions.extend(with_activation(options, color))
    return actions


def with_activation(actions, color):
    if color is None:
        return actions
    return [
        replace(a, name=f"Absorb {color.title()} + {a.name}", absorb=color)
        for a in actions
    ]


def event_actions(snapshot, model):
    bond_slots = {
        row["support_card_id"]: row["position"]
        for row in snapshot["support_cards"] or []
    }
    actions = []
    if len(snapshot["event_options"]) != 1:
        return actions
    for event in snapshot["event_options"]:
        for choice in event["choice_actions"]:
            branches = choice["branches"]
            key = f'{event["story_id"]}:{choice["choice_id"]}'
            probabilities = model.event_probabilities.get(
                key, [1 / len(branches)] * len(branches)
            )
            if (
                len(probabilities) != len(branches)
                or any(not math.isfinite(p) or p < 0 for p in probabilities)
                or not math.isclose(sum(probabilities), 1)
            ):
                raise ValueError(f"Invalid branch probabilities for {key}")
            outcomes = []
            for probability, branch in zip(probabilities, branches, strict=True):
                bonds = tuple(
                    (bond_slots[e["support_card_id"]], e["amount"])
                    for e in branch["effects"]
                    if e["kind"] == "bond" and e.get("support_card_id") in bond_slots
                )
                outcomes.append(
                    Outcome(
                        probability,
                        branch["deltas"],
                        bonds=bonds,
                        effects=tuple(branch["effects"]),
                    )
                )
            label = (
                choice["button"].title()
                if choice["button"]
                else f'Choice ID {choice["choice_id"]}'
            )
            actions.append(Action(label, tuple(outcomes), turn_cost=0))
    return actions


def root_actions(snapshot, s, model):
    if snapshot["event_options"]:
        return event_actions(snapshot, model)
    if not snapshot["decision_ready"] or s.turn >= FINISH:
        return []
    options = []
    training_seen = any(
        m["available"] and m["kind"] == "training" for m in snapshot["actions"]
    )
    for color in (None, s.ready) if s.ready else (None,):
        now = activate(s, color)
        actions = []
        seen_recreation = False
        for move in snapshot["actions"]:
            if not move["available"]:
                continue
            kind, name = move["kind"], move["name"]
            offer = () if now.active else fragment_ids(move["decoded_fragments"])
            if kind == "training" and move["success_delta"] is not None:
                delta, risk = move["success_delta"], move["failure_probability"]
                if color is not None:
                    indices = tuple(
                        i
                        for i, slot in enumerate(model.slots)
                        if slot in move["training_partner_ids"]
                    )
                    delta, risk, _ = base_training(now, model, name, indices)
                if risk is not None:
                    actions.append(
                        training(
                            name,
                            delta,
                            risk,
                            offer,
                            support_bonds(
                                move["training_partner_ids"], move["hint_partner_ids"]
                            ),
                        )
                    )
            elif kind == "camp_rest":
                actions.append(camp_rest(offer))
            elif kind == "rest":
                actions.append(rest(now, offer))
            elif kind == "recreation" and not seen_recreation and not camp(now.turn):
                seen_recreation = True
                group_offer = (
                    ()
                    if now.active
                    else (offer or fragment_ids(snapshot["recreation_fragments"]))
                )
                actions.append(recreation(group_offer))
                actions.extend(outing_actions(now, model, group_offer))
            elif kind == "race_entry":
                action = race(now, model, offer)
                if not training_seen and now.turn not in model.races:
                    # Objective gate observed, but its exact race is not configured.
                    action = replace(
                        action,
                        outcomes=tuple(
                            replace(x, gains=dict(x.gains, energy=0))
                            for x in action.outcomes
                        ),
                    )
                actions.append(action)
        options.extend(with_activation(actions, color))
    return options


def effective_stat(value):
    return value - 0.5 * max(0, value - STAT_SOFT_CAP)


def stat_utility(value, target, surplus_weight):
    difference = effective_stat(value) - effective_stat(target)
    return difference if difference < 0 else surplus_weight * difference


def utility(s, model):
    # Career-end objective. Once a minimum is met, only the configured surplus value applies.
    return (
        model.sp_weight * s.sp
        + model.hint_weight * sum(level for _, level in s.hints)
        - 0.02 * s.fan_shortfall
        - sum(model.chain_value.get(card_id, 0) for card_id in s.dead_chains)
        + sum(
            model.weights[key]
            * stat_utility(value, model.targets[key], model.surplus_weight)
            for key, value in zip(STATS, s.stats, strict=True)
        )
    )


def continuation(s, model):
    if s.turn >= FINISH:
        return utility(s, model)
    # Short-horizon residual value. Energy is valuable for subsequent boards;
    # near the finale the pressure to preserve it falls.
    remaining = FINISH - s.turn
    bond_value = sum(min(80, b) for b in s.bonds) * 0.028 * min(remaining / 16, 1)
    early_weight = model.junior_bond_weight * clamp(
        (2 * JUNIOR_END + 1 - s.turn) / JUNIOR_END, 0, 1
    )
    bond_value += early_weight * sum(
        min(80, s.bonds[slot - 1])
        for card, slot in zip(model.cards, model.slots, strict=True)
        if card.get("type") in STATS
    )
    fragment_value = 1.5 * len(s.fragments) + (4 if s.ready else 0)
    energy_value = 0.28 * min(s.energy, 60) + 0.14 * max(0, s.energy - 60)
    return (
        utility(s, model)
        + bond_value
        + (energy_value + 2 * (s.mood - 3) + fragment_value) * min(remaining / 3, 1)
        + wisdom_and_outing_value(s, model, remaining)
        + sum(s.facility) * 0.10 * min(remaining / 12, 1)
        + (
            model.practice_perfect_tail_value * remaining / 77
            if 10 in s.conditions
            else 0
        )
    )


def wisdom_and_outing_value(s, model, remaining):
    # Residual value for the quick policy, in utility per forecast training.
    training_turns = min(remaining, 24) * 0.60
    insight = sum(INSIGHT_TRAIN[level] for level in s.levels)
    red = RED_DISCOUNT[s.levels[0]]
    value = training_turns * (0.22 * insight + 5.6 * red)
    if model.progenitors_slot is not None:
        bond = s.bonds[model.progenitors_slot - 1]
        progress = (
            model.progenitors_unlock_bond
            if s.group_outings_unlocked
            else min(bond, model.progenitors_unlock_bond)
        )
        unlocked = 8 if s.group_outings_unlocked else 0
        value += (0.85 * progress + unlocked) * min(remaining / 24, 1)
    return value


@lru_cache(maxsize=65536)
def red_readiness(turns, colors, ready=None, forced_races=0):
    """Approximate best chance of having Red ready on the checkpoint turn.

    The proxy board offers two single-fragment moves and one double, with
    independent uniform offer colors. A double contains identical fragments.
    A scheduled objective race offers one double. Each bit in forced_races
    marks a race-only turn, with the current turn in the lowest bit.
    This small DP supplies a policy heuristic, not the rollout probabilities.
    """
    if ready == "red":
        return 1.0  # Can hold it until the race.
    if turns == 0:
        return 0.0
    if ready:
        return red_readiness(turns - 1, (), forced_races=forced_races >> 1)
    if len(colors) == 8 or turns * 2 < 8 - len(colors):
        return 0.0

    def after_offer(color, count):
        next_colors = colors + (color,) * min(count, 8 - len(colors))
        if len(next_colors) < 8:
            return red_readiness(turns - 1, next_colors, forced_races=forced_races >> 1)
        possible = wisdom_candidates(next_colors)
        if possible == ("red",):
            return 1.0
        retry = red_readiness(turns - 1, (), "other", forced_races >> 1)
        return (1 + retry) / 2 if "red" in possible else retry

    doubles = [after_offer(color, 2) for color in COLORS]
    if forced_races & 1:
        return sum(doubles) / 3
    singles = [after_offer(color, 1) for color in COLORS]
    return sum(max(a, b, c) for a in singles for b in singles for c in doubles) / 27


def race_guidance(s, model, checkpoint, forced_races):
    if s.turn > checkpoint:
        return 0.0
    base_stat, sp = FINALE_REWARD if checkpoint == FINALE else YEAR_END[checkpoint][1:]
    # Approximate the utility of the race bonus, excluding insight-level awards.
    ratio = 1 + model.race_bonus / 100
    ordinary = int(base_stat * ratio)
    boosted = int(base_stat * ratio * 1.35)
    bonus = 0.35 * ratio * model.sp_weight * sp
    for key, value, cap in zip(STATS, s.stats, model.caps, strict=True):
        before, after = ordinary, boosted
        if checkpoint == FINALE:
            before, after = half_gain(value, before), half_gain(value, after)
        target = model.targets[key]
        bonus += model.weights[key] * (
            stat_utility(min(cap, value + after), target, model.surplus_weight)
            - stat_utility(min(cap, value + before), target, model.surplus_weight)
        )
    turns = checkpoint - s.turn
    if s.active:
        chance = (
            float(s.active == "red")
            if not turns
            else red_readiness(turns - 1, (), forced_races=forced_races >> 1)
        )
    else:
        chance = red_readiness(
            turns, tuple(map(fragment_color, s.fragments)), s.ready, forced_races
        )
    return bonus * chance * (model.junior_red_weight if checkpoint == JUNIOR_END else 1)


def expected_one(s, action, model, seed, checkpoint=None, forced_races=0):
    total = 0.0
    for outcome in action.outcomes:
        if outcome.weight:
            next_state = apply(s, action, outcome, model, random.Random(seed))
            score = continuation(next_state, model)
            if trained_with_progenitors(outcome, model):
                # The fast policy uses a small event premium. The rollout itself
                # samples the event and chooses a color if it occurs.
                if s.turn >= 3:
                    score += fragment_event_chance(s, model) * 2
            if checkpoint is not None:
                score += race_guidance(
                    next_state, model, checkpoint, forced_races >> action.turn_cost
                )
            total += outcome.weight * score
    return total


def trained_with_progenitors(outcome, model):
    return (
        outcome.facility is not None
        and model.progenitors_slot is not None
        and any(partner == model.progenitors_slot for partner, _ in outcome.bonds)
    )


def fragment_event_chance(s, model):
    if s.passion_turns:
        return 1.0
    return min(
        1.0, model.progenitors_fragment_chance * (1 + BLUE_EVENT_BONUS[s.levels[1]])
    )


def play_turn(s, action, model, rng, checkpoint, forced_races):
    """Resolve a command, then its possible Progenitors after-training event."""
    outcome = draw_outcome(action, rng)
    after = apply(s, action, outcome, model, rng)
    slot = model.progenitors_slot
    if not trained_with_progenitors(outcome, model):
        return after

    if (
        not s.group_outings_unlocked
        and after.bonds[slot - 1] >= model.progenitors_unlock_bond
        and rng.random() < model.progenitors_unlock_chance
    ):
        gains = {
            stat: half_gain(value, 6)
            for stat, value in zip(STATS, after.stats, strict=True)
        }
        gains["skill_points"] = 12
        unlock = Outcome(1, gains, bonds=((slot, 5),))
        action = Action("Goddess See, Goddess Do", (unlock,), turn_cost=0)
        unlocked = apply(after, action, unlock, model, rng)
        return replace(unlocked, group_outings_unlocked=True, passion_turns=3)

    if s.turn < 3 or rng.random() >= fragment_event_chance(
        activate(s, action.absorb), model
    ):
        return after
    has_room = not (s.active or action.absorb or len(after.fragments) == 8)
    refresh_passion = (
        after.group_outings_unlocked
        and not s.passion_turns
        and rng.random() < model.progenitors_passion_chance
    )
    if refresh_passion:
        after = replace(after, passion_turns=3)
    return choose_progenitors_fragment(
        after, model, rng, has_room, checkpoint, forced_races >> 1
    )


def choose_progenitors_fragment(after, model, rng, has_room, checkpoint, forced_races):
    """Choose among the event's colors, averaging a possible Wisdom tie."""
    kind = rng.randrange(len(TRACKS))
    seed = rng.getrandbits(32)
    side_gains = (("skill_points", 4), ("speed", 4), ("stamina", 4))
    candidates = []
    for color, (key, amount) in enumerate(side_gains):
        if key in STATS:
            amount = half_gain(after.stats[STATS.index(key)], amount)
        gains = {key: amount}
        if not has_room:
            gains["skill_points"] = gains.get("skill_points", 0) + 4
        offer = (1 + 8 * color + kind,) if has_room else ()
        option = Outcome(1, gains, offer, ((model.progenitors_slot, 5),))
        state = apply(
            after,
            Action("A Change of Pace with the Goddesses", (option,), turn_cost=0),
            option,
            model,
            random.Random(seed),
        )
        # The game resolves a color tie after the player picks a fragment.
        wisdoms = (
            wisdom_candidates(tuple(map(fragment_color, state.fragments)))
            if len(after.fragments) == 7 and offer
            else (state.ready,)
        )
        score = 0.0
        for ready in wisdoms:
            possible = replace(state, ready=ready)
            score += continuation(possible, model)
            if checkpoint is not None:
                score += race_guidance(possible, model, checkpoint, forced_races)
        score /= len(wisdoms)
        candidates.append((score, state))
    best_score = max(score for score, _ in candidates)
    return rng.choice([state for score, state in candidates if score == best_score])


def draw_outcome(action, rng):
    return rng.choices(action.outcomes, [x.weight for x in action.outcomes])[0]


def forecast_targets(states, targets):
    shortfalls = [
        tuple(
            max(0, targets[key] - value)
            for key, value in zip(STATS, s.stats, strict=True)
        )
        for s in states
    ]
    return {
        "mean_shortfall": dict(
            zip(STATS, map(statistics.mean, zip(*shortfalls)), strict=True)
        ),
        "all_targets_rate": statistics.mean(not any(row) for row in shortfalls),
    }


def rollout_schedule(start, end, model, checkpoint, forecast_finish):
    """Give each simulated turn its next race and a bitmask of forced race turns."""
    schedule = {}
    for turn in range(start, end):
        race_turn = checkpoint
        if forecast_finish:
            # Keep career forecasts affordable. Earlier moves still affect the
            # tree through their actual simulated transitions.
            race_turn = next(
                (race for race in RACE_CHECKPOINTS if 0 <= race - turn <= 8), None
            )
        forced = 0
        if race_turn is not None:
            for future in range(turn, race_turn):
                if model.races.get(future, {}).get("mandatory"):
                    forced |= 1 << (future - turn)
        schedule[turn] = race_turn, forced
    return schedule


def rank(
    snapshot,
    config,
    *,
    horizon=4,
    samples=96,
    seed=1,
    through_year_end=False,
    forecast_finish=False,
):
    """Rank current actions by Monte Carlo rollout with a board-aware one-step policy."""
    if samples < 2 or horizon < 1:
        raise ValueError("horizon must be positive and samples must be at least 2")
    model = make_model(snapshot, config)
    start = initial_state(snapshot, random.Random(seed))
    actions = root_actions(snapshot, start, model)
    if not actions:
        return {
            "status": "no modeled decision in this snapshot",
            "turn": start.turn,
            "rankings": [],
        }
    checkpoint = (
        next((turn for turn in RACE_CHECKPOINTS if turn >= start.turn), None)
        if through_year_end or forecast_finish
        else None
    )
    end = (
        checkpoint + 1 if checkpoint is not None else min(FINISH, start.turn + horizon)
    )
    if checkpoint == JUNIOR_END:
        end += model.junior_extra_turns
    if forecast_finish:
        end = FINISH
    schedule = rollout_schedule(start.turn, end, model, checkpoint, forecast_finish)
    year_end = checkpoint in YEAR_END
    seeds = random.Random(seed).sample(range(2**32), samples)
    outcomes = []
    for index, action in enumerate(actions):
        scores = []
        states = []
        absorptions = []
        first_absorptions = []
        red_at_race = 0
        for trial in seeds:
            # Paired uncertainty for all root actions. Separate RNGs per simulated turn
            # keep different action branches from shifting the next board's random draws.
            state = initial_state(snapshot, random.Random(trial))
            first = root_actions(snapshot, state, model)[index]
            first_absorption = state.turn if first.absorb else None
            rng = random.Random(trial ^ 0x5EED)
            count = int(
                checkpoint is not None
                and state.turn < checkpoint
                and first.absorb is not None
            )
            if state.turn == checkpoint and first.turn_cost:
                red_at_race += (first.absorb or state.active) == "red"
            state = play_turn(state, first, model, rng, *schedule[state.turn])
            while state.turn < end:
                step_seed = (trial << 8) + state.turn
                board = sampled_board(state, model, random.Random(step_seed))
                race_turn, forced = schedule[state.turn]
                choice = max(
                    board,
                    key=lambda a: expected_one(
                        state,
                        a,
                        model,
                        step_seed + 17,
                        race_turn,
                        forced,
                    ),
                )
                if checkpoint is not None and state.turn < checkpoint:
                    count += choice.absorb is not None
                elif state.turn == checkpoint:
                    red_at_race += (choice.absorb or state.active) == "red"
                if first_absorption is None and choice.absorb:
                    first_absorption = state.turn
                rng = random.Random(step_seed + 29)
                state = play_turn(state, choice, model, rng, race_turn, forced)
            scores.append(continuation(state, model))
            states.append(state)
            absorptions.append(count)
            if first_absorption is not None:
                first_absorptions.append(first_absorption)
        race_metrics = {}
        if checkpoint is not None:
            race_metrics = {
                "red_at_race_rate": red_at_race / samples,
                "mean_absorptions_before_race": statistics.mean(absorptions),
            }
            if year_end:
                race_metrics["red_at_year_end_rate"] = race_metrics["red_at_race_rate"]
                race_metrics["mean_absorptions_before_year_end"] = race_metrics[
                    "mean_absorptions_before_race"
                ]
        if forecast_finish:
            race_metrics.update(
                mean_first_absorption_turn=(
                    statistics.mean(first_absorptions) if first_absorptions else None
                ),
                absorption_rate=len(first_absorptions) / samples,
            )
        outcomes.append((action, scores, states, race_metrics))
    outcomes.sort(key=lambda row: statistics.mean(row[1]), reverse=True)
    best_scores = outcomes[0][1]
    start_score = (
        utility(start, model) if forecast_finish else continuation(start, model)
    )
    return {
        "status": "ranked",
        "turn": start.turn,
        "sample_count": samples,
        "seed": seed,
        "horizon": end - start.turn,
        "last_simulated_turn": end - 1,
        "forecast_finish": forecast_finish,
        "race_checkpoint": checkpoint,
        "year_end_checkpoint": checkpoint if year_end else None,
        "targets": model.targets,
        "unknown_card_ids": model.unknown_cards,
        "warnings": [
            "Future boards and the cutoff value are approximations.",
            "Unspecified event-branch probabilities are uniform; unmapped effects are unscored.",
            "Race wins are assumed. Unlisted optional races and most random support events are not modeled.",
            "Progenitors unlock and ordinary fragment rates are estimates.",
        ],
        "rankings": [
            {
                "action": action.name,
                "score": statistics.mean(scores) - start_score,
                "behind_best": statistics.mean(
                    a - b for a, b in zip(best_scores, scores)
                ),
                "paired_se": statistics.stdev(
                    a - b for a, b in zip(best_scores, scores)
                )
                / math.sqrt(samples),
                "mean_stats": {
                    name: statistics.mean(s.stats[i] for s in states)
                    for i, name in enumerate(STATS)
                },
                "mean_sp": statistics.mean(s.sp for s in states),
                "mean_energy": statistics.mean(s.energy for s in states),
                "mean_friendship_ready_supports": statistics.mean(
                    sum(
                        s.bonds[slot - 1] >= 80
                        for card, slot in zip(model.cards, model.slots, strict=True)
                        if card.get("type") in STATS
                    )
                    for s in states
                ),
                **race_metrics,
                **(forecast_targets(states, model.targets) if forecast_finish else {}),
                "expected_immediate_gains": {
                    key: sum(o.weight * o.gains.get(key, 0) for o in action.outcomes)
                    for key in sorted({k for o in action.outcomes for k in o.gains})
                },
            }
            for action, scores, states, race_metrics in outcomes
        ],
    }


def parse_targets(values):
    return dict(zip(STATS, (int(v) for v in values.split(",")), strict=True))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "path", type=Path, help="umadump ZIP, career/turns folder or turn JSON"
    )
    parser.add_argument(
        "--catalog", type=Path, action="append", default=[],
        help="load a support/trainee catalog overlay (repeatable)",
    )
    parser.add_argument("--trainee-route", help="select an alternate race route for this trainee")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).with_name("champions_meeting.json"),
    )
    parser.add_argument(
        "--targets", help="five minimums in Speed,Stamina,Power,Guts,Wit order"
    )
    parser.add_argument(
        "--turn", type=int, help="replay the last actionable snapshot for one turn"
    )
    parser.add_argument(
        "--story-id",
        type=int,
        help="replay the latest ranked occurrence of an event story",
    )
    parser.add_argument(
        "--horizon",
        type=int,
        default=4,
        help="rollout turns when no race cutoff is selected",
    )
    parser.add_argument(
        "--through-year-end",
        action="store_true",
        help="plan through the next scenario race, with Wisdom timing guidance",
    )
    parser.add_argument(
        "--forecast-finish",
        action="store_true",
        help="score sampled careers at the finale and show stat shortfalls",
    )
    parser.add_argument("--samples", type=int, default=96)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--json", action="store_true", help="emit ranking as JSON")
    args = parser.parse_args(argv)
    if args.watch and (args.turn is not None or args.story_id is not None):
        parser.error("--turn and --story-id are for replay")
    try:
        config = json.loads(args.config.read_text(encoding="utf-8"))
        for path in args.catalog:
            overlay = json.loads(path.read_text(encoding="utf-8"))
            config.update(merge_catalogs(config, overlay))
        if args.trainee_route is not None:
            config["trainee_route"] = args.trainee_route
        if args.targets:
            config["targets"] = parse_targets(args.targets)
        if args.watch:
            sources = watch_snapshots(args.path)
        else:
            candidates = [
                (name, state)
                for name, state in iter_snapshots(args.path)
                if (args.turn is None or state["turn"] == args.turn)
                and (
                    args.story_id is None
                    or any(
                        event["story_id"] == args.story_id and event["choice_actions"]
                        for event in state["event_options"]
                    )
                )
            ]
            if not candidates:
                raise ValueError("No matching snapshot or modeled event choices")
            if args.turn is None:
                sources = candidates[-1:]
            else:
                actionable = [
                    row
                    for row in candidates
                    if row[1]["decision_ready"]
                    or row[1]["decision_kind"] == "event_choice"
                ]
                sources = (actionable or candidates)[-1:]
        last_state = None
        for name, state in sources:
            if state == last_state:
                continue
            last_state = state
            result = rank(
                state,
                config,
                horizon=args.horizon,
                samples=args.samples,
                seed=args.seed,
                through_year_end=args.through_year_end,
                forecast_finish=args.forecast_finish,
            )
            if args.json:
                print(json.dumps({"source": name, **result}), flush=True)
            else:
                print(
                    f'Turn {result["turn"]} | {name} | {result["status"]}', flush=True
                )
                if result["rankings"]:
                    print(
                        f'Model horizon {result["horizon"]} turns (through turn {result["last_simulated_turn"]}), '
                        f'{result["sample_count"]} paired rollouts per action'
                    )
                    if result["unknown_card_ids"]:
                        print(
                            f'Cards using neutral support data {result["unknown_card_ids"]}'
                        )
                    checkpoint = result["race_checkpoint"]
                    race_columns = (
                        f' {"Red @ race":>10} {"Absorbs before":>14}'
                        if checkpoint is not None
                        else ""
                    )
                    show_friendship = result["turn"] <= 2 * JUNIOR_END
                    friendship_column = f' {"Bond >=80":>10}' if show_friendship else ""
                    finish_columns = (
                        f' {"All goals":>10}  Shortfall (Spd/Sta/Pow/Guts/Wit)'
                        if args.forecast_finish
                        else ""
                    )
                    print(
                        f'{"Action":<37} {"Utility":>9} {"Gap":>8} {"Pair SE":>8} '
                        f'{"Mean SP":>9} {"Energy":>8}{friendship_column}{race_columns}'
                        f"{finish_columns}"
                    )
                    for row in result["rankings"]:
                        race_columns = (
                            f' {row["red_at_race_rate"]:>10.1%}'
                            f' {row["mean_absorptions_before_race"]:>14.2f}'
                            if checkpoint is not None
                            else ""
                        )
                        friendship_column = (
                            f' {row["mean_friendship_ready_supports"]:>10.2f}'
                            if show_friendship
                            else ""
                        )
                        finish_columns = ""
                        if args.forecast_finish:
                            gaps = "/".join(
                                f'{row["mean_shortfall"][key]:.0f}' for key in STATS
                            )
                            finish_columns = (
                                f' {row["all_targets_rate"]:>10.1%}  {gaps}'
                            )
                        print(
                            f'{row["action"]:<37} {row["score"]:>9.2f} {row["behind_best"]:>8.2f} '
                            f'{row["paired_se"]:>8.2f} {row["mean_sp"]:>9.1f} {row["mean_energy"]:>8.1f}'
                            f"{friendship_column}{race_columns}{finish_columns}"
                        )
                    sys.stdout.flush()
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, TypeError, KeyError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
