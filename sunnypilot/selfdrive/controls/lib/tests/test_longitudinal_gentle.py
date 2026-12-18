import math
import random

import numpy as np
import pytest

from openpilot.sunnypilot.selfdrive.controls.lib.longitudinal_gentle import (
  LIMO_ACCEL_BP, LIMO_ACCEL_VALS, LIMO_A_REQ_OFF, LIMO_A_REQ_ON, LIMO_BRAKE_JERK,
  LIMO_BRAKE_MIN_SPEED, LIMO_COMFORT_DECEL, LIMO_ESCAPE_DECEL, LIMO_ESCAPE_DWELL,
  LIMO_ESCAPE_RELEASE_DECEL, LIMO_MAX_ACCEL, MODE_MAX_ACCEL, LimoComfortBrake,
  ModeAcceleration, limit_positive_accel, limo_limits, mode_limits,
  personality_display_name, personality_key, required_decel)

DT = 0.05  # planner rate, DT_MDL
MPH = 0.44704


# Stock taper from selfdrive/controls/lib/longitudinal_planner.py, copied
# here because that module needs cereal/acados and this test must run
# off-device. If the stock taper ever changes, update both.
def stock_cap(v):
  return float(np.interp(v, [0., 10., 25., 40.], [1.6, 1.2, 0.8, 0.6]))


class TestBrakingUntouched:
  """V1 requirement on the ACCEL limiter itself: it never touches braking.

  (Limo v2 braking is a separate class, LimoComfortBrake below, with its
  own escape-fenced tests; this class still pins the accel limiter's
  half of the contract.)
  """

  def test_nonpositive_raw_is_exact_identity_for_all_state(self):
    rng = random.Random(20261211)
    for _ in range(20000):
      raw = rng.uniform(-4.0, 0.0)
      prev = rng.uniform(-4.0, 2.0)
      cap = rng.choice([0.4, 0.46, 0.85, 1.0])
      jerk = rng.choice([0.28, 0.4, 0.55, None])  # None: the flat per-mode ceilings
      assert limit_positive_accel(raw, prev, cap, jerk, DT) == raw

  def test_braking_frame_after_limited_acceleration(self):
    g = ModeAcceleration()
    v = 70 * MPH
    for _ in range(100):  # ramp up to the Limo cap
      out = g.update(0.72, v, "relaxed", False, DT)
    assert out == pytest.approx(0.458, abs=0.001)
    # full braking demand lands in one frame, exactly, no rate limit down
    assert g.update(-3.5, v, "relaxed", False, DT) == -3.5
    assert g.update(-0.2, v, "relaxed", False, DT) == -0.2

  def test_downward_moves_never_held_up(self):
    rng = random.Random(1)
    for _ in range(20000):
      prev = rng.uniform(-1.0, 1.6)
      raw = rng.uniform(-4.0, prev)  # any decrease
      cap = rng.choice([0.4, 0.85, 1.0])
      jerk = rng.choice([0.28, 0.55, None])
      out = limit_positive_accel(raw, prev, cap, jerk, DT)
      assert out <= raw  # the cap may pull it down sooner, never hold it up
      if raw <= cap:
        assert out == raw  # below the cap, decreases are unlimited

  def test_brake_release_to_zero_is_immediate(self):
    # without max(0, ...) a naive rate limiter would prolong deceleration,
    # which would be a braking change
    for prev in (-3.5, -1.0, -0.45):
      assert limit_positive_accel(0.4, prev, 0.46, 0.28, DT) == 0.0
      assert limit_positive_accel(0.0, prev, 0.46, 0.28, DT) == 0.0
    # from just below zero the ramp may cross it, but never by more than
    # one frame of jerk, and never stays negative when the plan is positive
    out = limit_positive_accel(0.4, -0.01, 0.46, 0.28, DT)
    assert 0.0 <= out <= 0.28 * DT


