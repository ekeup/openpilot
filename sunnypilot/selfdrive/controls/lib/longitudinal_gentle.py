"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import numpy as np

# Limo mode acceleration, added for Erik (Dec 11, 2026).
#
# Erik's requirements: "reduce maximum acceleration, sometimes jerk is too
# much", "I don't need any changes for braking, just acceleration", and the
# old relaxed slot becomes Limo -- much bigger gap (t_follow in long_mpc.py),
# extremely smooth acceleration, quiet alerts (quiet_mode.py). Final scope,
# 13:53 EST: "For now, we're just changing it for limo mode. We'll test it in
# limo mode. Cut it in half for limo mode. The max." So Slipstream /
# Aggressive / Standard are behaviour-identical to stock, Limo's max
# acceleration is exactly 1.0 m/s^2 (half the MPC's 2.0), and there are no
# general accel/smoothness settings for now -- test-first in Limo, and
# leaving Limo is the stock restore. The internal cereal enum stays
# `relaxed` for log/schema compatibility; Limo is its display name everywhere
# a person can see it.
#
# Which 2.0, and why the cap lives here (ACCEL_MAX audit, Dec 11, 2026):
# opendbc ACCEL_MAX = 2.0 is the MPC's soft accel bound (long_mpc.py params),
# the planner's initial clip and coast fallback, and half the
# excessive-actuation sanity threshold in selfdrived/helpers.py. It is not
# what the car is asked for: the planner already tapers the output
# [1.6, 1.2, 0.8, 0.6] m/s^2 at [0, 10, 25, 40] m/s (~0.72 at 70 mph, and
# highway aTarget never reached 1.0 in Erik's logs), and the Honda Nidec PID
# has its own flat 1.6 ceiling downstream. Halving ACCEL_MAX globally would
# change every mode, the MPC's plans and FCW inputs, and the sanity check.
# Instead LIMO_MAX_ACCEL caps the planner output in Limo only, after the
# stock clip. Plainly: the 1.0 ceiling itself bites at launch and low speed
# (97% of logged launches peaked above it); the Limo taper below does the
# highway work (0.46 at 70 mph). The cap is on desired net acceleration
# (aTarget): the PID downstream can still command more than 1.0 to achieve
# it uphill or into wind, and the car controller's pitch feedforward is
# untouched, so hill authority is not capped at 1.0 of pedal. Driver gas is
# unaffected -- the interceptor takes the max of driver and command.
#
# Jerk: the MPC jerk/a-change costs are symmetric, so raising them would
# soften braking onset too, which Erik ruled out. Jerk factor stays 1.0 and
# smoothness is a positive-only onset limit. Erik approved "~0.6 m/s^3" as a
# starting target; the logs show 0.6 at highway speed is the status quo
# (relaxed commanded positive-jerk p99 0.405 m/s^3, only 0.19% of samples
# >= 0.6), so Limo deliberately deviates from a flat 0.6: 0.55 at low speed
# (near his number, where launches live) fading to 0.28 on the highway,
# where 0.6 would feel like nothing changed. All numbers are tunable
# constants below, in this one place.
#
# Braking-untouched proof for limit_positive_accel: the ceiling is
# min(cap, max(0, prev + jerk*dt)) with cap > 0, so ceiling >= 0 always.
# For any frame where the stock output raw <= 0, min(raw, ceiling) == raw
# exactly, for every prev/cap/jerk. Downward moves are never held up (the
# cap can only pull a positive target down sooner), and brake release to 0
# is immediate because of the max(0, ...). Nothing upstream (MPC
# bounds/costs, shouldStop, FCW) or downstream (PID, car controller, panda)
# is touched. The honest boundary: a car that accelerated more gently
# arrives at a braking event slower or further back, and Limo's larger
# t_follow starts lead deceleration earlier and can ask for firmer
# deceleration to re-gap after a cut-in -- gap and arrival state change,
# the brake path itself does not.
#
# This module imports no cereal/native code, so the limiter and display map
# are unit-testable off-device.

# --- Display names -----------------------------------------------------------
# The personality-changed toast used to derive its text from the cereal enum
# name, so it would have kept announcing the old name after every menu was
# relabelled. This map is the single source for that derived string.
PERSONALITY_DISPLAY_NAMES = {
  "aggressive": "Aggressive",
  "standard": "Standard",
  "relaxed": "Limo",  # internal enum name kept for log compat; displayed as Limo
  "slipstream": "Slipstream",
}
# Enum order (cereal/log.capnp LongitudinalPersonality), for int/field inputs.
_PERSONALITY_ENUM_NAMES = ("aggressive", "standard", "relaxed", "slipstream")


