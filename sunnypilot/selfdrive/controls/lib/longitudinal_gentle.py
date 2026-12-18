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
# Update (Erik, Dec 17, 2026): the ceiling is now 0.9 m/s^2, lowered from
# the 1.0 of the original Dec 11 design described in this essay. The taper,
# jerk and braking behaviour are unchanged.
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
#
# --- Limo v2 addendum (Dec 15, 2026) ----------------------------------------
# Erik reversed the Dec 13 "braking untouched" decision above: "make it as
# smooth as possible, with a default three second gap, and use that gap to
# have better braking and better acceleration... like the best limo drivers
# in the world... without sacrificing any safety." So v2: t_follow 2.8 ->
# 3.0 s (long_mpc.py), the acceleration side below is unchanged, and
# LimoComfortBrake (bottom of this file) adds comfort braking -- a decel
# cap and a brake-jerk ramp on the planner output, Limo only at first
# (extended to Slipstream on Dec 17, 2026; see the addendum below), that
# is fenced in by escape conditions which hand the stock output through
# exactly the moment anything safety-relevant demands more. The v1
# braking-untouched proof above still holds for limit_positive_accel
# itself; braking behaviour in Limo is now governed by the v2 section.
# Design consult and review: Claude (see limo-v2-2026-12-15.md in
# comma-review). The honest boundary, same shape as v1's: inside the
# comfort band the car brakes later and gentler than stock would -- that
# is the feature -- and the escape set is the entire safety case for it.
#
# Update (Erik, Dec 17, 2026): the gap is back to the v1 value -- t_follow
# 2.8 s in long_mpc.py (~94 m at 70 mph, was 3.0 s / ~100 m in v2). No
# comfort-brake parameter moved with it: the escapes are kinematic on the
# actual gap (a_req, demand, aLeadK) or scale with the desired distance
# (danger zone), so the safety case is re-checked, not re-tuned -- see
# the review record in overlay-text-110-2026-12-17.md (comma-review).
#
# --- Per-mode max accel addendum (Dec 17, 2026) ------------------------------
# Erik, Dec 17, 2026 ~21:24 EST: "Set the max acceleration to Slipstream:
# 0.8, Aggressive 1.8, Standard 1.5, Limo 0.9." Erik revised two of those
# numbers minutes later (~21:42 EST): Aggressive 1.8 -> 1.6, Standard
# 1.5 -> 1.2; the constants below are the revised values. The Dec 11 "just Limo"
# scope at the top of this file is superseded: every personality now has
# a max-acceleration ceiling, applied by this same limiter in the
# planner, after the stock clip, under the same conditions the Limo cap
# has always had (positive targets only, braking bit-exact, reset
# publishes stock). What does NOT generalise: Limo's speed taper and
# jerk onset ramp stay Limo-only -- they are its smoothness character,
# not its ceiling -- and comfort braking stays Limo-only
# (superseded the same evening by the Slipstream extension addendum
# below). Slipstream /
# Aggressive / Standard get flat ceilings (MODE_MAX_ACCEL below): no
# taper and no onset ramp of their own. A pure ceiling cannot step
# further than the stock output itself steps (min(raw, cap) is
# 1-Lipschitz in raw); the one genuinely new step is a driver-initiated
# personality switch mid-acceleration, bounded by the difference
# between the two caps -- accepted in Claude's Dec 17, 2026 review and
# pinned in the tests. Limo's own numbers are untouched: ceiling 0.9
# over the same taper and jerk, via limo_limits.
#
# One flag, Erik's number notwithstanding: Slipstream's 0.8 sits only
# ~0.08 above the CR-V's ~0.72 standstill creep-brake threshold (see
# LIMO_MAX_ACCEL below -- the reason Limo's ceiling was never set under
# 0.9). The cap is on aTarget, not pedal, and the PID can still command
# past it to hold the target uphill or into wind, so launches should
# still move -- but Slipstream launch feel is the thing to watch on the
# first drives with this build.
# --- Slipstream extension (Dec 17, 2026) ----------------------------------
# Erik: Slipstream is the fuel-economy mode (1.0 s gap, drafting behind a
# lead -- a box truck is the best case), and the saving is in gradual
# changes: every brake tap is fuel turned into heat, and every overshoot
# is paid for twice. So the v2 comfort braking above now also runs under
# Slipstream -- the same LimoComfortBrake, the same -1.5 m/s^2 cap, the
# same escapes, one shared code path; the planner just passes the comfort
# gate for both personalities (is_comfort). Nothing is re-tuned, and no
# escape needed re-tuning: the demand escape is an absolute threshold on
# the planner's own output, a_req and the aLeadK trigger are absolute
# (a_req depends on STOP_DISTANCE only), and shouldStop / forceDecel /
# crash / solver triggers are personality-independent. The one scaled
# input is the danger zone, and it shrinks with the personality's
# desired distance: 0.5 x (1.0 s gap + 6 m) is 18.6 m at 70 mph, vs
# ~47 m in Limo -- closing traffic at the short gap is covered by the
# absolute a_req escape instead (a lead 10 mph slower at Slipstream's
# nominal 70 mph gap already needs ~4.15 m/s^2, far past the 1.2
# trigger), which is the same property that let Limo's gap move
# 3.0 -> 2.8 without touching a parameter. The LIMO_ constant names
# stay: they name the shared comfort envelope, wherever it runs.
# Braking only: the acceleration limiter above is untouched by this
# change (Slipstream's accel cap is the accel-per-mode work),
# Aggressive and Standard braking stay stock, and E2E braking stays
# stock in both comfort personalities (no radar state, no escapes).
# One honest difference of degree, not of kind: at a 1.0 s gap the
# comfort band is entered closer to the lead than at 2.8 s, so the
# escapes do correspondingly more of the work -- they are the safety
# case, exactly as they are in Limo.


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