class TestPerModeCaps:
  """Erik, Dec 17, 2026: every mode gets a max-acceleration ceiling.

  (Replaces TestOtherModesUntouched, which pinned the Dec 11, 2026
  "just Limo" scope: non-Limo modes were exact identity then. They are
  capped now -- flat ceilings, no taper, no onset ramp -- while braking
  stays bit-exact in every mode.)
  """

  def test_mode_max_accel_values(self):
    # Erik's numbers, Dec 17, 2026 ~21:24 EST, revised ~21:42 EST
    # (Aggressive 1.8 -> 1.6, Standard 1.5 -> 1.2)
    assert MODE_MAX_ACCEL == {"slipstream": 0.8, "aggressive": 1.6, "standard": 1.2}

  def test_flat_caps_are_speed_independent_pure_ceilings(self):
    for name, cap in MODE_MAX_ACCEL.items():
      for v in (0.0, 5.0, 10.0, 25.0, 31.3, 40.0, 45.0):
        assert mode_limits(name, v) == (cap, None)

  def test_limo_still_goes_through_limo_limits(self):
    for v in (0.0, 5.0, 10.0, 25.0, 31.3, 40.0):
      assert mode_limits("relaxed", v) == limo_limits(v)
    assert mode_limits("relaxed", 0.0)[0] == LIMO_MAX_ACCEL == 0.9

  def test_flat_cap_binds_immediately_no_onset_ramp(self):
    # the flat modes have no jerk ramp: a fresh limiter caps the very
    # first frame (unlike Limo, whose first frame is one jerk step)
    for name, cap in MODE_MAX_ACCEL.items():
      g = ModeAcceleration()
      assert g.update(2.0, 0.0, name, False, DT) == cap
      assert g.update(2.0, 31.3, name, False, DT) == cap

  def test_below_cap_passes_exactly_in_flat_modes(self):
    rng = random.Random(2)
    for name, cap in MODE_MAX_ACCEL.items():
      g = ModeAcceleration()
      for _ in range(2000):
        raw = rng.uniform(-3.5, cap)
        v = rng.uniform(0.0, 45.0)
        assert g.update(raw, v, name, False, DT) == raw

  def test_braking_is_exact_identity_in_every_mode(self):
    rng = random.Random(5)
    for name in ("slipstream", "aggressive", "standard", "relaxed"):
      g = ModeAcceleration()
      for _ in range(5000):
        raw = rng.uniform(-4.0, 0.0)
        v = rng.uniform(0.0, 45.0)
        assert g.update(raw, v, name, False, DT) == raw

  def test_leaving_limo_restores_mode_behaviour_immediately(self):
    g = ModeAcceleration()
    v = 70 * MPH
    for _ in range(100):
      g.update(0.72, v, "relaxed", False, DT)
    # Standard: below its cap the stock output passes exactly, and its
    # own ceiling applies from the same frame -- no Limo residue
    assert g.update(0.72, v, "standard", False, DT) == 0.72
    assert g.update(2.0, v, "standard", False, DT) == 1.2

  def test_slipstream_launch_is_capped_at_its_ceiling(self):
    # Slipstream's 0.8 binds from a standstill launch demand (stock 1.6)
    g = ModeAcceleration()
    assert g.update(1.6, 0.0, "slipstream", False, DT) == 0.8

  def test_personality_key_shapes(self):
    assert personality_key("standard") == "standard"
    assert personality_key(" Relaxed ") == "relaxed"
    assert [personality_key(i) for i in (0, 1, 2, 3)] == ["aggressive", "standard", "relaxed", "slipstream"]

    class Field:
      raw = 3
      def __str__(self):
        return "slipstream"
    assert personality_key(Field()) == "slipstream"

  def test_unknown_personality_fails_loudly(self):
    # an unhandled personality must raise, never silently pick a cap:
    # the same contract get_T_FOLLOW has upstream in the planner
    # (Claude review should-fix, Dec 17, 2026)
    with pytest.raises(KeyError):
      mode_limits("sport", 10.0)
    with pytest.raises(KeyError):
      ModeAcceleration().update(1.0, 10.0, "sport", False, DT)

  def test_mode_switch_step_is_bounded_by_cap_difference(self):
    # the one step a pure ceiling adds over stock: a driver-initiated
    # personality switch mid-acceleration moves the output by at most
    # the difference between the two caps, in a single frame (Claude
    # review Q4, Dec 17, 2026 -- accepted, pinned here)
    g = ModeAcceleration()
    v = 10.0
    assert g.update(1.5, v, "standard", False, DT) == 1.2
    assert g.update(1.5, v, "slipstream", False, DT) == 0.8  # drop of exactly 1.2 - 0.8
    g2 = ModeAcceleration()
    assert g2.update(1.2, v, "slipstream", False, DT) == 0.8
    # raw above the Standard cap, so the return leg proves the cap binds
    # rather than passing raw through (Claude review nit, Dec 17, 2026)
    assert g2.update(1.5, v, "standard", False, DT) == 1.2  # rise of exactly 1.2 - 0.8