def personality_display_name(personality) -> str:
  """User-visible name for a personality given as enum name, int, or capnp field."""
  raw = getattr(personality, "raw", personality)
  if isinstance(raw, int) and not isinstance(raw, bool) and 0 <= raw < len(_PERSONALITY_ENUM_NAMES):
    return PERSONALITY_DISPLAY_NAMES[_PERSONALITY_ENUM_NAMES[raw]]
  name = str(personality).strip().lower()
  return PERSONALITY_DISPLAY_NAMES.get(name, str(personality).title())


# --- Tunable constants (the one place to re-tune) ----------------------------

# Erik, Dec 11, 2026: "Cut it in half for limo mode. The max." Half the MPC's
# 2.0 m/s^2 bound, as a hard ceiling on Limo's planner output at every speed,
# cruise included. Explicit and tunable rather than folded into the taper,
# so the number Erik asked for is the number in the code. 1.0 at a
# standstill is safely above the CR-V's ~0.72 creep-brake threshold (gas > 0
# needs > 0.15 * 4.8 of command in the Honda Nidec controller), so launch
# never relies on the PID integrator alone; a 0.7-0.8 flat ceiling would sit
# on that threshold and risk a lurchy or integrator-reliant launch.
LIMO_MAX_ACCEL = 1.0  # m/s^2

# Limo acceleration taper (candidate C from the log study), m/s^2 at the
# stock breakpoints. The 1.0 ceiling above flattens its first metres per
# second (the taper crosses 1.0 at 4 m/s); from there the taper is the cap:
# ~0.77 at 30 mph, 0.56 at 50, 0.46 at 70 vs 0.72 stock -- clips roughly the
# top 2% of highway commands, the clear-road resume surges, and nothing
# about ordinary following (highway aTarget p95 is only 0.26).
LIMO_ACCEL_BP = (0.0, 10.0, 25.0, 40.0)  # m/s, same breakpoints as stock
LIMO_ACCEL_VALS = (1.1, 0.85, 0.5, 0.4)  # m/s^2, before LIMO_MAX_ACCEL

# Positive jerk onset limit, m/s^3: flat at low speed, fading between 10 and
# 22 m/s to a flat highway value. Speed-dependent because one number cannot
# serve both ends -- 0.28 would need ~3.6 s just to reach the launch ceiling,
# and a launch-friendly 0.55-0.6 is status quo on the highway (see header).
LIMO_JERK_BP = (0.0, 10.0, 22.0)  # m/s
LIMO_JERK_VALS = (0.55, 0.55, 0.28)  # m/s^3


def limit_positive_accel(raw: float, prev: float, cap: float, jerk: float, dt: float) -> float:
  """Cap positive accel and ramp increases into positive territory.

  raw <= 0 always returns raw exactly -- see the proof in the header.
  """
  ceiling = min(cap, max(0.0, prev + jerk * dt))
  return min(raw, ceiling)


def limo_limits(v_ego: float) -> tuple[float, float]:
  """Effective Limo (cap, jerk) at this speed."""
  cap = min(LIMO_MAX_ACCEL, float(np.interp(v_ego, LIMO_ACCEL_BP, LIMO_ACCEL_VALS)))
  jerk = float(np.interp(v_ego, LIMO_JERK_BP, LIMO_JERK_VALS))
  return cap, jerk


class LimoAcceleration:
  """Limiter state, owned by the longitudinal planner. Limo only."""

  def __init__(self):
    self.prev = 0.0  # last output, m/s^2

  def update(self, raw: float, v_ego: float, is_limo: bool, reset_state: bool, dt: float) -> float:
    if reset_state:
      # Disengaged / cruise uninitialised: publish the stock plan untouched
      # and forget it, so engagement always ramps from zero rather than
      # from a stale disengaged plan.
      self.prev = 0.0
      return raw

    if not is_limo:
      # Slipstream / Aggressive / Standard: stock output, unchanged, by
      # construction. prev still tracks it, so cycling into Limo
      # mid-acceleration ramps from where the car actually is, not from a
      # stale zero.
      self.prev = float(raw)
      return raw

    cap, jerk = limo_limits(v_ego)
    out = limit_positive_accel(float(raw), self.prev, cap, jerk, dt)
    self.prev = out
    return out
