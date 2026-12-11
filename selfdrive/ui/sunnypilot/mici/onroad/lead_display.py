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
LEAD_SPEED_FONT_SIZE = 39
MAX_LEAD_SPEED = 100.0  # m/s; beyond this the radar value is not sane

# Other cars (Dec 11, 2026): pale-cyan numbers on the Honda radar tracks
# around the lead (see other_car_speeds.py for selection). Same bare number
# and units as the lead.
#
# Sizing is Erik's design call the same day: the lead is differentiated by a
# font exactly 10% bigger than the other cars' labels (he considered an
# underline and settled on size; no underline). The lead keeps the 39 he
# enlarged it to earlier, so the others are derived from it, never a magic
# number of their own. Fixed, not distance-scaled: the lead number is itself
# fixed at every range, so only a fixed other-car size holds the 10% at any
# comparable distance -- scaling the others down with range would bring back
# the tiny far labels he rejected. Clutter is bounded elsewhere (max 6
# visible, 80 m, dedupe in other_car_speeds.py). Pale cyan vs the lead's
# white stays as a subtle second cue; size is the differentiator he chose.
# A float size is fine here: draw_text_ex/measure_text_cached both just
# multiply it by FONT_SCALE, which applies equally to lead and others, so
# the ratio on screen is the ratio below.
LEAD_FONT_RATIO = 1.10  # lead font = 1.10 x other-car font
OTHER_SPEED_FONT_SIZE = LEAD_SPEED_FONT_SIZE / LEAD_FONT_RATIO  # 35.4545...
OTHER_SPEED_COLOR = rl.Color(165, 215, 255, 220)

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
    font_size = OTHER_SPEED_FONT_SIZE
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
    text_size = measure_text_cached(self._font_bold, speed_text, LEAD_SPEED_FONT_SIZE)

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
    rl.draw_text_ex(self._font_bold, speed_text, rl.Vector2(text_x + 2, text_y + 2), LEAD_SPEED_FONT_SIZE, 0, shadow_color)
    rl.draw_text_ex(self._font_bold, speed_text, rl.Vector2(text_x, text_y), LEAD_SPEED_FONT_SIZE, 0, rl.WHITE)
