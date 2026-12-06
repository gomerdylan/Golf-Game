# AGENTS.md

## Project intent

Golf Game is a physics-based golf roguelike. The player chooses an action rather
than timing a swing. Before committing, the game shows a Monte Carlo distribution
of possible physics trajectories; committing produces a new, independently
sampled outcome.

Items should start from recognizable golf physics and bend it in legible,
composable ways. The player fantasy is discovering unusual physical synergies,
not merely collecting linear stat upgrades. Read `REACH_GOALS.md` for the design
space and `docs/ARCHITECTURE.md` for the implemented system.

## Simulation semantics

- Use SI units inside Python and Godot. Convert distances to yards only in
  player-facing UI.
- Python coordinates are `(x downrange, y left, z up)`. Godot coordinates are
  `(-y, z, -x)`: `X right, Y up, -Z forward`.
- Preview samples and the actual shot are separate calculations.
- A preview uses one fixed preview seed for the whole shot-decision context.
  Moving away from settings and returning must not reroll it.
- Reuse the same standard-normal cases across aim, club, and modifier changes
  (common random numbers) so comparisons are stable and fog motion is smooth.
- An actual shot uses a separate gameplay seed and a fresh draw. Never select
  the actual trajectory from the preview ensemble.
- An actual shot can fall outside visible fog because previews are finite and
  low-density areas are visually thresholded.
- `sample_count` remains a protocol parameter and different counts should use
  nested sample prefixes. No sample-count item/debuff is currently implemented.

## Runtime architecture

```text
Godot UI and renderer
    -> godot/physics_client.gd
    -> persistent physics_worker.py child process
    -> golf_sim.py
    <- density grid or one trajectory
```

- `golf_sim.py` is the canonical physics model and course definition.
- `physics_worker.py` handles simulation requests, deterministic preview
  caching, and independently seeded actual shots.
- `godot/physics_client.gd` owns process startup, the JSON-lines protocol,
  polling, and shutdown. Keep this boundary narrow so C++ can replace Python
  without changing the UI or renderer.
- `godot/main.gd` owns prototype UI state, debouncing, the Godot cache, fog
  construction, aim guide, perk toggles, animation, and cameras.
- `godot/probability_fog.gdshader` changes appearance only. It must not invent
  or alter probabilities.
- Terrain3D renders regions under `godot/terrain_data/`; the same Python height
  and surface grids drive physics and terrain export.

`godot/menu.tscn` is the F5 project entry. It explicitly starts either Campaign
or Sandbox before loading `main.tscn`. `RunState` is an autoload and owns
persistent player-facing state: mode, stats, unlocks, collected upgrades, hole
number, and run score. Running `main.tscn` directly with F6 intentionally uses
RunState's Sandbox default. Do not turn F6 into a restricted campaign launch;
it is the established physics-development workflow.

Campaign currently starts at Power/Control/Spin 10, with only the 5-iron,
Clean Hit Chance 75%, continuous Chip 0-40%, and Stock 100%. Debug panels, forced mis-hits, course
switching, and ball placement remain Sandbox-only. The character screen is
available in both modes and opens with C or I. Player-facing campaign stats must resolve through
`RunState.resolved_modifiers()` before entering the existing settings payload;
Python should continue receiving resolved physics parameters rather than UI,
inventory, or upgrade-card concepts.

Initial stat conversion is deliberately centralized and tunable: each Power
point above 10 adds 10% launch speed, each Control point multiplies current
launch dispersion by 0.8,
and each Spin point adds 20% launch spin. Future flat stat upgrades should
change integer stats; future percentage effects should be represented as a
separate modifier layer instead of silently changing these meanings.

Campaign upgrades are defined by `UpgradeDefinition` and owned/applied by
`RunState`; read `docs/UPGRADES.md`. The gameplay scene may render a draft but
must not directly mutate physics or duplicate eligibility rules. Stackable stat
and mis-hit upgrades use `upgrade_counts`; one-time club and shot unlocks leave
the eligible pool after acquisition. Campaign order comes from
`campaign_course_specs()`, exported to `godot/course_data/campaign.json`.
The campaign plays that order twice. Hole 9 opens the front-nine scorecard
before its draft. Holes 1–17 award one upgrade and Hole 18 opens the final scorecard.

