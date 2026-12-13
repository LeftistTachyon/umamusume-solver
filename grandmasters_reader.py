"""Read Grandmasters move previews from Werseter/umadump career snapshots.

Python 3.10+, standard library only. This module consumes exported files.

    python grandmasters_reader.py turns.zip
    python grandmasters_reader.py "path/to/career/turns" --watch
    python grandmasters_reader.py "path/to/career/turns" --watch --json

Solver API: parse_snapshot(mapping) normalizes one decoded snapshot.
iter_snapshots(path) replays a snapshot, turns directory, career directory or
ZIP. watch_snapshots(path, interval=...) yields the latest complete snapshot
and subsequent revisions from one career directory. Both iterators yield
(source_name, state). With --json, each stdout line is one state object.

The default display compares consecutive snapshots of the same career
and skips identical revisions.
Use --support-names with a JSON object mapping card IDs to display names to
label additional decks. The reader can identify unnamed cards by slot and ID.
A matching preview identifies a candidate action by its visible changes.

For each move, success_delta is the exported preview (home plus Venus
deltas). success_probability is conditional on selecting that training.
A preview describes the immediate successful action, with stochastic events,
failure penalties, and the next board outside its scope. A null preview means
the exporter did not provide one. Payload fields with uncertain semantics
remain in their original representation.
The recreation_fragments field holds offers exported for Recreation as a
category, without a specific home command ID.
Recreation reward references are published values, separate from the live
command previews. Facility progress contains level-based bounds when the
export omits point counters.
During events, event_options reports the exported choice entries. Reward
previews can be attached from umadump's companion events.json or log.json.
Each choice_actions entry groups the decoded deltas and effects by outcome
branch. The export does not supply branch probabilities.
decision_kind distinguishes an event choice from the ordinary turn menu.
insight retains the exact ordered fragment and crystal slots, plus the
available and active Wisdom state.

Schema references:
https://github.com/Werseter/umadump/blob/master/json_encoders/career.py
https://github.com/Werseter/umadump/blob/master/game_structs/enums.py
https://github.com/KevinVG207/UmaLauncher/blob/main/umalauncher/constants.py
https://github.com/KevinVG207/UmaLauncher/tree/main/umalauncher/_assets/gm
https://gametora.com/umamusume/grand-masters
https://gametora.com/umamusume/supports/30137-ancestors-guides
https://gamewith.jp/uma-musume/article/show/392647
"""

import argparse
from collections import defaultdict
import json
from math import isfinite
from pathlib import Path, PurePosixPath
import re
import sys
import time
from zipfile import BadZipFile, ZipFile

STAT_FIELDS = {
    "speed": "speed",
    "stamina": "stamina",
    "power": "power",
    "guts": "guts",
    "wit": "wiz",
}
PARAMETERS = {
    1: "speed",
    2: "stamina",
    3: "power",
    4: "guts",
    5: "wit",
    10: "energy",
    20: "motivation",
    30: "skill_points",
}
TRAINING_IDS = {
    101: "speed",
    105: "stamina",
    102: "power",
    103: "guts",
    106: "wit",
    601: "speed",
    602: "stamina",
    603: "power",
    604: "guts",
    605: "wit",
}
COMMAND_KINDS = {
    1: "training",
    2: "meal",
    3: "recreation",
    4: "race_entry",
    6: "camp",
    7: "rest",
    8: "infirmary",
    10: "live",
}
CAMP_REST_ID = 304
CAMP_REST_NAME = "Rest + Recreation"
CAMP_REST_GAINS = {"energy": 40, "motivation": 1}
PHASES = {
    0: "none",
    1: "turn_start",
    2: "race",
    3: "race_in_game",
    4: "race_result",
    5: "turn_end",
    6: "minigame",
    11: "factor_select",
    12: "venus_race_top",
    13: "venus_race_paddock",
    14: "venus_race_in_game",
    15: "venus_race_result",
    20: "factor_lottery_end",
}
SNAPSHOT_NAME = re.compile(r"turn_(\d+)(?:_(\d+))?\.json")
# UmaLauncher's numbered fragment icons identify these color/type combinations.
FRAGMENT_TYPES = (*STAT_FIELDS, "skill_points")
FRAGMENTS = {
    start + offset: (color, kind)
    for start, color in ((1, "red"), (9, "blue"), (17, "yellow"))
    for offset, kind in enumerate(FRAGMENT_TYPES)
}
# Names for the cards in the example deck. The snapshots supply card IDs.
SUPPORT_NAMES = {
    30010: "Fine Motion",
    30034: "Rice Shower",
    30101: "Agnes Tachyon",
    30107: "Maruzensky",
    30134: "Mejiro Ramonu",
    30137: "Progenitors and Guides",
}
NPC_NAMES = {102: "Director Akikawa"}
MOOD_NAMES = {1: "Awful", 2: "Bad", 3: "Normal", 4: "Good", 5: "Great"}
# Permanent facility thresholds. Camp and Wisdom can change the displayed
# training level without moving these thresholds.
FACILITY_THRESHOLDS = (0, 12, 24, 36, 48)
GODDESS_NAMES = {9040: "Darley Arabian", 9041: "Godolphin Barb", 9042: "Byerley Turk"}
GODDESS_COLORS = {9040: "red", 9041: "blue", 9042: "yellow"}
OUTING_SOURCE = "https://gametora.com/umamusume/supports/30137-ancestors-guides"
# Published level-50 figures, before applying the trainee's current caps.
PROGENITOR_OUTINGS = {
    9040: {
        "event": "A Journey with Greatness",
        "deltas": {"energy": 45, "motivation": 1, "skill_points": 24, "bond": 5},
        "hints": {"Straightaway Adept": 1, "Uma Stan": 1},
    },
    9041: {
        "event": "Almost like Magic",
        "deltas": {"energy": 32, "motivation": 1, "speed": 12, "wit": 12, "bond": 5},
        "hints": {"Productive Plan": 1, "Countermeasure": 1},
        "cures_negative_conditions": True,
    },
    9042: {
        "event": "The Cyclone's Strength",
        "deltas": {
            "energy": 32,
            "max_energy": 4,
            "motivation": 1,
            "stamina": 8,
            "power": 8,
            "guts": 8,
            "bond": 5,
        },
        "hints": {"Deep Breaths": 1, "All I've Got": 1},
    },
}
PROGENITOR_FOLLOWUPS = (
    {
        "outing_number": 4,
        "event": "From Goddesses to Students",
        "choices": [
            {"energy": 45, "motivation": 1, "bond": 5, **dict.fromkeys(STAT_FIELDS, 9)},
            {"energy": 45, "motivation": 1, "bond": 5, "speed": 24, "wit": 24},
            {
                "energy": 45,
                "motivation": 1,
                "bond": 5,
                "stamina": 15,
                "power": 15,
                "guts": 15,
            },
        ],
    },
    {
        "outing_number": 5,
        "event": "From Students to You",
        "deltas": {
            "energy": 52,
            "motivation": 1,
            "bond": 5,
            "skill_points": 36,
            **dict.fromkeys(STAT_FIELDS, 9),
        },
        "hints": {"Divine Speed": 3},
        "condition": "Pure Passion",
    },
)


