"""Fetch Elexon (BMRS) and NESO Data Portal data into a local parquet cache.

Cache layout (data/raw):
  elexon_fuelhh/YYYY-MM.parquet   generation by fuel type (monthly chunks)
  elexon_demand/YYYY-MM.parquet   initial demand outturn INDO/ITSDO (monthly chunks)
  neso_genmix/YYYY-MM.parquet     generation mix + carbon intensity (monthly chunks)
  neso_demand/YYYY.parquet        historic demand incl. embedded wind/solar (yearly resources)
  neso_forecast/YYYY.parquet      day-ahead embedded wind/solar forecasts (yearly resources)
  manifest.json                   what was fetched, when, and whether it is final

Monthly chunks are marked final once the month ended more than `refresh_days` ago
at fetch time; final chunks are never fetched again. Yearly NESO resources are
re-downloaded only when the portal's `last_modified` changes.
"""
from __future__ import annotations

import calendar
import json
import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests

log = logging.getLogger(__name__)

ELEXON = "https://data.elexon.co.uk/bmrs/api/v1"
NESO = "https://api.neso.energy/api/3/action"

NESO_DEMAND_PKG = "historic-demand-data"
NESO_GENMIX_PKG = "historic-generation-mix"
NESO_FORECAST_PKG = "embedded-wind-and-solar-forecasts"

GENMIX_COLUMNS = ["DATETIME", "GAS", "COAL", "NUCLEAR", "WIND", "WIND_EMB", "HYDRO", "IMPORTS",
                  "BIOMASS", "OTHER", "SOLAR", "STORAGE", "GENERATION", "CARBON_INTENSITY"]
DEMAND_COLUMNS = ["SETTLEMENT_DATE", "SETTLEMENT_PERIOD", "ND", "TSD", "FORECAST_ACTUAL_INDICATOR",
                  "EMBEDDED_WIND_GENERATION", "EMBEDDED_WIND_CAPACITY",
                  "EMBEDDED_SOLAR_GENERATION", "EMBEDDED_SOLAR_CAPACITY", "PUMP_STORAGE_PUMPING"]


class HttpClient:
    """requests wrapper with retry/backoff and a small delay between calls."""

    def __init__(self, min_interval: float = 0.25, retries: int = 5, timeout: int = 600):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "gb-energy-demo/1.0"
        self.min_interval, self.retries, self.timeout = min_interval, retries, timeout
        self._last = 0.0
        self.calls = 0

    def get_json(self, url: str, params: dict | None = None):
        for attempt in range(1, self.retries + 1):
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            self.calls += 1
            try:
                r = self.session.get(url, params=params, timeout=self.timeout)
                if r.status_code == 429 or r.status_code >= 500:
                    raise requests.HTTPError(f"HTTP {r.status_code}", response=r)
                r.raise_for_status()
                return r.json()
            except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as e:
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status is not None and status < 500 and status != 429:
                    raise
                if attempt == self.retries:
                    raise
                backoff = min(60, 2 ** attempt)
                log.warning("Request failed (%s), retry %d/%d in %ds", e, attempt, self.retries, backoff)
                time.sleep(backoff)


@dataclass
class Window:
    start: date  # first day of first month
    end: date    # inclusive last day (today)

    def months(self) -> list[tuple[int, int]]:
        out, y, m = [], self.start.year, self.start.month
        while (y, m) <= (self.end.year, self.end.month):
            out.append((y, m))
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        return out

    def years(self) -> list[int]:
        return list(range(self.start.year, self.end.year + 1))


