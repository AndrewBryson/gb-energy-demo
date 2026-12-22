# GB Electricity: Supply, Demand & Carbon (Elexon + NESO demo)

This demo combines public open data from **Elexon** and **NESO** into a single, self-contained, interactive HTML
report on the last 3 years of GB electricity supply, demand, generation mix, carbon intensity and embedded
wind and solar forecast accuracy.

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\.venv\Scripts\python run.py          # writes gb_energy_report.html
```

Open `gb_energy_report.html` in any browser. It works offline, because Plotly is embedded in the file, so you can
email it or put it on a file share.

## Why combine the two sources?

| | Elexon (BMRS / Insights Solution) | NESO Data Portal |
|---|---|---|
| Strength | Transmission-metered generation **by fuel type**, interconnector flows, settlement data | National demand, **embedded (distribution-connected) wind and solar**, carbon intensity, forecasts |
| Blind spot | Cannot see the ~20 GW+ of solar and small wind connected to local networks | No fuel-level breakdown at settlement-period resolution |

Joined on **settlement date + settlement period** (half-hourly), the two give a complete supply picture:

- **Total supply** = Elexon FUELHH (all fuels, interconnector imports, pumped-storage output) + NESO embedded wind + embedded solar
- **Underlying demand** = NESO national demand (ND) + embedded wind + embedded solar

## Report sections

1. **Overview**: per-year KPIs (demand, supply, renewable share, peak demand, carbon intensity).
2. **Demand vs supply**: daily trend with 7-day averages, zoom and range slider; monthly peak demand.
3. **Generation mix**: monthly stacked mix incl. embedded generation and imports; % share with renewable share and the Sept 2024 coal closure.
4. **Carbon intensity**: NESO carbon intensity vs renewable share; daily carbon intensity vs gas share scatter.
5. **Forecast vs actual**: NESO day-ahead embedded wind/solar forecasts vs outturn; monthly MAE as % of capacity.
6. **Reconciliation**: Elexon INDO vs NESO ND. The two demand figures agree to about 0.1%, which makes a good data-quality talking point.

## Data sources

| Source | Endpoint / dataset | Granularity | Notes |
|---|---|---|---|
| Elexon | `GET https://data.elexon.co.uk/bmrs/api/v1/datasets/FUELHH/stream` | half-hourly × fuel | `/stream` allows a month per call (the non-stream endpoint is limited to 7 days) |
| Elexon | `GET .../bmrs/api/v1/demand/outturn` (INDO/ITSDO) | half-hourly | max 28 days per call |
| NESO | `historic-demand-data` (one CKAN resource per year) | half-hourly | 2026 has a `FORECAST_ACTUAL_INDICATOR`; only actuals (`A`) are used |
| NESO | `historic-generation-mix` | half-hourly (UTC) | single large resource, queried per month with `datastore_search_sql` |
| NESO | `embedded-wind-and-solar-forecasts` | many forecasts per period (~5M rows/yr) | server-side SQL keeps one day-ahead forecast per period (issued ~09:00–10:00 the day before) |

No API keys are needed.