Completed campaign-hole scores and the current test-loop hole number live in
`RunState`, not the scene. The Scorecard overlay reads that state. Actual-shot
payloads also include speed and spin arrays aligned one-to-one with positions
and phases; the live playback ticker reads those precalculated arrays and must
not issue per-frame Python requests.
The ticker reports the magnitude of the full angular-velocity vector as
**TOTAL SPIN**, not signed backspin. `DONE` is defined as fully stopped, so the
integrator zeros both velocity and angular velocity before recording its final
sample. This also closes the otherwise unmodeled residual surface-normal spin
left by the rolling model's lack of torsional resistance.

The protocol is versioned newline-delimited JSON over redirected stdin/stdout.
Worker stdout is protocol-only; diagnostics use stderr. Every request has an ID.
Godot ignores obsolete responses for display but may cache them for later use.

## Worker lifecycle

Godot pipe-launched processes do not automatically die with Godot. Preserve:

- one persistent worker rather than one Python process per request;
- explicit `shutdown` during normal exit;
- termination on EOF or broken pipe in Python;
- closing pipes and killing an unresponsive worker when Godot exits;
- no orphaned worker or process-pool children.

If adding multiprocessing, keep one coordinator and create a persistent internal
pool. Benchmark worker counts and leave CPU for Godot. Never create a process
pool at import time on Windows.

## Preview requests and caches

Beginning an aim drag preserves the current azimuth and locks the camera behind
the ball; only subsequent horizontal drag rotates aim and camera together.
Physics preview requests use quarter-degree cache steps. Godot debounces unseen settings so
dragging does not queue dozens of simulations. Previously calculated settings display
immediately from the Godot cache. The worker also caches exact requests.

Cache keys must include everything affecting the preview:

- preview context/seed and sample count;
- aim, club, resolved shot action, and shot power;
- item modifiers, environment, and wind;
- course, position, and lie state;
- physics-model version if persisted beyond one process.

Deterministic regeneration is a correctness guarantee; caching is a performance
optimization. Do not expand finite precomputed aim previews across clubs, wind,
and items. That dimensionality does not scale. Live gameplay uses the worker;
legacy preview export files are development artifacts only.

Godot owns the current ball position and includes `start_xy_m` in both preview
and shot settings. After animation, it commits the worker's returned
`rest_xy_m`; the worker must not silently fall back to the tee when a start
position is supplied. A final at-rest green surface completes the current
prototype hole. Water relief uses the worker's last dry-side boundary crossing
and offers a one-stroke drop or replay. Out of bounds adds one penalty stroke
and automatically returns to the previous lie. Putting is intentionally not
implemented yet.

The Godot debug UI includes **DEBUG PLACE BALL** for repeatable lie setup. It
ray-marches against `Terrain3DData.get_height()` because the prototype terrain
does not have a physics collision body; do not replace it with a generic
`intersect_ray()` call unless collision generation is deliberately added.
Actual-shot payloads pair `positions_xyz_m` with authoritative `phases` from
the Python integrator; playback colors flight cyan, skid yellow, clean roll
green, and stopped gray. Preserve that one-to-one payload alignment when
changing trajectory recording or worker serialization.

The Sandbox **Character** screen contains the debug perk controls. Current launch
toggles map directly to `ShotModifiers`: Power uses `speed_multiplier=1.1`,
Consistency uses the campaign's 0.8 spread multiplier per stack, and Spin uses
`spin_multiplier=1.2`. Keep perk state inside `_physics_settings()` so preview
cache identity, preview simulation, and independent shots remain consistent.

Godot presents continuous **Chip** power at 0–40% plus discrete **Smooth**,
**Stock**, and **Full Power** notches at 80%, 100%, and 120% on one rail. The
50% marker remains a locked placeholder. Zero is a local no-shot state and
must not reach Python. Smooth and Full resolve to named shot types with
`shot_power=1.0`, while Chip sends its fraction. The
physics worker passes the resolved action and power separately from
`ShotModifiers`. `CHIP_PROFILES` in
`golf_sim.py` holds the deliberately tunable per-club dispersion penalty,
speed/spin sigma floors, launch reduction, and spin-power exponent. All Chip
effects must converge exactly to Stock at power 1.0, and preview seeds must
remain paired while the slider moves. Draw, fade, and punch remain internal
for the Streamlit physics lab and should not silently reappear in Godot.