def personality_key(personality) -> str:
  """Canonical enum-name key for a personality given as enum name, int, or capnp field."""
  raw = getattr(personality, "raw", personality)
  if isinstance(raw, int) and not isinstance(raw, bool) and 0 <= raw < len(_PERSONALITY_ENUM_NAMES):
    return _PERSONALITY_ENUM_NAMES[raw]
  return str(personality).strip().lower()


# --- Tunable constants (the one place to re-tune) ----------------------------

# Erik, Dec 11, 2026: "Cut it in half for limo mode. The max." Half the MPC's
# 2.0 m/s^2 bound, as a hard ceiling on Limo's planner output at every speed,
# cruise included. Explicit and tunable rather than folded into the taper,
# so the number Erik asked for is the number in the code. 1.0 at a
# standstill is safely above the CR-V's ~0.72 creep-brake threshold (gas > 0
# needs > 0.15 * 4.8 of command in the Honda Nidec controller), so launch
# never relies on the PID integrator alone; a 0.7-0.8 flat ceiling would sit
# on that threshold and risk a lurchy or integrator-reliant launch.
# Erik, Dec 17, 2026: lowered to 0.9 -- still above the ~0.72 creep-brake
# threshold, with a ~0.18 margin (was ~0.28 at 1.0).
LIMO_MAX_ACCEL = 0.9  # m/s^2

# Limo acceleration taper (candidate C from the log study), m/s^2 at the
# stock breakpoints. The 0.9 ceiling above flattens its first metres per
# second (the taper crosses 0.9 at 8 m/s); from there the taper is the cap:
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

# Flat max-acceleration ceilings for the non-Limo personalities (Erik,
# Dec 17, 2026). Flat: no speed taper and no jerk onset ramp -- those
# stay Limo-only (see the per-mode addendum in the header). Limo
# (relaxed) is deliberately absent here: its ceiling is LIMO_MAX_ACCEL
# over its taper, via limo_limits / mode_limits.
#
# Binding envelope in this tree (verified Dec 17, 2026): the planner
# clips aTarget to get_max_accel(v) -- the [1.6, 1.2, 0.8, 0.6] taper --
# before this limiter, in ACC and E2E alike, so a flat ceiling can only
# bind where the taper sits above it: Slipstream 0.8 below ~25 m/s,
# Standard 1.2 below 10 m/s, Aggressive 1.6 never (it equals the taper
# max at a standstill and the taper is below it at every speed above
# zero). The ceilings are Erik's stated maxima, implemented as asked;
# in Aggressive's case the stock taper is simply already at or below
# the cap everywhere.
MODE_MAX_ACCEL = {
  "slipstream": 0.8,
  "aggressive": 1.6,
  "standard": 1.2,
}  # m/s^2


def limit_positive_accel(raw: float, prev: float, cap: float, jerk: float | None, dt: float) -> float:
  """Cap positive accel and ramp increases into positive territory.

  raw <= 0 always returns raw exactly -- see the proof in the header.
  jerk None is a pure ceiling (the flat per-mode caps): no onset ramp
  beyond what the stock path already applies.
  """
  ceiling = cap if jerk is None else min(cap, max(0.0, prev + jerk * dt))
  return min(raw, ceiling)


