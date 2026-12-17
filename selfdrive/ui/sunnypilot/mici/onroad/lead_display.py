"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import math

import numpy as np
import pyray as rl

from openpilot.common.constants import CV
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.application import gui_app, FontWeight
from openpilot.system.ui.lib.text_measure import measure_text_cached

# Erik's request (Nov 27, 2026, revised the same evening): the only lead-car
# readout he wants is the lead vehicle's own speed — a bare number, no unit
# label, overlaid at the lead car's position on the camera view. This
# replaces the earlier same-day display (chevron + gap-in-seconds hero +
# distance/relative-speed chip), which he found too much; the chevron, the
# gap readout and the chip are all gone. It is drawn in the model renderer
# like the chevron was, so it follows the chevron's visibility: shown
# whenever the lead indicator renders (openpilot longitudinal control +
# valid radarState), including while disengaged.
#
# Placement (Erik, Dec 11, 2026): the number first sat on the stock
# chevron's road-surface spot, i.e. below the car; he wants it centred
# right over the top of the car. Lead and other-car labels alike are now
# centred, both ways, on a point SPEED_LABEL_HEIGHT (1.3 m) above the road
# at the vehicle, projected by ModelRenderer._map_vehicle_to_screen -- see
# there for why a projected height rather than a pixel nudge.
LEAD_SPEED_FONT_SIZE = 42.9  # 39 x 1.10 -- Erik, Dec 17, 2026: all overlay text +10%
MAX_LEAD_SPEED = 100.0  # m/s; beyond this the radar value is not sane

# Other cars (Dec 11, 2026): pale-cyan numbers on the Honda radar tracks
# around the lead (see other_car_speeds.py for selection). Same bare number
# and units as the lead.
#
# Sizing is Erik's design call the same day: the lead is differentiated by a
# font exactly 10% bigger than the other cars' labels (he considered an
# underline and settled on size; no underline). The lead keeps the size he
# enlarged it to earlier -- 39, raised a further 10% on Dec 17, 2026, to
# 42.9, when he asked for every overlay label 10% bigger -- so the others
# are derived from it, never a magic number of their own. Clutter is
# bounded elsewhere (max 6 visible, 80 m, dedupe in other_car_speeds.py).
# Pale cyan vs the lead's white stays as a subtle second cue; size is the
# differentiator he chose.
# A float size is fine here: draw_text_ex/measure_text_cached both just
# multiply it by FONT_SCALE, which applies equally to lead and others, so
# the ratio on screen is the ratio below.
LEAD_FONT_RATIO = 1.10  # lead font = 1.10 x other-car font
OTHER_SPEED_FONT_SIZE = LEAD_SPEED_FONT_SIZE / LEAD_FONT_RATIO  # 39.0
OTHER_SPEED_COLOR = rl.Color(165, 215, 255, 220)

# Distance growth (Erik, Dec 16, 2026, superseding the fixed sizes above at
# close range): each label's size scales with its own car's distance -- far
# cars keep exactly today's size, nearer cars grow, and the nearest are
# bigger than anything the overlay drew before. His correction the same
# day: today's size is the FLOOR, never shrink below it -- a far label is
# the size it has always been, growth is only added as a car gets closer.
# Both the lead and the other cars scale by the same factor of their own
# distance, so at any comparable distance the lead is still 10%
# bigger (to within the quantization step below); a nearer other car can
# now outsize a farther lead, which is the
# point -- size now reads as distance first, lead second (colour still
# separates them). Linear in distance between the two anchors rather than
# true 1/d perspective: perspective would slam into the cap by ~40 m and
# hold it for the whole close range, while linear spreads the growth over
# the full working range. The factor itself is the cap -- no label can
# exceed base x SIZE_GROWTH_MAX (lead 64.35, others 58.5; ~75/~68 px after
# FONT_SCALE), big but nowhere near the 536 px-wide view, and the lead's
# rect clamp measures at the scaled size so a close lead still fits. The
# other-car labels have no rect clamp (the renderer already rejects
# off-screen track points), so their edge overhang grows along with the
# text -- unchanged behaviour, watched as an in-car follow-up.
# The factor is quantized to SIZE_GROWTH_STEP steps: measure_text_cached
# (system/ui/lib/text_measure.py) keeps an UNBOUNDED dict keyed by the
# exact float font size, so a continuously varying size would grow it a
# few entries a second forever. 21 possible factors bound the distinct
# sizes per base font, and the ~1 px steps also kill sub-pixel shimmer as
# a car's distance jitters. The 10% lead/other ratio then holds to within
# one step (~1%), not exactly -- invisible, and worth the bounded cache.
SIZE_GROWTH_MAX = 1.5  # size multiplier at SIZE_GROWTH_NEAR_M and closer
SIZE_GROWTH_NEAR_M = 5.0  # m; full growth at/below (other cars start at 5 m)
SIZE_GROWTH_FAR_M = 60.0  # m; today's size at/above
SIZE_GROWTH_STEP = 0.025  # factor quantization; see above