def _recreation_options(actions, card_ids, partner_state):
    menu_available = any(
        move["kind"] == "recreation" and move["available"] for move in actions
    )
    supports = []
    followups = None
    for row in partner_state or []:
        slot = row["training_partner_id"]
        if slot not in card_ids:
            continue
        card_id = card_ids[slot]
        group = row.get("group_outing_info_array") or []
        if card_id == 30137:
            step = row.get("story_step") or 0
            completed = {
                target.get("chara_id") for target in group if target.get("story_step")
            }
            followups = {
                "support_card_id": card_id,
                "support_level": 50,
                "support_slot": slot,
                "source": OUTING_SOURCE,
                "story_step": step,
                "outing_flag": bool(row.get("is_outing")),
                "available": (
                    menu_available
                    and bool(row.get("is_outing"))
                    and GODDESS_NAMES.keys() <= completed
                    and 0 <= step < len(PROGENITOR_FOLLOWUPS)
                ),
                "events": [
                    {**event, "support_slot": slot} for event in PROGENITOR_FOLLOWUPS
                ],
            }
        for target in group or [row]:
            member = target.get("chara_id") if group else None
            reference = PROGENITOR_OUTINGS.get(member) if card_id == 30137 else None
            supports.append(
                {
                    "support_slot": slot,
                    "support_card_id": card_id,
                    "group_member_id": member,
                    "group_member_name": GODDESS_NAMES.get(member),
                    "outing_flag": target.get("is_outing"),
                    "story_step": target.get("story_step"),
                    "reward_reference": (
                        {**reference, "support_level": 50, "source": OUTING_SOURCE}
                        if reference and target.get("story_step") == 0
                        else None
                    ),
                }
            )
    return {
        "menu_available": menu_available,
        "trainee": {"observable_outcome": None},
        "supports": supports,
        "followup_reward_reference": followups,
    }


def _facility_progress(levels):
    progress = {}
    for row in levels or []:
        command_id, level = row["command_id"], row["level"]
        if (
            not 101 <= command_id <= 106
            or command_id not in TRAINING_IDS
            or not 1 <= level <= 5
        ):
            continue
        minimum = FACILITY_THRESHOLDS[level - 1]
        next_threshold = FACILITY_THRESHOLDS[level] if level < 5 else None
        progress[TRAINING_IDS[command_id]] = {
            "level": level,
            "points": None,
            "next_level_at": next_threshold,
            "points_remaining_bounds": (
                [1, next_threshold - minimum] if next_threshold is not None else None
            ),
        }
    return progress


def _rows(section, field, key):
    """Group exported rows one-to-many, without assuming unique offers."""
    grouped = defaultdict(list)
    for row in section.get(field) or []:
        grouped[row[key]].append(row)
    return grouped


def _event_key(turn, event):
    contents = event.get("event_contents_info") or {}
    return (
        turn,
        event.get("event_id"),
        event.get("story_id"),
        event.get("chara_id"),
        contents.get("support_card_id"),
    )


def _event_options(events):
    options = []
    for event in events:
        contents = event.get("event_contents_info") or {}
        options.append(
            {
                "event_id": event.get("event_id"),
                "story_id": event.get("story_id"),
                "chara_id": event.get("chara_id"),
                "support_card_id": contents.get("support_card_id"),
                "choices": contents.get("choice_array") or [],
                "reward_previews": None,
                "choice_actions": [],
                "title": None,
                "event_source": "pending_snapshot",
            }
        )
    return options


