#!/usr/bin/env python3
"""
AMR capacity plan: private endpoints, subnet space and SKUs to reserve.

Reads amr_mapping.xlsx (from amr_mapping.py) and writes amr_capacity_plan.xlsx:

  summary          totals per landing-zone subscription
  subnets          per subscription x region: PEs, IPs needed, recommended CIDR size
  pe_by_env        private endpoints per subscription x region x environment
  sku_reservation  AMR instances and GB per subscription x region x SKU
  instance_plan    one row per AMR instance to build (DR pairs = 2 rows)
  by_migration_unit one row per source cache to migrate; geo secondaries folded into
                   their primary (named in secondary_instance_name)

Each AMR instance gets one private endpoint in every landing-zone region
(LZ_REGIONS in amr_mapping.py). A geo-replicated DR pair is two instances,
one in the primary and one in the secondary region, so it needs 2 PEs per region.

Requirements:  pip install pandas openpyxl
Usage:         python amr_capacity_plan.py [--in amr_mapping.xlsx] [--out amr_capacity_plan.xlsx]
"""
from __future__ import annotations

import argparse
import math
import sys

import pandas as pd

# --------------------------------------------------------------------------- #
# Editable settings
# --------------------------------------------------------------------------- #
IPS_PER_PE = 1              # IPs one AMR private endpoint takes in its subnet (verify in sandbox)
SUBNET_GROWTH = 0.50        # headroom for new onboarding, re-creates, retries (50%)
AZURE_RESERVED_IPS = 5      # Azure reserves 5 IPs in every subnet
MIN_PREFIX = 28             # never recommend smaller than a /28


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def pe_regions(df: pd.DataFrame) -> list[str]:
    return [c.removeprefix("amr_pe_") for c in df.columns
            if c.startswith("amr_pe_") and c != "amr_pe_total"]


def prefix_for(ips_needed: int) -> int:
    """Smallest subnet (largest prefix) that fits the IPs plus Azure's reserved ones."""
    if ips_needed <= 0:
        return MIN_PREFIX
    bits = math.ceil(math.log2(ips_needed + AZURE_RESERVED_IPS))
    return min(32 - bits, MIN_PREFIX)


def instance_rows(df: pd.DataFrame) -> pd.DataFrame:
    """Explode the mapping into one row per AMR instance to build."""
    out = []
    for r in df[df["amr_instances"] > 0].to_dict("records"):
        base = {
            "source_cache": r.get("name"),
            "source_subscription": r.get("subscription"),
            "source_location": r.get("location"),
            "environment": r.get("environment"),
            "humana_application_id": r.get("humana_application_id"),
            "target_subscription": r["amr_target_subscription"],
            "sku": r["amr_suggested_sku"],
            "total_gb": r["amr_suggested_total_gb"],
            "deployment_topology": r["amr_deployment_topology"],
            "high_availability": r["amr_high_availability"],
            "clustering_policy": r["amr_clustering_policy"],
            "eviction_policy": r["amr_eviction_policy"],
            "persistence": r["amr_persistence"],
            "auth": r["amr_auth"],
        }
        if r["amr_instances"] >= 2:   # DR pair: primary + secondary region
            out.append({**base, "instance_role": "dr primary",
                        "region": r["amr_primary_location"],
                        "paired_region": r["amr_secondary_location"]})
            out.append({**base, "instance_role": "dr secondary",
                        "region": r["amr_secondary_location"],
                        "paired_region": r["amr_primary_location"]})
        else:
            out.append({**base, "instance_role": "standalone",
                        "region": r["amr_primary_location"], "paired_region": None})
    inst = pd.DataFrame(out)
    if not inst.empty:
        inst = inst.sort_values(["target_subscription", "region", "environment", "source_cache"],
                                na_position="last").reset_index(drop=True)
    return inst