def limo_limits(v_ego: float) -> tuple[float, float]:
  """Effective Limo (cap, jerk) at this speed."""
  cap = min(LIMO_MAX_ACCEL, float(np.interp(v_ego, LIMO_ACCEL_BP, LIMO_ACCEL_VALS)))
  jerk = float(np.interp(v_ego, LIMO_JERK_BP, LIMO_JERK_VALS))
  return cap, jerk


def mode_limits(personality, v_ego: float) -> tuple[float, float | None]:
  """Effective (cap, jerk) for a personality at this speed.

  Limo (relaxed) is limo_limits: ceiling over taper, with the jerk
  onset ramp. Every other personality is its flat MODE_MAX_ACCEL
  ceiling with jerk None (pure ceiling, speed-independent). An unknown
  personality raises KeyError; the planner's MPC path (get_T_FOLLOW)
  already rejects those upstream, so this is unreachable in production.
  """
  if personality_key(personality) == "relaxed":
    return limo_limits(v_ego)
  return MODE_MAX_ACCEL[personality_key(personality)], None


class ModeAcceleration:
  """Per-mode positive-accel limiter state, owned by the longitudinal planner.

  The planner calls update for every personality; what differs is only
  the (cap, jerk) from mode_limits. prev tracks the limited output --
  what the car was actually asked for (identical to stock whenever
  raw <= 0, which passes through exactly) -- so switching personalities
  mid-acceleration ramps or caps from reality, never from a stale
  un-limited plan.
  """

  def __init__(self):
    self.prev = 0.0  # last output, m/s^2

  def update(self, raw: float, v_ego: float, personality, reset_state: bool, dt: float) -> float:
    if reset_state:
      # Disengaged / cruise uninitialised: publish the stock plan untouched
      # and forget it, so engagement always ramps from zero rather than
      # from a stale disengaged plan.
      self.prev = 0.0
      return raw

    cap, jerk = mode_limits(personality, v_ego)
    out = limit_positive_accel(float(raw), self.prev, cap, jerk, dt)
    self.prev = out
    return out


# The pre-generalisation name, kept as an import alias only: update()'s
# signature changed in the Dec 17, 2026 per-mode addendum (personality
# replaces is_limo), so old callers must be updated, not just re-imported.
LimoAcceleration = ModeAcceleration


# --- Limo v2 comfort braking -------------------------------------------------
#
# What a good chauffeur actually does, in planner terms: with a big gap
# (2.8 s; v2's 3.0 s was set back by Erik on Dec 17, 2026) there is time,
# so braking starts early, builds at a
# limited rate (brake jerk), and peaks low (comfort decel cap) -- the car
# eases down on the gap instead of arriving late and braking firmly. And
# when something genuinely needs the brakes, a chauffeur brakes: the
# comfort path below is fenced in by escapes, any one of which hands the
# stock planner output through exactly, that same frame, with the state
# snapped to it. The limiter can therefore only ever soften braking the
# stock planner itself considers gentle, in situations an independent
# kinematic check also considers gentle.
#
# The escapes (any one releases; planner computes the state ones):
#   demand    raw <= LIMO_ESCAPE_DECEL -- the stock planner wants more
#             than the comfort envelope; its word is final.
#   a_req     the constant decel required to stop behind the lead at the
#             stop distance, assuming the lead holds its speed, reaches
#             LIMO_A_REQ_ON (hysteresis off at LIMO_A_REQ_OFF). This is
#             the trigger that covers closing traffic and stopped leads,
#             and the plateau case where stock demand sits inside the
#             band while the gap quietly erodes.
#   state     shouldStop, forceDecel, MPC crash counter >= 1, lead
#             braking hard (aLeadK), or the gap inside
#             LIMO_DANGER_FRACTION of the desired distance.
# The latch then holds the escape for at least LIMO_ESCAPE_DWELL and
# until demand is back above LIMO_ESCAPE_RELEASE_DECEL with every state
# trigger clear, so the boundary cannot chatter, and a radar dropout
# mid-brake cannot release it early (release needs a shallow demand,
# which a dropout does not produce).
#
# Numbers, and why (Claude design consult, Dec 15, 2026):
#   cap -1.5 m/s^2: the v1 offline MPC study at the old 2.8 s gap planned
#     -0.27..-0.68 for same-speed cut-ins at 74..25 m and -1.25 for a
#     5 mph slower lead at 45 m; ordinary following lives well inside
#     -1.5. The cap is an outer bound -- with a_req escaping at 1.2, the
#     jerk ramp does most of the felt work.
#   jerk 0.8 m/s^3: 0 to -1.5 in ~1.9 s. 0.6 would feel stricter-limo
#     but costs more margin against a step demand; 0.8 until a
#     closed-loop measurement says otherwise.
#   escape -2.0: Erik's logged clean highway braking demand median was
#     ~-1.4 and never below ~-2.0 (Dec 11, 2026 assessment), so -2.0
#     almost never fires in ordinary braking, and anything past it is
#     definitionally not comfort braking.
#   a_req on 1.2 / off 0.9: fires at ~114 m behind a 10 mph slower lead
#     at 70 mph (at the 93.6 m nominal gap that lead already gives
#     ~1.48, so highway closing runs on stock, deliberately) and at
#     ~400 m from a stopped lead. The crossing distances are pure
#     kinematics on the actual gap -- they do not move with t_follow;
#     only the at-the-nominal-gap reading does (was ~1.38 at 3.0 s).
#   Below LIMO_BRAKE_MIN_SPEED the limiter is bypassed entirely: at
#     creep speeds the 6 m buffer and the stop approach matter more
#     than onset smoothness, and shouldStop escapes cover the stop.
#
# MPC bounds/costs, shouldStop computation, FCW, the PID and the car
# controller are untouched, exactly as in v1 -- the symmetric MPC costs
# stay stock so urgent braking onset inside the solver is never softened
# where no post-plan escape could reach it. LongControl consumes only
# aTarget (error + feedforward) and shouldStop from the plan in this
# tree, so limiting aTarget genuinely limits what the PID asks for;
# nothing re-injects the un-limited trajectory.