def _choice_catalog(log):
    indexed = defaultdict(list)
    cursor = log.get("cursor") or {}
    active_sequence = cursor.get("current_event_sequence")
    active = None
    events = log.get("events") or []
    observations = [(item, None) for item in log.get("choice_observations") or []]
    for entry in events:
        observations.extend(
            (item, entry) for item in entry.get("choice_observations") or []
        )
    for observation, entry in observations:
        event = observation.get("event")
        turn = observation.get("turn")
        rewards = observation.get("choice_reward_array")
        if (
            turn is not None
            and isinstance(event, dict)
            and isinstance(rewards, list)
            and rewards
        ):
            matches = indexed[_event_key(turn, event)]
            if rewards not in matches:
                matches.append(rewards)
            if (
                active_sequence is None
                or observation.get("event_sequence") != active_sequence
                or turn != cursor.get("turn")
            ):
                continue
            boundary = observation.get("after_sequence")
            if not isinstance(boundary, int):
                continue
            if entry is not None:
                later = any(
                    record["sequence"] > boundary
                    for field in ("effects", "selections")
                    for record in entry.get(field) or []
                )
            else:
                later = any(
                    record.get("event_sequence") == active_sequence
                    and record["sequence"] > boundary
                    for record in log.get("entries") or []
                )
            if not later and (active is None or boundary > active["boundary"]):
                active = {
                    "event": event,
                    "turn": turn,
                    "phase": observation.get("playing_state"),
                    "title": cursor.get("event_title"),
                    "boundary": boundary,
                }
    return (indexed, active) if indexed else None


def _choice_actions(option, rewards):
    grouped = defaultdict(list)
    event_key = option["support_card_id"], option["story_id"]
    rice_start = event_key == (30034, 830034001)
    fine_start = event_key == (30010, 830010001)
    buttons = (
        {1: "top", 2: "bottom"}
        if rice_start
        else {1: "top", 2: "middle", 3: "bottom"} if fine_start else {}
    )
    for reward in rewards or []:
        deltas = defaultdict(int)
        effects = []
        for gain in reward.get("gain_param_array") or []:
            display = gain["display_id"]
            target, value = gain["effect_value_0"], gain["effect_value_1"]
            if display == 1 and target in PARAMETERS:
                deltas[PARAMETERS[target]] += value
            elif display == 4:
                effect = {"kind": "bond", "target_id": target, "amount": value}
                if rice_start and target == 1030:
                    effect["support_card_id"] = 30034
                if fine_start and target == 1022:
                    effect["support_card_id"] = 30010
                effects.append(effect)
            elif display == 6:
                effect = {"kind": "skill_hint", "skill_id": target, "levels": value}
                if rice_start and target == 201202:
                    effect["name"] = "Passing Pro"
                effects.append(effect)
            elif display == 12 and rice_start:
                effects.append({"kind": "end_support_chain", "support_card_id": 30034})
            elif display == 9 and target == 10 and fine_start:
                effects.append(
                    {
                        "kind": "gain_condition",
                        "condition_id": 10,
                        "name": "Practice Perfect",
                    }
                )
            else:
                effects.append({"kind": "unmapped", **gain})
        grouped[reward["select_index"]].append(
            {"deltas": dict(deltas), "effects": effects}
        )

    return [
        {
            "choice_id": choice_id,
            "button": buttons.get(choice_id),
            "chain_continues": (
                choice_id == 1 if rice_start and choice_id in (1, 2) else None
            ),
            "branches": branches,
        }
        for choice_id, branches in sorted(grouped.items())
    ]


def _attach_event_rewards(state, catalog, *, allow_active=False):
    if not catalog:
        return state
    indexed, active = catalog
    events = state["pending_events"]
    from_log = (
        allow_active
        and active
        and state["decision_ready"]
        and state["turn"] == active["turn"]
        and state["phase"].replace("_", "").lower() == (active["phase"] or "").lower()
    )
    if from_log:
        events = [active["event"]]
    elif not events:
        return state

    options = []
    for event, option in zip(events, _event_options(events), strict=True):
        matches = indexed.get(_event_key(state["turn"], event), [])
        # Repeated events in the same turn can have different reward caches.
        rewards = matches[0] if len(matches) == 1 else None
        options.append(
            {
                **option,
                "reward_previews": rewards,
                "choice_actions": _choice_actions(option, rewards),
                "title": active["title"] if from_log else None,
                "event_source": "active_event_log" if from_log else "pending_snapshot",
            }
        )
    result = {
        **state,
        "event_options": options,
        "decision_kind": (
            "event_choice"
            if any(len(option["choice_actions"]) > 1 for option in options)
            else "event"
        ),
    }
    if from_log:
        result.update(
            decision_ready=False,
            actions=[{**move, "available": False} for move in state["actions"]],
            recreation={**state["recreation"], "menu_available": False},
        )
    return result


def _move(command, scenario_commands, fragment_offers, disabled, decision_ready, chara):
    kind = COMMAND_KINDS.get(command["command_type"], "unknown")
    command_id = command["command_id"]
    if kind == "recreation" and command_id == CAMP_REST_ID:
        kind = "camp_rest"
    name = (
        TRAINING_IDS.get(command_id, f"training_{command_id}")
        if kind == "training"
        else kind
    )
    offers = fragment_offers.get(command_id, [])
    delta = defaultdict(int)
    for part in [command, *scenario_commands.get(command_id, [])]:
        for row in part.get("params_inc_dec_info_array") or []:
            target = row["target_type"]
            delta[PARAMETERS.get(target, f"parameter_{target}")] += row["value"]
    if kind == "camp_rest":
        name = CAMP_REST_NAME
        for key, value in CAMP_REST_GAINS.items():
            delta.setdefault(key, value)
        offers = offers or [
            offer for offer in fragment_offers.get(0, []) if offer.get("command_type") == 3
        ]

    enabled = None if command.get("is_enable") is None else bool(command["is_enable"])
    if command_id in disabled:
        enabled = False
    failure_percent = command.get("failure_rate") if kind == "training" else None
    if failure_percent is not None and not 0 <= failure_percent <= 100:
        raise ValueError(f"Invalid training failure rate for command {command_id}")
    energy_after = None
    if (
        "energy" in delta
        and chara.get("vital") is not None
        and chara.get("max_vital") is not None
    ):
        energy_after = max(0, min(chara["vital"] + delta["energy"], chara["max_vital"]))

    return {
        "command_id": command_id,
        "command_type": command["command_type"],
        "kind": kind,
        "name": name,
        "enabled_in_snapshot": enabled,
        "available": decision_ready and enabled is True,
        "level": command.get("level") if kind == "training" else None,
        "failure_probability": (
            None if failure_percent is None else failure_percent / 100
        ),
        "success_probability": (
            None if failure_percent is None else (100 - failure_percent) / 100
        ),
        "success_delta": dict(delta) if delta else None,
        "energy_after_success": energy_after,
        "training_partner_ids": command.get("training_partner_array") or [],
        "hint_partner_ids": command.get("tips_event_partner_array") or [],
        "fragment_offers": offers,
    }


