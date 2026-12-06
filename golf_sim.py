"""
golf_sim.py — Monte Carlo prototype for a tactical, physics-based golf game.

The player chooses a club, a shot type and an aim point. The game samples launch
conditions from a distribution (push/pull, hook/slice, thin/fat, spin variation),
integrates each ball's flight, bounce and roll, and shows a heatmap of where the
ball is likely to finish. The "real" shot is simply one more draw from the same
simulator, so the forecast is honest by construction.

Everything is vectorized across samples: each state variable is an (N, 3) array
and all N trajectories advance together.

Coordinates (right-handed):
    x  downrange (m)
    y  LEFT of the tee line (m)
    z  up (m)
Angles the player sees (aim, start direction, spin axis) are "positive = right",
which is how golfers think; they are converted at the boundary.

Run:
    python golf_sim.py                               # driver off the tee
    python golf_sim.py --club 7iron --start 230 0 --target 385 -5
    python golf_sim.py --shot draw --wind-mph 12 --wind-dir 90
"""

from __future__ import annotations

import argparse
import time
from dataclasses import dataclass, field

import numpy as np
import matplotlib.pyplot as plt
from matplotlib.colors import ListedColormap

from course_spec import CourseSpec, rasterize_course_spec, test_hole_spec
from physics_terrain import PhysicsTerrain

# ----------------------------------------------------------------------------
# Units and constants
# ----------------------------------------------------------------------------
G = 9.81                      # m/s^2
M_TO_YD = 1.0936133
MPH = 0.44704                 # mph -> m/s
RPM = 2 * np.pi / 60          # rpm -> rad/s
UP = np.array([0.0, 0.0, 1.0])

FLIGHT, SKID, ROLL, DONE = 0, 1, 2, 3
AT_REST, IN_WATER, OUT_OF_BOUNDS = 0, 1, 2


# ----------------------------------------------------------------------------
# Ball, environment, aerodynamics
# ----------------------------------------------------------------------------
@dataclass
class Ball:
    mass: float = 0.04593      # kg (USGA max)
    radius: float = 0.021335   # m (USGA min diameter 42.67 mm)
    inertia_k: float = 0.4     # I = k m r^2 (solid sphere = 0.4)

    @property
    def area(self) -> float:
        return np.pi * self.radius ** 2


@dataclass
class Environment:
    air_density: float = 1.225                       # kg/m^3 (sea level). Denver ~1.0
    wind: np.ndarray = field(default_factory=lambda: np.zeros(3))  # m/s, (x, y, z)
    spin_decay_tau: float = 20.0                     # s, exponential spin decay
    magnus_lift_multiplier: float = 1.0
    drag_multiplier: float = 1.0
    gravity_multiplier: float = 1.0

    def __post_init__(self):
        if self.air_density < 0:
            raise ValueError("air_density cannot be negative")
        if self.spin_decay_tau <= 0:
            raise ValueError("spin_decay_tau must be greater than zero")
        if self.magnus_lift_multiplier < 0:
            raise ValueError("magnus_lift_multiplier cannot be negative")
        if self.drag_multiplier < 0:
            raise ValueError("drag_multiplier cannot be negative")
        if self.gravity_multiplier <= 0:
            raise ValueError("gravity_multiplier must be greater than zero")

    @property
    def gravity(self) -> float:
        return G * self.gravity_multiplier


