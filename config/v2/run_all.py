#!/usr/bin/env python3
"""
Run the ACR -> AMR migration scripts in order, each waiting for the previous one.

  1. acr_inventory.py      Azure calls          -> acr_inventory.xlsx
  2. amr_mapping.py        reads step 1 output  -> amr_mapping.xlsx
  3. amr_capacity_plan.py  reads step 2 output  -> amr_capacity_plan.xlsx
  4. amr_pricing.py        reads step 2 output  -> amr_pricing.xlsx

Stops at the first step that fails. Run `az login` first.

Usage
-----
    python run_all.py                       # all 4 steps
    python run_all.py --from 2              # skip the Azure inventory, reuse acr_inventory.xlsx
    python run_all.py --fast                # inventory without metrics / firewall lookups
    python run_all.py --prices-file azure_redis_prices.json   # pricing offline
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent

STEPS = [
    # (step, script, file it needs before running, file it produces)
    (1, "acr_inventory.py", None, "acr_inventory.xlsx"),
    (2, "amr_mapping.py", "acr_inventory.xlsx", "amr_mapping.xlsx"),
    (3, "amr_capacity_plan.py", "amr_mapping.xlsx", "amr_capacity_plan.xlsx"),
    (4, "amr_pricing.py", "amr_mapping.xlsx", "amr_pricing.xlsx"),
]


def is_locked(path: Path) -> bool:
    """True if Excel has the file open (Windows locks it)."""
    if not path.exists():
        return False
    try:
        with open(path, "a"):
            return False
    except PermissionError:
        return True


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="start", type=int, default=1, choices=[1, 2, 3, 4],
                    help="first step to run (default 1)")
    ap.add_argument("--to", dest="end", type=int, default=4, choices=[1, 2, 3, 4],
                    help="last step to run (default 4)")
    ap.add_argument("--fast", action="store_true",
                    help="pass --fast to acr_inventory.py (skip metrics and firewall)")
    ap.add_argument("--subscriptions", nargs="*",
                    help="pass to acr_inventory.py to limit subscriptions")
    ap.add_argument("--prices-file", help="pass to amr_pricing.py to price offline")
    args = ap.parse_args()

    steps = [s for s in STEPS if args.start <= s[0] <= args.end]

    # Pre-flight: scripts present, outputs not open in Excel
    missing = [s[1] for s in steps if not (HERE / s[1]).exists()]
    if not (HERE / "az_env.py").exists():              # shared AZ1.0/2.0/3.0 helper
        missing.append("az_env.py")
    if missing:
        sys.exit(f"Missing scripts in {HERE}: {', '.join(missing)}")
    locked = [s[3] for s in steps if is_locked(HERE / s[3])]
    if locked:
        sys.exit(f"Close these files in Excel first: {', '.join(locked)}")

    extra = {
        1: (["--fast"] if args.fast else [])
           + (["--subscriptions", *args.subscriptions] if args.subscriptions else []),
        4: ["--prices-file", args.prices_file] if args.prices_file else [],
    }

    overall = time.time()
    for step, script, needs, makes in steps:
        if needs and not (HERE / needs).exists():
            sys.exit(f"Step {step} needs {needs}, which doesn't exist. "
                     f"Run from an earlier step (--from {step - 1}).")

        cmd = [sys.executable, str(HERE / script), *extra.get(step, [])]
        print(f"\n=== Step {step}/4: {script} ===", flush=True)
        start = time.time()
        result = subprocess.run(cmd, cwd=HERE)          # waits until the script finishes
        took = time.time() - start

        if result.returncode != 0:
            sys.exit(f"\nStep {step} ({script}) failed after {took:.0f}s "
                     f"(exit code {result.returncode}). Stopped; later steps not run.\n"
                     f"Fix the error above, then resume with: python run_all.py --from {step}")
        print(f"--- Step {step} done in {took:.0f}s -> {makes}", flush=True)

    print(f"\nAll done in {time.time() - overall:.0f}s. Outputs in {HERE}:")
    for _, _, _, makes in steps:
        print(f"  {makes}")


if __name__ == "__main__":
    main()