def parse_snapshot(snapshot):
    """Return a JSON-compatible state and move list from a Grandmasters export."""
    if not isinstance(snapshot, dict):
        raise ValueError("Expected a snapshot JSON object")
    common = snapshot.get("single_mode_load_common") or {}
    chara = common.get("chara_info") or {}
    venus = snapshot.get("venus_data_set")
    if chara.get("scenario_id") != 5 or not isinstance(venus, dict):
        raise ValueError("Expected a Grandmasters snapshot with a Venus data set")

    home = common.get("home_info") or {}
    events = common.get("unchecked_event_array") or []
    phase = chara.get("playing_state")
    # The exporter can still carry the old board during TurnEnd or an event.
    decision_ready = chara.get("state") == 0 and phase == 1 and not events
    disabled = set(home.get("disable_command_id_array") or [])
    scenario_commands = _rows(venus, "command_info_array", "command_id")
    fragment_offers = _rows(venus, "venus_chara_command_info_array", "command_id")
    # ID 0 is an outing-category offer. The home board may list several
    # Recreation commands (such as 301 and 390) without a variant-specific offer.
    recreation_fragments = [
        _decode_fragment(offer)
        for offer in fragment_offers.get(0, [])
        if COMMAND_KINDS.get(offer.get("command_type")) == "recreation"
    ]
    actions = [
        _move(
            command, scenario_commands, fragment_offers, disabled, decision_ready, chara
        )
        for command in home.get("command_info_array") or []
    ]
    support_cards = chara.get("support_card_array")
    card_ids = {
        card["position"]: card["support_card_id"]
        for card in support_cards or []
        if "position" in card and "support_card_id" in card
    }
    partner_state = chara.get("evaluation_info_array")
    bonds = {
        row["training_partner_id"]: row["evaluation"] for row in partner_state or []
    }
    levels = chara.get("training_level_info_array")
    for move in actions:
        move["participants"] = [
            {
                "partner_id": partner,
                "support_card_id": card_ids.get(partner),
                "npc_name": NPC_NAMES.get(partner),
                "bond": bonds.get(partner),
                "hint_available": partner in move["hint_partner_ids"],
            }
            for partner in move["training_partner_ids"]
        ]
        move["decoded_fragments"] = [
            _decode_fragment(offer) for offer in move["fragment_offers"]
        ]

    return {
        "schema_version": 1,
        "turn": chara["turn"],
        "scenario_id": chara["scenario_id"],
        "career_id": chara.get("single_mode_chara_id"),
        "card_id": chara.get("card_id"),
        "career_status": chara.get("state"),
        "playing_state": phase,
        "phase": PHASES.get(phase, "unknown"),
        "decision_ready": decision_ready,
        "decision_kind": "turn_menu" if decision_ready else "event" if events else None,
        "stats": {name: chara.get(field) for name, field in STAT_FIELDS.items()},
        "stat_caps": {
            name: chara.get(f"max_{field}") for name, field in STAT_FIELDS.items()
        },
        "energy": chara.get("vital"),
        "max_energy": chara.get("max_vital"),
        "motivation": chara.get("motivation"),
        "mood": MOOD_NAMES.get(chara.get("motivation")),
        "fans": chara.get("fans"),
        "skill_points": chara.get("skill_point"),
        "skills": chara.get("skill_array"),
        "skill_hints": chara.get("skill_tips_array"),
        "condition_ids": chara.get("chara_effect_id_array"),
        "aptitudes": {
            key: value for key, value in chara.items() if key.startswith("proper_")
        },
        "support_cards": support_cards,
        "bonds_by_partner": bonds,
        "partner_state": partner_state,
        "guest_outings": chara.get("guest_outing_info_array"),
        "training_levels": levels,
        "facility_progress": _facility_progress(levels),
        "scenario_partner_state": venus.get("evaluation_info_array"),
        "pending_events": events,
        "event_options": _event_options(events),
        "races": {
            "program_id": chara.get("race_program_id"),
            "reserved_program_id": chara.get("reserve_race_program_id"),
            "conditions": common.get("race_condition_array"),
            "scheduled": common.get("reserved_race_array"),
            "entry_restriction": home.get("race_entry_restriction"),
        },
        "insight": _decode_insight(venus),
        # Preserve offers that have no corresponding home command.
        "fragment_offers_by_command": dict(fragment_offers),
        "recreation_fragments": recreation_fragments,
        "recreation": _recreation_options(actions, card_ids, partner_state),
        "actions": actions,
    }


