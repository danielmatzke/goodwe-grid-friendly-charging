"""Tests for the safety layer: protective charge priority, the safeguard's
conditions, manual mode and the notifications.

Background (docs/lessons-learned.md): after a three-day dark spell the SOC on
the reference system had drifted to 3 %. The inverter started a protective
charge from the grid on its own, the old safeguard read that as "grid import
while charging", set the emergency stop and the control blocked the charge
at 0 A for 13 hours, unnoticed.
"""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from ha_template import World, load_packages, render_entity, template_entities
from test_logic import stage, world

TZ = ZoneInfo("Europe/Berlin")
ENT = template_entities()
PKGS = load_packages()
AUTOMATIONS = {a["id"]: a for a in PKGS["gfc_control"]["automation"]}


def priority(soc, dod="85.0", this="off"):
    w = World(datetime(2026, 12, 6, 7, 30, tzinfo=TZ),
              {"sensor.battery_state_of_charge": soc,
               "number.goodwe_depth_of_discharge_on_grid": dod})
    return render_entity(w, ENT["binary_sensor.gfc_protective_charge_priority"], "state", this)


# ── protective charge priority ───────────────────────────────────────────────

@pytest.mark.parametrize("soc,dod,this,expected", [
    ("3", "85.0", "off", "True"),          # the morning of the incident
    ("14", "85.0", "off", "True"),
    ("15", "85.0", "off", "False"),        # exactly on the floor: off
    ("17", "85.0", "on", "True"),          # hysteresis holds until floor + 3
    ("18", "85.0", "on", "False"),
    ("16", "85.0", "unknown", "False"),    # after a reload only below the floor
    ("40", "50.0", "off", "True"),         # a raised winter floor moves along
    ("10", "unavailable", "off", "True"),  # depth of discharge unknown -> 15 %
    ("16", "unavailable", "off", "False"),
    ("unavailable", "85.0", "on", "False"),  # SOC unknown -> off
])
def test_protective_charge_priority(soc, dod, this, expected):
    assert priority(soc, dod, this) == expected


def test_priority_beats_emergency_stop():
    w = world(hour=7, input_boolean__gfc_emergency_stop="on",
              binary_sensor__gfc_protective_charge_priority="on")
    assert stage(w) == "25"
    w.states["binary_sensor.gfc_protective_charge_priority"] = "off"
    assert stage(w) == "0"


def test_priority_off_changes_nothing_without_emergency():
    for hour in (9, 13, 16, 22):
        w = world(hour=hour, sensor__pv_remaining_usable="9.5")
        before = stage(w, this="6")
        w.states["binary_sensor.gfc_protective_charge_priority"] = "off"
        assert stage(w, this="6") == before


# ── safeguard: grid import while charging ────────────────────────────────────

PROTECTIVE_CHARGE = {   # reference system, 07:28, inverter charges from the grid
    "sensor.meter_active_power_total": "-2393", "sensor.battery_power": "-1994",
    "sensor.pv_power": "0", "sensor.battery_state_of_charge": "4",
    "input_number.min_reserve_soc": "20",
    "select.goodwe_inverter_operation_mode": "general",
    "input_boolean.gfc_manual_mode": "off"}
ECO_CHARGE = dict(PROTECTIVE_CHARGE, **{   # 13:16, user-configured eco charging
    "sensor.meter_active_power_total": "-2488", "sensor.battery_power": "-1993",
    "sensor.pv_power": "142", "sensor.battery_state_of_charge": "7",
    "select.goodwe_inverter_operation_mode": "eco"})
REAL_FAULT = dict(PROTECTIVE_CHARGE, **{   # charging from the grid in the sun, SOC high
    "sensor.meter_active_power_total": "-900", "sensor.battery_power": "-3000",
    "sensor.pv_power": "1500", "sensor.battery_state_of_charge": "55"})


def grid_import(states):
    w = World(datetime(2026, 12, 6, 12, 0, tzinfo=TZ), states)
    return render_entity(w, ENT["binary_sensor.gfc_grid_import_while_charging"])


def test_safeguard_ignores_inverter_initiated_grid_charging():
    assert grid_import(PROTECTIVE_CHARGE) == "False"
    assert grid_import(ECO_CHARGE) == "False"


def test_safeguard_still_detects_a_real_fault():
    assert grid_import(REAL_FAULT) == "True"


@pytest.mark.parametrize("key,value", [
    ("sensor.pv_power", "250"),
    ("sensor.battery_state_of_charge", "19"),
    ("sensor.battery_state_of_charge", "unavailable"),
    ("select.goodwe_inverter_operation_mode", "eco"),
    ("select.goodwe_inverter_operation_mode", "unavailable"),
    ("input_boolean.gfc_manual_mode", "on"),
    ("sensor.meter_active_power_total", "-250"),
    ("sensor.battery_power", "-150"),
])
def test_every_safeguard_condition_matters(key, value):
    assert grid_import(dict(REAL_FAULT, **{key: value})) == "False"