def distance_size_factor(d_rel: float) -> float:
  """Label size multiplier for a car `d_rel` metres ahead: SIZE_GROWTH_MAX
  at SIZE_GROWTH_NEAR_M or closer, 1.0 (today's size) at SIZE_GROWTH_FAR_M
  or farther, linear between, quantized to SIZE_GROWTH_STEP steps.
  Non-finite distance -> 1.0."""
  if not math.isfinite(d_rel):
    return 1.0
  t = (SIZE_GROWTH_FAR_M - d_rel) / (SIZE_GROWTH_FAR_M - SIZE_GROWTH_NEAR_M)
  factor = 1.0 + (SIZE_GROWTH_MAX - 1.0) * min(1.0, max(0.0, t))
  return round(factor / SIZE_GROWTH_STEP) * SIZE_GROWTH_STEP

SCREEN_MARGIN = 16


class LeadDisplay:
  def __init__(self):
    self._font_bold = gui_app.font(FontWeight.BOLD)

  def draw(self, sm, radar_state, rect: rl.Rectangle, lead_vehicles, other_cars=()) -> None:
    """Draw other-car speeds, then the lead's on top. Others show even with no lead."""
    for car, point in other_cars:
      self._draw_other_car(car, point)
    self._draw_lead(sm, radar_state, rect, lead_vehicles)

  def _draw_other_car(self, car, point) -> None:
    conversion = CV.MS_TO_KPH if ui_state.is_metric else CV.MS_TO_MPH
    speed_text = str(round(car.v_abs * conversion))
    font_size = OTHER_SPEED_FONT_SIZE * distance_size_factor(car.d_rel)
    text_size = measure_text_cached(self._font_bold, speed_text, font_size)
    # Centred both ways on the raised point over the top of the car. Not
    # clamped into the rect: the renderer already rejected off-screen
    # tracks, and clamping would detach a label from its car.
    text_x = point[0] - text_size.x / 2
    text_y = point[1] - text_size.y / 2
    rl.draw_text_ex(self._font_bold, speed_text, rl.Vector2(text_x + 2, text_y + 2), font_size, 0, rl.Color(0, 0, 0, 200))
    rl.draw_text_ex(self._font_bold, speed_text, rl.Vector2(text_x, text_y), font_size, 0, OTHER_SPEED_COLOR)

  def _draw_lead(self, sm, radar_state, rect: rl.Rectangle, lead_vehicles) -> None:
    """Draw the lead vehicle's speed (bare number) at the lead car's position."""
    lead = radar_state.leadOne
    if not lead or not lead.status:
      return

    lead_vehicle = lead_vehicles[0]
    if lead_vehicle.label_point is None and len(lead_vehicle.chevron) < 3:
      return

    # Absolute lead speed: radard's vLead when it is populated, otherwise
    # reconstruct it from ego speed + relative speed.
    v_lead = None
    if math.isfinite(lead.vLead) and lead.vLead > 0.0:
      v_lead = lead.vLead
    else:
      v_ego = sm['carState'].vEgo
      if math.isfinite(lead.vRel) and math.isfinite(v_ego):
        v_lead = v_ego + lead.vRel
    if v_lead is not None and -0.5 <= v_lead < 0.0:
      v_lead = 0.0  # filter noise around a stopped lead, not a real negative speed
    if v_lead is None or not math.isfinite(v_lead) or not 0.0 <= v_lead <= MAX_LEAD_SPEED:
      return

    conversion = CV.MS_TO_KPH if ui_state.is_metric else CV.MS_TO_MPH
    speed_text = str(round(v_lead * conversion))
    font_size = LEAD_SPEED_FONT_SIZE * distance_size_factor(lead.dRel)
    text_size = measure_text_cached(self._font_bold, speed_text, font_size)

    # Centre the number both ways on the raised point over the top of the
    # car. The old chevron spot (apex x, midway to the base, below the car)
    # is only a fallback for the edge case where the raised point clips out
    # of the renderer's clip region but the ground point did not -- a lead
    # number in the old place beats no lead number. Unlike the other-car
    # labels this one stays clamped into the rect, as it always has: a lead
    # half out of frame in a cut-in still shows its speed at the edge.
    if lead_vehicle.label_point is not None:
      center_x, center_y = lead_vehicle.label_point
    else:
      chevron = lead_vehicle.chevron
      center_x = chevron[1][0]
      center_y = (chevron[1][1] + chevron[0][1]) / 2
    text_x = float(np.clip(center_x - text_size.x / 2, SCREEN_MARGIN,
                           max(SCREEN_MARGIN, rect.width - text_size.x - SCREEN_MARGIN)))
    text_y = float(np.clip(center_y - text_size.y / 2, SCREEN_MARGIN,
                           max(SCREEN_MARGIN, rect.height - text_size.y - SCREEN_MARGIN)))

    shadow_color = rl.Color(0, 0, 0, 200)
    rl.draw_text_ex(self._font_bold, speed_text, rl.Vector2(text_x + 2, text_y + 2), font_size, 0, shadow_color)
    rl.draw_text_ex(self._font_bold, speed_text, rl.Vector2(text_x, text_y), font_size, 0, rl.WHITE)