def _snapshot_key(name):
    match = SNAPSHOT_NAME.fullmatch(name)
    return (int(match[1]), int(match[2] or 0), name) if match else None


def _turns_directory(path):
    path = Path(path)
    if not path.is_dir():
        raise ValueError(
            f"Expected a turns directory or single career directory: {path}"
        )
    nested = path / "turns"
    return nested if nested.is_dir() else path


def _snapshot_paths(folder):
    return sorted(
        (
            path
            for path in folder.iterdir()
            if _snapshot_key(path.name) and path.is_file()
        ),
        key=lambda path: _snapshot_key(path.name),
    )


def _read(path):
    return parse_snapshot(json.loads(path.read_bytes()))


def _event_log_paths(turns_folder):
    career = turns_folder.parent if turns_folder.name == "turns" else turns_folder
    return (career / "events.json", career / "log.json")


def _local_choice_catalog(folder, cache):
    for path in _event_log_paths(folder):
        try:
            stat = path.stat()
            stamp = (path, stat.st_mtime_ns, stat.st_size)
            if cache.get("stamp") == stamp:
                return cache["catalog"]
            catalog = _choice_catalog(json.loads(path.read_bytes()))
        except (OSError, UnicodeError, ValueError, AttributeError, TypeError):
            continue
        if catalog:
            cache.update(stamp=stamp, catalog=catalog)
            return catalog
    return {}


def iter_snapshots(path):
    """Replay one exported career. ZIP entries are read without extracting."""
    path = Path(path)
    if path.is_dir():
        folder = _turns_directory(path)
        files = _snapshot_paths(folder)
        if not files:
            raise ValueError(f"No turn snapshots in {path}")
        catalog = _local_choice_catalog(folder, {})
        for file in files:
            yield file.name, _attach_event_rewards(
                _read(file), catalog, allow_active=file == files[-1]
            )
    elif path.suffix.lower() == ".zip":
        with ZipFile(path) as archive:
            entries = [
                (PurePosixPath(entry.filename), entry)
                for entry in archive.infolist()
                if not entry.is_dir()
                and _snapshot_key(PurePosixPath(entry.filename).name)
            ]
            if not entries:
                raise ValueError(f"No turn snapshots in {path}")
            parents = {name.parent for name, _ in entries}
            if len(parents) != 1:
                raise ValueError("ZIP must contain snapshots for one career")
            catalog = {}
            for log_path in _event_log_paths(parents.pop()):
                if str(log_path) in archive.namelist():
                    catalog = _choice_catalog(json.loads(archive.read(str(log_path))))
                    if catalog:
                        break
            ordered = sorted(entries, key=lambda item: _snapshot_key(item[0].name))
            for name, entry in ordered:
                state = parse_snapshot(json.loads(archive.read(entry)))
                yield str(name), _attach_event_rewards(
                    state, catalog, allow_active=entry == ordered[-1][1]
                )
    else:
        catalog = _local_choice_catalog(path.parent, {})
        files = _snapshot_paths(path.parent)
        yield path.name, _attach_event_rewards(
            _read(path), catalog, allow_active=bool(files and path == files[-1])
        )


def watch_snapshots(path, interval=0.5, *, on_error=None):
    """Poll one career for newly written revisions; retry incomplete writes."""
    if not isfinite(interval) or interval <= 0:
        raise ValueError("Poll interval must be finite and positive")
    seen = set()
    problems = {}
    initial = True
    cache = {}
    latest = None
    displayed = None
    while True:
        folder = _turns_directory(path)
        files = _snapshot_paths(folder)
        catalog = _local_choice_catalog(folder, cache)
        if initial and files:
            # Begin at the latest complete snapshot on startup.
            for index in range(len(files) - 1, -1, -1):
                file = files[index]
                try:
                    state = _read(file)
                except (OSError, UnicodeError, ValueError, KeyError, TypeError):
                    continue
                seen.update(files[: index + 1])
                initial = False
                latest = (file.name, state)
                displayed = _attach_event_rewards(
                    state, catalog, allow_active=file == files[-1]
                )
                yield file.name, displayed
                break

        # Retry replace-in-place/partial writes without discarding later files.
        if not initial:
            for file in files:
                if file in seen:
                    continue
                try:
                    state = _read(file)
                except (
                    OSError,
                    UnicodeError,
                    ValueError,
                    KeyError,
                    TypeError,
                ) as error:
                    message = str(error)
                    if on_error is not None and problems.get(file) != message:
                        on_error(file, message)
                    problems[file] = message
                    continue
                seen.add(file)
                problems.pop(file, None)
                latest = (file.name, state)
                displayed = _attach_event_rewards(
                    state, catalog, allow_active=file == files[-1]
                )
                yield file.name, displayed
        elif files and on_error is not None and files[-1] not in problems:
            problems[files[-1]] = "waiting for a readable snapshot"
            on_error(files[-1], problems[files[-1]])
        if latest is not None:
            source, state = latest
            refreshed = _attach_event_rewards(
                state, catalog, allow_active=bool(files and files[-1].name == source)
            )
            if refreshed != displayed:
                displayed = refreshed
                yield source, displayed
        time.sleep(interval)


DISPLAY_STATS = {
    "speed": "Speed",
    "stamina": "Stamina",
    "power": "Power",
    "guts": "Guts",
    "wit": "Wit",
    "skill_points": "SP",
    "energy": "Energy",
    "motivation": "Mood",
}


def _tracked_values(state):
    return {
        **state["stats"],
        "skill_points": state["skill_points"],
        "energy": state["energy"],
        "motivation": state["motivation"],
    }