**Licences and attribution** (both shown in the report footer):
- Contains BMRS data © Elexon Limited copyright and database right, used under the [BMRS Data Licence](https://www.elexon.co.uk/bsc/data/balancing-mechanism-reporting-agent/copyright-licence-bmrs-data/).
- Supported by National Energy SO Open Data, used under the [NESO Open Data Licence](https://www.neso.energy/data-portal/neso-open-licence).

## How it works

```
run.py ─► fetch.py ─► data/raw/*.parquet (+ manifest.json) ─► transform.py ─► build_report.py ─► gb_energy_report.html
           (Elexon + NESO APIs, cached)                        (pandas)        (Plotly + Jinja2 templates/report.html.j2)
```

### Local cache (avoids repeated API calls)

| Dataset | Cache unit | When it is fetched again |
|---|---|---|
| Elexon FUELHH, Elexon demand outturn, NESO generation mix | one parquet file per **month** | Only until the month is "final", i.e. more than `--refresh-days` (default 7) days after month end. Final months are never fetched again. |
| NESO historic demand, NESO forecast archive | one parquet file per **year** (NESO publishes one resource per year) | Only when the resource's `last_modified` on the NESO portal changes. One cheap metadata call checks this. |

- The first run backfills 3 years: about 150 HTTP calls, roughly 2 minutes. Most of that is the NESO forecast archive SQL, about 30 s per year.
- Later runs typically make about 6 calls and finish in seconds.

| Option | Effect |
|---|---|
| `--offline` | Build from cache only (no network); handy in a demo with poor Wi-Fi |
| `--refresh-days N` | Rolling re-fetch window for late or revised data |
| `--force-refresh` | Rebuild the cache from scratch |
| `--years N` | History window (default 3) |
| `--out FILE` | Output file |

### Data handling notes

- **Clock changes:** spring days have 46 settlement periods and autumn days 50. Data is keyed on (settlement date, period), and daily energy sums whole settlement days, so no timestamp arithmetic is needed.
- **Energy:** each MW value is a half-hour average, so MWh = MW × 0.5.
- **Coverage:** only periods present in both Elexon generation and NESO actuals are included. NESO actuals lag real time by a few weeks, so the report ends at the latest NESO actual.
- **Dates:** sources mix ISO (`2024-01-31`) and NESO's older `31-Jan-23` format, and each is parsed with an explicit format.
- **Two NESO portal quirks:**
  - `datastore_search` with `fields=` fails unless `_id` is included.
  - The SQL endpoint returns numbers as text.

## AI layer (explainer only, not built in this phase)

An **AI Q&A layer** lets people ask questions about the data in plain English instead of reading charts. For example:

- *"What was the renewable share last winter compared with the winter before?"*
- *"On which days in 2025 did embedded solar exceed 10 GW, and what was the carbon intensity?"*
- *"Why is supply higher than demand?"* (answered from the methodology notes)
- *"Which month had the worst day-ahead wind forecast and by how much?"*

**How it would work:**

1. **Grounding data:** the curated half-hourly, daily and monthly tables that `transform.py` already produces. In the Fabric phase these become the Gold Lakehouse tables or a semantic model.
2. **Model:** an LLM (Azure OpenAI GPT-4-class model through Azure AI Foundry) that turns the question into a query (SQL/DAX/pandas), runs it against the curated tables, and explains the result. It answers from the data rather than from memory, which keeps answers accurate and auditable.
3. **Context:** a short system prompt plus the schema and glossary from this README (ND, TSD, embedded generation, settlement periods), so the model uses GB energy terms correctly.
4. **Guardrails:** read-only access, row limits, the generated query shown alongside each answer for transparency, and Azure AI Content Safety.

**Implementation options:**

| Option | Where | Effort | Notes |
|---|---|---|---|
| **Fabric Data Agent** | Microsoft Fabric | Low (configuration) | Point it at the Lakehouse or semantic model, add instructions and example queries; usable from Fabric and Copilot Studio / Teams |
| **Power BI Copilot** | Power BI report | Low | Q&A and narrative summaries over the semantic model |
| **Azure AI Foundry agent** | Azure | Medium (code) | Custom agent with a SQL/code-interpreter tool, embeddable in a web app; most flexible |

**Suggested approach:** build the Fabric version first (below), then add a **Fabric Data Agent** over the Gold tables.
This shows Elexon and NESO open data → governed lakehouse → natural-language insight, with almost no custom code.

## Roadmap: making it production-grade with Microsoft Fabric (next phase)

1. **Ingest:** move `fetch.py` into Fabric notebooks or pipelines that write raw JSON/parquet to a **Bronze** Lakehouse. Keep the same monthly/yearly incremental logic and schedule it daily.
2. **Silver:** typed, de-duplicated Delta tables, a reusable version of `transform.py`.
3. **Gold:** star schema (`fact_generation`, `fact_demand`, `fact_carbon`, `fact_forecast`, `dim_date`, `dim_settlement_period`, `dim_fuel`).
4. **Power BI:** Direct Lake semantic model and report replacing the HTML, with row-level security if needed.
5. **AI:** Fabric Data Agent / Copilot over Gold, as described above.
6. **Possible extensions:** Elexon system prices vs renewables, interconnector flows by country, and NESO balancing costs.

## Files

| File | Purpose |
|---|---|
| `run.py` | CLI entry point |
| `fetch.py` | API clients, retry/backoff, parquet cache and manifest |
| `transform.py` | Cleansing, fuel mapping, joins, aggregates, forecast error, reconciliation |
| `build_report.py` | Plotly figures and HTML rendering |
| `templates/report.html.j2` | Report layout and narrative text |

*Demonstration only; not an official statistic.*