def aero_coeffs(S: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Drag and lift coefficients as functions of spin parameter S = r*omega/v.

    Simple fits in the spirit of published wind-tunnel data for dimpled balls
    at golf Reynolds numbers. These are the main knobs for calibrating carry.
    """
    Cd = 0.23 + 0.25 * S
    Cl = np.clip(2.0 * S - 2.0 * S ** 2, 0.0, 0.30)
    # Calibrated so stock shots land near PGA Tour average carries
    # (driver ~270 yd, 7-iron ~170 yd, PW ~126 yd on flat ground, sea level).
    return Cd, Cl


def flight_accel(vel, omega, ball: Ball, env: Environment):
    """Acceleration from gravity, quadratic drag and Magnus lift. Shapes (n, 3)."""
    v_rel = vel - env.wind
    speed = np.linalg.norm(v_rel, axis=1, keepdims=True) + 1e-9
    w = np.linalg.norm(omega, axis=1, keepdims=True)
    S = ball.radius * w / speed
    Cd, Cl = aero_coeffs(S)
    k = 0.5 * env.air_density * ball.area / ball.mass
    a_drag = -k * env.drag_multiplier * Cd * speed * v_rel
    w_hat = omega / (w + 1e-9)
    a_lift = (
        k
        * env.magnus_lift_multiplier
        * Cl
        * speed
        * np.cross(w_hat, v_rel)
    )
    return a_drag + a_lift - env.gravity * UP


# ----------------------------------------------------------------------------
# Course: heightfield + surface types on a regular grid
# ----------------------------------------------------------------------------
# Surface table. Index = surface code stored in the grid.
SURFACES = ["rough", "fairway", "green", "bunker", "water", "tee"]
ROUGH, FAIRWAY, GREEN, BUNKER, WATER, TEE = range(len(SURFACES))
# Bounce uses Penner's effective-plane idea (A. R. Penner, "The run of a golf
# ball", Can. J. Phys. 2002), but not his unbounded linear extrapolation. The
# p=0 crater law below treats the impulse direction as speed-independent and
# makes the deformation asymmetry vanish for both normal and grazing impacts.
# Directional restitution in the effective-plane frame. Normal restitution
# controls pop; tangential restitution preserves forward release before the
# separate spin-dependent contact-friction impulse. Bunker and water are dead.
NORMAL_RESTITUTION = np.array([0.18, 0.30, 0.16, 0.0, 0.0, 0.30])
TANGENTIAL_RESTITUTION = np.array([0.50, 0.75, 0.68, 0.0, 0.0, 0.75])
# Separate contact mechanisms so physics modifiers can target impact coupling,
# sustained sliding, and the ability to maintain no-slip rolling independently.
# Most begin with the same fiducial values; bunker skid is deliberately much
# stronger as a coarse proxy for plowing through loose, deformable sand.
BOUNCE_FRICTION = np.array([0.50, 0.43, 0.43, 0.70, 0.0, 0.43])
SKID_FRICTION = np.array([0.50, 0.43, 0.43, 3.00, 0.0, 0.43])
STATIC_FRICTION = np.array([0.50, 0.43, 0.43, 0.70, 0.0, 0.43])
DEFORMATION_ASYMMETRY = np.array([0.30, 0.40, 0.35, 0.0, 0.0, 0.40])
DEFORMATION_ASYMMETRY_SCALE = 1.0
ROLL_RESIST = np.array([0.24, 0.12, 0.055, 8.00, 0.0, 0.12])
SURFACE_COLORS = [
    "#4f7d3a", "#7fbf4d", "#a6e07a", "#e8d9a0", "#4a90c2", "#7fbf4d"
]
OUT_OF_BOUNDS_COLOR = "#f2f2f2"
OOB_DISPLAY_MARGIN_M = 100.0
# A 0.5 m/s vertical rebound rises about 1.3 cm. Smaller rebounds enter
# constrained ground contact rather than spending time on tiny late hops.
SKID_NORMAL_THRESHOLD = 0.5  # m/s: smaller rebound enters ground contact
SKID_SLIP_THRESHOLD = 0.05  # m/s: contact-point slip small enough for pure rolling


class Course(PhysicsTerrain):
    """Heights H[i, j] and surface codes S[i, j] at x = x0 + i*dx, y = y0 + j*dx."""

    def __init__(self, x0, y0, dx, H, S):
        self.x0, self.y0, self.dx = x0, y0, dx
        self.H, self.S = H, S
        self.nx, self.ny = H.shape

    def sample(self, x, y):
        """Bilinear height and gradient, nearest surface type, and in-bounds mask."""
        fx = (x - self.x0) / self.dx
        fy = (y - self.y0) / self.dx
        inside = (fx >= 0) & (fx <= self.nx - 1) & (fy >= 0) & (fy <= self.ny - 1)
        i = np.clip(np.floor(fx).astype(int), 0, self.nx - 2)
        j = np.clip(np.floor(fy).astype(int), 0, self.ny - 2)
        tx = np.clip(fx - i, 0, 1)
        ty = np.clip(fy - j, 0, 1)
        h00, h10 = self.H[i, j], self.H[i + 1, j]
        h01, h11 = self.H[i, j + 1], self.H[i + 1, j + 1]
        h = h00 * (1 - tx) * (1 - ty) + h10 * tx * (1 - ty) + h01 * (1 - tx) * ty + h11 * tx * ty
        dhdx = ((h10 - h00) * (1 - ty) + (h11 - h01) * ty) / self.dx
        dhdy = ((h01 - h00) * (1 - tx) + (h11 - h10) * tx) / self.dx
        si = np.clip(np.rint(fx).astype(int), 0, self.nx - 1)
        sj = np.clip(np.rint(fy).astype(int), 0, self.ny - 1)
        surf = self.S[si, sj]
        return h, dhdx, dhdy, surf, inside

    def inside_oob_apron(self, x, y):
        """Whether coordinates remain inside the extended simulation display."""
        x_max = self.x0 + (self.nx - 1) * self.dx
        y_max = self.y0 + (self.ny - 1) * self.dx
        return (
            (x >= self.x0 - OOB_DISPLAY_MARGIN_M)
            & (x <= x_max + OOB_DISPLAY_MARGIN_M)
            & (y >= self.y0 - OOB_DISPLAY_MARGIN_M)
            & (y <= y_max + OOB_DISPLAY_MARGIN_M)
        )

    @property
    def memory_nbytes(self):
        return self.H.nbytes + self.S.nbytes


def compile_course(spec: CourseSpec, dx: float = 1.0) -> Course:
    """Bake a semantic CourseSpec into the current raster physics terrain."""
    xs, ys, heights, surfaces = rasterize_course_spec(spec, dx)
    return Course(xs[0], ys[0], dx, heights, surfaces)


def make_test_hole(dx: float = 1.0) -> Course:
    """Compile the canonical ~440-yard test-hole specification."""
    return compile_course(test_hole_spec(), dx)


def make_water_carry_hole(dx: float = 1.0) -> Course:
    from course_spec import water_carry_hole_spec

    return compile_course(water_carry_hole_spec(), dx)


# ----------------------------------------------------------------------------
# Shot model: clubs, shot types, sampling launch conditions
# ----------------------------------------------------------------------------
@dataclass
class Club:
    name: str
    ball_speed: float      # m/s
    launch_deg: float      # vertical launch angle
    spin_rpm: float        # total spin
    # 1-sd dispersion
    sd_speed_frac: float = 0.025
    sd_launch_deg: float = 1.0
    sd_spin_frac: float = 0.08
    sd_start_deg: float = 1.5   # horizontal start direction (push/pull)
    sd_axis_deg: float = 4.0    # spin-axis tilt (hook/slice)
    corr_start_axis: float = 0.4  # open face -> starts right AND curves right


@dataclass(frozen=True)
class ShotModifiers:
    """Player/item modifiers applied to otherwise stock launch conditions."""

    speed_multiplier: float = 1.0
    dispersion_multiplier: float = 1.0
    launch_angle_offset_deg: float = 0.0
    spin_multiplier: float = 1.0
    spin_axis_offset_deg: float = 0.0
    start_direction_dispersion_multiplier: float = 1.0
    spin_axis_dispersion_multiplier: float = 1.0

    def __post_init__(self):
        if self.speed_multiplier <= 0:
            raise ValueError("speed_multiplier must be greater than zero")
        if self.dispersion_multiplier < 0:
            raise ValueError("dispersion_multiplier cannot be negative")
        if self.spin_multiplier < 0:
            raise ValueError("spin_multiplier cannot be negative")
        if self.start_direction_dispersion_multiplier < 0:
            raise ValueError(
                "start_direction_dispersion_multiplier cannot be negative"
            )
        if self.spin_axis_dispersion_multiplier < 0:
            raise ValueError("spin_axis_dispersion_multiplier cannot be negative")


# Means roughly follow published PGA Tour launch-monitor averages.
CLUBS = {
    "driver": Club("Driver", 167 * MPH, 10.9, 2686, sd_start_deg=2.0, sd_axis_deg=6.0, sd_spin_frac=0.10),
    "3wood": Club("3-wood", 158 * MPH, 9.2, 3655, sd_start_deg=1.8, sd_axis_deg=5.0),
    "5iron": Club("5-iron", 132 * MPH, 12.1, 5361),
    "7iron": Club("7-iron", 120 * MPH, 16.3, 7097, sd_start_deg=1.3, sd_axis_deg=3.5),
    "pw": Club("Pitching wedge", 102 * MPH, 24.2, 9304, sd_start_deg=1.0, sd_axis_deg=3.0),
}

# Shot types shift the means and scale the dispersion. Add your own here.
SHOT_TYPES = {
    "stock":  dict(),
    "draw":   dict(start_deg=+2.0, axis_deg=-6.0, spin_frac=-0.05),
    "fade":   dict(start_deg=-2.0, axis_deg=+6.0, spin_frac=+0.05),
    "punch":  dict(launch_deg=-4.0, spin_frac=-0.30, speed_frac=-0.10,
                   dispersion_multiplier=0.9),
    "smooth": dict(speed_frac=-0.20, dispersion_multiplier=0.75),
    "full":   dict(speed_frac=+0.20, dispersion_multiplier=1.35),
}


@dataclass(frozen=True)
class ChipProfile:
    """Club-specific response to reducing power in the Chip action.

    These are deliberately exposed gameplay calibration coefficients, not
    claims that partial swings follow a universal material law. All effects
    vanish at shot_power=1, where Chip exactly reproduces Stock.
    """

    dispersion_penalty: float
    speed_sigma_floor: float
    spin_sigma_floor: float
    launch_reduction_deg: float
    spin_power_exponent: float = 1.0


CHIP_PROFILES = {
    "Driver": ChipProfile(3.00, 0.65, 0.50, 2.0, 1.10),
    "3-wood": ChipProfile(2.25, 0.55, 0.45, 3.0, 1.10),
    "5-iron": ChipProfile(1.40, 0.45, 0.35, 4.0, 1.05),
    "7-iron": ChipProfile(0.90, 0.35, 0.30, 5.0, 1.05),
    "Pitching wedge": ChipProfile(0.40, 0.25, 0.20, 8.0, 1.00),
}


@dataclass(frozen=True)
class MishitModifier:
    """A discrete failure applied after the intended launch draw.

    Multipliers preserve the random variation already drawn for the intended
    shot; offsets then impose the characteristic failure shape. Mis-hits are
    actual-shot events and are deliberately excluded from ordinary previews.
    """

    key: str
    display_name: str
    speed_multiplier: float = 1.0
    launch_multiplier: float = 1.0
    launch_offset_deg: float = 0.0
    spin_multiplier: float = 1.0
    start_direction_offset_deg: float = 0.0
    spin_axis_offset_deg: float = 0.0
    start_direction_sigma_deg: float = 0.0
    minimum_launch_deg: float = 0.25


# Club-specific failure modes. Outcomes are initially uniform within each club
# so the player only needs to understand the flat top-level mis-hit chance and
# the visible list of possibilities. The table retains explicit weights so a
# future design can revisit weighting without changing the draw protocol.
# Positive spin axis curves right (slice); negative curves left (hook).
MISHIT_TABLES = {
    "Driver": (
        (0.25, MishitModifier("slice", "Sliced", 0.94, spin_multiplier=1.30,
                              start_direction_sigma_deg=4.0,
                              spin_axis_offset_deg=28.0)),
        (0.25, MishitModifier("hook", "Hooked", 0.95, spin_multiplier=1.20,
                              start_direction_offset_deg=4.0,
                              spin_axis_offset_deg=-28.0)),
        (0.25, MishitModifier("top", "Topped", 0.42, 0.0, -12.0,
                              spin_multiplier=0.55, spin_axis_offset_deg=180.0,
                              minimum_launch_deg=-89.0)),
        (0.25, MishitModifier("popup", "Popped Up", 0.55, 1.65, 8.0,
                              spin_multiplier=1.35)),
    ),
    "3-wood": (
        (0.25, MishitModifier("slice", "Sliced", 0.94, spin_multiplier=1.30,
                              start_direction_sigma_deg=4.0,
                              spin_axis_offset_deg=26.0)),
        (0.25, MishitModifier("hook", "Hooked", 0.95, spin_multiplier=1.20,
                              start_direction_offset_deg=4.0,
                              spin_axis_offset_deg=-26.0)),
        (0.25, MishitModifier("top", "Topped", 0.62, 0.10,
                              spin_multiplier=0.20)),
        (0.25, MishitModifier("chunk", "Chunked", 0.48, 0.85,
                              spin_multiplier=0.55)),
    ),
    "5-iron": (
        (0.20, MishitModifier("slice", "Sliced", 0.95, spin_multiplier=1.25,
                              start_direction_sigma_deg=3.0,
                              spin_axis_offset_deg=22.0)),
        (0.20, MishitModifier("hook", "Hooked", 0.96, spin_multiplier=1.15,
                              start_direction_offset_deg=3.0,
                              spin_axis_offset_deg=-22.0)),
        (0.20, MishitModifier("chunk", "Chunked", 0.48, 0.85,
                              spin_multiplier=0.55)),
        (0.20, MishitModifier("thin", "Thinned", 0.90, 0.28,
                              spin_multiplier=0.40)),
        (0.20, MishitModifier("shank", "Shanked", 0.72, 0.75,
                              spin_multiplier=0.65,
                              start_direction_offset_deg=24.0,
                              spin_axis_offset_deg=5.0)),
    ),
    "7-iron": (
        (0.20, MishitModifier("slice", "Sliced", 0.95, spin_multiplier=1.25,
                              start_direction_sigma_deg=3.0,
                              spin_axis_offset_deg=21.0)),
        (0.20, MishitModifier("hook", "Hooked", 0.96, spin_multiplier=1.15,
                              start_direction_offset_deg=3.0,
                              spin_axis_offset_deg=-21.0)),
        (0.20, MishitModifier("chunk", "Chunked", 0.45, 0.85,
                              spin_multiplier=0.50)),
        (0.20, MishitModifier("thin", "Thinned", 0.92, 0.24,
                              spin_multiplier=0.35)),
        (0.20, MishitModifier("shank", "Shanked", 0.70, 0.72,
                              spin_multiplier=0.60,
                              start_direction_offset_deg=25.0,
                              spin_axis_offset_deg=5.0)),
    ),
    "Pitching wedge": (
        (0.25, MishitModifier("chunk", "Chunked", 0.38, 0.90,
                              spin_multiplier=0.45)),
        (0.25, MishitModifier("blade", "Bladed", 0.95, 0.16,
                              spin_multiplier=0.28)),
        (0.25, MishitModifier("shank", "Shanked", 0.65, 0.65,
                              spin_multiplier=0.55,
                              start_direction_offset_deg=27.0,
                              spin_axis_offset_deg=4.0)),
        (0.25, MishitModifier("popup", "Popped Up", 0.42, 1.55, 8.0,
                              spin_multiplier=1.20)),
    ),
}


def draw_mishit(club: Club, rng: np.random.Generator) -> MishitModifier:
    """Draw one weighted failure mode for ``club``."""
    weighted = MISHIT_TABLES[club.name]
    weights = np.asarray([weight for weight, _ in weighted], dtype=float)
    if np.any(weights < 0) or not np.isclose(weights.sum(), 1.0):
        raise ValueError(f"mis-hit weights for {club.name} must sum to one")
    index = int(rng.choice(len(weighted), p=weights))
    return weighted[index][1]


def mishit_for_key(club: Club, key: str) -> MishitModifier:
    """Return a named club-specific failure or raise a useful protocol error."""
    for _, mishit in MISHIT_TABLES[club.name]:
        if mishit.key == key:
            return mishit
    raise ValueError(f"unknown mis-hit for {club.name}: {key}")


@dataclass(frozen=True)
class LieLaunchModifier:
    """Launch-distribution changes caused by club, lie, and shot selection."""

    speed_multiplier: float = 1.0
    dispersion_multiplier: float = 1.0
    launch_angle_offset_deg: float = 0.0
    spin_multiplier: float = 1.0
    # Scales the intentional mean start-direction and spin-axis offsets defined
    # by draw/fade. It does not change dispersion or modify trajectories after
    # launch.
    shot_type_mean_offset_multiplier: float = 1.0
    spin_axis_dispersion_multiplier: float = 1.0


# Fiducial gameplay values. Each tuple is
# (mean speed, all-sigma multiplier, launch offset degrees, mean spin).
_LIE_CLUB_VALUES = {
    "tee": {
        "Driver": (1.00, 1.00, 0.0, 1.00),
        "3-wood": (1.01, 0.95, 0.5, 1.00),
        "5-iron": (1.01, 0.95, 0.5, 1.00),
        "7-iron": (1.01, 0.95, 0.5, 1.00),
        "Pitching wedge": (1.00, 0.95, 0.5, 1.00),
    },
    "fairway": {
        "Driver": (0.82, 1.55, -2.0, 0.80),
        "3-wood": (0.97, 1.10, 0.0, 0.95),
        "5-iron": (1.00, 1.00, 0.0, 1.00),
        "7-iron": (1.00, 1.00, 0.0, 1.00),
        "Pitching wedge": (1.00, 1.00, 0.0, 1.00),
    },
    "rough": {
        "Driver": (0.62, 2.00, -3.0, 0.55),
        "3-wood": (0.78, 1.65, -1.0, 0.65),
        "5-iron": (0.88, 1.40, 1.0, 0.70),
        "7-iron": (0.92, 1.30, 2.0, 0.72),
        "Pitching wedge": (0.95, 1.20, 3.0, 0.75),
    },
    "bunker": {
        "Driver": (0.20, 3.00, -6.0, 0.20),
        "3-wood": (0.30, 2.70, -4.0, 0.25),
        "5-iron": (0.43, 2.20, -1.0, 0.35),
        "7-iron": (0.57, 1.80, 3.0, 0.50),
        "Pitching wedge": (0.72, 1.35, 8.0, 0.65),
    },
}


def lie_launch_modifier(club: Club, shot: str, surface: int) -> LieLaunchModifier:
    """Return composed club-lie and shot-lie launch modifiers.

    Green uses the clean fairway table if queried, though reaching it currently
    completes the hole. Water is not a playable lie and must be resolved before
    requesting another shot.
    """
    if shot not in SHOT_TYPES and shot != "chip":
        raise ValueError(f"unknown shot type: {shot}")
    if surface == WATER:
        raise ValueError("cannot launch directly from water")
    lie_name = "fairway" if surface == GREEN else SURFACES[surface]
    if lie_name not in _LIE_CLUB_VALUES:
        raise ValueError(f"unsupported launch lie: {lie_name}")
    speed, dispersion, launch, spin = _LIE_CLUB_VALUES[lie_name][club.name]

    shot_type_mean_offset = 1.0
    axis_dispersion = 1.0
    if lie_name in ("rough", "bunker"):
        if shot == "smooth":
            dispersion *= 0.85
        elif shot == "full":
            speed += 0.04 if lie_name == "rough" else 0.03
            dispersion *= 1.25 if lie_name == "rough" else 1.35
        elif shot == "punch":
            speed -= 0.05 if lie_name == "rough" else 0.10
            dispersion *= 1.15 if lie_name == "rough" else 1.35
            launch -= 1.0 if lie_name == "rough" else 3.0
        elif shot in ("draw", "fade"):
            shot_type_mean_offset = 0.55 if lie_name == "rough" else 0.20
            axis_dispersion = 1.25 if lie_name == "rough" else 1.60

    return LieLaunchModifier(
        speed_multiplier=speed,
        dispersion_multiplier=dispersion,
        launch_angle_offset_deg=launch,
        spin_multiplier=spin,
        shot_type_mean_offset_multiplier=shot_type_mean_offset,
        spin_axis_dispersion_multiplier=axis_dispersion,
    )

N_SHOT_VARS = 5  # speed, launch, spin, start direction, spin axis


def draw_standard_normals(n: int, rng: np.random.Generator) -> np.ndarray:
    """Independent N(0,1) draws. Keep these fixed while the player adjusts aim
    (common random numbers) so the heatmap moves smoothly instead of flickering."""
    return rng.standard_normal((n, N_SHOT_VARS))


def launch_vectors_from_parameters(params: dict, aim_deg: float):
    """Rebuild velocity and angular velocity from launch parameters."""
    speed = np.asarray(params["speed"], dtype=float)
    launch = np.asarray(params["launch"], dtype=float)
    spin = np.maximum(np.asarray(params["spin"], dtype=float), 0.0)
    start = np.asarray(params["start"], dtype=float)
    axis = np.asarray(params["axis"], dtype=float)

    psi = np.radians(aim_deg + start)
    theta = np.radians(launch)
    direction = np.stack(
        [np.cos(psi), -np.sin(psi), np.zeros_like(psi)], axis=1
    )
    velocity = speed[:, None] * (
        np.cos(theta)[:, None] * direction + np.sin(theta)[:, None] * UP
    )

    # Pure backspin is direction x up. Positive axis tilt curves right in the
    # current right-handed convention.
    backspin_axis = np.cross(direction, UP)
    axis_radians = np.radians(axis)[:, None]
    angular_velocity = (spin * RPM)[:, None] * (
        np.cos(axis_radians) * backspin_axis - np.sin(axis_radians) * UP
    )
    return velocity, angular_velocity


def apply_mishit_to_launch(params: dict, aim_deg: float,
                           mishit: MishitModifier, rng: np.random.Generator):
    """Apply one discrete failure transform after the intended launch draw."""
    transformed = {
        key: np.asarray(value, dtype=float).copy()
        for key, value in params.items()
    }
    transformed["speed"] *= mishit.speed_multiplier
    transformed["launch"] = (
        transformed["launch"] * mishit.launch_multiplier
        + mishit.launch_offset_deg
    )
    transformed["spin"] *= mishit.spin_multiplier
    transformed["start"] += mishit.start_direction_offset_deg
    if mishit.start_direction_sigma_deg > 0.0:
        transformed["start"] += rng.normal(
            0.0, mishit.start_direction_sigma_deg, size=transformed["start"].shape
        )
    transformed["axis"] += mishit.spin_axis_offset_deg
    transformed["speed"] = np.maximum(transformed["speed"], 0.1)
    transformed["launch"] = np.clip(
        transformed["launch"], mishit.minimum_launch_deg, 89.0
    )
    transformed["spin"] = np.maximum(transformed["spin"], 0.0)
    velocity, angular_velocity = launch_vectors_from_parameters(
        transformed, aim_deg
    )
    return velocity, angular_velocity, transformed


def launch_conditions(
    Z,
    club: Club,
    shot: str,
    aim_deg: float,
    item_modifiers: ShotModifiers | None = None,
    lie_modifier: LieLaunchModifier | None = None,
    shot_power: float = 1.0,
):
    """Map standard normals Z (n, 5) to initial velocity and spin vectors.

    aim_deg: heading of the aim line, positive = right of the +x axis.
    Returns v0 (n, 3), w0 (n, 3) and a dict of the sampled shot parameters.
    """
    shot_type_settings = {} if shot == "chip" else SHOT_TYPES[shot]
    if not 0.0 < shot_power <= 1.0:
        raise ValueError("shot_power must be greater than 0 and at most 1.0")
    if shot != "chip" and not np.isclose(shot_power, 1.0):
        raise ValueError("shot_power can only vary for chip shots")
    if item_modifiers is None:
        item_modifiers = ShotModifiers()
    if lie_modifier is None:
        lie_modifier = LieLaunchModifier()

    shot_type_dispersion_multiplier = shot_type_settings.get(
        "dispersion_multiplier", 1.0
    )
    power = shot_power if shot == "chip" else 1.0
    chip_profile = CHIP_PROFILES[club.name] if shot == "chip" else None
    partial_dispersion_multiplier = (
        1.0
        + chip_profile.dispersion_penalty * (1.0 - power) ** 2
        if chip_profile is not None
        else 1.0
    )
    combined_dispersion_multiplier = (
        shot_type_dispersion_multiplier
        * partial_dispersion_multiplier
        * lie_modifier.dispersion_multiplier
        * item_modifiers.dispersion_multiplier
    )

    # Correlate start direction and spin axis via a Cholesky factor.
    corr = np.eye(N_SHOT_VARS)
    corr[3, 4] = corr[4, 3] = club.corr_start_axis
    Zc = Z @ np.linalg.cholesky(corr).T

    speed_noise_power_scale = (
        power + chip_profile.speed_sigma_floor * (1.0 - power)
        if chip_profile is not None
        else 1.0
    )
    speed = (
        item_modifiers.speed_multiplier
        * lie_modifier.speed_multiplier
        * club.ball_speed
        * (
            power * (1 + shot_type_settings.get("speed_frac", 0))
            + combined_dispersion_multiplier
            * speed_noise_power_scale
            * club.sd_speed_frac
            * Zc[:, 0]
        )
    )
    if chip_profile is not None and power < 1.0:
        speed = np.maximum(speed, 0.1)
    launch = (
        club.launch_deg
        + shot_type_settings.get("launch_deg", 0)
        - (
            chip_profile.launch_reduction_deg * (1.0 - power)
            if chip_profile is not None
            else 0.0
        )
        + lie_modifier.launch_angle_offset_deg
        + item_modifiers.launch_angle_offset_deg
        + combined_dispersion_multiplier * club.sd_launch_deg * Zc[:, 1]
    )
    spin_mean_power_scale = (
        power ** chip_profile.spin_power_exponent
        if chip_profile is not None
        else 1.0
    )
    spin_noise_power_scale = (
        power + chip_profile.spin_sigma_floor * (1.0 - power)
        if chip_profile is not None
        else 1.0
    )
    spin = (
        item_modifiers.spin_multiplier
        * lie_modifier.spin_multiplier
        * club.spin_rpm
        * (
            spin_mean_power_scale * (1 + shot_type_settings.get("spin_frac", 0))
            + combined_dispersion_multiplier
            * spin_noise_power_scale
            * club.sd_spin_frac
            * Zc[:, 2]
        )
    )
    start = (
        lie_modifier.shot_type_mean_offset_multiplier
        * shot_type_settings.get("start_deg", 0)
        + combined_dispersion_multiplier
        * item_modifiers.start_direction_dispersion_multiplier
        * club.sd_start_deg
        * Zc[:, 3]
    )
    axis = (
        lie_modifier.shot_type_mean_offset_multiplier
        * shot_type_settings.get("axis_deg", 0)
        + item_modifiers.spin_axis_offset_deg
        + combined_dispersion_multiplier
        * item_modifiers.spin_axis_dispersion_multiplier
        * lie_modifier.spin_axis_dispersion_multiplier
        * club.sd_axis_deg
        * Zc[:, 4]
    )
    spin = np.maximum(spin, 0)

    params = dict(
        speed=speed,
        launch=launch,
        spin=spin,
        start=start,
        axis=axis,
        power=np.full(len(speed), power),
    )
    v0, w0 = launch_vectors_from_parameters(params, aim_deg)
    return v0, w0, params


# ----------------------------------------------------------------------------
# Ground interaction
# ----------------------------------------------------------------------------
def crater_angle(speed, impact_deg, surf):
    """Effective-plane tilt for deformable turf.

    Haake's calibration point is 15.4 degrees at an incidence of 44.4 degrees
    from the surface normal. Penner extrapolated the angle linearly in speed
    and incidence, which becomes unbounded and is largest at exactly grazing
    incidence. Instead, use the p=0 member of the component-constrained model:

        tan(theta_c) = tan(theta_0) * DEFORMATION_ASYMMETRY_SCALE
                       * DEFORMATION_ASYMMETRY[surface]
                       * sin(phi)^2 cos(phi)^2
                       / (sin(phi_0)^2 cos(phi_0)^2)

    The angular factor is proportional to v_t^2*v_n^2/v^4. It makes deformation
    asymmetry vanish quadratically at both normal and grazing incidence. Thus
    the effective ramp becomes negligible relative to the incoming angle at
    either endpoint: it neither reverses a nearly vertical shot nor sustains a
    sequence of grazing skips. ``speed`` remains in the signature for
    compatibility and to make the deliberate speed independence explicit.
    """
    del speed
    phi = np.radians(np.clip(impact_deg, 0.0, 90.0))
    phi0 = np.radians(44.4)
    angular_factor = (
        np.sin(phi) ** 2 * np.cos(phi) ** 2
        / (np.sin(phi0) ** 2 * np.cos(phi0) ** 2)
    )
    impulse_ratio = (
        np.tan(np.radians(15.4))
        * DEFORMATION_ASYMMETRY_SCALE
        * DEFORMATION_ASYMMETRY[surf]
        * angular_factor
    )
    return np.arctan(impulse_ratio)


def impact_angle_from_normal_deg(normal_velocity, tangential_speed):
    """Incoming angle from the local surface normal (vertical=0, grazing=90)."""
    return np.degrees(np.arctan2(tangential_speed, -normal_velocity))


def bounce(vel, omega, dhdx, dhdy, surf, ball: Ball):
    """Impulsive bounce on sloped, deformable turf with spin-dependent friction.

    1. Tilt the surface normal against the direction of travel using the p=0
       effective-contact law. The impact angle is measured from the surface
       normal: vertical = 0 degrees and grazing = 90 degrees.
    2. Restitution: retain separate constant fractions of effective-plane
       tangential speed and reversed normal speed.
    3. Tangential: friction opposes contact-point slip, capped at the impulse
       that brings the ball to pure rolling (2/7 of slip for a solid sphere).
    """
    n0 = np.stack([-dhdx, -dhdy, np.ones_like(dhdx)], axis=1)
    n0 /= np.linalg.norm(n0, axis=1, keepdims=True)
    speed = np.linalg.norm(vel, axis=1) + 1e-9
    vn0 = np.sum(vel * n0, axis=1, keepdims=True)
    vt0 = vel - vn0 * n0
    vt0_mag = np.linalg.norm(vt0, axis=1, keepdims=True) + 1e-9
    t_hat = vt0 / vt0_mag
    # Penner defines phi from the surface normal, not from the surface plane.
    # The former implementation inverted this ratio, making steep impacts look
    # grazing and producing an unphysically large effective-normal tilt.
    impact_deg = impact_angle_from_normal_deg(vn0[:, 0], vt0_mag[:, 0])
    theta_c = crater_angle(speed, impact_deg, surf)
    n = np.cos(theta_c)[:, None] * n0 - np.sin(theta_c)[:, None] * t_hat

    vn = np.sum(vel * n, axis=1, keepdims=True)
    vt = vel - vn * n
    rn = NORMAL_RESTITUTION[surf][:, None]
    rt = TANGENTIAL_RESTITUTION[surf][:, None]
    reflected_vel = rt * vt - rn * vn * n
    mu = BOUNCE_FRICTION[surf][:, None]

    reflected_vn = np.sum(reflected_vel * n, axis=1, keepdims=True)
    reflected_vt = reflected_vel - reflected_vn * n
    slip = reflected_vt + np.cross(omega, -ball.radius * n)
    slip_mag = np.linalg.norm(slip, axis=1, keepdims=True) + 1e-9
    roll_frac = 1.0 / (1.0 + 1.0 / ball.inertia_k)       # 2/7 for k = 0.4
    normal_impulse_per_mass = (1.0 + rn) * np.abs(vn)
    jt = np.minimum(mu * normal_impulse_per_mass, roll_frac * slip_mag)
    dvt = -jt * slip / slip_mag

    new_vel = reflected_vel + dvt
    new_omega = omega + np.cross(-n, dvt) / (ball.inertia_k * ball.radius)
    new_vn = np.sum(new_vel * n0, axis=1)                 # rebound speed off the true surface
    return new_vel, new_omega, new_vn


def contact_point_slip(vel, omega, normal, ball: Ball):
    """Velocity of the ball's ground-contact point tangent to the surface."""
    tangent_vel = vel - np.sum(vel * normal, axis=1, keepdims=True) * normal
    slip = tangent_vel + np.cross(omega, -ball.radius * normal)
    return slip - np.sum(slip * normal, axis=1, keepdims=True) * normal


def skid_step(vel, omega, normal, surf, ball: Ball, env: Environment, dt):
    """Advance ground-constrained sliding under gravity and kinetic friction.

    Friction opposes contact-point slip and applies equal linear and angular
    impulses. The impulse is capped at the exact no-slip value, preventing a
    finite time step from pushing the contact point through zero and creating
    energy.
    """
    normal_speed = np.sum(vel * normal, axis=1, keepdims=True)
    tangent_vel = vel - normal_speed * normal
    normal_z = np.clip(normal[:, 2:3], 0.0, 1.0)
    gravity_tangent = -env.gravity * (UP - normal_z * normal)
    tangent_vel = tangent_vel + gravity_tangent * dt

    slip = contact_point_slip(tangent_vel, omega, normal, ball)
    slip_mag = np.linalg.norm(slip, axis=1, keepdims=True)
    roll_frac = ball.inertia_k / (1.0 + ball.inertia_k)
    friction_capacity = SKID_FRICTION[surf][:, None] * env.gravity * normal_z * dt
    dvt_mag = np.minimum(friction_capacity, roll_frac * slip_mag)
    dvt = -dvt_mag * slip / np.maximum(slip_mag, 1e-12)

    new_vel = tangent_vel + dvt
    new_omega = omega + np.cross(-normal, dvt) / (
        ball.inertia_k * ball.radius
    )
    remaining_slip = contact_point_slip(new_vel, new_omega, normal, ball)
    return new_vel, new_omega, np.linalg.norm(remaining_slip, axis=1)


def required_static_friction(normal, ball: Ball):
    """Minimum coefficient needed to maintain no-slip rolling on a slope.

    For I = k m R^2, static friction supplies k/(1+k) of the downslope
    gravitational force. Dividing that requirement by the normal force gives
    mu_required = k/(1+k) tan(slope).
    """
    tan_slope = np.linalg.norm(normal[:, :2], axis=1) / np.maximum(
        normal[:, 2], 1e-12
    )
    return ball.inertia_k / (1.0 + ball.inertia_k) * tan_slope


# ----------------------------------------------------------------------------
# Simulator
# ----------------------------------------------------------------------------
@dataclass
class Result:
    rest: np.ndarray          # (n, 2) final x, y
    status: np.ndarray        # AT_REST / IN_WATER / OUT_OF_BOUNDS
    surface: np.ndarray       # surface code where the ball finished
    first_land: np.ndarray    # (n, 2) first ground contact (carry)
    paths: list               # trajectories (x, y, z arrays) for the first few samples
    relief: np.ndarray | None = None  # (n, 2) last safe point before water/OOB
    path_phases: list | None = None  # phase code at every recorded path point
    path_speeds: list | None = None  # ball speed (m/s) at every path point
    path_spin_rpm: list | None = None  # angular-speed magnitude at every path point


def _last_safe_crossing(course: Course, start_xy, end_xy, is_safe, iterations=16):
    """Bisect a terrain boundary and return a point on its playable side.

    Relief is based on where the ball crossed a boundary, not where its later
    trajectory happened to terminate.  ``start_xy`` must satisfy ``is_safe``
    and ``end_xy`` must not.  Keeping the returned point on the safe side also
    prevents the next simulation from starting in water or out of bounds.
    """
    safe = np.asarray(start_xy, dtype=float).copy()
    unsafe = np.asarray(end_xy, dtype=float).copy()
    for _ in range(iterations):
        midpoint = 0.5 * (safe + unsafe)
        if is_safe(midpoint):
            safe = midpoint
        else:
            unsafe = midpoint
    return safe


def simulate(course: Course, v0, w0, start_xy, ball=Ball(), env=Environment(),
             dt=0.1, t_max=40.0, keep_paths=25,
             keep_telemetry=False) -> Result:
    n = len(v0)
    pos = np.zeros((n, 3))
    pos[:, :2] = start_xy
    pos[:, 2] = course.sample(pos[:, 0], pos[:, 1])[0]
    vel = v0.copy()
    omega = w0.copy()

    phase = np.full(n, FLIGHT)
    status = np.full(n, AT_REST)
    first_land = np.full((n, 2), np.nan)
    relief = np.full((n, 2), np.nan)
    k = min(keep_paths, n)
    paths = [[pos[i].copy()] for i in range(k)]
    path_phases = [[int(phase[i])] for i in range(k)]
    path_speeds = (
        [[float(np.linalg.norm(vel[i]))] for i in range(k)]
        if keep_telemetry else None
    )
    path_spin_rpm = (
        [[float(np.linalg.norm(omega[i]) / RPM)] for i in range(k)]
        if keep_telemetry else None
    )
    recorded_end = [False] * k

    def deriv(v, w):
        return v, flight_accel(v, w, ball, env), -w / env.spin_decay_tau

    t = 0.0
    while t < t_max and np.any(phase != DONE):
        # ---- Flight: RK4 on airborne balls --------------------------------
        f = np.flatnonzero(phase == FLIGHT)
        if f.size:
            p0, v_0, w_0 = pos[f], vel[f], omega[f]
            k1 = deriv(v_0, w_0)
            k2 = deriv(v_0 + 0.5 * dt * k1[1], w_0 + 0.5 * dt * k1[2])
            k3 = deriv(v_0 + 0.5 * dt * k2[1], w_0 + 0.5 * dt * k2[2])
            k4 = deriv(v_0 + dt * k3[1], w_0 + dt * k3[2])
            p1 = p0 + dt / 6 * (k1[0] + 2 * k2[0] + 2 * k3[0] + k4[0])
            v1 = v_0 + dt / 6 * (k1[1] + 2 * k2[1] + 2 * k3[1] + k4[1])
            w1 = w_0 + dt / 6 * (k1[2] + 2 * k2[2] + 2 * k3[2] + k4[2])

            h0, _, _, surf0, inside0 = course.sample(p0[:, 0], p0[:, 1])
            h1, _, _, surf1, inside = course.sample(p1[:, 0], p1[:, 1])

            # Remember the most recent playable-side boundary point.  Water
            # relief uses the last point where the horizontal flight path
            # crossed into the marked penalty area, even if the ball remained
            # airborne for some time afterward.
            crossed_oob = inside0 & ~inside
            for local_i in np.flatnonzero(crossed_oob):
                global_i = f[local_i]
                relief[global_i] = _last_safe_crossing(
                    course,
                    p0[local_i, :2],
                    p1[local_i, :2],
                    lambda xy: bool(course.sample(xy[0], xy[1])[4]),
                )
            crossed_water = inside0 & inside & (surf0 != WATER) & (surf1 == WATER)
            for local_i in np.flatnonzero(crossed_water):
                global_i = f[local_i]
                relief[global_i] = _last_safe_crossing(
                    course,
                    p0[local_i, :2],
                    p1[local_i, :2],
                    lambda xy: (
                        bool(course.sample(xy[0], xy[1])[4])
                        and int(course.sample(xy[0], xy[1])[3]) != WATER
                    ),
                )
            pos[f], vel[f], omega[f] = p1, v1, w1

            # A ball may fly across the boundary and curve back onto the
            # course.  OOB is determined by where it finishes, not merely by
            # crossing the boundary in flight.  Continue over edge-extruded
            # terrain until contact so the final location decides the result.
            inside_apron = course.inside_oob_apron(p1[:, 0], p1[:, 1])
            phase[f[~inside_apron]] = DONE
            status[f[~inside_apron]] = OUT_OF_BOUNDS

            hit = inside_apron & (p1[:, 2] < h1)
            if np.any(hit):
                g = f[hit]
                gap0 = np.maximum(p0[hit, 2] - h0[hit], 0)
                gap1 = p1[hit, 2] - h1[hit]
                frac = (gap0 / (gap0 - gap1 + 1e-12))[:, None]
                pc = p0[hit] + frac * (p1[hit] - p0[hit])
                vc = v_0[hit] + frac * (v1[hit] - v_0[hit])
                h, gx, gy, surf, contact_inside = course.sample(pc[:, 0], pc[:, 1])
                pc[:, 2] = h
                pos[g] = pc

                new = np.isnan(first_land[g, 0])
                first_land[g[new]] = pc[new, :2]

                landed_oob = ~contact_inside
                phase[g[landed_oob]] = DONE
                status[g[landed_oob]] = OUT_OF_BOUNDS

                wet = ~landed_oob & (surf == WATER)
                phase[g[wet]] = DONE
                status[g[wet]] = IN_WATER

                dry = ~landed_oob & ~wet
                if np.any(dry):
                    gd = g[dry]
                    nv, nw, vn = bounce(vc[dry], omega[gd], gx[dry], gy[dry], surf[dry], ball)
                    vel[gd], omega[gd] = nv, nw
                    to_ground = vn < SKID_NORMAL_THRESHOLD
                    phase[gd[to_ground]] = SKID

        # ---- Skid: ground contact with residual translation/spin slip -----
        q = np.flatnonzero(phase == SKID)
        if q.size:
            skid_start = pos[q, :2].copy()
            _, gx, gy, surf, inside0 = course.sample(pos[q, 0], pos[q, 1])
            normal = np.stack([-gx, -gy, np.ones_like(gx)], axis=1)
            normal /= np.linalg.norm(normal, axis=1, keepdims=True)
            vel[q], omega[q], _ = skid_step(
                vel[q], omega[q], normal, surf, ball, env, dt
            )
            pos[q, :2] += vel[q, :2] * dt
            h, gx2, gy2, surf2, inside = course.sample(pos[q, 0], pos[q, 1])
            pos[q, 2] = h

            crossed_oob = inside0 & ~inside
            for local_i in np.flatnonzero(crossed_oob):
                global_i = q[local_i]
                relief[global_i] = _last_safe_crossing(
                    course,
                    skid_start[local_i],
                    pos[global_i, :2],
                    lambda xy: bool(course.sample(xy[0], xy[1])[4]),
                )
            crossed_water = inside0 & inside & (surf != WATER) & (surf2 == WATER)
            for local_i in np.flatnonzero(crossed_water):
                global_i = q[local_i]
                relief[global_i] = _last_safe_crossing(
                    course,
                    skid_start[local_i],
                    pos[global_i, :2],
                    lambda xy: (
                        bool(course.sample(xy[0], xy[1])[4])
                        and int(course.sample(xy[0], xy[1])[3]) != WATER
                    ),
                )

            status[q[~inside]] = OUT_OF_BOUNDS
            status[q[inside]] = AT_REST
            inside_apron = course.inside_oob_apron(pos[q, 0], pos[q, 1])
            phase[q[~inside_apron]] = DONE
            wet = inside & (status[q] != OUT_OF_BOUNDS) & (surf2 == WATER)
            phase[q[wet]] = DONE
            status[q[wet]] = IN_WATER

            still_dry = inside_apron & inside & ~wet
            if np.any(still_dry):
                local = np.flatnonzero(still_dry)
                normal2 = np.stack(
                    [-gx2[local], -gy2[local], np.ones(len(local))], axis=1
                )
                normal2 /= np.linalg.norm(normal2, axis=1, keepdims=True)
                slip2 = np.linalg.norm(
                    contact_point_slip(
                        vel[q[local]], omega[q[local]], normal2, ball
                    ),
                    axis=1,
                )
                to_roll = slip2 < SKID_SLIP_THRESHOLD
                phase[q[local[to_roll]]] = ROLL

        # ---- Roll: balls on the ground ------------------------------------
        r = np.flatnonzero(phase == ROLL)
        if r.size:
            roll_start = pos[r, :2].copy()
            _, gx, gy, surf, inside0 = course.sample(pos[r, 0], pos[r, 1])
            grad = np.stack([gx, gy], axis=1)
            normal = np.stack([-gx, -gy, np.ones_like(gx)], axis=1)
            normal /= np.linalg.norm(normal, axis=1, keepdims=True)

            # Static friction does no work during ideal rolling, but it must be
            # large enough to supply the torque required on a slope. If not,
            # no-slip rolling cannot be maintained and sliding resumes.
            loses_traction = required_static_friction(normal, ball) > STATIC_FRICTION[surf]
            phase[r[loses_traction]] = SKID
            rolling = ~loses_traction

            roll_accel_fraction = 1.0 / (1.0 + ball.inertia_k)
            v = vel[r, :2] - roll_accel_fraction * env.gravity * grad * dt
            s = np.linalg.norm(v, axis=1)
            s_new = np.maximum(
                s - ROLL_RESIST[surf] * env.gravity * dt,
                0.0,
            )
            v *= (s_new / np.maximum(s, 1e-12))[:, None]
            rr = r[rolling]
            vel[rr, :2] = v[rolling]
            vel[rr, 2] = np.sum(grad[rolling] * v[rolling], axis=1)

            # Keep angular velocity consistent with rolling without slipping.
            # Spin about the surface normal is preserved because torsional
            # resistance is not yet modeled.
            omega_normal = (
                np.sum(omega[rr] * normal[rolling], axis=1, keepdims=True)
                * normal[rolling]
            )
            omega[rr] = (
                np.cross(normal[rolling], vel[rr]) / ball.radius + omega_normal
            )

            holds = (
                roll_accel_fraction * np.linalg.norm(grad, axis=1)
                <= ROLL_RESIST[surf]
            )
            stopped = rolling & (s_new < 1e-3) & holds
            phase[r[stopped]] = DONE

            moving_local_mask = rolling & ~stopped
            moving = r[moving_local_mask]
            pos[moving, :2] += vel[moving, :2] * dt
            h, _, _, surf2, inside = course.sample(pos[moving, 0], pos[moving, 1])
            pos[moving, 2] = h
            moving_local = np.flatnonzero(moving_local_mask)
            crossed_oob = inside0[moving_local] & ~inside
            for local_i in np.flatnonzero(crossed_oob):
                global_i = moving[local_i]
                relief[global_i] = _last_safe_crossing(
                    course,
                    roll_start[moving_local[local_i]],
                    pos[global_i, :2],
                    lambda xy: bool(course.sample(xy[0], xy[1])[4]),
                )
            crossed_water = (
                inside0[moving_local]
                & inside
                & (surf[moving_local] != WATER)
                & (surf2 == WATER)
            )
            for local_i in np.flatnonzero(crossed_water):
                global_i = moving[local_i]
                relief[global_i] = _last_safe_crossing(
                    course,
                    roll_start[moving_local[local_i]],
                    pos[global_i, :2],
                    lambda xy: (
                        bool(course.sample(xy[0], xy[1])[4])
                        and int(course.sample(xy[0], xy[1])[3]) != WATER
                    ),
                )
            status[moving[~inside]] = OUT_OF_BOUNDS
            status[moving[inside]] = AT_REST
            inside_apron = course.inside_oob_apron(
                pos[moving, 0], pos[moving, 1]
            )
            phase[moving[~inside_apron]] = DONE
            wet = (
                inside
                & (status[moving] != OUT_OF_BOUNDS)
                & (surf2 == WATER)
            )
            phase[moving[wet]] = DONE
            status[moving[wet]] = IN_WATER

        # DONE is the gameplay definition of a completely stopped ball. The
        # rolling model intentionally omits torsional resistance and can leave
        # residual spin about the surface normal after translation stops; zero
        # both state vectors here so the terminal state is self-consistent.
        done = np.flatnonzero(phase == DONE)
        vel[done] = 0.0
        omega[done] = 0.0

        for i in range(k):
            if phase[i] != DONE or not recorded_end[i]:
                paths[i].append(pos[i].copy())
                path_phases[i].append(int(phase[i]))
                if keep_telemetry:
                    path_speeds[i].append(float(np.linalg.norm(vel[i])))
                    path_spin_rpm[i].append(float(np.linalg.norm(omega[i]) / RPM))
                recorded_end[i] = phase[i] == DONE
        t += dt

    # Any first_land still NaN (e.g. went OOB in the air) -> use final position.
    miss = np.isnan(first_land[:, 0])
    first_land[miss] = pos[miss, :2]
    surface = course.sample(pos[:, 0], pos[:, 1])[3]
    missing_relief = np.isnan(relief[:, 0])
    relief[missing_relief] = pos[missing_relief, :2]
    return Result(
        rest=pos[:, :2].copy(),
        status=status,
        surface=surface,
        first_land=first_land,
        paths=[np.array(p) for p in paths],
        relief=relief,
        path_phases=[np.array(p, dtype=np.uint8) for p in path_phases],
        path_speeds=(
            [np.array(p) for p in path_speeds] if keep_telemetry else None
        ),
        path_spin_rpm=(
            [np.array(p) for p in path_spin_rpm] if keep_telemetry else None
        ),
    )


# ----------------------------------------------------------------------------
# Heatmap and reporting
# ----------------------------------------------------------------------------
def smooth2d(A, sigma_cells=1.5):
    """Separable Gaussian blur (NumPy only) to turn a histogram into a heatmap."""
    rad = int(3 * sigma_cells)
    ker = np.exp(-0.5 * (np.arange(-rad, rad + 1) / sigma_cells) ** 2)
    ker /= ker.sum()
    A = np.apply_along_axis(lambda m: np.convolve(m, ker, mode="same"), 0, A)
    return np.apply_along_axis(lambda m: np.convolve(m, ker, mode="same"), 1, A)


def landing_density(course: Course, res: Result, bin_size=2.0,
                    sigma_cells=1.5, min_fraction=0.05, bounds=None):
    """Return the shared smoothed landing density used by 2D and 3D views."""
    # Preserve actual OOB exit positions in a visual apron around the playable
    # course. Only exceptionally large integration steps are clipped to the
    # apron's outside edge, rather than being misreported on the course boundary.
    finish_positions = res.rest.copy()
    display_x_min = course.x0 - OOB_DISPLAY_MARGIN_M
    display_x_max = course.x0 + (course.nx - 1) * course.dx + OOB_DISPLAY_MARGIN_M
    display_y_min = course.y0 - OOB_DISPLAY_MARGIN_M
    display_y_max = course.y0 + (course.ny - 1) * course.dx + OOB_DISPLAY_MARGIN_M
    finish_positions[:, 0] = np.clip(
        finish_positions[:, 0], display_x_min, display_x_max
    )
    finish_positions[:, 1] = np.clip(
        finish_positions[:, 1], display_y_min, display_y_max
    )
    if bounds is None:
        x_min, x_max = display_x_min, display_x_max
        y_min, y_max = display_y_min, display_y_max
    else:
        x_min = max(display_x_min, float(bounds[0]))
        x_max = min(display_x_max, float(bounds[1]))
        y_min = max(display_y_min, float(bounds[2]))
        y_max = min(display_y_max, float(bounds[3]))
        # An extreme OOB integration step can put the requested local window
        # wholly beyond the finite display apron. Fall back to the safe full
        # display extent rather than constructing reversed histogram edges.
        if x_min >= x_max:
            x_min, x_max = display_x_min, display_x_max
        if y_min >= y_max:
            y_min, y_max = display_y_min, display_y_max
    bins_x = np.arange(x_min, x_max + bin_size, bin_size)
    bins_y = np.arange(y_min, y_max + bin_size, bin_size)
    density, edges_x, edges_y = np.histogram2d(
        finish_positions[:, 0], finish_positions[:, 1], bins=[bins_x, bins_y]
    )
    sample_count = density.sum()
    density = smooth2d(density, sigma_cells=sigma_cells)
    # Convolution at the course edge otherwise loses kernel mass. Preserve one
    # total unit per physical shot, including water and OOB outcomes.
    if density.sum() > 0:
        density *= sample_count / density.sum()
    threshold = density.max() * min_fraction if density.size else 0.0
    visible = density >= threshold if threshold > 0 else np.zeros_like(density, dtype=bool)
    centers_x = 0.5 * (edges_x[:-1] + edges_x[1:])
    centers_y = 0.5 * (edges_y[:-1] + edges_y[1:])
    return centers_x, centers_y, density, visible


def shot_statistics(res: Result, start_xy, aim_xy) -> dict[str, float]:
    """Return display-ready shot metrics without printing or plotting."""
    start = np.asarray(start_xy)
    aim_dir = np.asarray(aim_xy) - start
    aim_distance = np.linalg.norm(aim_dir)
    if aim_distance == 0:
        raise ValueError("aim point must differ from start point")
    aim_dir = aim_dir / aim_distance
    right = np.array([aim_dir[1], -aim_dir[0]])          # unit vector to the right of aim
    carry = (res.first_land - start) @ aim_dir * M_TO_YD
    total = (res.rest - start) @ aim_dir * M_TO_YD
    lateral = (res.rest - start) @ right * M_TO_YD
    n = len(res.status)
    stats = {
        "carry_mean_yd": float(carry.mean()),
        "carry_sd_yd": float(carry.std()),
        "total_mean_yd": float(total.mean()),
        "total_sd_yd": float(total.std()),
        "lateral_mean_yd": float(lateral.mean()),
        "lateral_sd_yd": float(lateral.std()),
        "water_pct": float(100 * np.mean(res.status == IN_WATER)),
        "ob_pct": float(100 * np.mean(res.status == OUT_OF_BOUNDS)),
    }
    for code, name in enumerate(SURFACES):
        if name != "water":
            stats[f"{name}_pct"] = float(
                100 * np.sum((res.status == AT_REST) & (res.surface == code)) / n
            )
    return stats


def summarize(res: Result, start_xy, aim_xy):
    stats = shot_statistics(res, start_xy, aim_xy)
    print(f"  carry   mean {stats['carry_mean_yd']:6.1f} yd   sd {stats['carry_sd_yd']:5.1f}")
    print(f"  total   mean {stats['total_mean_yd']:6.1f} yd   sd {stats['total_sd_yd']:5.1f}")
    print(
        f"  lateral mean {stats['lateral_mean_yd']:+6.1f} yd   "
        f"sd {stats['lateral_sd_yd']:5.1f}  (+ = right)"
    )
    print("  finish: ", end="")
    parts = []
    for name in SURFACES:
        if name == "water":
            continue
        parts.append(f"{name} {stats[f'{name}_pct']:.1f}%")
    parts.append(f"water {stats['water_pct']:.1f}%")
    parts.append(f"OB {stats['ob_pct']:.1f}%")
    print(", ".join(parts))


def _draw_top_down(ax, course: Course, res: Result, start_xy, aim_xy,
                   actual: Result | None, title: str):
    xs = course.x0 + course.dx * np.arange(course.nx)
    ys = course.y0 + course.dx * np.arange(course.ny)
    # Display: downrange goes up the screen, right is right.
    Xd, Yd = np.meshgrid(-ys * M_TO_YD, xs * M_TO_YD)

    ax.set_facecolor(OUT_OF_BOUNDS_COLOR)
    ax.pcolormesh(Xd, Yd, course.S, cmap=ListedColormap(SURFACE_COLORS),
                  vmin=-0.5, vmax=len(SURFACES) - 0.5, shading="nearest")
    ax.contour(Xd, Yd, course.H, levels=12, colors="k", linewidths=0.3, alpha=0.3)

    cx, cy, density, visible = landing_density(course, res)
    masked_density = np.ma.masked_where(~visible, density)
    HX, HY = np.meshgrid(-cy * M_TO_YD, cx * M_TO_YD)
    heat = ListedColormap(plt.get_cmap("inferno")(np.linspace(0.35, 1.0, 256)))
    ax.pcolormesh(HX, HY, masked_density, cmap=heat, alpha=0.8, shading="nearest")

    for p in res.paths:
        ax.plot(-p[:, 1] * M_TO_YD, p[:, 0] * M_TO_YD, lw=0.5, color="white", alpha=0.5)
    sx, sy = start_xy
    ax.plot(
        [-sy * M_TO_YD, -aim_xy[1] * M_TO_YD],
        [sx * M_TO_YD, aim_xy[0] * M_TO_YD],
        color="cyan",
        linestyle="--",
        linewidth=1.4,
        alpha=0.9,
    )
    ax.plot(-sy * M_TO_YD, sx * M_TO_YD, "wo", ms=6, mec="k")
    ax.plot(-aim_xy[1] * M_TO_YD, aim_xy[0] * M_TO_YD, "w+", ms=14, mew=2)
    if actual is not None:
        ax.plot(-actual.rest[0, 1] * M_TO_YD, actual.rest[0, 0] * M_TO_YD,
                "*", color="cyan", ms=16, mec="k", label="actual shot")
        ax.legend(loc="lower left")
    ax.set_aspect("equal")
    ax.set_xlabel("yards (right +)")
    ax.set_ylabel("yards downrange")
    ax.set_title(title)


def _draw_side_view(ax, res: Result):
    for p in res.paths:
        ax.plot(p[:, 0] * M_TO_YD, p[:, 2] * M_TO_YD, lw=0.8, alpha=0.7)
    ax.set_xlabel("yards downrange")
    ax.set_ylabel("height (yd)")
    ax.set_title("Side view of sample trajectories")
    ax.grid(alpha=0.3)


def plot_top_down(course: Course, res: Result, start_xy, aim_xy,
                  actual: Result | None, title: str):
    """Create the primary tactical view without constructing the side view."""
    fig, ax = plt.subplots(figsize=(7, 10))
    _draw_top_down(ax, course, res, start_xy, aim_xy, actual, title)
    fig.tight_layout()
    return fig


def plot_side_view(res: Result):
    """Create an optional trajectory profile figure."""
    fig, ax = plt.subplots(figsize=(11, 4))
    _draw_side_view(ax, res)
    fig.tight_layout()
    return fig


def plot(course: Course, res: Result, start_xy, aim_xy, actual: Result | None,
         title: str, out_path: str | None = None, show: bool = False):
    """Create the original combined CLI report."""
    fig, (ax, ax2) = plt.subplots(1, 2, figsize=(13, 8),
                                  gridspec_kw=dict(width_ratios=[1, 1.4]))
    _draw_top_down(ax, course, res, start_xy, aim_xy, actual, title)
    _draw_side_view(ax2, res)

    fig.tight_layout()
    if out_path:
        fig.savefig(out_path, dpi=130)
        print(f"  saved {out_path}")
    if show:
        plt.show()
    return fig


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--club", default="driver", choices=CLUBS)
    ap.add_argument("--shot", default="stock", choices=SHOT_TYPES)
    ap.add_argument("--n", type=int, default=100, help="number of Monte Carlo samples")
    ap.add_argument("--start", type=float, nargs=2, default=[2.0, 0.0], metavar=("X", "Y"),
                    help="ball position in metres (x downrange, y left)")
    ap.add_argument("--target", type=float, nargs=2, default=[260.0, -5.0], metavar=("X", "Y"),
                    help="aim point in metres (x downrange, y left)")
    ap.add_argument("--wind-mph", type=float, default=0.0)
    ap.add_argument("--wind-dir", type=float, default=0.0,
                    help="direction the wind blows TOWARD, deg; 0 = downwind, 90 = toward the right")
    ap.add_argument("--air-density", type=float, default=1.225)
    ap.add_argument("--seed", type=int, default=2)
    ap.add_argument("--out", default="heatmap.png")
    ap.add_argument("--show", action="store_true")
    args = ap.parse_args()

    course = make_test_hole()
    club = CLUBS[args.club]
    wd = np.radians(args.wind_dir)
    env = Environment(air_density=args.air_density,
                      wind=args.wind_mph * MPH * np.array([np.cos(wd), -np.sin(wd), 0.0]))

    start = np.array(args.start)
    aim = np.array(args.target)
    to_aim = aim - start
    aim_deg = np.degrees(np.arctan2(-to_aim[1], to_aim[0]))   # positive = right

    rng = np.random.default_rng(args.seed)

    # Forecast: N samples.
    Z = draw_standard_normals(args.n, rng)
    v0, w0, _ = launch_conditions(Z, club, args.shot, aim_deg)
    t0 = time.perf_counter()
    res = simulate(course, v0, w0, start, env=env)
    elapsed = time.perf_counter() - t0

    # The actual shot: one more draw from the same distribution and code path.
    Za = draw_standard_normals(1, rng)
    va, wa, _ = launch_conditions(Za, club, args.shot, aim_deg)
    actual = simulate(course, va, wa, start, env=env, keep_paths=0)

    print(f"{club.name}, {args.shot}, {args.n} samples: simulated in {elapsed * 1000:.0f} ms")
    summarize(res, start, aim)
    title = f"{club.name} ({args.shot}), {args.n} samples"
    if args.wind_mph:
        title += f", wind {args.wind_mph:.0f} mph @ {args.wind_dir:.0f}°"
    plot(course, res, start, aim, actual, title, args.out, args.show)


if __name__ == "__main__":
    main()