def _preview_matches(state, previous, changes):
    # A turn-end snapshot may retain the training board from before the move.
    # Use the last decision snapshot independently of that retained board.
    if not (
        state["turn"] == previous["turn"]
        and state["phase"] == "turn_end"
        and previous["decision_ready"]
        and changes
        and changes.keys() == DISPLAY_STATS.keys()
    ):
        return None
    matches = []
    for move in previous["actions"]:
        if not (
            move["available"] and move["kind"] == "training" and move["success_delta"]
        ):
            continue
        expected = move["success_delta"].copy()
        if move["energy_after_success"] is not None:
            expected["energy"] = move["energy_after_success"] - previous["energy"]
        if expected.keys() <= changes.keys() and all(
            changes[key] == expected.get(key, 0) for key in changes
        ):
            matches.append(move["name"].title())
    return matches


def _show_observed(state, previous):
    if (
        previous is None
        or state["career_id"] is None
        or state["career_id"] != previous["career_id"]
    ):
        return
    before = _tracked_values(previous)
    after = _tracked_values(state)
    changes = {
        key: after[key] - before[key]
        for key in DISPLAY_STATS
        if before[key] is not None and after[key] is not None
    }
    differences = ", ".join(
        f"{DISPLAY_STATS[key]} {value:+d}" for key, value in changes.items() if value
    )
    if differences:
        print(f"Observed since last snapshot  {differences}")
    matches = _preview_matches(state, previous, changes) if differences else None
    if matches:
        print(
            f"Preview check                 Matches {' / '.join(matches)} (inferred from deltas)"
        )
    elif matches == []:
        print(
            "Preview check                 No exact training match for these observed changes"
        )


def _decode_fragment(offer):
    spirit_id = offer.get("spirit_id")
    color, kind = FRAGMENTS.get(spirit_id, (None, None))
    return {
        "spirit_id": spirit_id,
        "color": color,
        "type": kind,
        "count": 2 if offer.get("is_boost") else 1,
    }


def _decode_insight(venus):
    tree = venus.get("spirit_info_array")
    active = venus.get("venus_spirit_active_effect_info_array")
    levels = venus.get("venus_chara_info_array")
    # Exported positions are 1–8 for fragments, 9–12 for crystals,
    # 13–14 for merged crystals, and 15 for completed Wisdom.
    grouped = {}
    for key, first, last in (
        ("fragments", 1, 8),
        ("crystals", 9, 12),
        ("merged_crystals", 13, 14),
    ):
        grouped[key] = [
            {
                "slot": row["spirit_num"],
                "effect_group_id": row.get("effect_group_id"),
                **_decode_fragment(row),
            }
            for row in sorted(tree or [], key=lambda row: row["spirit_num"])
            if first <= row["spirit_num"] <= last
        ]
    wisdom = next((row for row in tree or [] if row["spirit_num"] == 15), None)
    anchors = [row["color"] for row in grouped["fragments"] if row["slot"] in (1, 5)]
    return {
        "tree": tree,
        "active_effects": active,
        "goddess_levels": levels,
        **grouped,
        "fragment_count": len(grouped["fragments"]) if tree is not None else None,
        "locked_wisdom_color": (
            anchors[0] if len(anchors) == 2 and anchors[0] == anchors[1] else None
        ),
        "completed_wisdom": (
            {
                **wisdom,
                "goddess": GODDESS_NAMES.get(wisdom["spirit_id"]),
                "color": GODDESS_COLORS.get(wisdom["spirit_id"]),
            }
            if wisdom
            else None
        ),
        "wisdom_ready": (
            bool(wisdom) and not active
            if tree is not None and active is not None
            else None
        ),
    }


def _fragment_text(fragments):
    labels = []
    for fragment in fragments:
        color, kind = fragment["color"], fragment["type"]
        label = (
            f"{color.title()} {kind.replace('_', ' ').title()}"
            if color
            else f'ID #{fragment["spirit_id"]}'
        )
        if fragment["count"] == 2:
            label += " x2"
        labels.append(label)
    return ", ".join(labels) or "-"


def _show_insight(insight):
    count = insight["fragment_count"]
    if count is None:
        print("Insight Tree  unavailable in snapshot")
        return
    print(f"\nInsight Tree  {count}/8 fragments")
    for key, title in (
        ("fragments", "Fragments"),
        ("crystals", "Crystals"),
        ("merged_crystals", "Merged crystals"),
    ):
        slots = [f'{row["slot"]} {_fragment_text([row])}' for row in insight[key]]
        if slots:
            print(f'  {title:<16} {" | ".join(slots)}')
    wisdom = insight["completed_wisdom"]
    if wisdom and insight["wisdom_ready"]:
        print(f'  Ready Wisdom     {wisdom["goddess"] or wisdom["spirit_id"]}')
    elif not wisdom and insight["locked_wisdom_color"]:
        print(
            f'  On completion    {insight["locked_wisdom_color"].title()} Wisdom (slots 1 and 5 match)'
        )
    active = [
        GODDESS_NAMES.get(row["chara_id"], f'#{row["chara_id"]}')
        for row in insight["active_effects"] or []
    ]
    if active:
        print(f'  Active Wisdom    {", ".join(active)}')
    levels = [
        f'{GODDESS_NAMES.get(row["chara_id"], row["chara_id"])} {row["venus_level"]}'
        for row in insight["goddess_levels"] or []
    ]
    if levels:
        print(f'  Insight levels   {" | ".join(levels)}')


def _bond_label(bond):
    return f"{bond}/100" if bond is not None else "bond unknown"


