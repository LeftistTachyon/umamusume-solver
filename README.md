# Grandmasters solver v1

A read-only Python 3.10+ planner for Werseter's umadump exports. The bundle includes the matching snapshot reader and a configurable Champion's Meeting profile. There are no external Python dependencies. Run the commands from the folder containing the scripts.

## Run

```powershell
python grandmasters_solver.py "path\to\career.zip"
python grandmasters_solver.py "path\to\career.zip" --turn 26 --horizon 4 --samples 192
python grandmasters_solver.py "path\to\career.zip" --story-id 830010001
python grandmasters_solver.py "path\to\career\turns" --watch
```

Use `--json` to emit rankings and the mean forecast stats. To change the minimums on the command line, use `--targets 1500,800,1200,600,1100` in Speed, Stamina, Power, Guts, Wit order. To change the objective weights or simulation inputs, edit a copy of `champions_meeting.json` and pass it with `--config`. Use `--seed` for reproducibility. One-shot archive mode uses the latest snapshot by default. `--turn` selects the last actionable snapshot of that turn. `--story-id` is handy for comparing an earlier event's options.

For live ranking, leave `events.json` or `log.json` alongside the `turns` directory. The reader uses the event log when it identifies an active choice absent from the latest turn JSON. A pending event without usable choices shows “no modeled decision.” This is also how unsupported screens are handled.

## What the scores mean

The planner evaluates each available first action with paired Monte Carlo rollouts. It uses the current board's exported gains and training failure percentages for ordinary observed actions. On subsequent turns, it samples a new board, then chooses an action based on that board's modeled one-step expected utility. That board-aware policy is reused throughout the rollout. It provides approximate lookahead, with a default horizon of four turns. Current event choices are applied with no turn cost, then the planner simulates continuation from the resulting state.

Career-end utility subtracts weighted stat shortfalls and rewards SP. The default profile treats every missing stat point as one utility point, gives each SP a weight of 0.65, and gives zero value to stat surplus. Hints have a configurable approximate level value. Before the career ends, a cutoff heuristic adds continuation value for energy, mood, bonds, facilities and the Insight Tree. The `Utility` column is modeled improvement over the current state at that cutoff. `Gap` is the modeled utility difference from the top action. `Pair SE` measures Monte Carlo error of that paired difference and excludes uncertainty in the game model.

The profile supports optional `chain_value` entries by support card ID, expressed as utility lost if a choice ends a chain. An absent value is zero. The simulator does not generate future individual support events, so this setting can express the importance of preserving a chain such as Rice Shower's. `practice_perfect_tail_value` is an optional residual value at the cutoff, scaled by the fraction of turns remaining. Practice Perfect already reduces modeled training failure probabilities inside the rollout. By default only that in-horizon effect is counted.

## Transition data and assumptions

- Rest uses GameWith's 3,833-outcome sample. The counts were 975 for +70 energy, 2,226 for +50, 492 for +30, and 140 for +30 with Night Owl. Night Owl's ongoing penalty uses a separate community estimate. These are empirical defaults, and distributions can differ by build or context. [GameWith](https://gamewith.jp/uma-musume/article/show/257617) · [Uma Reference](https://www.umareference.com/guide/percentages-of-events)
- Trainee Recreation uses the 100-outing Kamigame sample summarized by Uma Musume Hub. The modeled buckets are 40% for +2 mood, 46% for +1 mood/+10 energy, 13% for +1 mood/+20 energy, and 1% for +1 mood/+30 energy. Shrine cures and crane games are outside this model. The camp Rest action gives +40 energy and +1 mood. [Uma Musume Hub](https://mihonostudios.com/guides/training)
- Future support positions use independently sampled normalized placement weights. Configured card effects are editable reference values, mainly level-50 values, with some conditional effects and unlisted cards approximated. The training gain formula uses regular flat gains, friendship, mood, headcount, growth and training modifiers. The failure curve, conditional placements, color/type offer distribution, hint handling, and NPC participation are simplified; observed first-turn previews take precedence. The synthesized training gain is halved above 1,200. [Placement and training reference](https://github.com/mee1080/umasim/blob/a589216f/core/src/commonMain/kotlin/io/github/mee1080/umasim/simulation2/Calculator.kt) · [Training formula](https://uma.guide/guides/career-mechanics) · [Stat gains](https://mihonostudios.com/guides/getting-started)
- The tree starts from the ordered exported fragments and crystals. Simulated actions add and combine fragments, then can activate ready Wisdom before a turn action. Simulated training incorporates facility thresholds and year-end bonuses. Since exact initial facility points are missing, each rollout samples within the exported level interval. Red and Yellow activation are modeled using estimated training effects; Blue's extra hint effects are not simulated. Follow-up offers and after-training events are simplified. [Grandmasters mechanics](https://gametora.com/umamusume/grand-masters)
- Race wins are assumed. The sample profile includes the New Year Kitasan objective race calendar and the March fan target. Individual race payouts and fan gains are configurable approximations; annual Grandmasters races use the published base win rewards. The simulator forces specified objective race turns and charges a soft penalty for missing a modeled fan deadline. It does not simulate disqualification, buy skills, or infer a complete optional-race calendar. Extra optional races can be added by turn to the profile. At a live menu the available exported race entry is ranked using the configured race or a generic win estimate. [New Year Kitasan calendar](https://gametora.com/umamusume/characters/106802-kitasan-black) · [Race bonus reference](https://uma.guide/guides/deckbuilding)
- Visible event choice branches come from the reader. Missing probabilities default to equal weights. Override them in `event_probabilities` using `story_id:choice_id` keys with probabilities in exported branch order. Unmapped effects remain unscored. Only currently unlocked, supported group outings with reference rewards are in the rollout, and their displayed rewards are approximations.

A short-horizon score is best used to compare actions on the same board, with the same profile. If the gap is small or sensitive to the horizon and weights, the model has not resolved the choice robustly.
