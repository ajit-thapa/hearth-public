"""Keeps hearth.db in step with what Hearth holds, and hands Hearth its tariff and sensor list from it.

Your own tariff and the sensor choices are read from the database (migration step 3). Everything else is still read from
the JSON files. When the database cannot be read, Hearth falls back on its settings, exactly as before."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from homeassistant.helpers.event import async_call_later, async_track_time_change
from homeassistant.util import dt as dt_util

from . import mirror, repair
from .database import Database
from .feature import Feature

_LOGGER = logging.getLogger(__name__)
FIRST_AFTER = 60              # let the other integrations bring their sensors up first
FULL_EVERY = timedelta(hours=1)
ENTITY_CAP = 400              # sensors logged hourly
ENTITY_DAYS = 180             # how far back the first pass reaches
WORRY_AFTER = 3               # failed writes in a row before a person hears of it


class HearthDatabase(Feature):
    name = "database"

    def __init__(self, brain) -> None:
        super().__init__(brain)
        self.db = Database(*self.paths())
        self.info: dict[str, Any] = {}
        self.error = ""
        self.fails = 0
        self._ready = False
        self._full_at: datetime | None = None
        self._known: dict[int, tuple] = {}
        self._lock = asyncio.Lock()
        self._busy_entities = False
        self._entities_done = False
        self._own: dict[str, Any] | None = None   # your open tariff as stored, with its bands
        self.filled: list[str] = []               # sensor settings that were missing and came back from the database
        self._memo: tuple | None = None

    def paths(self) -> tuple[Path, Path]:
        # never inside <config>/hearth/: that folder is served over http without a login
        return Path(self.hass.config.path("hearth.db")), Path(self.hass.config.path("hearth_backups", "hearth.db"))

    async def start(self) -> None:
        self._full_at = None
        self._unsubs.append(async_call_later(self.hass, FIRST_AFTER, self._tick))
        self._unsubs.append(async_track_time_change(self.hass, self._tick, minute=range(0, 60, 5), second=20))
        self._unsubs.append(async_track_time_change(self.hass, self._nightly, hour=3, minute=12, second=40))
        self._unsubs.append(async_call_later(self.hass, 300, self._entities))
        self._unsubs.append(async_track_time_change(self.hass, self._entities, minute=40, second=30))

    # ---- reading (step 3) -------------------------------------------------------------
    async def prime(self) -> None:
        """Before anything else starts: open the file, put back sensor choices the settings lost, write the tariff and
        sensor list, and read them back. A fault leaves Hearth on its settings, as before step 3."""
        now = dt_util.now()
        saved = {**self.brain.entry.data, **self.brain.entry.options}
        try:
            async with self._lock:
                done, before = await self.hass.async_add_executor_job(self._open, now.strftime("%Y%m%d-%H%M%S"))
                self._ready = True
                if done in ("restored", "rebuilt"):
                    self.brain.log("database", "hearth.db was damaged: " + (
                        "put back from last night's copy" if done == "restored" else "started a new one") + ", the damaged file was kept")
                self.filled = self._fill(before, saved)
                batch = {"now": now.isoformat(timespec="seconds"),
                         "home": (self.hass.config.location_name or "Home", str(dt_util.get_default_time_zone())),
                         "assets": mirror.assets(self.brain), "sources": mirror.sources(self.brain),
                         "tariffs": mirror.tariffs(self.brain), "keep_own": repair.example_rates(self.brain.opts)}

                def work() -> dict[str, Any] | None:
                    self.db.write(batch)
                    return self.db.own_tariff()

                self._own = await self.hass.async_add_executor_job(work)
        except Exception as err:   # the settings still hold everything
            self._own, self._ready = None, False
            self.error = f"{type(err).__name__}: {err}"[:200]
            _LOGGER.warning("hearth.db could not be read at start, using the settings: %s", self.error)
            return
        if self.filled:
            self.brain.log("database", "Sensor choices missing from the settings were taken from hearth.db: " + ", ".join(self.filled))

    def _open(self, stamp: str) -> tuple[str, list[dict[str, Any]]]:
        return self.db.prepare(stamp), self.db.sources()

    def _fill(self, stored: list[dict[str, Any]], saved: dict[str, Any]) -> list[str]:
        """A sensor setting that is gone altogether (not cleared on purpose) gets its first choice back from the database."""
        first = {(r["asset_id"], r["role"]): r["entity_id"] for r in stored if r["priority"] == 1}
        out = []
        for key, job in mirror.SOURCES.items():
            if key in saved or not (eid := first.get(job)):
                continue
            self.brain.opts[key] = eid
            out.append(key)
        return out

    def own_plan(self):
        """Your tariff from the database, or None to use the settings.

        The database wins when it agrees with the settings, and when the settings only hold Hearth's example rates (a
        lost setting, the cause of wrong prices). If you have just entered other rates, they win until they are written."""
        row = self._own
        if row is None:
            return None
        examples, mine = repair.example_rates(self.brain.opts), self.brain.energy.options_plan()
        key = (id(row), examples, mine)
        if self._memo and self._memo[0] == key:
            return self._memo[1]
        plan = mirror.bands_plan(row["kind"], row["supply_c"], row["bands"], row["extra"])
        if not examples:
            same = (sorted(mirror.plan_bands(mine), key=lambda b: (b["direction"], b["rank"])) == row["bands"]
                    and abs(mine.supply_charge - row["supply_c"]) < 1e-9)
            plan = plan if same else None
        self._memo = (key, plan)
        return plan

    def tariff_source(self) -> str:
        return "hearth.db" if self.own_plan() is not None else "settings"

    async def _tick(self, _now: datetime) -> None:
        await self.sync()

    async def sync(self, everything: bool = False) -> bool:
        """Write what is new; once an hour write and compare everything. True when it landed."""
        async with self._lock:
            now = dt_util.now()
            try:
                if not self._ready:
                    done = await self.hass.async_add_executor_job(self.db.prepare, now.strftime("%Y%m%d-%H%M%S"))
                    self._ready = True
                    if done in ("restored", "rebuilt"):
                        self.brain.log("database", "hearth.db was damaged: " + (
                            "put back from last night's copy" if done == "restored" else "started a new one") + ", the damaged file was kept")
                if everything or self._full_at is None or now - self._full_at >= FULL_EVERY:
                    batch, want = mirror.full(self.brain, now, self._known), mirror.expected(self.brain)

                    def work() -> tuple[dict[str, Any], dict[str, Any] | None]:
                        self.db.write(batch)
                        return self.db.check(want), self.db.own_tariff()

                    self.info, self._own = await self.hass.async_add_executor_job(work)
                    self._known.update({r[1]: r for r in batch["readings"] if r[0] == "hour"})
                    self._full_at = now
                    if self.info["off"]:
                        _LOGGER.warning("hearth.db differs from the JSON files: %s", "; ".join(self.info["off"]))
                        self._known.clear()  # send every hour again next time
                else:
                    await self.hass.async_add_executor_job(self.db.write, mirror.light(self.brain, now))
            except Exception as err:  # the JSON files still hold everything, so Hearth carries on
                self.fails += 1
                self.error = f"{type(err).__name__}: {err}"[:200]
                self._ready, self._full_at = False, None
                self._known.clear()   # the tariff read last stays: a failed write does not make it wrong
                if self.fails in (1, WORRY_AFTER):
                    _LOGGER.warning("hearth.db could not be written: %s", self.error)
                return False
            self.fails, self.error = 0, ""
            self.info["at"] = now.isoformat(timespec="seconds")
            return True

    async def _entities(self, _now: datetime | None = None) -> None:
        """Hourly statistics of every Home Assistant sensor that has them. The first pass reaches back half a year."""
        if not self._ready or self._busy_entities:
            return
        self._busy_entities = True
        try:
            from homeassistant.components.recorder import get_instance
            from homeassistant.components.recorder.statistics import async_list_statistic_ids, statistics_during_period

            known = await async_list_statistic_ids(self.hass)
            ids = sorted({r["statistic_id"] for r in known if r.get("source") == "recorder" and "." in r["statistic_id"]})[:ENTITY_CAP]
            start = dt_util.utcnow() - timedelta(days=ENTITY_DAYS if not self._entities_done else 3)
            for at in range(0, len(ids), 50):
                stats = await get_instance(self.hass).async_add_executor_job(
                    statistics_during_period, self.hass, start, None, set(ids[at:at + 50]), "hour", None, {"mean", "min", "max", "change"})
                rows = []
                for eid, series in stats.items():
                    for r in series:
                        s = r["start"]
                        ts = int(s.timestamp() if isinstance(s, datetime) else float(s))
                        rows.append((eid, ts, r.get("mean"), r.get("min"), r.get("max"), r.get("change")))
                if rows:
                    await self.hass.async_add_executor_job(self.db.write_entities, rows)
            self._entities_done = True
        except Exception as err:   # Hearth's own readings do not depend on this
            _LOGGER.debug("Sensor statistics were not logged: %s", err)
        finally:
            self._busy_entities = False

    async def _nightly(self, _now: datetime) -> None:
        await self.copy_now()

    async def adopt(self, other: Path) -> None:
        """Bring back a restored copy, and fill the hours the older history file is missing."""
        history, now = self.brain.history, dt_util.now()
        if not self._ready and not await self.sync():
            raise OSError(self.error)
        async with self._lock:
            rows = await self.hass.async_add_executor_job(self.db.adopt, other, now.strftime("%Y%m%d-%H%M%S"))
            self._known.clear()
            self._full_at = None
        first = now.timestamp() - history.keep_days() * 86400
        for row in rows:
            if row[0] >= first:
                history.rows.setdefault(row[0], row)
        await history.store.async_save(history._dump())

    async def copy_now(self) -> bool:
        """Bring the database up to date and refresh the copy beside the backups."""
        if not await self.sync(everything=True):
            return False
        now = dt_util.now()
        async with self._lock:
            try:
                await self.hass.async_add_executor_job(self.db.nightly, int(now.timestamp()), now.date().isoformat())
            except Exception:
                _LOGGER.warning("The nightly copy of hearth.db failed", exc_info=True)
                return False
        return True

    def status(self) -> dict[str, Any]:
        rows = self.info.get("rows") or {}
        return {"at": self.info.get("at"), "readings": rows.get("reading", 0), "rows": sum(rows.values()), "size": self.info.get("size", 0),
                "off": list(self.info.get("off") or []), "error": self.error if self.fails >= WORRY_AFTER else "",
                "tariff_from": self.tariff_source(), "filled": list(self.filled)}