class TestLimoLimits:
  def test_max_accel_ceiling(self):
    # Erik, Dec 11, 2026: "Cut it in half for limo mode. The max" (1.0, half
    # the MPC's 2.0); lowered to 0.9 on Dec 17, 2026 at his request.
    assert LIMO_MAX_ACCEL == 0.9
    for v in np.arange(0, 50, 0.25):
      cap, _ = limo_limits(float(v))
      assert cap <= 0.9
      assert cap <= stock_cap(float(v)) + 1e-9  # never above the stock taper either
    # the ceiling is what binds at launch, the taper from 8 m/s up
    assert limo_limits(0.0)[0] == 0.9
    assert limo_limits(3.9)[0] == 0.9
    assert limo_limits(7.9)[0] == 0.9
    assert limo_limits(8.1)[0] < 0.9  # taper has taken over: identical to the old 1.0 ceiling from here up
    assert limo_limits(10.0)[0] == pytest.approx(0.85)

  def test_launch_clears_creep_threshold(self):
    # gas > 0 at a standstill needs > ~0.72 m/s^2 on the CR-V; the ceiling
    # keeps real authority above it (margin ~0.28 at the original 1.0,
    # ~0.18 at Erik's Dec 17, 2026 setting of 0.9)
    assert limo_limits(0.0)[0] > 0.72 + 0.15

  def test_taper_and_jerk_numbers(self):
    assert LIMO_ACCEL_VALS == (1.1, 0.85, 0.5, 0.4)
    assert LIMO_ACCEL_BP == (0.0, 10.0, 25.0, 40.0)
    for mph, expected in ((30, 0.770), (50, 0.562), (70, 0.458), (80, 0.428)):
      assert limo_limits(mph * MPH)[0] == pytest.approx(expected, abs=0.001)
    # jerk: flat low, fading 10-22 m/s, flat highway
    assert limo_limits(0.0)[1] == 0.55
    assert limo_limits(10.0)[1] == 0.55
    assert limo_limits(22.0)[1] == pytest.approx(0.28)
    assert limo_limits(40.0)[1] == pytest.approx(0.28)
    assert 0.28 < limo_limits(16.0)[1] < 0.55

  def test_gap_arithmetic(self):
    # t_follow 2.8 (asserted against long_mpc in test_longitudinal_personality)
    # + 6 m STOP_DISTANCE; the v1 gap, ~94 m at 70 mph (v2 ran 3.0 s /
    # ~100 m from Dec 15, 2026 until Erik set it back on Dec 17, 2026)
    for mph, expected in ((30, 43.6), (50, 68.6), (70, 93.6)):
      assert 2.8 * mph * MPH + 6.0 == pytest.approx(expected, abs=0.1)

  def test_cap_never_exceeded_and_ramp_slope_is_jerk(self):
    g = ModeAcceleration()
    v = 70 * MPH
    prev, outs = 0.0, []
    for _ in range(200):
      out = g.update(2.0, v, "relaxed", False, DT)
      assert out <= 0.4581
      assert out - prev <= 0.28 * DT + 1e-9  # highway Limo jerk
      prev, outs = out, outs + [out]
    assert outs[-1] == pytest.approx(0.458, abs=0.001)
    # 0 to cap takes about cap/jerk seconds, not a step
    assert sum(o < 0.457 for o in outs) * DT == pytest.approx(0.458 / 0.28, abs=0.1)

  def test_launch_ramp(self):
    g = ModeAcceleration()
    outs = [g.update(1.6, 0.0, "relaxed", False, DT) for _ in range(100)]
    assert max(outs) == 0.9  # Erik's ceiling, reached by ramp not step
    assert outs[0] == pytest.approx(0.55 * DT)
    assert sum(o < 0.72 for o in outs) * DT == pytest.approx(0.72 / 0.55, abs=0.1)  # creep threshold ~1.3 s

  def test_reset_publishes_stock_and_engagement_ramps_from_zero(self):
    g = ModeAcceleration()
    v = 31.3
    for _ in range(50):
      g.update(0.7, v, "relaxed", False, DT)
    assert g.update(0.7, v, "relaxed", True, DT) == 0.7  # disengaged plan untouched
    assert g.update(0.7, v, "relaxed", False, DT) == pytest.approx(0.28 * DT)

  def test_cycling_into_limo_ramps_from_actual_output(self):
    g = ModeAcceleration()
    v = 31.3
    g.update(0.3, v, "standard", False, DT)  # Standard, prev tracked (0.3 < its 1.2 cap)
    # cycle into Limo mid-acceleration: continue from 0.3, do not drop to ~0
    assert g.update(0.7, v, "relaxed", False, DT) == pytest.approx(0.3 + 0.28 * DT)
    # but a target above the Limo cap is pulled down to the cap at once
    g2 = ModeAcceleration()
    g2.update(0.72, v, "standard", False, DT)
    assert g2.update(0.72, v, "relaxed", False, DT) == pytest.approx(0.458, abs=0.001)

  def test_limits_are_finite_and_positive(self):
    for v in (-5.0, 0.0, 31.3, 100.0):
      cap, jerk = limo_limits(v)
      assert math.isfinite(cap) and math.isfinite(jerk)
      assert 0 < cap <= 0.9 and jerk > 0


  def test_limited_never_above_stock_or_below_zero_when_stock_positive(self):
    # Claude re-review invariant: in Limo the output only ever lowers a
    # positive stock target, and never through zero into braking
    rng = random.Random(3)
    g = ModeAcceleration()
    for _ in range(10000):
      raw = rng.uniform(0.0, 2.0)
      out = g.update(raw, rng.uniform(0.0, 45.0), "relaxed", False, DT)
      assert 0.0 <= out <= raw