def _show_supports(state, card_names, training):
    cards = state["support_cards"] or []
    if cards:
        print("\nSupport friendship")
        for card in cards:
            slot, card_id = card.get("position"), card.get("support_card_id")
            name = card_names.get(card_id, "Support card")
            print(
                f'  Slot {slot}  {name} #{card_id}  {_bond_label(state["bonds_by_partner"].get(slot))}'
            )
    if training:
        print("\nTraining participants  (! = hint marker)")
        for move in training:
            labels = []
            for item in move["participants"]:
                card_id, partner = item["support_card_id"], item["partner_id"]
                if card_id is not None:
                    name = card_names.get(card_id, f"Card #{card_id}")
                else:
                    name = item["npc_name"] or f"Partner #{partner}"
                marker = " !" if item["hint_available"] else ""
                labels.append(f'{name} ({_bond_label(item["bond"])}){marker}')
            print(f'  {move["name"].title():<8} {", ".join(labels) or "-"}')


def _show_recreation(recreation, card_names):
    if not recreation["menu_available"]:
        return
    print("\nRecreation")
    print("  Trainee  Random outcome, no exact reward in snapshot")
    unlocked = [
        option
        for option in recreation["supports"]
        if option["outing_flag"]
        and not (option["group_member_id"] and option["story_step"])
    ]
    for option in unlocked:
        card_id = option["support_card_id"]
        card = card_names.get(card_id, f"Card #{card_id}")
        member = option["group_member_name"]
        name = f"{member} ({card})" if member else card
        reward = option["reward_reference"]
        if not reward:
            print(f'  {name}  |  Story step {option["story_step"]}, reward unavailable')
            continue
        parts = [
            f"{DISPLAY_STATS.get(key, key.replace('_', ' ').title())} {value:+d}"
            for key, value in reward["deltas"].items()
        ]
        parts.extend(f"{name} hint +{level}" for name, level in reward["hints"].items())
        if reward.get("cures_negative_conditions"):
            parts.append("Cures negative conditions")
        print(
            f'  {name}  |  Lv {reward["support_level"]} reference  |  {", ".join(parts)}'
        )
    followups = recreation.get("followup_reward_reference")
    if followups and followups.get("available"):
        event = followups["events"][followups["story_step"]]
        print(
            f'  Progenitors and Guides outing {event["outing_number"]}  |  {event["event"]}'
        )
        choices = event.get("choices")
        for index, delta in enumerate(choices or (event.get("deltas"),), 1):
            parts = [
                f"{DISPLAY_STATS.get(key, key.replace('_', ' ').title())} {value:+d}"
                for key, value in delta.items()
            ]
            parts.extend(
                f"{name} hint +{level}"
                for name, level in event.get("hints", {}).items()
            )
            if event.get("condition"):
                parts.append(event["condition"])
            choice = f"Choice {index}  |  " if choices else ""
            print(f'    {choice}{", ".join(parts)}')
    elif not unlocked and recreation["supports"]:
        print("  No modeled support outing available")


def _show_facilities(progress):
    if not progress:
        return
    print("\nPermanent facility levels  (exact point counters absent from snapshot)")
    for name, item in progress.items():
        threshold = item["next_level_at"]
        next_level = (
            f"next at {threshold} total points"
            if threshold is not None
            else "max level"
        )
        print(f'  {name.title():<8} Lv {item["level"]}  |  {next_level}')


def _show_moves(state, card_names):
    actions = state["actions"]
    training = [
        move for move in actions if move["available"] and move["kind"] == "training"
    ]
    rows = [
        (
            "Training",
            "Lv",
            "SPD",
            "STA",
            "POW",
            "GUT",
            "WIT",
            "SP",
            "Energy +/-",
            "Energy after",
            "Fail",
            "Fragment",
        )
    ]
    for move in training:
        delta = move["success_delta"]
        gains = [
            "?" if delta is None else f"{delta[key]:+d}" if delta.get(key) else "-"
            for key in (*STAT_FIELDS, "skill_points", "energy")
        ]
        risk = move["failure_probability"]
        rows.append(
            (
                move["name"].title(),
                str(move["level"] or "-"),
                *gains,
                (
                    str(move["energy_after_success"])
                    if move["energy_after_success"] is not None
                    else "-"
                ),
                f"{risk:.0%}" if risk is not None else "?",
                _fragment_text(move["decoded_fragments"]),
            )
        )
    if len(rows) > 1:
        print("\nTraining preview on success")
        widths = [max(map(len, column)) for column in zip(*rows)]
        for name, *cells in rows:
            print(
                "  ".join(
                    [
                        name.ljust(widths[0]),
                        *(cell.rjust(width) for cell, width in zip(cells, widths[1:])),
                    ]
                )
            )
    _show_supports(state, card_names, training)
    _show_facilities(state["facility_progress"])

    other = []
    unavailable = []
    for move in actions:
        label = f'{move["name"].replace("_", " ").title()} [{move["command_id"]}]'
        if not move["available"]:
            unavailable.append(label)
        elif move["kind"] != "training":
            delta = move["success_delta"]
            if move["kind"] == "recreation" and not (
                delta or move["decoded_fragments"]
            ):
                continue
            preview = (
                ", ".join(
                    f"{DISPLAY_STATS.get(key, key)} {value:+d}"
                    for key, value in delta.items()
                )
                if delta
                else "outcome unreported"
            )
            fragment = _fragment_text(move["decoded_fragments"])
            if fragment != "-":
                preview += f", fragment {fragment}"
            other.append(f"  {label:<22} {preview}")
    if other:
        print("\nOther available commands")
        print("\n".join(other))
    if state["recreation_fragments"] and any(
        move["available"] and move["kind"] == "recreation" for move in actions
    ):
        print(
            f'  Recreation fragment offer  {_fragment_text(state["recreation_fragments"])}'
        )
    _show_recreation(state["recreation"], card_names)
    if unavailable:
        print(f'Unavailable  {", ".join(unavailable)}')


