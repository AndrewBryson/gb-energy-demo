"""Clean, combine and aggregate Elexon + NESO data for the report.

All source data is half-hourly, keyed by settlement date + settlement period (SP).
Clock-change days have 46 or 50 SPs; keying on (date, SP) and summing energy per
day handles them correctly without timestamp arithmetic.
MW values are half-hour averages, so energy (MWh) = MW x 0.5.
"""
from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

KEY = ["date", "sp"]

# Elexon FUELHH fuel types -> report fuel groups. Interconnectors (INT*) map to Imports.
FUEL_GROUPS = {
    "CCGT": "Gas", "OCGT": "Gas", "COAL": "Coal", "NUCLEAR": "Nuclear", "WIND": "Wind (transmission)",
    "BIOMASS": "Biomass", "NPSHYD": "Hydro", "PS": "Pumped storage", "OIL": "Other", "OTHER": "Other",
}
EMBEDDED = {"emb_wind": "Wind (embedded)", "emb_solar": "Solar (embedded)"}
RENEWABLE = ["Wind (transmission)", "Wind (embedded)", "Solar (embedded)", "Hydro", "Biomass"]
FUEL_ORDER = ["Nuclear", "Biomass", "Hydro", "Wind (transmission)", "Wind (embedded)", "Solar (embedded)",
              "Gas", "Coal", "Pumped storage", "Other", "Imports"]


def _to_date(s: pd.Series) -> pd.Series:
    # Sources mix ISO ("2024-01-31", "2024-01-31T00:00:00") and NESO's older "31-Jan-23" style.
    s = s.astype(str)
    iso = s.str.match(r"^\d{4}-\d{2}-\d{2}")
    out = pd.Series(pd.NaT, index=s.index, dtype="datetime64[ns]")
    out[iso] = pd.to_datetime(s[iso].str[:10], format="%Y-%m-%d")
    out[~iso] = pd.to_datetime(s[~iso], format="%d-%b-%y")
    return out


@dataclass
class Model:
    hh: pd.DataFrame          # half-hourly combined, MW
    daily: pd.DataFrame       # daily energy (GWh) + KPIs
    monthly: pd.DataFrame     # monthly energy (TWh) + KPIs
    forecast: pd.DataFrame    # half-hourly forecast vs actual
    forecast_monthly: pd.DataFrame
    recon_daily: pd.DataFrame
    start: pd.Timestamp
    end: pd.Timestamp


def _fuelhh(df: pd.DataFrame) -> pd.DataFrame:
    df = df.assign(date=_to_date(df["settlementDate"]), sp=df["settlementPeriod"].astype(int))
    # Keep the latest publication per period/fuel in case of re-publication.
    df = df.sort_values("publishTime").drop_duplicates(KEY + ["fuelType"], keep="last")
    df["group"] = df["fuelType"].map(
        lambda ft: FUEL_GROUPS.get(ft) or ("Imports" if ft.startswith("INT") else "Other"))
    return df.pivot_table(index=KEY, columns="group", values="generation", aggfunc="sum").reset_index()


def _neso_demand(df: pd.DataFrame) -> pd.DataFrame:
    df = df[df.get("FORECAST_ACTUAL_INDICATOR", pd.Series("A", index=df.index)).fillna("A") == "A"].copy()
    df = df.assign(date=_to_date(df["SETTLEMENT_DATE"]), sp=df["SETTLEMENT_PERIOD"].astype(int))
    out = df.rename(columns={"ND": "nd", "TSD": "tsd", "EMBEDDED_WIND_GENERATION": "emb_wind",
                             "EMBEDDED_SOLAR_GENERATION": "emb_solar", "EMBEDDED_WIND_CAPACITY": "emb_wind_cap",
                             "EMBEDDED_SOLAR_CAPACITY": "emb_solar_cap", "PUMP_STORAGE_PUMPING": "pumping"})
    cols = KEY + ["nd", "tsd", "emb_wind", "emb_solar", "emb_wind_cap", "emb_solar_cap", "pumping"]
    return out[cols].drop_duplicates(KEY, keep="last")


