"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import math

from cereal import log

from openpilot.common.params import Params

LaneChangeState = log.LaneChangeState

# A true lane-position offset, added for Erik (Nov 27, 2026) after a Claude
# code review showed CameraOffset cannot do this job: it only warps the
# model's input image, over a designed range of -0.35..+0.35, with no
# guaranteed relationship to where the car ends up in the lane.
#
# This loop instead measures where the car actually sits in the lane (from
# modelV2's ego lane lines), runs a small PI controller on the error versus
# the LanePositionOffset param, and returns a curvature bias that controlsd
# adds to the model's desired curvature before clip_curvature. Gains are
# starting values from the design review and are unverified on the road;
# the safety envelope below (caps, slew, gates, divergence latch) is the
# part that must not be loosened without a re-review. (Re-reviewed
# Dec 15, 2026 for the 20 in range: MAX_OFFSET raised only together with
# the lane-width cap below — HALF_LANE_CLEAR / width filter — and the
# integral anti-windup clamp; everything else unchanged.)
#
# Dec 15, 2026 sign fix (branch sp-honda-lane-offset-signfix): the
# measurement lines in update() were written assuming a y-plus-LEFT
# lane-line frame, but this build's modelV2 lane lines are y-plus-RIGHT
# (evidence in the note in update()). lane_width therefore came out at
# about -3.3 m on every real drive, the MIN_LANE_WIDTH gate never passed,
# and the loop returned 0.0 always — the offset never worked at +/-10 in
# or at +/-20 in. Erik's Dec 15, 2026 road-test rlogs (route
# 000000b3--2cae94c107) prove it: the commanded curvature bias is the
# model's own on every engaged segment. Only the two measurement lines
# changed; gains, slew, caps, gate thresholds and the integral limit are
# untouched.
MAX_OFFSET = 20 * 0.0254   # m, hard clamp on the setpoint, whatever the param says (20 in)
HALF_LANE_CLEAR = 1.15     # m, car half-width (0.93) + clearance: the applied offset is
                           # capped at lane_width/2 - this, so the car's side stays off the line
WIDTH_RELEASE_TAU = 2.0    # s, slow release of the filtered lane width (narrowing is instant)
KP = 0.08                  # 1/s^2, proportional gain on the lateral error
KI = 0.02                  # 1/s^3, integral gain (needed: the model re-centres itself)
INTEGRAL_LIMIT = 0.20      # m/s^2, clamp on the integral's contribution
A_BIAS_LIMIT = 0.30        # m/s^2, clamp on the total lateral-accel bias
SETPOINT_SLEW = 0.03       # m/s, the applied setpoint moves no faster than this
MIN_SPEED = 11.0           # m/s, no offset below this
MIN_CURVATURE_SPEED = 8.0  # m/s, floor in the accel -> curvature conversion
MIN_LINE_PROB = 0.6        # both ego lane lines must be at least this confident
MAX_LINE_STD = 0.3         # m, and at least this steady (design-review estimate)
MIN_LANE_WIDTH = 2.5       # m, sane-lane sanity bounds
MAX_LANE_WIDTH = 4.5       # m
MAX_CENTRE_OFFSET = 1.2    # m, sanity bound on the measured centre offset
CENTRE_FILTER_TAU = 0.5    # s, first-order filter on the measured centre offset
DIVERGENCE_MARGIN = 0.5    # m of error beyond |setpoint| before the latch trips
DIVERGENCE_TIME = 2.0      # s the divergence must persist before latching off


