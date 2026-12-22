"""Build the GB electricity supply & demand report from Elexon + NESO open data.

Examples:
  python run.py                          # incremental fetch, then build gb_energy_report.html
  python run.py --offline                # rebuild from cache only (no API calls)
  python run.py --years 2 --out r.html   # different window / output
  python run.py --force-refresh          # ignore cache and re-download everything
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

from build_report import build_html
from fetch import Cache, Fetcher, default_window, load_all
from transform import build_model

HERE = Path(__file__).parent


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--years", type=int, default=3, help="history window in years (default 3)")
    p.add_argument("--out", type=Path, default=HERE / "gb_energy_report.html", help="output HTML file")
    p.add_argument("--cache-dir", type=Path, default=HERE / "data" / "raw", help="local cache directory")
    p.add_argument("--offline", action="store_true", help="build from cache only; make no API calls")
    p.add_argument("--refresh-days", type=int, default=7,
                   help="re-fetch monthly chunks until this many days after month end (default 7)")
    p.add_argument("--force-refresh", action="store_true", help="re-download everything, ignoring the cache")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args(argv)
    if a.offline and a.force_refresh:
        p.error("--offline and --force-refresh are mutually exclusive")

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        stream=sys.stdout)
    log = logging.getLogger("run")
    t0 = time.time()
    window = default_window(a.years)
    cache = Cache(a.cache_dir)
    log.info("Window %s to %s", window.start, window.end)

    if a.offline:
        info = {"mode": "offline (cache only)", "calls": 0, "fetched": 0, "cached": "all"}
    else:
        f = Fetcher(cache, refresh_days=a.refresh_days, force=a.force_refresh)
        f.fetch_all(window)
        info = {"mode": "incremental", "calls": f.http.calls, **f.stats}

    model = build_model(load_all(cache, window), window.start, window.end)
    out = build_html(model, a.out, info)
    log.info("Report written to %s (%.1f MB) in %.0fs", out.resolve(), out.stat().st_size / 1e6, time.time() - t0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
