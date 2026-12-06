# Campaign Upgrades

## Current prototype loop

Campaign mode plays the nine fixed courses twice:

1. Play until the ball finishes on the green.
2. On holes 1–17, choose one of three eligible upgrades.
3. Apply it to persistent `RunState`.
4. Start the next hole with the new stats and unlocks.

Hole 9 shows the front-nine scorecard before its draft. Hole 18 opens the
final scorecard. Sandbox play awards no upgrades.

## Data model

`upgrade_definition.gd` describes one upgrade type:

- stable ID;
- player-facing title and description;
- effect type, key, and amount;
- maximum number of collectible stacks.

`RunState` owns the catalog, acquired stack counts, persistent character state,
eligibility filtering, random draft generation, and effect application. The UI
only presents definitions and reports the selected definition back to
`RunState`; it does not directly modify physics.

The worker remains inventory-agnostic. Stats and upgrades resolve into ordinary
physics settings in Godot before a preview or actual shot is requested.

## Initial pool

| Upgrade | Maximum copies | Effect |
|---|---:|---|
| Power | 5 | Adds 10 percentage points of base launch speed |
| Control | 5 | Multiplies current launch dispersion by 0.8 |
| Spin | 5 | Adds 20 percentage points of base launch spin |
| Lower Mis-hit Chance | 8 | Reduces by 5 percentage points above 20%, 2.5 from 10–20% inclusive, or 1 below 10% |
| Pitching Wedge | 1 | Unlock club |
| 5-iron | 1 | Unlock club |
| 3-wood | 1 | Unlock club |
| Driver | 1 | Unlock club |
| Smooth Shot | 1 | Unlock controlled 80% shot |
| Full Power Shot | 1 | Unlock less-controlled 120% shot |

Three different eligible definitions are drawn for each reward. Stackable
definitions can return on later holes until their cap is reached. A one-time
unlock leaves the pool after collection.

The stack limits and conversion coefficients are prototype tuning values, not
promises about final balance. Future percentage-based upgrades should remain a
separate modifier layer so `+1 Power` and `+10% Power` have unambiguous and
different meanings.