def default_window(years: int, today: date | None = None) -> Window:
    """Rolling window of `years` x 12 whole/partial months ending today."""
    today = today or date.today()
    total = today.year * 12 + (today.month - 1) - (years * 12 - 1)
    return Window(date(total // 12, total % 12 + 1, 1), today)


class Cache:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.manifest_path = root / "manifest.json"
        self.manifest = json.loads(self.manifest_path.read_text()) if self.manifest_path.exists() else {}

    def path(self, dataset: str, key: str) -> Path:
        return self.root / dataset / f"{key}.parquet"

    def entry(self, dataset: str, key: str) -> dict | None:
        e = self.manifest.get(f"{dataset}/{key}")
        return e if e and self.path(dataset, key).exists() else None

    def save(self, dataset: str, key: str, df: pd.DataFrame, **meta):
        p = self.path(dataset, key)
        p.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(p, index=False)
        self.manifest[f"{dataset}/{key}"] = {"fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                             "rows": len(df), **meta}
        self.manifest_path.write_text(json.dumps(self.manifest, indent=2, sort_keys=True))

    def load(self, dataset: str, keys: list[str]) -> pd.DataFrame:
        frames = [pd.read_parquet(self.path(dataset, k)) for k in keys if self.path(dataset, k).exists()]
        missing = [k for k in keys if not self.path(dataset, k).exists()]
        if missing:
            raise FileNotFoundError(f"Cache missing for {dataset}: {', '.join(missing)} (run without --offline)")
        frames = [f for f in frames if not f.empty]
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def _month_bounds(y: int, m: int) -> tuple[date, date]:
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


class Fetcher:
    def __init__(self, cache: Cache, refresh_days: int = 7, force: bool = False):
        self.cache, self.refresh_days, self.force = cache, refresh_days, force
        self.http = HttpClient()
        self.stats = {"fetched": 0, "cached": 0}
        self._packages: dict[str, dict] = {}

    # ---- generic monthly / yearly orchestration -------------------------------------------
    def _monthly(self, dataset: str, window: Window, fn):
        today = date.today()
        for y, m in window.months():
            key = f"{y}-{m:02d}"
            e = self.cache.entry(dataset, key)
            if e and e.get("final") and not self.force:
                self.stats["cached"] += 1
                continue
            first, last = _month_bounds(y, m)
            log.info("Fetching %s %s", dataset, key)
            df = fn(first, min(last, today))
            final = today > last + timedelta(days=self.refresh_days)
            self.cache.save(dataset, key, df, final=final)
            self.stats["fetched"] += 1

    def _package(self, pkg: str) -> dict:
        if pkg not in self._packages:
            self._packages[pkg] = self.http.get_json(f"{NESO}/package_show", {"id": pkg})["result"]
        return self._packages[pkg]

    def _yearly(self, dataset: str, pkg: str, name_prefix: str, window: Window, fn):
        resources = {r["name"]: r for r in self._package(pkg)["resources"]}
        for y in window.years():
            res = resources.get(f"{name_prefix} {y}")
            if not res:
                log.warning("NESO resource '%s %s' not found; skipping", name_prefix, y)
                continue
            key = str(y)
            e = self.cache.entry(dataset, key)
            if e and e.get("last_modified") == res.get("last_modified") and not self.force:
                self.stats["cached"] += 1
                continue
            log.info("Fetching %s %s (resource %s)", dataset, key, res["id"])
            self.cache.save(dataset, key, fn(res["id"]), last_modified=res.get("last_modified"),
                            resource_id=res["id"])
            self.stats["fetched"] += 1

    # ---- NESO helpers ---------------------------------------------------------------------
    def _neso_sql(self, sql: str) -> pd.DataFrame:
        res = self.http.get_json(f"{NESO}/datastore_search_sql", {"sql": " ".join(sql.split())})
        if not res.get("success"):
            raise RuntimeError(f"NESO SQL failed: {res.get('error')}")
        return pd.DataFrame(res["result"]["records"])

    def _neso_all_rows(self, resource_id: str, fields: list[str], page: int = 32000) -> pd.DataFrame:
        # Schemas vary by year (e.g. FORECAST_ACTUAL_INDICATOR only exists from 2026), so request
        # only the wanted fields that this resource actually has.
        meta = self.http.get_json(f"{NESO}/datastore_search", {"resource_id": resource_id, "limit": 0})["result"]
        available = {f["id"] for f in meta["fields"]}
        fields = ["_id"] + [f for f in fields if f in available]  # _id required: portal counts on it
        frames, offset = [], 0
        while True:
            res = self.http.get_json(f"{NESO}/datastore_search", {
                "resource_id": resource_id, "limit": page, "offset": offset, "fields": ",".join(fields)})["result"]
            frames.append(pd.DataFrame(res["records"]))
            offset += page
            if offset >= res.get("total", 0) or not res["records"]:
                break
        return pd.concat(frames, ignore_index=True)

    # ---- datasets -------------------------------------------------------------------------
    def elexon_fuelhh(self, window: Window):
        def fn(first: date, last: date) -> pd.DataFrame:
            data = self.http.get_json(f"{ELEXON}/datasets/FUELHH/stream",
                                      {"settlementDateFrom": first.isoformat(), "settlementDateTo": last.isoformat()})
            df = pd.DataFrame(data)
            cols = ["settlementDate", "settlementPeriod", "startTime", "publishTime", "fuelType", "generation"]
            return df[cols] if not df.empty else pd.DataFrame(columns=cols)
        self._monthly("elexon_fuelhh", window, fn)

    def elexon_demand(self, window: Window):
        def fn(first: date, last: date) -> pd.DataFrame:
            frames, start = [], first
            while start <= last:  # API limit: 28 days per call
                end = min(start + timedelta(days=27), last)
                data = self.http.get_json(f"{ELEXON}/demand/outturn", {
                    "settlementDateFrom": start.isoformat(), "settlementDateTo": end.isoformat(), "format": "json"})
                frames.append(pd.DataFrame(data.get("data", [])))
                start = end + timedelta(days=1)
            df = pd.concat(frames, ignore_index=True)
            cols = ["settlementDate", "settlementPeriod", "initialDemandOutturn", "initialTransmissionSystemDemandOutturn"]
            return df[cols] if not df.empty else pd.DataFrame(columns=cols)
        self._monthly("elexon_demand", window, fn)

    def neso_genmix(self, window: Window):
        rid = next(r["id"] for r in self._package(NESO_GENMIX_PKG)["resources"] if r.get("datastore_active"))
        cols = ", ".join(f'"{c}"' for c in GENMIX_COLUMNS)

        def fn(first: date, last: date) -> pd.DataFrame:
            return self._neso_sql(f'''SELECT {cols} FROM "{rid}" WHERE "DATETIME" >= '{first}'
                                      AND "DATETIME" < '{last + timedelta(days=1)}' ''')
        self._monthly("neso_genmix", window, fn)

    def neso_demand(self, window: Window):
        self._yearly("neso_demand", NESO_DEMAND_PKG, "Historic Demand Data", window,
                     lambda rid: self._neso_all_rows(rid, DEMAND_COLUMNS))

    def neso_forecast(self, window: Window):
        # The archive holds every hourly forecast issue (~5M rows/yr). Keep one per settlement
        # period: the day-ahead issue made ~09:00-10:00 the day before (server-side filter).
        def fn(rid: str) -> pd.DataFrame:
            return self._neso_sql(f'''SELECT "SETTLEMENT_DATE", "SETTLEMENT_PERIOD", "EMBEDDED_WIND_FORECAST",
                "EMBEDDED_SOLAR_FORECAST", "Forecast_Datetime" FROM "{rid}"
                WHERE "Forecast_Datetime" >= "SETTLEMENT_DATE" - interval '15 hours'
                  AND "Forecast_Datetime" <  "SETTLEMENT_DATE" - interval '14 hours' ''')
        self._yearly("neso_forecast", NESO_FORECAST_PKG, "Embedded Solar and Wind Forecast Archive", window, fn)

    def fetch_all(self, window: Window):
        for step in (self.elexon_fuelhh, self.elexon_demand, self.neso_demand, self.neso_genmix, self.neso_forecast):
            step(window)
        log.info("Fetch complete: %d chunks fetched, %d served from cache, %d HTTP calls",
                 self.stats["fetched"], self.stats["cached"], self.http.calls)


def load_all(cache: Cache, window: Window) -> dict[str, pd.DataFrame]:
    months = [f"{y}-{m:02d}" for y, m in window.months()]
    years = [str(y) for y in window.years()]

    def years_available(ds):  # NESO may not have published the newest year yet
        return [y for y in years if cache.path(ds, y).exists()] or years
    return {
        "fuelhh": cache.load("elexon_fuelhh", months),
        "elexon_demand": cache.load("elexon_demand", months),
        "genmix": cache.load("neso_genmix", months),
        "neso_demand": cache.load("neso_demand", years_available("neso_demand")),
        "neso_forecast": cache.load("neso_forecast", years_available("neso_forecast")),
    }
