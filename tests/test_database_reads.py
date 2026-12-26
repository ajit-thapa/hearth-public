"""Step 3: your own tariff and the sensor list are read from hearth.db; the settings only when the database has nothing."""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hearth import mirror, tariff
from custom_components.hearth.const import DEFAULTS, DOMAIN
from custom_components.hearth.database import Database
from custom_components.hearth.migrate import SCHEMA

from .home import HOME
from .test_care_feature import _setup

RATES = {k: DEFAULTS[k] for k in DEFAULTS if k.startswith(("rate_", "fit_")) and not k.endswith(("start", "end"))}
PLANS = [tariff.Plan(), tariff.Plan(kind="flat"), tariff.Plan(peak_days="everyday"), tariff.Plan(peak_days="weekdays", high_months=()),
         tariff.Plan(shoulder_window=(22, 6), fit_evening_window=(21, 2)), tariff.Plan(shoulder_window=(0, 0), high_months=tuple(range(1, 13))),
         tariff.Plan(peak_window=(0, 0)), tariff.Plan(demand_rate_high=50.0, demand_rate_low=20.0, supply_charge=99.0)]


@pytest.mark.parametrize("plan", PLANS)
def test_a_stored_tariff_prices_every_hour_of_a_year_like_the_plan_it_came_from(plan):
    extra = {"demand": {"high": plan.demand_rate_high, "low": plan.demand_rate_low}} if plan.demand_rate_high or plan.demand_rate_low else {}
    back, t = mirror.bands_plan(plan.kind, plan.supply_charge, mirror.plan_bands(plan), extra), datetime(2026, 1, 1)
    assert (back.supply_charge, back.demand_rate_high, back.demand_rate_low) == (plan.supply_charge, plan.demand_rate_high, plan.demand_rate_low)
    while t.year == 2026:
        for holiday in (False, True):
            assert tariff.import_rate(t, back, holiday) == tariff.import_rate(t, plan, holiday), (t, holiday)
        assert tariff.feed_in_rate(t, back) == tariff.feed_in_rate(t, plan), t
        t += timedelta(hours=1)


def test_an_ordinary_plan_comes_back_whole():
    plan = tariff.Plan(shoulder=9.9, peak_window=(15, 21), peak_days="weekdays", high_months=(1, 2, 12))
    assert mirror.bands_plan("tou", plan.supply_charge, mirror.plan_bands(plan)) == plan


def test_the_tariff_in_force_on_a_day_is_the_one_read(tmp_path):
    db = Database(tmp_path / "x.db", tmp_path / "c.db")
    db.prepare("s")
    db.write({"now": "2026-12-01T10:00:00+11:00", "home": ("Home", "Australia/Sydney")})
    for day, rate in (("2026-12-01", 11.0), ("2026-12-10", 13.0)):
        db.write({"now": f"{day}T10:00:00+11:00", "tariffs": [{"own": True, "ref": "own", "name": "AGL", "kind": "tou", "supply_c": 100.0, "extra": {},
                                                             "bands": [mirror.band("import", 1, rate)]}]})
    assert db.own_tariff()["bands"][0]["rate_c"] == 13.0
    assert db.own_tariff("2026-12-05")["bands"][0]["rate_c"] == 11.0
    assert db.own_tariff("2026-11-30") is None


async def test_your_tariff_is_read_from_the_database(hass: HomeAssistant):
    brain = await _setup(hass)
    assert brain.database.tariff_source() == "hearth.db"
    assert brain.database.status()["tariff_from"] == "hearth.db"
    assert mirror.plan_bands(brain.energy.plan()) == mirror.plan_bands(brain.energy.options_plan())


async def test_rates_you_just_entered_win_until_they_are_written(hass: HomeAssistant):
    brain = await _setup(hass)
    brain.opts["rate_shoulder"] = 7.5            # not yet in the database
    assert brain.database.own_plan() is None and brain.energy.plan().shoulder == 7.5
    assert await brain.database.sync(everything=True)
    assert brain.database.own_plan().shoulder == 7.5


async def _restart(hass: HomeAssistant, brain, **opts):
    """Unload, then start again with other settings on the same hearth.db."""
    await hass.config_entries.async_unload(brain.entry.entry_id)
    entry = MockConfigEntry(domain=DOMAIN, title="Hearth", data={"schema": SCHEMA}, options=opts)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return hass.data[DOMAIN][entry.entry_id]


async def test_lost_rates_are_priced_from_the_database_and_put_back(hass: HomeAssistant):
    brain = await _setup(hass, peak_start="15:00:00", peak_end="21:00:00")
    assert await brain.database.sync(everything=True)
    lost = {**DEFAULTS, **HOME, "observe_only": True, **RATES}   # rates and windows back at the examples
    brain = await _restart(hass, brain, **lost)
    plan = brain.energy.plan()
    assert (plan.shoulder, plan.peak_window, plan.supply_charge) == (11.11, (15, 21), 166.617)
    assert brain.database.tariff_source() == "hearth.db"
    with patch.object(brain.backup, "old_rates", AsyncMock(return_value=None)), patch.object(hass.config_entries, "async_update_entry") as update:
        changes = await brain.rates.sync()
    assert changes["rate_shoulder"] == 11.11 and changes["fit_evening"] == 28.0
    assert changes["peak_start"] == "15:00:00" and changes["peak_end"] == "21:00:00"
    assert "hearth.db" in brain.repair.log[0]["text"] and update.call_count == 1


async def test_a_lost_sensor_choice_comes_back_from_the_database(hass: HomeAssistant):
    brain = await _setup(hass)
    assert await brain.database.sync(everything=True)
    lost = {k: v for k, v in {**DEFAULTS, **HOME, "observe_only": True}.items() if k not in ("studio_pv", "battery_soc")}
    cleared = {**DEFAULTS, **HOME, "observe_only": True, "studio_grid": ""}
    brain = await _restart(hass, brain, **lost)
    assert brain.opts["studio_pv"] == HOME["studio_pv"] and brain.opts["battery_soc"] == HOME["battery_soc"]
    assert set(brain.database.status()["filled"]) == {"studio_pv", "battery_soc"}
    brain = await _restart(hass, brain, **cleared)   # cleared on purpose: left cleared
    assert brain.opts["studio_grid"] == "" and brain.database.filled == []


async def test_an_unreadable_database_leaves_hearth_on_its_settings(hass: HomeAssistant):
    with patch.object(Database, "prepare", side_effect=OSError("no permission")):
        brain = await _setup(hass)
    assert brain.database.tariff_source() == "settings"
    assert brain.energy.plan() == brain.energy.options_plan()


async def test_months_in_another_order_are_not_a_change(hass: HomeAssistant):
    brain = await _setup(hass)
    assert await brain.database.sync(everything=True)
    brain = await _restart(hass, brain, **{**DEFAULTS, **HOME, "observe_only": True, **RATES})
    assert "high_months" not in brain.rates._windows({**DEFAULTS, **RATES})