LIMO_COMFORT_DECEL = -1.5  # m/s^2, deepest output on the comfort path
LIMO_BRAKE_JERK = 0.8  # m/s^3, rate the comfort floor may deepen
LIMO_ESCAPE_DECEL = -2.0  # m/s^2, stock demand at/below this passes exactly
LIMO_ESCAPE_RELEASE_DECEL = -1.2  # m/s^2, latch release needs demand above this
LIMO_ESCAPE_DWELL = 1.5  # s, minimum time the escape latch holds
LIMO_A_REQ_ON = 1.2  # m/s^2, required-decel escape engages
LIMO_A_REQ_OFF = 0.9  # m/s^2, required-decel escape clears
LIMO_BRAKE_MIN_SPEED = 5.0  # m/s, below this the brake limiter is bypassed
LIMO_LEAD_HARD_BRAKE = -1.5  # m/s^2, lead aLeadK at/below this escapes: a lead
# braking at or beyond the comfort cap cannot be followed within the cap --
# required_decel assumes a constant-speed lead, so the lead's own braking
# needs its own trigger at the cap, not below it (Claude code review)
LIMO_DANGER_FRACTION = 0.5  # of desired distance; inside this, escape


def required_decel(v_ego: float, v_lead: float, d_rel: float, stop_distance: float) -> float:
  """Constant decel (m/s^2, positive) ego needs to stop behind the lead.

  Kinematic: the decel that closes the current speed difference over
  the usable gap (d_rel - stop_distance), i.e. ego ends stop_distance
  behind a lead that holds its current speed. Assumes the lead holds
  its speed; a lead that is itself braking is covered by the aLeadK
  escape, and a lead braking harder than that grows the planner's own
  demand into the demand escape. 0.0 when not closing.
  """
  v_lead = max(0.0, v_lead)
  if v_ego <= v_lead:
    return 0.0
  return (v_ego ** 2 - v_lead ** 2) / (2.0 * max(d_rel - stop_distance, 1.0))


def lead_escape_inputs(v_ego: float, t_follow: float, stop_distance: float,
                       leads) -> tuple[float | None, bool]:
  """(a_req, lead_escape) for the comfort brake, from the radar leads.

  leads is an iterable of (status, v_lead, d_rel, a_lead_k) tuples --
  plain numbers, so the planner's escape wiring is unit-testable
  off-device. BOTH radar leads are considered: the MPC plans against
  both, and a leadOne cut-out can reveal a stopped leadTwo (Claude
  review must-fix 2, Limo v2). a_req is the largest required_decel over
  the present leads, or None when no lead is present -- a dropped lead
  must not read as a gentle one. lead_escape is True when any present
  lead is braking at or beyond the comfort cap (a lead braking that
  hard cannot be followed within the cap) or sits inside
  LIMO_DANGER_FRACTION of the desired distance. The danger zone is the
  one escape input that scales, and it scales with the ACTIVE
  personality's t_follow, passed in by the planner: Limo's 2.8 s or
  Slipstream's 1.0 s.
  """
  desired_dist = t_follow * v_ego + stop_distance
  a_req = None
  lead_escape = False
  for status, v_lead, d_rel, a_lead_k in leads:
    if status:
      lead_req = required_decel(v_ego, v_lead, d_rel, stop_distance)
      a_req = lead_req if a_req is None else max(a_req, lead_req)
      lead_escape = lead_escape or (a_lead_k <= LIMO_LEAD_HARD_BRAKE or
                                    d_rel < LIMO_DANGER_FRACTION * desired_dist)
  return a_req, lead_escape