def build_model(raw: dict[str, pd.DataFrame], start, end) -> Model:
    start, end = pd.Timestamp(start), pd.Timestamp(end)

    gen = _fuelhh(raw["fuelhh"])
    dem = _neso_demand(raw["neso_demand"])
    ex = raw["elexon_demand"].assign(date=lambda d: _to_date(d["settlementDate"]),
                                     sp=lambda d: d["settlementPeriod"].astype(int))
    ex = ex.rename(columns={"initialDemandOutturn": "indo"})[KEY + ["indo"]].drop_duplicates(KEY, keep="last")

    # Inner join: only periods where both Elexon generation and NESO actuals exist.
    hh = gen.merge(dem, on=KEY, how="inner").merge(ex, on=KEY, how="left")
    hh = hh[(hh["date"] >= start) & (hh["date"] <= end)].sort_values(KEY).reset_index(drop=True)
    for col, name in EMBEDDED.items():
        hh[name] = hh[col]
    fuels = [f for f in FUEL_ORDER if f in hh.columns]
    hh[fuels] = hh[fuels].fillna(0)
    hh["supply"] = hh[fuels].sum(axis=1)
    hh["underlying_demand"] = hh["nd"] + hh["emb_wind"] + hh["emb_solar"]
    hh["renewable"] = hh[[f for f in RENEWABLE if f in hh.columns]].sum(axis=1)

    # ---- daily ----
    energy_cols = fuels + ["supply", "underlying_demand", "nd", "tsd", "renewable"]
    daily = (hh.groupby("date")[energy_cols].sum() * 0.5 / 1000)  # MWh -> GWh
    daily["peak_nd_mw"] = hh.groupby("date")["nd"].max()
    daily["periods"] = hh.groupby("date").size()
    daily["renewable_share"] = daily["renewable"] / daily["supply"] * 100

    gm = raw["genmix"].copy()
    num = [c for c in gm.columns if c != "DATETIME"]
    gm[num] = gm[num].apply(pd.to_numeric, errors="coerce")  # NESO SQL endpoint returns text
    gm["ts"] = pd.to_datetime(gm["DATETIME"])
    gm["date"] = gm["ts"].dt.normalize()
    gm = gm[(gm["date"] >= start) & (gm["date"] <= end)]
    gm["ci_x_gen"] = gm["CARBON_INTENSITY"] * gm["GENERATION"]
    g = gm.groupby("date")[["ci_x_gen", "GENERATION", "GAS", "COAL"]].sum()
    daily["carbon_intensity"] = g["ci_x_gen"] / g["GENERATION"]
    daily["gas_share_neso"] = g["GAS"] / g["GENERATION"] * 100
    daily = daily.reset_index()

    # ---- monthly ----
    hh["month"] = hh["date"].dt.to_period("M").dt.to_timestamp()
    monthly = hh.groupby("month")[energy_cols].sum() * 0.5 / 1e6  # MWh -> TWh
    monthly["peak_nd_mw"] = hh.groupby("month")["nd"].max()
    monthly["days"] = hh.groupby("month")["date"].nunique()
    monthly["complete"] = monthly["days"] == monthly.index.days_in_month
    monthly["renewable_share"] = monthly["renewable"] / monthly["supply"] * 100
    gm["month"] = gm["date"].dt.to_period("M").dt.to_timestamp()
    gmm = gm.groupby("month")[["ci_x_gen", "GENERATION", "GAS"]].sum()
    monthly["carbon_intensity"] = gmm["ci_x_gen"] / gmm["GENERATION"]
    monthly["gas_share_neso"] = gmm["GAS"] / gmm["GENERATION"] * 100
    monthly = monthly.reset_index()

    # ---- forecast vs actual (embedded wind & solar, day-ahead) ----
    fc = raw["neso_forecast"].copy()
    fc = fc.assign(date=_to_date(fc["SETTLEMENT_DATE"]), sp=fc["SETTLEMENT_PERIOD"].astype(int))
    fc = fc.rename(columns={"EMBEDDED_WIND_FORECAST": "wind_fc", "EMBEDDED_SOLAR_FORECAST": "solar_fc"})
    fc = fc[KEY + ["wind_fc", "solar_fc"]].drop_duplicates(KEY, keep="last")
    forecast = fc.merge(dem[KEY + ["emb_wind", "emb_solar", "emb_wind_cap", "emb_solar_cap"]], on=KEY)
    forecast = forecast[(forecast["date"] >= start) & (forecast["date"] <= end)].sort_values(KEY)
    for k in ("wind", "solar"):
        forecast[f"{k}_err"] = forecast[f"{k}_fc"] - forecast[f"emb_{k}"]
    forecast["month"] = forecast["date"].dt.to_period("M").dt.to_timestamp()
    fm = forecast.groupby("month").agg(
        wind_mae=("wind_err", lambda s: s.abs().mean()), wind_bias=("wind_err", "mean"),
        solar_mae=("solar_err", lambda s: s.abs().mean()), solar_bias=("solar_err", "mean"),
        wind_cap=("emb_wind_cap", "mean"), solar_cap=("emb_solar_cap", "mean"), periods=("sp", "size"))
    fm["wind_nmae"] = fm["wind_mae"] / fm["wind_cap"] * 100
    fm["solar_nmae"] = fm["solar_mae"] / fm["solar_cap"] * 100
    forecast_monthly = fm.reset_index()

    # ---- reconciliation: Elexon initial demand outturn (INDO) vs NESO national demand (ND) ----
    rc = hh.dropna(subset=["indo"]).assign(diff=lambda d: d["indo"] - d["nd"])
    recon_daily = rc.groupby("date").agg(indo=("indo", "mean"), nd=("nd", "mean"), diff=("diff", "mean"),
                                         abs_diff=("diff", lambda s: s.abs().mean())).reset_index()
    recon_daily["pct_diff"] = recon_daily["diff"] / recon_daily["nd"] * 100

    return Model(hh, daily, monthly, forecast, forecast_monthly, recon_daily, hh["date"].min(), hh["date"].max())


def yearly_kpis(m: Model) -> pd.DataFrame:
    """Per calendar year KPIs (latest year may be partial)."""
    hh = m.hh.assign(year=m.hh["date"].dt.year)
    y = hh.groupby("year").agg(
        demand_twh=("underlying_demand", lambda s: s.sum() * 0.5 / 1e6),
        supply_twh=("supply", lambda s: s.sum() * 0.5 / 1e6),
        renewable_twh=("renewable", lambda s: s.sum() * 0.5 / 1e6),
        peak_nd_mw=("nd", "max"), days=("date", "nunique"))
    y["renewable_share"] = y["renewable_twh"] / y["supply_twh"] * 100
    d = m.daily.assign(year=m.daily["date"].dt.year)
    gw = d.dropna(subset=["carbon_intensity"])
    y["carbon_intensity"] = (gw["carbon_intensity"] * gw["supply"]).groupby(gw["year"]).sum() / gw.groupby("year")["supply"].sum()
    return y.reset_index()
