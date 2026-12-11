import math
import random

import numpy as np
import pytest

from openpilot.sunnypilot.selfdrive.controls.lib.longitudinal_gentle import (
  LIMO_ACCEL_BP, LIMO_ACCEL_VALS, LIMO_MAX_ACCEL, LimoAcceleration,
  limit_positive_accel, limo_limits, personality_display_name)

DT = 0.05  # planner rate, DT_MDL
MPH = 0.44704


# Stock taper from selfdrive/controls/lib/longitudinal_planner.py, copied
# here because that module needs cereal/acados and this test must run
# off-device. If the stock taper ever changes, update both.
def stock_cap(v):
  return float(np.interp(v, [0., 10., 25., 40.], [1.6, 1.2, 0.8, 0.6]))


class TestBrakingUntouched:
  """Erik's explicit requirement: acceleration only, no braking changes."""

  def test_nonpositive_raw_is_exact_identity_for_all_state(self):
    rng = random.Random(20261211)
    for _ in range(20000):
      raw = rng.uniform(-4.0, 0.0)
      prev = rng.uniform(-4.0, 2.0)
      cap = rng.choice([0.4, 0.46, 0.85, 1.0])
      jerk = rng.choice([0.28, 0.4, 0.55])
      assert limit_positive_accel(raw, prev, cap, jerk, DT) == raw

  def test_braking_frame_after_limited_acceleration(self):
    g = LimoAcceleration()
    v = 70 * MPH
    for _ in range(100):  # ramp up to the Limo cap
      out = g.update(0.72, v, True, False, DT)
    assert out == pytest.approx(0.458, abs=0.001)
    # full braking demand lands in one frame, exactly, no rate limit down
    assert g.update(-3.5, v, True, False, DT) == -3.5
    assert g.update(-0.2, v, True, False, DT) == -0.2

  def test_downward_moves_never_held_up(self):
    rng = random.Random(1)
    for _ in range(20000):
      prev = rng.uniform(-1.0, 1.6)
      raw = rng.uniform(-4.0, prev)  # any decrease
      cap = rng.choice([0.4, 0.85, 1.0])
      jerk = rng.choice([0.28, 0.55])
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


class TestOtherModesUntouched:
  """Erik, Dec 11, 2026 13:53: for now, just Limo. Test it in Limo."""

  def test_non_limo_is_exact_identity(self):
    g = LimoAcceleration()
    rng = random.Random(2)
    for _ in range(5000):
      raw = rng.uniform(-3.5, 2.0)
      v = rng.uniform(0.0, 45.0)
      assert g.update(raw, v, False, False, DT) == raw

  def test_leaving_limo_restores_stock_immediately(self):
    g = LimoAcceleration()
    v = 70 * MPH
    for _ in range(100):
      g.update(0.72, v, True, False, DT)
    assert g.update(0.72, v, False, False, DT) == 0.72


class TestLimoLimits:
  def test_max_accel_is_exactly_half(self):
    # Erik: "Cut it in half for limo mode. The max." Half the MPC's 2.0.
    assert LIMO_MAX_ACCEL == 1.0
    for v in np.arange(0, 50, 0.25):
      cap, _ = limo_limits(float(v))
      assert cap <= 1.0
      assert cap <= stock_cap(float(v)) + 1e-9  # never above the stock taper either
    # the ceiling is what binds at launch, the taper from 4 m/s up
    assert limo_limits(0.0)[0] == 1.0
    assert limo_limits(3.9)[0] == 1.0
    assert limo_limits(10.0)[0] == pytest.approx(0.85)

  def test_launch_clears_creep_threshold(self):
    # gas > 0 at a standstill needs > ~0.72 m/s^2 on the CR-V; 1.0 keeps
    # real authority, a 0.7-0.8 flat ceiling would sit on the threshold
    assert limo_limits(0.0)[0] > 0.72 + 0.2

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
    # + 6 m STOP_DISTANCE; Erik approved ~94 m at 70 mph, not t_follow 3.0
    for mph, expected in ((30, 43.6), (50, 68.6), (70, 93.6)):
      assert 2.8 * mph * MPH + 6.0 == pytest.approx(expected, abs=0.1)

  def test_cap_never_exceeded_and_ramp_slope_is_jerk(self):
    g = LimoAcceleration()
    v = 70 * MPH
    prev, outs = 0.0, []
    for _ in range(200):
      out = g.update(2.0, v, True, False, DT)
      assert out <= 0.4581
      assert out - prev <= 0.28 * DT + 1e-9  # highway Limo jerk
      prev, outs = out, outs + [out]
    assert outs[-1] == pytest.approx(0.458, abs=0.001)
    # 0 to cap takes about cap/jerk seconds, not a step
    assert sum(o < 0.457 for o in outs) * DT == pytest.approx(0.458 / 0.28, abs=0.1)

  def test_launch_ramp(self):
    g = LimoAcceleration()
    outs = [g.update(1.6, 0.0, True, False, DT) for _ in range(100)]
    assert max(outs) == 1.0  # Erik's ceiling, reached by ramp not step
    assert outs[0] == pytest.approx(0.55 * DT)
    assert sum(o < 0.72 for o in outs) * DT == pytest.approx(0.72 / 0.55, abs=0.1)  # creep threshold ~1.3 s

  def test_reset_publishes_stock_and_engagement_ramps_from_zero(self):
    g = LimoAcceleration()
    v = 31.3
    for _ in range(50):
      g.update(0.7, v, True, False, DT)
    assert g.update(0.7, v, True, True, DT) == 0.7  # disengaged plan untouched
    assert g.update(0.7, v, True, False, DT) == pytest.approx(0.28 * DT)

  def test_cycling_into_limo_ramps_from_actual_output(self):
    g = LimoAcceleration()
    v = 31.3
    g.update(0.3, v, False, False, DT)  # Standard, prev tracked
    # cycle into Limo mid-acceleration: continue from 0.3, do not drop to ~0
    assert g.update(0.7, v, True, False, DT) == pytest.approx(0.3 + 0.28 * DT)
    # but a target above the Limo cap is pulled down to the cap at once
    g2 = LimoAcceleration()
    g2.update(0.72, v, False, False, DT)
    assert g2.update(0.72, v, True, False, DT) == pytest.approx(0.458, abs=0.001)

  def test_limits_are_finite_and_positive(self):
    for v in (-5.0, 0.0, 31.3, 100.0):
      cap, jerk = limo_limits(v)
      assert math.isfinite(cap) and math.isfinite(jerk)
      assert 0 < cap <= 1.0 and jerk > 0


  def test_limited_never_above_stock_or_below_zero_when_stock_positive(self):
    # Claude re-review invariant: in Limo the output only ever lowers a
    # positive stock target, and never through zero into braking
    rng = random.Random(3)
    g = LimoAcceleration()
    for _ in range(10000):
      raw = rng.uniform(0.0, 2.0)
      out = g.update(raw, rng.uniform(0.0, 45.0), True, False, DT)
      assert 0.0 <= out <= raw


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
