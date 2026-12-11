"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import math
from dataclasses import dataclass

# Erik's request (Dec 11, 2026): speed labels for the other cars around him,
# not just the lead. The source is the Honda Nidec radar's own object tracks
# (liveTracks, published by card at 20 Hz; 16 CAN track slots on this car),
# NOT the comma camera model: modelV2.leadsV3 is one predicted lead at three
# time offsets (now / +2 s / +4 s), so it cannot label adjacent-lane cars,
# and radarState.leadTwo is that +2 s prediction, usually the same car as
# leadOne. Radar tracks give real range / lateral offset / range-rate, so a
# track's absolute speed is vEgo + vRel.
#
# This module is deliberately free of UI imports so the selection logic can
# be unit tested on its own. Display only: nothing here feeds control.
#
# Filters, and why:
# - distance 5-80 m: closer than 5 m is at/below the bottom of the mici
#   camera view, beyond 80 m labels pile up unreadably at the horizon
# - |yRel| <= 8 m: own lane plus the adjacent lanes (centres ~3.6 m) and
#   most of the next lane over, without labelling the far shoulder
# - absolute speed >= 3 m/s plus an off-axis allowance: drops stationary
#   clutter (guardrail, signs, parked cars) and oncoming traffic (negative
#   absolute speed in this frame). The DBC does not say whether REL_SPEED is
#   radial or longitudinal; if radial, a stationary object at angle theta
#   reads vEgo*(1-cos(theta)) instead of 0 (~4 m/s for a guardrail at 30
#   degrees at highway speed), so the floor rises by exactly that term.
#   That never distorts a displayed speed, it only asks an off-axis track to
#   be that much more clearly moving. Stopped traffic is NOT labelled
# - absolute speed <= 60 m/s: beyond this the track is not a sane car
# The lead car is removed by exact radar track id when radard matched a
# track, and by position otherwise (vision-only lead), so it never gets a
# second, smaller label under its big one. Near-duplicate tracks (a truck
# sometimes holds two) are collapsed to the closest.
MAX_OTHER_CARS = 6  # visible labels; applied by the renderer after projection
MIN_DISTANCE = 5.0  # m
MAX_DISTANCE = 80.0  # m
MAX_ABS_Y_REL = 8.0  # m
MIN_SPEED = 3.0  # m/s absolute
MAX_SPEED = 60.0  # m/s absolute

LEAD_DEDUPE_DISTANCE = 6.0  # m longitudinal, vs the lead when no track id match
LEAD_DEDUPE_Y = 1.8  # m lateral
TRACK_DEDUPE_DISTANCE = 3.0  # m longitudinal, between tracks
TRACK_DEDUPE_Y = 1.2  # m lateral


@dataclass(frozen=True)
class OtherCar:
  track_id: int
  d_rel: float  # m ahead of the front bumper
  y_rel: float  # m, left positive (radarState/liveTracks convention)
  v_abs: float  # m/s, vEgo + vRel


def select_other_cars(points, v_ego: float, lead=None) -> list[OtherCar]:
  """Filtered, deduped radar tracks worth labelling, closest first.

  `points` are liveTracks RadarPoints (trackId/dRel/yRel/vRel), `lead` is
  radarState.leadOne or None. No count cap here: the renderer caps after
  projection so off-screen tracks don't use up label slots.
  """
  if not math.isfinite(v_ego):
    return []

  lead_present = bool(lead and lead.status and math.isfinite(lead.dRel) and math.isfinite(lead.yRel))
  lead_track_id = lead.radarTrackId if (lead_present and lead.radar and lead.radarTrackId >= 0) else None

  candidates = []
  for pt in points:
    if not (math.isfinite(pt.dRel) and math.isfinite(pt.yRel) and math.isfinite(pt.vRel)):
      continue
    v_abs = v_ego + pt.vRel
    if not (MIN_DISTANCE <= pt.dRel <= MAX_DISTANCE and abs(pt.yRel) <= MAX_ABS_Y_REL):
      continue
    off_axis = abs(v_ego) * (1.0 - pt.dRel / math.hypot(pt.dRel, pt.yRel))
    if not (MIN_SPEED + off_axis <= v_abs <= MAX_SPEED):
      continue
    if lead_present:
      if lead_track_id is not None and pt.trackId == lead_track_id:
        continue
      # Vision dRel error grows with range, so the position window does too
      if abs(pt.dRel - lead.dRel) <= max(LEAD_DEDUPE_DISTANCE, 0.15 * lead.dRel) and abs(pt.yRel - lead.yRel) <= LEAD_DEDUPE_Y:
        continue
    candidates.append(OtherCar(int(pt.trackId), float(pt.dRel), float(pt.yRel), float(v_abs)))

  candidates.sort(key=lambda c: c.d_rel)
  selected: list[OtherCar] = []
  for car in candidates:
    if any(abs(car.d_rel - s.d_rel) <= TRACK_DEDUPE_DISTANCE and abs(car.y_rel - s.y_rel) <= TRACK_DEDUPE_Y for s in selected):
      continue
    selected.append(car)
  return selected
