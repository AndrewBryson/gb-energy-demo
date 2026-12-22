"""Render the combined Elexon + NESO model as a single self-contained interactive HTML file."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
from jinja2 import Environment, FileSystemLoader, select_autoescape
from plotly.offline import get_plotlyjs
from plotly.subplots import make_subplots

from transform import FUEL_ORDER, Model, yearly_kpis

COLORS = {
    "Nuclear": "#8e44ad", "Biomass": "#6d8b3a", "Hydro": "#1f77b4", "Wind (transmission)": "#17becf",
    "Wind (embedded)": "#7fd8e6", "Solar (embedded)": "#f5c518", "Gas": "#e67e22", "Coal": "#4d4d4d",
    "Pumped storage": "#2c7fb8", "Other": "#bdbdbd", "Imports": "#d62728",
}
LAYOUT = dict(template="plotly_white", margin=dict(l=60, r=20, t=50, b=40), hovermode="x unified",
              legend=dict(orientation="h", y=-0.15), height=450, font=dict(family="Segoe UI, Arial", size=12))
RANGE_SELECTOR = dict(buttons=[dict(count=3, label="3m", step="month", stepmode="backward"),
                               dict(count=1, label="1y", step="year", stepmode="backward"),
                               dict(count=1, label="YTD", step="year", stepmode="todate"),
                               dict(step="all", label="All")],
                      x=1, xanchor="right", y=1.02, yanchor="bottom")
SLIDER_LAYOUT = dict(height=540, legend=dict(orientation="h", y=-0.32))
COAL_CLOSURE = "2024-09-30"  # Ratcliffe-on-Soar, GB's last coal plant, closed


def _html(fig: go.Figure) -> str:
    return fig.to_html(full_html=False, include_plotlyjs=False, config={"displaylogo": False, "responsive": True})


def fig_demand_supply(m: Model) -> go.Figure:
    d = m.daily.set_index("date")
    fig = go.Figure()
    for col, name, color in [("underlying_demand", "Underlying demand (NESO ND + embedded wind & solar)", "#1f3b73"),
                             ("supply", "Total supply (Elexon FUELHH + NESO embedded)", "#2ca02c"),
                             ("nd", "National demand – ND (NESO)", "#9ecae1")]:
        fig.add_scatter(x=d.index, y=d[col].round(1), name=name, line=dict(color=color, width=1), opacity=0.35,
                        legendgroup=col, showlegend=False, hovertemplate="%{y:.0f} GWh")
        fig.add_scatter(x=d.index, y=d[col].rolling(7, center=True).mean().round(1), name=name + " · 7-day avg",
                        line=dict(color=color, width=2.5), legendgroup=col, hovertemplate="%{y:.0f} GWh")
    fig.update_layout(**{**LAYOUT, **SLIDER_LAYOUT}, title="Daily electricity demand vs supply (GWh/day)", yaxis_title="GWh per day")
    fig.update_xaxes(rangeselector=RANGE_SELECTOR, rangeslider=dict(visible=True, thickness=0.06))
    return fig


def _complete(m: Model) -> pd.DataFrame:
    return m.monthly[m.monthly["complete"]]


def fig_peak(m: Model) -> go.Figure:
    mo = _complete(m)
    fig = go.Figure(go.Bar(x=mo["month"], y=mo["peak_nd_mw"] / 1000, marker_color="#1f3b73",
                           hovertemplate="%{x|%b %Y}: %{y:.1f} GW<extra></extra>"))
    fig.update_layout(**{**LAYOUT, "hovermode": "closest"}, title="Monthly peak national demand (GW)", yaxis_title="GW")
    return fig


def fig_mix(m: Model) -> go.Figure:
    mo = _complete(m)
    fig = go.Figure()
    for f in [f for f in FUEL_ORDER if f in mo.columns]:
        fig.add_scatter(x=mo["month"], y=mo[f].round(3), name=f, stackgroup="one", line=dict(width=0.5, color=COLORS[f]),
                        hovertemplate="%{y:.2f} TWh")
    fig.add_scatter(x=mo["month"], y=mo["underlying_demand"].round(3), name="Underlying demand",
                    line=dict(color="black", dash="dot", width=2), hovertemplate="%{y:.2f} TWh")
    fig.update_layout(**LAYOUT, title="Monthly generation mix incl. imports & embedded generation (TWh)", yaxis_title="TWh")
    return fig


def fig_mix_share(m: Model) -> go.Figure:
    mo = _complete(m)
    fuels = [f for f in FUEL_ORDER if f in mo.columns]
    share = mo[fuels].div(mo["supply"], axis=0) * 100
    fig = go.Figure()
    for f in fuels:
        fig.add_scatter(x=mo["month"], y=share[f].round(2), name=f, stackgroup="one", groupnorm="percent",
                        line=dict(width=0.5, color=COLORS[f]), hovertemplate="%{y:.1f}%")
    fig.add_scatter(x=mo["month"], y=mo["renewable_share"].round(2), name="Renewable share",
                    line=dict(color="black", width=3), hovertemplate="%{y:.1f}%")
    fig.add_vline(x=pd.Timestamp(COAL_CLOSURE).timestamp() * 1000, line_dash="dash", line_color="#4d4d4d")
    fig.add_annotation(x=COAL_CLOSURE, y=100, text="Last coal plant closes", showarrow=False, yshift=10)
    fig.update_layout(**LAYOUT, title="Share of supply by source (%) and renewable share", yaxis_title="% of supply",
                      yaxis_range=[0, 100])
    return fig


def fig_carbon(m: Model) -> go.Figure:
    d = m.daily.dropna(subset=["carbon_intensity"]).set_index("date")
    fig = make_subplots(specs=[[{"secondary_y": True}]])
    fig.add_scatter(x=d.index, y=d["carbon_intensity"].round(0), name="Carbon intensity (daily)",
                    line=dict(color="#7f7f7f", width=1), opacity=0.4, hovertemplate="%{y:.0f} gCO₂/kWh")
    fig.add_scatter(x=d.index, y=d["carbon_intensity"].rolling(30, center=True).mean().round(0),
                    name="Carbon intensity · 30-day avg", line=dict(color="#2d2d2d", width=2.5),
                    hovertemplate="%{y:.0f} gCO₂/kWh")
    fig.add_scatter(x=d.index, y=d["renewable_share"].rolling(30, center=True).mean().round(1),
                    name="Renewable share · 30-day avg", line=dict(color="#2ca02c", width=2.5),
                    hovertemplate="%{y:.1f}%", secondary_y=True)
    fig.update_layout(**LAYOUT, title="Grid carbon intensity vs renewable share")
    fig.update_yaxes(title_text="gCO₂/kWh", secondary_y=False)
    fig.update_yaxes(title_text="Renewable share %", secondary_y=True, showgrid=False, tickformat=".0f")
    fig.update_xaxes(rangeselector=RANGE_SELECTOR)
    return fig


def fig_carbon_scatter(m: Model) -> go.Figure:
    d = m.daily.dropna(subset=["carbon_intensity"])
    fig = go.Figure()
    for y, g in d.groupby(d["date"].dt.year):
        fig.add_scatter(x=g["gas_share_neso"].round(1), y=g["carbon_intensity"].round(0), mode="markers", name=str(y),
                        marker=dict(size=5, opacity=0.6), text=g["date"].dt.strftime("%d %b %Y"),
                        hovertemplate="%{text}<br>Gas %{x:.1f}% → %{y:.0f} gCO₂/kWh<extra></extra>")
    fig.update_layout(**{**LAYOUT, "hovermode": "closest"}, title="Daily carbon intensity vs gas share of generation",
                      xaxis_title="Gas share of generation (%)", yaxis_title="gCO₂/kWh")
    return fig


def fig_forecast_error(m: Model) -> go.Figure:
    fm = m.forecast_monthly
    fm = fm[fm["periods"] >= 0.9 * 48 * fm["month"].dt.days_in_month]  # skip partial months
    fig = go.Figure()
    fig.add_bar(x=fm["month"], y=fm["wind_nmae"].round(2), name="Embedded wind", marker_color=COLORS["Wind (embedded)"],
                hovertemplate="MAE %{y:.1f}% of capacity")
    fig.add_bar(x=fm["month"], y=fm["solar_nmae"].round(2), name="Embedded solar", marker_color=COLORS["Solar (embedded)"],
                hovertemplate="MAE %{y:.1f}% of capacity")
    fig.update_layout(**LAYOUT, barmode="group", title="Day-ahead forecast error: monthly MAE as % of installed capacity",
                      yaxis_title="MAE (% of capacity)")
    return fig


def fig_forecast_daily(m: Model) -> go.Figure:
    f = m.forecast.groupby("date")[["wind_fc", "emb_wind", "solar_fc", "emb_solar"]].mean()
    fig = go.Figure()
    for col, name, color, dash in [("emb_solar", "Solar actual", "#d4a000", None), ("solar_fc", "Solar day-ahead forecast", "#f5c518", "dot"),
                                   ("emb_wind", "Wind actual", "#0e8a99", None), ("wind_fc", "Wind day-ahead forecast", "#7fd8e6", "dot")]:
        fig.add_scatter(x=f.index, y=f[col].round(0), name=name, line=dict(color=color, dash=dash, width=1.8),
                        hovertemplate="%{y:.0f} MW")
    fig.update_layout(**{**LAYOUT, **SLIDER_LAYOUT}, yaxis_title="MW",
                      title="Embedded wind & solar: day-ahead forecast vs actual (daily mean MW), last 4 months shown")
    fig.update_xaxes(rangeselector=RANGE_SELECTOR, rangeslider=dict(visible=True, thickness=0.06),
                     range=[f.index.max() - pd.Timedelta(days=120), f.index.max()])
    return fig


def fig_recon(m: Model) -> go.Figure:
    r = m.recon_daily
    fig = make_subplots(rows=1, cols=2, column_widths=[0.7, 0.3],
                        subplot_titles=("Daily mean difference (Elexon INDO − NESO ND), %", "Distribution of daily % difference"))
    fig.add_scatter(x=r["date"], y=r["pct_diff"].round(2), name="Daily % difference", line=dict(color="#1f3b73", width=1),
                    hovertemplate="%{y:.2f}%", row=1, col=1)
    fig.add_hline(y=0, line_color="grey", row=1, col=1)
    fig.add_histogram(x=r["pct_diff"].round(2), nbinsx=60, marker_color="#1f3b73", name="Days", row=1, col=2)
    fig.update_layout(**{**LAYOUT, "hovermode": "closest"}, title="Data reconciliation: two sources, one truth?", showlegend=False)
    return fig


def _summary(m: Model) -> dict:
    k = yearly_kpis(m)
    r, fm = m.recon_daily, m.forecast_monthly
    mo = _complete(m)
    first_full, last_full = mo.iloc[:12], mo.iloc[-12:]
    return {
        "years": k.to_dict("records"),
        "recon_mean": r["pct_diff"].mean(), "recon_abs": r["pct_diff"].abs().mean(),
        "recon_mw": r["abs_diff"].mean(), "recon_days": len(r),
        "wind_nmae": (fm["wind_mae"] * fm["periods"]).sum() / (fm["wind_cap"] * fm["periods"]).sum() * 100,
        "solar_nmae": (fm["solar_mae"] * fm["periods"]).sum() / (fm["solar_cap"] * fm["periods"]).sum() * 100,
        "fc_periods": int(fm["periods"].sum()),
        "ren_first": first_full["renewable"].sum() / first_full["supply"].sum() * 100,
        "ren_last": last_full["renewable"].sum() / last_full["supply"].sum() * 100,
        "first_label": f"{first_full['month'].iloc[0]:%b %Y}–{first_full['month'].iloc[-1]:%b %Y}",
        "last_label": f"{last_full['month'].iloc[0]:%b %Y}–{last_full['month'].iloc[-1]:%b %Y}",
        "periods": len(m.hh),
    }


def build_html(m: Model, out: Path, cache_info: dict) -> Path:
    env = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"), autoescape=select_autoescape())
    html = env.get_template("report.html.j2").render(
        plotlyjs=get_plotlyjs(),
        generated=datetime.now(timezone.utc).strftime("%d %b %Y %H:%M UTC"),
        start=m.start, end=m.end, s=_summary(m), cache=cache_info,
        charts={name: _html(fn(m)) for name, fn in [
            ("demand_supply", fig_demand_supply), ("peak", fig_peak), ("mix", fig_mix), ("mix_share", fig_mix_share),
            ("carbon", fig_carbon), ("carbon_scatter", fig_carbon_scatter), ("forecast_daily", fig_forecast_daily),
            ("forecast_error", fig_forecast_error), ("recon", fig_recon)]},
    )
    out.write_text(html, encoding="utf-8")
    return out