class LanePositionOffset:
  def __init__(self):
    self.params = Params()
    self.offset_param = 0.0  # metres, + = right of lane centre

    self.centre = 0.0          # filtered measured car offset, + = right of centre
    self.width_f = None        # filtered lane width (fast attack, slow release); None until first measured
    self.applied = 0.0         # slew-limited setpoint actually being chased
    self.integral = 0.0        # integral of the lateral error
    self.divergence_timer = 0.0
    self.latched_off = False   # divergence latch; clears on disengage

  def get_params(self) -> None:
    try:
      val = float(self.params.get("LanePositionOffset", return_default=True))
    except (TypeError, ValueError):
      val = 0.0
    if not math.isfinite(val):
      val = 0.0
    self.offset_param = max(-MAX_OFFSET, min(MAX_OFFSET, val))

  def reset(self) -> None:
    self.centre = 0.0
    self.width_f = None
    self.applied = 0.0
    self.integral = 0.0
    self.divergence_timer = 0.0
    self.latched_off = False

  def update(self, model_v2, CS, lat_active: bool, freeze_integral: bool, dt: float) -> float:
    """Curvature bias (1/m, + = left) to add to the desired curvature."""
    if not lat_active:
      self.reset()
      return 0.0

    # Measure where the car sits in the lane. In THIS build's modelV2 the
    # lane-line y axis is + RIGHT: sunnypilot/modeld_v2/fill_model_msg.py
    # fills laneLines raw from the network output with no sign flip, so
    # laneLines[1] (the left ego line) sits at NEGATIVE y and
    # laneLines[2] (the right ego line) at positive y; y[0] is at
    # x ~= 0, i.e. at the car. Proven from Erik's Dec 15, 2026 road-test
    # rlogs (route 000000b3--2cae94c107): laneLines[1].y[0] ~= -1.7 m and
    # laneLines[2].y[0] ~= +1.7 m throughout. The codebase's own LDW
    # (selfdrive/controls/lib/ldw.py) uses the same convention: the left
    # line counts as close when lane_lines[1].y[0] > -(1.08 +
    # CAMERA_OFFSET).
    # Guard the list accesses: before the first valid model message these
    # can be empty, and an IndexError here would kill controlsd's loop.
    if (len(model_v2.laneLines) < 3 or len(model_v2.laneLineProbs) < 3 or
        len(model_v2.laneLineStds) < 3 or len(model_v2.laneLines[1].y) == 0 or
        len(model_v2.laneLines[2].y) == 0):
      return 0.0
    y_left = model_v2.laneLines[1].y[0]
    y_right = model_v2.laneLines[2].y[0]
    lane_width = y_right - y_left
    # The lane centre's position in the +right frame is
    # (y_left + y_right) / 2 — negative when the centre is to the car's
    # left. Negate it so c_raw keeps this module's semantics: + means
    # the car itself sits that far RIGHT of centre.
    c_raw = -(y_left + y_right) / 2.0
    alpha = dt / (CENTRE_FILTER_TAU + dt)
    self.centre += alpha * (c_raw - self.centre)

    # Filtered lane width for the width cap below: fast attack, slow
    # release. Narrowing is the unsafe direction, so a narrower reading
    # applies at once; widening (and upward noise spikes) is released
    # over WIDTH_RELEASE_TAU. Input is clamped to the sane-lane bounds;
    # a non-finite width skips the update entirely (min/max would pass
    # a NaN straight through and poison the filter). Updated before
    # the gates so it tracks even while the offset is gated off.
    if math.isfinite(lane_width):
      w = min(max(lane_width, MIN_LANE_WIDTH), MAX_LANE_WIDTH)
      if self.width_f is None or w < self.width_f:
        self.width_f = w
      else:
        self.width_f += dt / (WIDTH_RELEASE_TAU + dt) * (w - self.width_f)

    # Every gate must hold, or the offset fades out.
    gated = (
      model_v2.meta.laneChangeState == LaneChangeState.off and
      CS.vEgo >= MIN_SPEED and
      not CS.steeringPressed and
      not CS.standstill and
      model_v2.laneLineProbs[1] >= MIN_LINE_PROB and
      model_v2.laneLineProbs[2] >= MIN_LINE_PROB and
      model_v2.laneLineStds[1] < MAX_LINE_STD and
      model_v2.laneLineStds[2] < MAX_LINE_STD and
      MIN_LANE_WIDTH < lane_width < MAX_LANE_WIDTH and
      abs(c_raw) < MAX_CENTRE_OFFSET and
      not self.latched_off
    )

    target = self.offset_param if gated else 0.0

    # Lane-width cap (Dec 15, 2026 re-review): never hold an offset that
    # puts the car's side on the lane line. On a 3.6 m highway lane the
    # cap is 0.65 m, so the full 20 in is available; on a 2.5 m lane it
    # is 0.10 m. The target is capped, and if the lane narrows under an
    # already-applied offset, applied is clamped at once (not via the
    # 0.03 m/s slew). The integral is scaled by the same ratio — at
    # steady state it is ~proportional to the setpoint, so scaling it
    # keeps the return governed by the car's own dynamics instead of a
    # ~25 s integral unwind — but only when the car actually sits
    # beyond the new cap; scaling on every small downward width
    # fluctuation would keep knocking the integral down near the cap
    # boundary and the offset would chronically under-hold.
    cap = max(0.0, self.width_f / 2.0 - HALF_LANE_CLEAR) if self.width_f is not None else MAX_OFFSET
    target = max(-cap, min(cap, target))
    if abs(self.applied) > cap:
      if math.copysign(1.0, self.applied) * self.centre > cap:
        self.integral *= cap / abs(self.applied)
      self.applied = math.copysign(cap, self.applied)

    # Slew the applied setpoint toward the target, so live changes from
    # the sunnylink button arrive gently (0.15 m takes about 5 s).
    step = SETPOINT_SLEW * dt
    if self.applied < target:
      self.applied = min(self.applied + step, target)
    elif self.applied > target:
      self.applied = max(self.applied - step, target)

    if self.applied == 0.0:
      # Nothing to chase: the model's own centring is the behaviour.
      # Bleed the integral away so a later re-engage starts clean.
      self.integral *= max(0.0, 1.0 - dt / 2.0)
      self.divergence_timer = 0.0
      return 0.0

    e = self.applied - self.centre  # + means: the car must move further right

    # Divergence latch: error far beyond the setpoint and not closing
    # means a sign error or oscillation — off until the next disengage.
    if abs(e) > abs(self.applied) + DIVERGENCE_MARGIN:
      self.divergence_timer += dt
      if self.divergence_timer > DIVERGENCE_TIME:
        self.latched_off = True
        self.integral = 0.0
        return 0.0
    else:
      self.divergence_timer = 0.0

    if not freeze_integral:
      self.integral += e * dt
      # Anti-windup: the term is clamped to INTEGRAL_LIMIT anyway, so
      # clamp the state to the value that produces it; otherwise the
      # state keeps growing in saturation and takes ~tens of seconds
      # to unwind after a reversal (Dec 15, 2026 re-review).
      i_max = INTEGRAL_LIMIT / KI
      self.integral = max(-i_max, min(i_max, self.integral))
    integral_term = max(-INTEGRAL_LIMIT, min(INTEGRAL_LIMIT, KI * self.integral))

    # Lateral-accel bias; rightward is negative (curvature is + left).
    a_bias = -(KP * e + integral_term)
    a_bias = max(-A_BIAS_LIMIT, min(A_BIAS_LIMIT, a_bias))

    kappa_bias = a_bias / max(CS.vEgo, MIN_CURVATURE_SPEED) ** 2
    return kappa_bias if math.isfinite(kappa_bias) else 0.0