def test_missing_manual_mode_entity_does_not_disable_the_safeguard():
    states = {k: v for k, v in REAL_FAULT.items() if k != "input_boolean.gfc_manual_mode"}
    assert grid_import(states) == "True"


# ── manual mode and emergency path in the automations ────────────────────────

def manual_condition(automation):
    tpl = automation["conditions"][0 if automation["id"] != "gfc_reconcile" else 1]["value_template"]
    assert "gfc_manual_mode" in tpl
    return tpl


@pytest.mark.parametrize("aid", ["gfc_control", "gfc_safeguard", "gfc_reconcile"])
@pytest.mark.parametrize("state,expected", [("on", "False"), ("off", "True"), (None, "True")])
def test_manual_mode_stops_every_writer(aid, state, expected):
    states = {} if state is None else {"input_boolean.gfc_manual_mode": state}
    w = World(datetime(2026, 12, 6, 12, 0, tzinfo=TZ), states)
    assert w.render(manual_condition(AUTOMATIONS[aid])) == expected


def test_switching_manual_mode_off_triggers_the_reconcile():
    trig = next(t for t in AUTOMATIONS["gfc_reconcile"]["triggers"] if t.get("id") == "manual_mode_off")
    assert (trig["entity_id"], trig["from"], trig["to"]) == ("input_boolean.gfc_manual_mode", "on", "off")


@pytest.mark.parametrize("prio,ampere", [("on", "25"), ("off", "0"), (None, "0")])
def test_emergency_path_writes_25_below_the_floor(prio, ampere):
    control = AUTOMATIONS["gfc_control"]
    states = {"input_boolean.gfc_emergency_stop": "on"}
    if prio is not None:
        states["binary_sensor.gfc_protective_charge_priority"] = prio
    w = World(datetime(2026, 12, 6, 7, 30, tzinfo=TZ), states)
    variables = control["actions"][0]["variables"]
    is_prio = w.render(variables["priority"]) == "True"
    target = w.render(variables["target"], emergency=True, priority=is_prio,
                      trigger={"id": "emergency_watch_tick"})
    amp = w.render(control["actions"][1]["choose"][0]["sequence"][0]["data"]["ampere"],
                   priority=is_prio)
    assert target == ampere and amp == ampere


def test_normal_path_unchanged():
    control = AUTOMATIONS["gfc_control"]
    w = World(datetime(2026, 12, 6, 12, 0, tzinfo=TZ), {})
    trig = {"id": "stage", "to_state": type("S", (), {"state": "12"})()}
    assert w.render(control["actions"][0]["variables"]["target"],
                    emergency=False, priority=True, trigger=trig) == "12"


# ── notifications ────────────────────────────────────────────────────────────

NOTIFY = AUTOMATIONS["gfc_notifications"]


@pytest.mark.parametrize("tid", ["emergency", "alarm", "connection", "soc_low", "evening"])
def test_notification_texts_render(tid):
    w = World(datetime(2026, 12, 6, 19, 0, tzinfo=TZ),
              {"sensor.battery_state_of_charge": "6", "input_boolean.gfc_emergency_stop": "on",
               "input_boolean.gfc_manual_mode": "on", "sensor.charge_control_result": "ALARM_readback"},
              {"sensor.charge_control_result": {"last_value": 0.0}})
    v = NOTIFY["actions"][0]["variables"]
    ctx = {"trigger": {"id": tid}, "soc": "6", "last_value": 0.0, "flag_on": True}
    title = w.render(v["title"], **ctx)
    text = w.render(v["text"], **ctx)
    assert title.startswith("GFC:") and len(text) > 20 and "{" not in text
    if tid == "evening":
        assert text == ("State of charge 6 %. Emergency stop is active. "
                        "Manual mode is on, the control writes nothing.")
    if tid == "alarm":
        assert "ALARM_readback" in text


@pytest.mark.parametrize("soc,flag,manual,expected", [
    ("50", "off", "off", "False"), ("7", "off", "off", "True"), ("50", "on", "off", "True"),
    ("50", "off", "on", "True"), ("unavailable", "off", "off", "False")])
def test_evening_reminder_only_when_something_is_wrong(soc, flag, manual, expected):
    w = World(datetime(2026, 12, 6, 19, 0, tzinfo=TZ),
              {"sensor.battery_state_of_charge": soc, "input_boolean.gfc_emergency_stop": flag,
               "input_boolean.gfc_manual_mode": manual})
    tpl = NOTIFY["conditions"][0]["value_template"]
    assert w.render(tpl, trigger={"id": "evening"}) == expected
    assert w.render(tpl, trigger={"id": "emergency"}) == "True"


@pytest.mark.parametrize("service,expected", [
    ("notify.mobile_app_my_phone", "True"), ("", "False"), ("unknown", "False"), ("notify.", "False")])
def test_push_only_with_a_configured_notify_action(service, expected):
    script = PKGS["gfc_control"]["script"]["gfc_notify"]
    tpl = script["sequence"][1]["if"][0]["value_template"]
    w = World(datetime(2026, 12, 6, 19, 0, tzinfo=TZ), {"input_text.gfc_notify_service": service})
    assert w.render(tpl) == expected
