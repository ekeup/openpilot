import math
from types import SimpleNamespace

from openpilot.selfdrive.ui.sunnypilot.mici.onroad.other_car_speeds import select_other_cars


def pt(track_id, d, y, v_rel):
  return SimpleNamespace(trackId=track_id, dRel=d, yRel=y, vRel=v_rel)


def lead(d=30.0, y=0.0, radar=True, track_id=1, status=True):
  return SimpleNamespace(status=status, dRel=d, yRel=y, radar=radar, radarTrackId=track_id)


V_EGO = 30.0  # m/s


def test_adjacent_cars_labelled_with_absolute_speed():
  cars = select_other_cars([pt(1, 30, 0, -2), pt(2, 25, -3.6, -5), pt(3, 40, 3.6, 2)], V_EGO, lead())
  assert [(c.track_id, c.v_abs) for c in cars] == [(2, 25.0), (3, 32.0)]


def test_lead_removed_by_track_id_even_if_it_moved():
  assert select_other_cars([pt(1, 55, 2.0, 0)], V_EGO, lead()) == []


def test_vision_only_lead_removed_by_position():
  cars = select_other_cars([pt(9, 33, 0.5, -2), pt(10, 33, -3.6, -2)], V_EGO, lead(radar=False, track_id=-1))
  assert [c.track_id for c in cars] == [10]


def test_no_lead_labels_everything_moving():
  assert len(select_other_cars([pt(1, 30, 0, -2)], V_EGO, lead(status=False))) == 1
  assert len(select_other_cars([pt(1, 30, 0, -2)], V_EGO, None)) == 1


def test_clutter_and_out_of_range_filtered():
  points = [
    pt(1, 30, -6, -V_EGO),        # stationary guardrail: 0 m/s absolute
    pt(2, 30, 6, -2 * V_EGO),     # oncoming: negative absolute
    pt(3, 30, 0, -29),            # stopped traffic (1 m/s): intentionally unlabelled
    pt(4, 3, 0, 0),               # too close
    pt(5, 120, 0, 0),             # too far
    pt(6, 30, 12, 0),             # too far sideways
    pt(7, 30, 0, 40),             # 70 m/s: not a sane car
    pt(8, math.nan, 0, 0),
    pt(9, 30, math.inf, 0),
  ]
  assert select_other_cars(points, V_EGO, None) == []


def test_duplicate_tracks_collapsed_closest_first_no_cap_here():
  points = [pt(2, 41, 3.6, 0), pt(1, 40, 3.4, 0)] + [pt(10 + i, 10 + 8 * i, -3.6, 0) for i in range(8)]
  cars = select_other_cars(points, V_EGO, None)
  assert 2 not in [c.track_id for c in cars]  # truck's second track
  assert [c.d_rel for c in cars] == sorted(c.d_rel for c in cars)
  assert len(cars) == 9  # visible-count cap is the renderer's, after projection


def test_bad_v_ego():
  assert select_other_cars([pt(1, 30, 0, 0)], math.nan, None) == []


def test_off_axis_stationary_clutter_filtered_but_real_car_kept():
  # Guardrail 10 m ahead, 6 m over: if REL_SPEED is radial it reads
  # -vEgo*cos(theta), i.e. ~4.3 m/s absolute -- above a flat 3 m/s floor
  radial_v_rel = -V_EGO * 10 / math.hypot(10, 6)
  assert select_other_cars([pt(1, 10, 6, radial_v_rel)], V_EGO, None) == []
  assert len(select_other_cars([pt(2, 10, 3.6, -5)], V_EGO, None)) == 1  # real adjacent car, 25 m/s


def test_lead_edge_cases_and_boundaries():
  # radar=True but no track id, and a NaN lead: position dedupe / no dedupe, no crash
  assert select_other_cars([pt(9, 31, 0.5, 0)], V_EGO, lead(radar=True, track_id=-1)) == []
  assert len(select_other_cars([pt(9, 31, 0.5, 0)], V_EGO, lead(d=math.nan))) == 1
  # inclusive bounds, on-axis so no off-axis allowance
  assert len(select_other_cars([pt(1, 5, 0, 0), pt(2, 80, 0, 0)], V_EGO, None)) == 2
  assert len(select_other_cars([pt(1, 30, 8, 0)], V_EGO, None)) == 1
  assert len(select_other_cars([pt(1, 30, 0, 3 - V_EGO)], V_EGO, None)) == 1  # exactly MIN_SPEED
  assert len(select_other_cars([pt(1, 30, 0, 60 - V_EGO)], V_EGO, None)) == 1  # exactly MAX_SPEED
  # far vision lead: window scales with range
  assert select_other_cars([pt(9, 68, 0.5, 0)], V_EGO, lead(d=78.0, radar=False, track_id=-1)) == []
