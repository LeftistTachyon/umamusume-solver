"""Build a solver catalog overlay from pinned umaSim data tables."""

import argparse
import csv
import io
import json
import sys
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

SOURCE = (
    "https://raw.githubusercontent.com/mee1080/umasim/"
    "38c8759a5d4a24f9485d6c36d15eb5edbf7b66bc/data/"
)
STATS = ("speed", "stamina", "power", "guts", "wit")
SUPPORT_TYPES = dict(zip(("スピード", "スタミナ", "パワー", "根性", "賢さ"), STATS))
SUPPORT_TYPES.update({"友人": "friend", "グループ": "group"})
FLAT_COLUMNS = dict(zip(STATS, range(2, 7), strict=True)) | {"skill_points": 23}


def read_table(filename, local_path):
    if local_path is not None:
        data = local_path.read_text(encoding="utf-8-sig")
    else:
        with urlopen(SOURCE + filename, timeout=30) as response:
            data = response.read().decode("utf-8-sig")
    return csv.reader(io.StringIO(data), delimiter="\t", quoting=csv.QUOTE_NONE)


def require_ids(found, requested, label):
    missing = requested - found.keys()
    if missing:
        raise ValueError(f"{label} IDs missing from the source: {', '.join(sorted(missing))}")


def support_catalog(rows, requested):
    levels_by_card = {}
    for row in rows:
        if not row or row[0] not in requested:
            continue
        card_id, name, _, _, level_break, _, specialty = row[:7]
        stats = list(map(int, row[7:33]))
        unique = list(map(int, row[33:59]))
        flat = {
            key: stats[i] + unique[i]
            for key, i in FLAT_COLUMNS.items()
            if stats[i] + unique[i]
        }
        effects = {
            "name": name,
            "type": SUPPORT_TYPES[specialty],
            "friendship": stats[0],
            "unique_friendship": unique[0],
            "mood": stats[1] + unique[1],
            "flat": flat,
            "training": stats[7] + unique[7],
            "race_bonus": stats[14] + unique[14],
            "priority": stats[18],
            "unique_priority": unique[18],
            "wit_recovery": stats[24] + unique[24],
        }
        if effects["type"] in ("friend", "group"):
            effects["friend"] = True
        if effects["type"] == "group":
            effects["group"] = True
        if len(row) > 61 and row[61].strip():
            effects["unmodeled_special_unique"] = True
        levels_by_card.setdefault(card_id, {})[int(level_break)] = effects
    require_ids(levels_by_card, requested, "Support card")
    cards = {}
    for card_id, levels in sorted(levels_by_card.items()):
        base_level = max(levels)
        base = levels[base_level]
        cards[card_id] = {
            **base,
            "by_limit_break": {
                str(level): {key: value for key, value in effects.items() if base.get(key) != value}
                for level, effects in sorted(levels.items())
                if level != base_level
            },
        }
        if any(effects.get("unmodeled_special_unique") for effects in levels.values()):
            print(f"Support {card_id}: conditional unique effects need review.", file=sys.stderr)
    return cards


def goal_calendars(rows, requested_characters):
    calendars = {}
    for row in rows:
        if not row or row[0] not in requested_characters:
            continue
        races = {}
        for goal in row[1].split(","):
            # Bare turns in this table denote URA Finals markers.
            if ":" not in goal:
                continue
            turn, name, _, fans, grade, *_ = goal.split(":")
            races[turn] = {
                "name": name,
                "mandatory": True,
                "fans": int(fans),
                "sp": {900: 30, 200: 35}.get(int(grade), 45),
            }
        calendars[row[0]] = races
    return calendars


def trainee_catalog(rows, goal_rows, requested):
    trainees, character_ids = {}, {}
    for row in rows:
        if not row or row[0] not in requested:
            continue
        card_id = row[0]
        character_ids[card_id] = row[2]
        trainees[card_id] = {
            "name": f"{row[3]} {row[1]}",
            "growth": dict(zip(STATS, map(int, row[6:11]), strict=True)),
        }
    require_ids(trainees, requested, "Trainee")
    if goal_rows is not None:
        calendars = goal_calendars(goal_rows, set(character_ids.values()))
        for card_id, trainee in trainees.items():
            races = calendars.get(character_ids[card_id])
            if races:
                trainee["races"] = races
            else:
                print(f"Trainee {card_id}: source has no default goal calendar.", file=sys.stderr)
    return trainees


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--support", nargs="+", default=[], metavar="ID")
    parser.add_argument("--trainee", nargs="+", default=[], metavar="ID")
    parser.add_argument("--with-goals", action="store_true", help="include draft default race calendars")
    parser.add_argument("--support-tsv", type=Path, help="read a local umaSim support_card.txt")
    parser.add_argument("--trainee-tsv", type=Path, help="read a local umaSim chara.txt")
    parser.add_argument("--goals-tsv", type=Path, help="read a local umaSim goal_race.txt")
    parser.add_argument("--output", required=True, type=Path, help="write a new JSON catalog overlay")
    args = parser.parse_args(argv)
    if not (args.support or args.trainee):
        parser.error("supply at least one --support or --trainee ID")
    try:
        overlay = {}
        if args.support:
            rows = read_table("support_card.txt", args.support_tsv)
            overlay["cards"] = support_catalog(rows, set(args.support))
        if args.trainee:
            rows = read_table("chara.txt", args.trainee_tsv)
            goals = read_table("goal_race.txt", args.goals_tsv) if args.with_goals else None
            overlay["trainees"] = trainee_catalog(rows, goals, set(args.trainee))
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(overlay, output, ensure_ascii=False, indent=2)
            output.write("\n")
    except (OSError, URLError, ValueError, KeyError, IndexError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