def _show_events(options, card_names):
    print("\nPending events")
    for event in options:
        card_id = event["support_card_id"]
        support = (
            f'  |  {card_names.get(card_id, f"Support #{card_id}")}' if card_id else ""
        )
        title = f'{event["title"]}  |  ' if event["title"] else ""
        print(
            f'  {title}Event #{event["event_id"]}  |  Story #{event["story_id"]}{support}'
        )
        if event["choice_actions"]:
            print("    Possible choice outcomes from event log")
            for choice in event["choice_actions"]:
                label = (
                    choice["button"].title()
                    if choice["button"]
                    else f'Choice ID {choice["choice_id"]}'
                )
                for branch in choice["branches"]:
                    gains = [
                        f"{DISPLAY_STATS.get(stat, stat)} {value:+d}"
                        for stat, value in branch["deltas"].items()
                    ]
                    for effect in branch["effects"]:
                        kind = effect["kind"]
                        if kind == "bond":
                            target = card_names.get(
                                effect.get("support_card_id"),
                                f'target #{effect["target_id"]}',
                            )
                            gains.append(f'{target} bond {effect["amount"]:+d}')
                        elif kind == "skill_hint":
                            skill = effect.get("name", f'Skill #{effect["skill_id"]}')
                            gains.append(f'{skill} hint +{effect["levels"]}')
                        elif kind == "end_support_chain":
                            gains.append("Ends support chain")
                        elif kind == "gain_condition":
                            gains.append(f'Gain {effect["name"]}')
                        else:
                            gains.append(
                                f'Effect #{effect["display_id"]} '
                                f'({effect["effect_value_0"]}, {effect["effect_value_1"]}, {effect["effect_value_2"]})'
                            )
                    if choice["chain_continues"]:
                        gains.append("Keeps support chain open")
                    print(f'      {label}  |  {", ".join(gains) or "no gains listed"}')
            continue
        if event["choices"]:
            print(f'    Exported choice entries ({len(event["choices"])})')
            for choice in event["choices"]:
                details = [f'reward index {choice.get("gain_select_id_index", "?")}']
                if choice.get("receive_item_id"):
                    details.append(f'item #{choice["receive_item_id"]}')
                if choice.get("target_race_id"):
                    details.append(f'race #{choice["target_race_id"]}')
                print(
                    f'      Select index {choice.get("select_index", "?")}  |  {", ".join(details)}'
                )
        else:
            print("    No choice entries in this snapshot.")
        if event["choices"]:
            print(
                "    Reward values unavailable in the snapshot and matching event log."
            )


def _show(source, state, previous=None, card_names=SUPPORT_NAMES):
    if state["decision_ready"]:
        status = "Choose a move"
    elif state["event_options"]:
        status = "Event pending"
    else:
        status = state["phase"].replace("_", " ").title()
    if previous is not None:
        print()
    print(f'Turn {state["turn"]} | {status} | {PurePosixPath(source).name}')
    print(
        "  ".join(f'{DISPLAY_STATS[key]} {state["stats"][key]}' for key in STAT_FIELDS)
    )
    print(
        f'Energy {state["energy"]}/{state["max_energy"]}   SP {state["skill_points"]}   Mood {state["mood"] or "Unknown"}'
    )
    _show_observed(state, previous)
    _show_insight(state["insight"])
    if state["decision_ready"]:
        _show_moves(state, card_names)
    elif state["event_options"]:
        _show_events(state["event_options"], card_names)
    else:
        print("Training preview hidden until move selection.")
    sys.stdout.flush()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "path", type=Path, help="snapshot JSON, ZIP, turns folder, or one career folder"
    )
    parser.add_argument(
        "--watch", action="store_true", help="follow new snapshots in one directory"
    )
    parser.add_argument(
        "--interval", type=float, default=0.5, help="watch poll interval in seconds"
    )
    parser.add_argument(
        "--json", action="store_true", help="emit one JSON object per line"
    )
    parser.add_argument(
        "--support-names",
        type=Path,
        help="JSON object mapping support card IDs to display names",
    )
    args = parser.parse_args(argv)

    def report_error(file, message):
        print(f"{file.name}: {message}; retrying", file=sys.stderr)

    try:
        card_names = SUPPORT_NAMES.copy()
        if args.support_names:
            overrides = json.loads(args.support_names.read_bytes())
            if not isinstance(overrides, dict) or not all(
                isinstance(name, str) for name in overrides.values()
            ):
                raise ValueError(
                    "--support-names expects a JSON object of card IDs and names"
                )
            card_names.update(
                {int(card_id): name for card_id, name in overrides.items()}
            )
        snapshots = (
            watch_snapshots(args.path, args.interval, on_error=report_error)
            if args.watch
            else iter_snapshots(args.path)
        )
        previous = None
        for source, state in snapshots:
            if args.json:
                print(
                    json.dumps({"source": source, **state}, separators=(",", ":")),
                    flush=True,
                )
            elif state != previous:
                _show(source, state, previous, card_names)
                previous = state
    except KeyboardInterrupt:
        return 0
    except (
        BadZipFile,
        OSError,
        UnicodeError,
        ValueError,
        KeyError,
        TypeError,
    ) as error:
        print(f"{args.path}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
