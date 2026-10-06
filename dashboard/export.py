"""Run a backtest and write the result to dashboard/public/data.json.

    .venv\\Scripts\\python dashboard\\export.py --years 6 --retune-every 126

The live service (python -m tradenexus serve) can run the same backtest from
the dashboard; this script is for a static copy. It uses the strategies
configured in the bot's saved state. Alpaca keys come from the environment or
the repo's .env file; without keys it falls back to synthetic data. Nothing
here places orders: it only downloads daily bars.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = Path(__file__).resolve().parent / "public" / "data.json"
sys.path.insert(0, str(ROOT))

from tradenexus.backtest import backtest_report, run_backtest  # noqa: E402
from tradenexus.cli import _load_bars  # noqa: E402
from tradenexus.config import Settings, load_dotenv  # noqa: E402
from tradenexus.data import synthetic_bars  # noqa: E402
from tradenexus.state import open_store  # noqa: E402
from tradenexus.strategies import load_plugins  # noqa: E402


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--years", type=float, default=6)
    p.add_argument("--retune-every", type=int, default=126)
    p.add_argument("--synthetic", action="store_true", help="use synthetic data instead of Alpaca")
    args = p.parse_args(argv)

    os.chdir(ROOT)
    load_dotenv(".env")
    for problem in load_plugins("custom_strategies"):
        print("Plugin problem:", problem)
    settings = Settings.from_env()
    specs = open_store(settings).load().strategy_specs()
    synthetic = args.synthetic or not settings.alpaca_key
    if synthetic:
        print("Using synthetic data (no Alpaca keys, or --synthetic).")
        bars = synthetic_bars(settings.universe, days=int(args.years * 252))
    else:
        print(f"Downloading {args.years:g} years of daily bars for {len(settings.universe)} symbols...")
        bars = _load_bars(settings, years=args.years)

    print(f"Running backtest with {sum(s.enabled for s in specs)} strategies...")
    result = run_backtest(bars, settings, retune_every=args.retune_every or None, specs=specs)
    data = backtest_report(result, settings, specs, source="synthetic" if synthetic else "alpaca",
                           years=args.years, retune_every=args.retune_every)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, indent=1), encoding="utf-8")
    m = data["metrics"]
    print(f"Wrote {OUT.relative_to(ROOT)}: bot {m['bot_total_return']:+.1%} vs SPY "
          f"{m['benchmark_total_return']:+.1%}, {len(result.tune_log)} parameter changes.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