Actual shots have a separate mis-hit layer documented in `docs/MISHITS.md`.
Godot sends the flat chance; Python uniformly draws a club-specific
`MishitModifier` after the intended launch draw and before integration. Keep
the launch and mis-hit RNG streams independent so mis-hit tuning does not reroll
the underlying shot. Ordinary previews must exclude mis-hits until a dedicated
normal/mis-hit preview switch is implemented; do not silently pool failures
into the main fog.
The Godot **MIS-HIT DEBUG** radio group may send `forced_mishit` for actual-shot
calibration. Validate it against the selected club's table in Python; never
let the debug override modify or replace the normal preview.

Tactical camera framing is derived from the fog density grid. Godot selects
the highest-density cells whose summed grid weight reaches
`tactical_probability_capture` (default 0.85), fits a padded sphere around that
region, and stores the result in `tactical_orbit_distance_m`. Use this fitted
distance for preview resets and the post-shot tactical transition; do not fit
the complete grid bounds, because negligible KDE tails would dominate zoom.

The outcome HUD reads `statistics` from the existing preview payload. Keep its
surface percentages sourced from Python's `shot_statistics()` rather than
recounting fog pixels in Godot; the latter are a smoothed visualization and do
not preserve categorical surface outcomes.

The **FLYOVER** button is a guided presentation camera, not a physics mode or
free camera. It moves at `flyover_speed_mps` along the current aim direction,
samples Terrain3D height under both camera and look-ahead point, passes beyond
`selection_auto_focus`, then returns through `_return_to_distribution_view()`.
Starting a shot or resetting the hole must cancel `flyover_active`.

The worker samples the start surface for every request and composes the
club-lie and shot-lie tables through `lie_launch_modifier()`. Tee is a distinct
surface from fairway. Keep terrain effects separate from `ShotModifiers`,
which represent perks/items and apply after the lie layer.

## Terrain and generated data

`CourseSpec` in `course_spec.py` is the engine-neutral semantic source for a
hole. `make_test_hole()` compiles the canonical test spec into the current
uniform raster-backed `PhysicsTerrain`. Rendering and physics may bake at
different resolutions, but must derive from the same spec. The rejected tiled
multiresolution prototype is documented in
`docs/TERRAIN_RESOLUTION_EXPERIMENT.md` and is not active on main. After
changing the spec, compiler, or export resolution, run:

```powershell
.\.venv\Scripts\python.exe .\export_godot_course.py
& $godot --headless --path .\godot --script res://tools/build_test_hole.gd
```

Godot world units stay in meters. Terrain3D currently uses 0.5-meter vertex
spacing. Never scale terrain or trajectories to yards.

Terrain3D creates temporary hot-reload DLLs beginning with `~` or ending in
`.TMP`. They are ignored and must not be committed. Real native libraries under
`godot/addons/terrain_3d/bin/` are required.

Read `docs/COURSE_AUTHORING.md` before adding or switching holes. In particular,
do not hide overlapping Terrain3D nodes and do not assign `data_directory` at
runtime. Terrain3D 1.1.2 ignored the former and crashed natively on the latter.
Only the selected course terrain may enter the scene tree; detach inactive
terrains in the parent's `_enter_tree()` before their native renderers initialize.

## Godot communication

- Nodes are objects in the left Scene tree.
- Properties are controls in the right Inspector for the selected node.
- The root `Main` node exposes playback, camera, and aim-guide properties.
- Player controls live in the running window: aim, club, and Shoot.

Assume documentation readers are new to game engines. Name the panel, node,
property section, and exact action.

## Validation

After Python physics, worker, cache, or protocol changes:

```powershell
.\.venv\Scripts\python.exe -m unittest -q
```

After Godot, GDScript, shader, Terrain3D, or integration changes:

```powershell
& $godot --headless --path .\godot --quit-after 8
```

When lifecycle code changes, verify no `physics_worker.py` process remains after
Godot exits. Use small simulations before scaling performance tests.

## Repository hygiene

- Do not commit `.venv/`, Godot import caches, temporary DLLs, or secrets.
- Preserve user changes in a dirty worktree.
- Keep vendored Terrain3D byte-for-byte unless deliberately upgrading it. Do
  not reformat third-party whitespace.
- Do not commit player-specific paths.
- Update `README.md` for user setup/controls, this file for agent constraints,
  and `docs/ARCHITECTURE.md` for structural changes.

## Near-term direction

- Instrument end-to-end preview latency before parallelizing.
- Add wind and future item controls through the existing settings dictionary
  rather than new transport paths.
- Keep Python canonical while physics changes rapidly.
- Later replace the hot path with native C++ while preserving the
  `PhysicsClient` request/response contract.