class TestRequiredDecel:
  def test_not_closing_is_zero(self):
    assert required_decel(20.0, 25.0, 50.0, 6.0) == 0.0
    assert required_decel(25.0, 25.0, 50.0, 6.0) == 0.0

  def test_claude_cross_checks(self):
    # Claude design consult + code review, Dec 15, 2026: at 70 mph the
    # a_req >= 1.2 crossing is ~114 m behind a 10 mph slower lead (the
    # d - 6 term), ~1.38 at the 100 m nominal gap, and ~400 m from a
    # stopped lead
    v = 70 * MPH
    v_lead = v - 10 * MPH
    assert required_decel(v, v_lead, 114.0, 6.0) == pytest.approx(1.202, abs=0.01)
    assert required_decel(v, v_lead, 114.0, 6.0) >= LIMO_A_REQ_ON
    assert required_decel(v, v_lead, 120.0, 6.0) < LIMO_A_REQ_ON
    assert required_decel(v, v_lead, 100.0, 6.0) == pytest.approx(1.381, abs=0.01)
    assert required_decel(v, 0.0, 400.0, 6.0) == pytest.approx(1.242, abs=0.01)
    assert required_decel(v, 0.0, 400.0, 6.0) >= LIMO_A_REQ_ON

  def test_guards(self):
    # a reversing lead counts as stopped; the usable-gap floor keeps the
    # denominator sane at point-blank range
    assert required_decel(10.0, -3.0, 30.0, 6.0) == pytest.approx(100.0 / 48.0)
    assert required_decel(10.0, 0.0, 5.0, 6.0) == 50.0
    assert required_decel(10.0, 0.0, 0.0, 6.0) == 50.0