# --------------------------------------------------------------------------- #
# Tables
# --------------------------------------------------------------------------- #
def subnet_table(df: pd.DataFrame, regions: list[str], inst: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for sub in sorted(df["amr_target_subscription"].dropna().unique()):
        d = df[df["amr_target_subscription"] == sub]
        for reg in regions:
            pes = int(d[f"amr_pe_{reg}"].sum())
            hosted = int(((inst["target_subscription"] == sub) & (inst["region"] == reg)).sum()) \
                if not inst.empty else 0
            ips = pes * IPS_PER_PE
            planned = math.ceil(ips * (1 + SUBNET_GROWTH))
            prefix = prefix_for(planned)
            rows.append({
                "target_subscription": sub,
                "region": reg,
                "amr_instances_hosted_here": hosted,
                "private_endpoints": pes,
                "ips_needed": ips,
                f"ips_with_{int(SUBNET_GROWTH * 100)}pct_growth": planned,
                "azure_reserved_ips": AZURE_RESERVED_IPS,
                "recommended_subnet": f"/{prefix}",
                "usable_ips_in_subnet": 2 ** (32 - prefix) - AZURE_RESERVED_IPS,
            })
    return pd.DataFrame(rows)


def pe_by_env(df: pd.DataFrame, regions: list[str]) -> pd.DataFrame:
    d = df.copy()
    d["environment"] = d["environment"].fillna("(missing)") if "environment" in d \
        else "(missing)"
    t = d.groupby(["amr_target_subscription", "environment"])[
        [f"amr_pe_{r}" for r in regions] + ["amr_pe_total", "amr_instances"]].sum()
    return t.reset_index().rename(columns={"amr_target_subscription": "target_subscription"})


def sku_table(inst: pd.DataFrame) -> pd.DataFrame:
    if inst.empty:
        return pd.DataFrame()
    t = (inst.groupby(["target_subscription", "region", "sku"], dropna=False)
         .agg(instances=("sku", "size"), total_gb=("total_gb", "sum"),
              dr_instances=("instance_role", lambda s: int(s.str.startswith("dr").sum())))
         .reset_index())
    # natural SKU order within each tier (B5 before B10)
    t["_n"] = t["sku"].astype(str).str.extract(r"(\d+)$")[0].astype(float)
    return t.sort_values(["target_subscription", "region", "sku"], key=lambda s: s if s.name != "sku"
                         else t["sku"].astype(str).str.split("_").str[0] + t["_n"]
                         .fillna(0).map("{:06.0f}".format)).drop(columns="_n")


def migration_units(df: pd.DataFrame, regions: list[str]) -> pd.DataFrame:
    """One row per migration unit (geo secondaries folded into their primary)."""
    d = df[df["amr_instances"] > 0].copy()
    geo = d["amr_geo_pair_role"].astype(str).str.startswith("geo primary")
    d["secondary_instance_name"] = d["geo_partner_name"].where(geo) \
        if "geo_partner_name" in d else None
    cols = ["name", "secondary_instance_name", "environment", "humana_application_id",
            "amr_target_subscription", "amr_deployment_topology", "amr_suggested_sku",
            "amr_suggested_vcpus", "amr_instances", "amr_primary_location",
            "amr_secondary_location", *[f"amr_pe_{r}" for r in regions], "amr_pe_total"]
    out = d[[c for c in cols if c in d.columns]].rename(columns={"name": "source_cache"})
    return out.sort_values(["amr_target_subscription", "amr_primary_location", "source_cache"],
                           na_position="last").reset_index(drop=True)


def summary_table(df, inst, subnets) -> pd.DataFrame:
    rows = []
    for sub in sorted(df["amr_target_subscription"].dropna().unique()):
        d = df[df["amr_target_subscription"] == sub]
        i = inst[inst["target_subscription"] == sub] if not inst.empty else inst
        s = subnets[subnets["target_subscription"] == sub]
        rows.append({
            "target_subscription": sub,
            "source_acr_caches": len(d),
            "covered_geo_secondaries": int((d["amr_instances"] == 0).sum()),
            "amr_instances": len(i),
            "dr_pairs": int((d["amr_instances"] >= 2).sum()),
            "private_endpoints": int(d["amr_pe_total"].sum()),
            "amr_total_gb": round(float(i["total_gb"].sum()), 1) if len(i) else 0,
            "subnets": ", ".join(f"{r.region} {r.recommended_subnet}" for r in s.itertuples()),
        })
    tot = pd.DataFrame(rows)
    if not tot.empty:
        total = tot.drop(columns=["target_subscription", "subnets"]).sum(numeric_only=True)
        tot.loc[len(tot)] = {"target_subscription": "total", **total.to_dict(), "subnets": ""}
    return tot


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
def write(sheets: dict[str, pd.DataFrame], path: str) -> None:
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1F4E78")
    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        for name, df in sheets.items():
            if df.empty:
                df = pd.DataFrame({"note": ["nothing to plan"]})
            df.to_excel(xw, sheet_name=name, index=False)
            ws = xw.sheets[name]
            ws.freeze_panes = "B2"
            ws.auto_filter.ref = ws.dimensions
            for i, col in enumerate(df.columns, 1):
                c = ws.cell(row=1, column=i)
                c.font, c.fill = header_font, header_fill
                width = max([len(str(col))] + [len(str(v)) for v in df[col].head(500)])
                ws.column_dimensions[get_column_letter(i)].width = min(max(width + 2, 10), 45)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--in", dest="inp", default="amr_mapping.xlsx")
    ap.add_argument("--out", default="amr_capacity_plan.xlsx")
    args = ap.parse_args()

    df = (pd.read_excel(args.inp, sheet_name="amr_mapping")
          if args.inp.lower().endswith((".xlsx", ".xlsm")) else pd.read_csv(args.inp))
    if "amr_target_subscription" not in df.columns:
        sys.exit("Input has no landing-zone columns: rerun the latest amr_mapping.py first.")

    regions = pe_regions(df)
    inst = instance_rows(df)
    subnets = subnet_table(df, regions, inst)
    sheets = {
        "summary": summary_table(df, inst, subnets),
        "subnets": subnets,
        "pe_by_env": pe_by_env(df, regions),
        "sku_reservation": sku_table(inst),
        "instance_plan": inst,
        "by_migration_unit": migration_units(df, regions),
    }
    write(sheets, args.out)
    print(f"{len(inst)} AMR instances, {int(df['amr_pe_total'].sum())} private endpoints "
          f"-> {args.out}")


if __name__ == "__main__":
    main()