class LimoComfortBrake:
  """Comfort braking limiter state, owned by the longitudinal planner.

  Runs under Limo and Slipstream (the planner passes is_comfort for
  either personality), and the planner bypasses it (is_comfort=False)
  in E2E mode: a vision-only obstacle has no radar state to feed the
  escapes, so E2E braking keeps stock behaviour exactly. One instance
  serves both personalities, so cycling between them mid-event carries
  the floor and the escape latch across -- the state is the car's, not
  the mode's.
  """

  def __init__(self):
    self.floor = 0.0  # most-negative output currently permitted, m/s^2
    self.escaped = False  # escape latch
    self.escape_time = 0.0  # s since the latch last (re)triggered
    self.a_req_latched = False
    self.seeded = False  # floor seeded from a real output since reset

  def update(self, raw: float, v_ego: float, is_comfort: bool, reset_state: bool,
             escape_state: bool, a_req: float | None, dt: float) -> float:
    raw = float(raw)
    # Bound the jerk/dwell math: the planner passes a nominal dt, and a
    # stall must not turn one frame into seconds of ramp or dwell.
    dt = min(max(dt, 0.0), 0.25)

    if reset_state:
      # Disengaged / cruise uninitialised: publish the stock plan
      # untouched and forget everything, so the next engagement starts
      # clean (its first Limo frame re-seeds the floor, below).
      self.floor = 0.0
      self.escaped = False
      self.escape_time = 0.0
      self.a_req_latched = False
      self.seeded = False
      return raw

    if not is_comfort:
      # Aggressive / Standard (and Limo / Slipstream in E2E mode): stock
      # output, unchanged, by construction. The floor still tracks the
      # actual output, so entering a comfort personality starts from
      # where the car really is -- but the escape latch is FROZEN, not
      # cleared: an E2E/DEC interlude mid-event must not drop the dwell
      # guarantee (Claude code review). Only the output needs to be
      # stock here.
      self.floor = min(raw, 0.0)
      self.seeded = True
      return raw

    if not self.seeded:
      # First comfort frame after a reset: seed the floor from this
      # frame's stock output instead of ramping up from zero into a
      # braking situation that is already developed (Claude code review).
      self.floor = min(raw, 0.0)
      self.seeded = True

    # Required-decel hysteresis. A dropped lead (a_req None) clears this
    # sub-latch only; the main latch below still cannot release on a
    # dropout, because release also needs a shallow stock demand.
    if a_req is None:
      self.a_req_latched = False
    elif a_req >= LIMO_A_REQ_ON:
      self.a_req_latched = True
    elif a_req <= LIMO_A_REQ_OFF:
      self.a_req_latched = False

    if escape_state or self.a_req_latched or raw <= LIMO_ESCAPE_DECEL:
      self.escaped = True
      self.escape_time = 0.0
    elif self.escaped:
      self.escape_time += dt
      if (self.escape_time >= LIMO_ESCAPE_DWELL and not escape_state and not self.a_req_latched
          and raw > LIMO_ESCAPE_RELEASE_DECEL):
        self.escaped = False

    if self.escaped or v_ego < LIMO_BRAKE_MIN_SPEED:
      # Escaped (or creep / stop-approach speeds): stock output exactly,
      # and the floor tracks it, so comfort re-entry ramps from reality
      # and never steps.
      self.floor = min(raw, 0.0)
      return raw

    # Comfort path: the floor may deepen toward the cap at the brake
    # jerk, and shallows instantly (brake release is never held up).
    deepest = max(LIMO_COMFORT_DECEL, self.floor - LIMO_BRAKE_JERK * dt)
    out = max(raw, deepest) if raw < 0.0 else raw
    self.floor = out if out < 0.0 else 0.0
    return out