class TestLimoComfortBrake:
  V = 70 * MPH  # highway

  def run(self, brake, raws, **kw):
    args = dict(v_ego=self.V, is_limo=True, reset_state=False, escape_state=False, a_req=None, dt=DT)
    args.update(kw)
    return [brake.update(raw, **args) for raw in raws]

  def test_comfort_cap_holds_under_sustained_inband_demand(self):
    # task test (i): a sustained -1.9 demand (inside the band, no escape
    # flags) is held at the -1.5 cap and never goes below it
    b = LimoComfortBrake()
    outs = self.run(b, [-1.9] * 200)
    assert min(outs) == pytest.approx(LIMO_COMFORT_DECEL)
    assert all(o >= LIMO_COMFORT_DECEL for o in outs)
    assert outs[-1] == LIMO_COMFORT_DECEL

  def test_onset_jerk_never_exceeds_brake_jerk(self):
    # a step demand to the cap is reached on the jerk ramp, not in a step
    # (first frame is the engagement frame: it seeds the floor at 0)
    b = LimoComfortBrake()
    assert b.update(0.0, self.V, True, False, False, None, DT) == 0.0
    outs = self.run(b, [-1.5] * 100)
    assert outs[0] == pytest.approx(-LIMO_BRAKE_JERK * DT)
    for prev, out in zip(outs, outs[1:], strict=False):
      assert prev - out <= LIMO_BRAKE_JERK * DT + 1e-9
    assert outs[-1] == LIMO_COMFORT_DECEL
    # 0 to cap takes about cap/jerk seconds
    assert sum(o > LIMO_COMFORT_DECEL + 0.001 for o in outs) * DT == pytest.approx(1.5 / LIMO_BRAKE_JERK, abs=0.1)

  def test_gentle_following_tracks_demand_and_release_is_immediate(self):
    # task test (i): gentle following profile -- ease to -1.2, hold, release
    b = LimoComfortBrake()
    ramp = [-1.2 * i / 40 for i in range(41)]  # 0 -> -1.2 over 2 s
    hold = [-1.2] * 60
    release = [0.0]
    outs = self.run(b, ramp + hold + release)
    assert all(o >= LIMO_COMFORT_DECEL for o in outs)
    assert outs[len(ramp) + 30] == pytest.approx(-1.2)  # converged onto the demand
    assert outs[-1] == 0.0  # brake release is never held up

  def test_brake_release_from_cap_is_immediate(self):
    b = LimoComfortBrake()
    self.run(b, [-1.9] * 100)  # floor at the cap
    assert b.update(-0.2, self.V, True, False, False, None, DT) == -0.2
    assert b.update(0.3, self.V, True, False, False, None, DT) == 0.3

  def test_escape_by_demand_same_frame(self):
    # task test (ii): demand at/below the escape decel passes exactly,
    # the same frame, from any comfort state
    b = LimoComfortBrake()
    self.run(b, [-1.9] * 100)  # floor at the cap
    assert b.update(-2.5, self.V, True, False, False, None, DT) == -2.5
    assert b.update(-3.5, self.V, True, False, False, None, DT) == -3.5
    b2 = LimoComfortBrake()  # also from a cold start
    assert b2.update(-2.0, self.V, True, False, False, None, DT) == -2.0

  def test_escape_by_state_flag_is_exact(self):
    # task test (ii): shouldStop / forceDecel / crash / lead-state escape
    # (all planner-side, arriving as escape_state) passes raw exactly,
    # even a gentle raw the comfort path would have ramped
    b = LimoComfortBrake()
    assert b.update(-0.8, self.V, True, False, True, None, DT) == -0.8

  def test_escape_by_a_req_with_hysteresis(self):
    # task test (ii): a_req >= 1.2 escapes; between off and on it stays
    # latched; at <= 0.9, after the dwell, with shallow demand, it
    # releases back to the comfort path without a step
    b = LimoComfortBrake()
    assert b.update(-1.0, self.V, True, False, False, 1.25, DT) == -1.0  # escaped from cold
    for _ in range(60):  # a_req in the hysteresis band: still escaped
      assert b.update(-1.9, self.V, True, False, False, 1.0, DT) == -1.9
    outs = [b.update(-1.0, self.V, True, False, False, LIMO_A_REQ_OFF - 0.1, DT) for _ in range(40)]
    assert not b.escaped
    assert outs[-1] == -1.0  # floor tracked the output throughout: no step

  def test_latch_dwell_blocks_early_release(self):
    b = LimoComfortBrake()
    assert b.update(-1.8, self.V, True, False, True, None, DT) == -1.8  # escape frame
    # triggers clear, but inside the dwell a firm in-band demand must
    # still pass exactly (comfort would cap it at -1.5)
    frames = int(LIMO_ESCAPE_DWELL / DT) - 2
    for _ in range(frames):
      assert b.update(-1.9, self.V, True, False, False, None, DT) == -1.9
    assert b.escaped

  def test_latch_needs_shallow_demand_to_release(self):
    # dwell alone is not enough: a demand still deeper than the release
    # threshold holds the latch indefinitely
    b = LimoComfortBrake()
    b.update(-1.8, self.V, True, False, True, None, DT)
    for _ in range(200):  # 10 s, well past the dwell
      assert b.update(-1.8, self.V, True, False, False, None, DT) == -1.8
    assert b.escaped

  def test_radar_dropout_cannot_release_latch(self):
    # task test (ii): escaped on a_req, the lead then drops out entirely;
    # with demand still firm the latch must hold (Claude Q4)
    b = LimoComfortBrake()
    assert b.update(-1.8, self.V, True, False, False, 1.3, DT) == -1.8
    for _ in range(60):
      assert b.update(-1.8, self.V, True, False, False, None, DT) == -1.8
    assert b.escaped

  def test_close_cut_in_profile_escapes_to_stock(self):
    # task test (ii): the v1 offline scenario, 45 m cut-in with the lead
    # 10 mph slower -- planned demand ramps to -2.16. While the demand is
    # gentle the limiter visibly binds; from the frame the demand crosses
    # the escape decel, output equals stock exactly.
    b = LimoComfortBrake()
    demand = [-2.16 * min(1.0, i / 40) for i in range(41)] + [-2.16] * 60
    outs = self.run(b, demand)
    cross = next(i for i, d in enumerate(demand) if d <= LIMO_ESCAPE_DECEL)
    assert any(o > d + 0.05 for o, d in zip(outs[:cross], demand[:cross], strict=True))  # limiter was working
    assert outs[cross:] == demand[cross:]  # and from the crossing, stock exactly

  def test_escape_recovery_has_no_step(self):
    # after a hard escape, when demand shallows past the release
    # threshold the comfort path resumes from the tracked floor,
    # never stepping the output
    b = LimoComfortBrake()
    b.update(-3.0, self.V, True, False, False, None, DT)
    shallow = LIMO_ESCAPE_RELEASE_DECEL + 0.2
    outs = [b.update(shallow, self.V, True, False, False, None, DT) for _ in range(40)]
    assert not b.escaped
    assert outs[-1] == -1.0
    assert all(abs(o) <= 1.5 + 1e-9 for o in outs[1:])

  def test_non_limo_is_exact_identity(self):
    # task test (iii): other personalities never see the brake limiter
    b = LimoComfortBrake()
    rng = random.Random(4)
    for _ in range(5000):
      raw = rng.uniform(-3.5, 2.0)
      out = b.update(raw, rng.uniform(0.0, 45.0), False, False,
                     rng.random() < 0.5, rng.choice([None, 0.5, 1.3]), DT)
      assert out == raw

  def test_reset_publishes_stock_and_clears_state(self):
    b = LimoComfortBrake()
    self.run(b, [-1.9] * 100)
    assert b.update(-1.9, self.V, True, True, False, None, DT) == -1.9
    assert not b.escaped and not b.seeded
    # the next engagement re-seeds the floor from its first stock output
    # (Claude review should-fix) instead of ramping up from zero
    assert b.update(-1.0, self.V, True, False, False, None, DT) == -1.0

  def test_engagement_seeds_floor_from_stock_output(self):
    # engaging into an already-developed braking situation must not spend
    # ~2 s ramping the floor up from zero: the first frame is capped at
    # the comfort cap, not at one jerk step
    b = LimoComfortBrake()
    assert b.update(-1.9, self.V, True, False, False, None, DT) == LIMO_COMFORT_DECEL
    # and an in-band first demand passes exactly (the floor starts there)
    b2 = LimoComfortBrake()
    assert b2.update(-1.0, self.V, True, False, False, None, DT) == -1.0

  def test_latch_survives_bypass_interlude(self):
    # an E2E/DEC interlude (is_limo=False) returns stock but must not
    # clear the escape latch or its dwell (Claude review should-fix)
    b = LimoComfortBrake()
    assert b.update(-1.8, self.V, True, False, True, None, DT) == -1.8  # escape
    for _ in range(10):  # bypassed: stock out, latch frozen
      assert b.update(-0.5, self.V, False, False, False, None, DT) == -0.5
    assert b.escaped
    # back in Limo, still inside the dwell: an in-band firm demand still
    # passes exactly (comfort would cap it at LIMO_COMFORT_DECEL)
    assert b.update(-1.9, self.V, True, False, False, None, DT) == -1.9

  def test_dt_is_clamped(self):
    # a planner stall must not turn one frame into seconds of ramp
    b = LimoComfortBrake()
    b.update(0.0, self.V, True, False, False, None, DT)  # engagement frame
    assert b.update(-1.5, self.V, True, False, False, None, 10.0) == pytest.approx(-LIMO_BRAKE_JERK * 0.25)

  def test_low_speed_bypass(self):
    # below LIMO_BRAKE_MIN_SPEED the limiter is out of the path entirely
    # (stop approach / creep), even for an in-band demand
    b = LimoComfortBrake()
    v = LIMO_BRAKE_MIN_SPEED - 0.1
    assert b.update(-1.9, v, True, False, False, None, DT) == -1.9
    # and just above it, the comfort path is live (first frame seeds the
    # floor from the stock output, so it lands on the cap, not a ramp)
    b2 = LimoComfortBrake()
    assert b2.update(-1.9, LIMO_BRAKE_MIN_SPEED + 0.1, True, False, False, None, DT) == LIMO_COMFORT_DECEL

  def test_positive_raw_passes_untouched(self):
    # positives are the accel limiter's territory; the brake limiter
    # must not touch them even mid-comfort-braking
    b = LimoComfortBrake()
    self.run(b, [-1.9] * 100)
    assert b.update(0.8, self.V, True, False, False, None, DT) == 0.8


class TestDisplayName:
  def test_limo_every_input_shape(self):
    # the toast passes the enum name string; ints and capnp fields (.raw)
    # are accepted too, so no caller can resurrect the old name
    assert personality_display_name("relaxed") == "Limo"
    assert personality_display_name(2) == "Limo"

    class Field:
      raw = 2
      def __str__(self):
        return "relaxed"
    assert personality_display_name(Field()) == "Limo"
    for value in ("relaxed", 2, Field()):
      assert "Relaxed" not in personality_display_name(value)

  def test_other_personalities_unchanged(self):
    assert [personality_display_name(n) for n in ("aggressive", "standard", "slipstream")] == \
      ["Aggressive", "Standard", "Slipstream"]
    assert [personality_display_name(i) for i in (0, 1, 3)] == ["Aggressive", "Standard", "Slipstream"]
