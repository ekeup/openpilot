from cereal import log

from openpilot.selfdrive.controls.lib.drive_helpers import get_lead_distance_bars
from openpilot.selfdrive.controls.lib.longitudinal_mpc_lib.long_mpc import get_T_FOLLOW, get_jerk_factor
from openpilot.sunnypilot.selfdrive.controls.lib.longitudinal_gentle import MODE_MAX_ACCEL, limo_limits, mode_limits, personality_key

PERSONALITIES = [getattr(log.LongitudinalPersonality, name) for name in log.LongitudinalPersonality.schema.enumerants]


class TestLongitudinalPersonality:
  def test_all_personalities_supported(self):
    # every enumerant must be handled: an unhandled personality raises
    # NotImplementedError inside the longitudinal planner every frame
    for personality in PERSONALITIES:
      get_T_FOLLOW(personality)
      get_jerk_factor(personality)

  def test_t_follow_floor(self):
    # Erik's floor: no personality may follow closer than a 1.0 s gap
    for personality in PERSONALITIES:
      assert get_T_FOLLOW(personality) >= 1.0

  def test_enumerants_dense(self):
    # the distance-button cycle and the UI option lists assume values are 0..n-1
    values = sorted(log.LongitudinalPersonality.schema.enumerants.values())
    assert values == list(range(len(values)))

  def test_slipstream_values(self):
    assert get_T_FOLLOW(log.LongitudinalPersonality.slipstream) == 1.0
    assert get_jerk_factor(log.LongitudinalPersonality.slipstream) == 0.5

  def test_limo_values(self):
    # Limo is the relaxed slot: 2.8 s + 6 m (~94 m at 70 mph -- the v1
    # value; v2 raised it to 3.0 s on Erik's Dec 15, 2026 call and he set
    # it back to 2.8 s on Dec 17, 2026), and the symmetric MPC jerk factor
    # stays 1.0 so braking onset is not softened inside the solver; Limo
    # smoothness (accel and escape-fenced comfort braking) is post-plan,
    # in longitudinal_gentle.py
    assert get_T_FOLLOW(log.LongitudinalPersonality.relaxed) == 2.8
    assert get_jerk_factor(log.LongitudinalPersonality.relaxed) == 1.0
    # ordering of the other modes is unmoved
    assert get_T_FOLLOW(log.LongitudinalPersonality.standard) == 1.45
    assert get_T_FOLLOW(log.LongitudinalPersonality.aggressive) == 1.25

  def test_accel_caps(self):
    # Erik, Dec 17, 2026 ~21:24 EST: per-mode max acceleration --
    # Slipstream 0.8, Aggressive 1.8, Standard 1.5, Limo 0.9; revised
    # ~21:42 EST to Aggressive 1.6, Standard 1.2. The flat modes are
    # speed-independent pure ceilings (jerk None); Limo (relaxed) keeps
    # its ceiling over the taper via limo_limits.
    assert MODE_MAX_ACCEL == {"slipstream": 0.8, "aggressive": 1.6, "standard": 1.2}
    for v in (0.0, 5.0, 10.0, 25.0, 31.3, 40.0):
      assert mode_limits(log.LongitudinalPersonality.slipstream, v) == (0.8, None)
      assert mode_limits(log.LongitudinalPersonality.aggressive, v) == (1.6, None)
      assert mode_limits(log.LongitudinalPersonality.standard, v) == (1.2, None)
      assert mode_limits(log.LongitudinalPersonality.relaxed, v) == limo_limits(v)
    # Limo's ceiling itself is unmoved by the generalisation
    assert mode_limits(log.LongitudinalPersonality.relaxed, 0.0)[0] == 0.9

  def test_all_personalities_have_accel_cap(self):
    # every enumerant must resolve to a cap inside the stock envelope:
    # a personality mode_limits cannot handle raises inside the planner
    for personality in PERSONALITIES:
      cap, _ = mode_limits(personality, 10.0)
      assert 0.0 < cap <= 2.0

  def test_personality_key_matches_schema(self):
    # personality_key's ordinal table must match the real schema order
    # (cereal/log.capnp: aggressive 0, standard 1, relaxed 2,
    # slipstream 3) for both input shapes the planner can produce:
    # the schema constant and its raw ordinal (Claude review blocking
    # check, Dec 17, 2026 -- the gentle suite cannot catch a swap,
    # it never touches cereal)
    for name, value in log.LongitudinalPersonality.schema.enumerants.items():
      assert personality_key(getattr(log.LongitudinalPersonality, name)) == name
      assert personality_key(value) == name

  def test_lead_distance_bars_in_range(self):
    # HUD bars are packed into a 2-bit signal on cars that display them;
    # every personality must map into 1..3 (see get_lead_distance_bars)
    for personality in PERSONALITIES:
      assert 1 <= get_lead_distance_bars(personality) <= 3
    assert get_lead_distance_bars(log.LongitudinalPersonality.slipstream) == 1
    # the pre-existing mapping must not move
    existing = [log.LongitudinalPersonality.aggressive, log.LongitudinalPersonality.standard, log.LongitudinalPersonality.relaxed]
    assert [get_lead_distance_bars(p) for p in existing] == [1, 2, 3]
    # non-Honda ports keep the generic three-bar mapping exactly
    assert [get_lead_distance_bars(p, "toyota") for p in existing] == [1, 2, 3]
    assert get_lead_distance_bars(log.LongitudinalPersonality.slipstream, "toyota") == 1

  def test_lead_distance_bars_honda_four_bars(self):
    # Honda's cluster has four indicators; 4 is masked to HUD_DISTANCE=0 by
    # opendbc's 2-bit CAN packer, Honda's historical max-distance encoding
    ordered = [log.LongitudinalPersonality.slipstream, log.LongitudinalPersonality.aggressive,
               log.LongitudinalPersonality.standard, log.LongitudinalPersonality.relaxed]
    assert [get_lead_distance_bars(p, "honda") for p in ordered] == [1, 2, 3, 4]

  def test_lead_distance_bars_message_field(self):
    # production passes a capnp message field (with .raw), not a schema constant int;
    # both representations must map to the same bars
    expected = {log.LongitudinalPersonality.aggressive: 1, log.LongitudinalPersonality.standard: 2,
                log.LongitudinalPersonality.relaxed: 3, log.LongitudinalPersonality.slipstream: 1}
    for personality, bars in expected.items():
      msg = log.Event.new_message()
      msg.init('selfdriveState')
      msg.selfdriveState.personality = personality
      field = msg.as_reader().selfdriveState.personality
      assert hasattr(field, "raw")  # plain ints have no .raw, so this really exercises the message-field path
      assert get_lead_distance_bars(field) == bars
    # the production message-field path also reaches Honda's fourth bar
    msg = log.Event.new_message()
    msg.init('selfdriveState')
    msg.selfdriveState.personality = log.LongitudinalPersonality.relaxed
    assert get_lead_distance_bars(msg.as_reader().selfdriveState.personality, "honda") == 4
