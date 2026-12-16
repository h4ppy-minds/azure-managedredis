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

Network sheets (need the network columns from the latest acr_inventory.py / amr_mapping.py):
  instances_by_cache_type     AMR instances by the source cache's AZ type, region, env
  instances_by_consumer_type  AMR instances by consumer AZ type (AZ1.0 / AZ2.0 / AZ3.0)
  pe_subnet_capacity          PE-2 per 3.0 shared PE subnet, PE-1 per 1.0 spoke subnet,
                              vs free IPs from acr_inventory.xlsx (sheet "subnets")
  network_summary             instances, PE-1 / PE-2 counts, subnets at risk,
                              AZ2.0-only caches still needing a 1.0 host spoke

Requirements:  pip install pandas openpyxl
Usage:         python amr_capacity_plan.py [--in amr_mapping.xlsx] [--out amr_capacity_plan.xlsx]
"""
from __future__ import annotations

import argparse
import math
import sys

import pandas as pd

from az_env import split_list, split_types   # shared AZ helpers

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
# Network tables (dual-PE design)
# --------------------------------------------------------------------------- #
def has_network(df: pd.DataFrame) -> bool:
    return {"PE1_Required", "PE2_Subnets", "Consumer_Env_Types"} <= set(df.columns)


def _str(v) -> str:
    return "" if v is None or (isinstance(v, float) and pd.isna(v)) else str(v).strip()


def network_instances(df: pd.DataFrame) -> pd.DataFrame:
    """One row per AMR instance with its cache AZ type and consumer AZ types."""
    out = []
    for r in df[df["amr_instances"] > 0].to_dict("records"):
        regions = [_str(r.get("amr_primary_location"))]
        if r["amr_instances"] >= 2:
            regions.append(_str(r.get("amr_secondary_location")))
        for g in filter(None, regions):
            out.append({"target_subscription": r.get("amr_target_subscription"),
                        "region": g,
                        "environment": _str(r.get("environment")) or "(missing)",
                        "source_cache": r.get("name"),
                        "cache_type": _str(r.get("Azure_Subscription_Type")) or "UNKNOWN",
                        "consumer_types": sorted(split_types(r.get("Consumer_Env_Types")))
                        or ["NONE (public)"]})
    return pd.DataFrame(out)


def by_type(ni: pd.DataFrame, consumer: bool) -> pd.DataFrame:
    if ni.empty:
        return pd.DataFrame()
    d = ni.explode("consumer_types").reset_index(drop=True) if consumer else ni
    col = "consumer_types" if consumer else "cache_type"
    t = pd.crosstab([d["target_subscription"], d["region"], d["environment"]], d[col])
    # instances: each counted once, even when it has several consumer types
    t["amr_instances"] = ni.groupby(["target_subscription", "region", "environment"]).size()
    t.columns.name = None
    t = t.reset_index()
    total = t.drop(columns=["target_subscription", "region", "environment"]).sum()
    t.loc[len(t)] = {"target_subscription": "total", "region": "", "environment": "",
                     **total.to_dict()}
    return t


def load_inventory_subnets(path: str | None) -> pd.DataFrame | None:
    if not path:
        return None
    try:
        return pd.read_excel(path, sheet_name="subnets")
    except Exception as e:                                   # noqa: BLE001
        print(f"  note: no subnet data from {path} ({e}); free IPs will show as unknown")
        return None


def pe_subnet_capacity(df: pd.DataFrame, inv_subnets: pd.DataFrame | None) -> pd.DataFrame:
    """PE IPs needed per target subnet, compared with free IPs in the inventory."""
    need: dict[tuple, dict] = {}

    def add(pe_type, key, label, region, sid, cache):
        k = (pe_type, key)
        e = need.setdefault(k, {"pe_type": pe_type, "target_subnet": label, "region": region,
                                "subnet_id": sid or None, "private_endpoints": 0, "caches": set()})
        e["private_endpoints"] += 1
        e["caches"].add(_str(cache))

    for r in df[df["amr_instances"] > 0].to_dict("records"):
        inst = int(r["amr_instances"])
        # PE-2: one per instance in every 3.0 shared PE subnet listed
        for name in split_list(r.get("PE2_Subnets")):
            if name:
                reg = name.split("az3-private-endpoint-")[-1].rsplit("-", 2)[0]
                for _ in range(inst):
                    add("PE-2", name.lower(), name, reg, None, r.get("name"))
        # PE-1: one per regional instance, in the listed 1.0 subnet (or a TBD bucket)
        if _str(r.get("PE1_Required")) == "Yes":
            regs = split_list(r.get("PE1_Regions"))
            ids = split_list(r.get("PE1_Target_Subnet_Ids"))
            targets = [t.strip() for t in _str(r.get("PE1_Targets")).split("; ")]
            for i, g in enumerate(regs):
                sid = ids[i].lower() if i < len(ids) else ""
                text = targets[i].split(": ", 1)[-1] if i < len(targets) else ""
                if sid:
                    add("PE-1", sid, text, g, sid, r.get("name"))
                else:
                    bucket = text.split(" (")[0] if text.startswith("TBD") else "TBD"
                    add("PE-1", f"tbd|{g}|{bucket}", bucket, g, None, r.get("name"))

    by_id, by_name = {}, {}
    if inv_subnets is not None and not inv_subnets.empty:
        for s in inv_subnets.to_dict("records"):
            by_id[_str(s.get("subnet_id")).lower()] = s
            by_name.setdefault(_str(s.get("subnet")).lower(), []).append(s)

    rows = []
    for (pe_type, key), e in sorted(need.items(), key=lambda kv: (kv[0][0], kv[1]["region"],
                                                                     kv[1]["target_subnet"])):
        ips = e["private_endpoints"] * IPS_PER_PE
        if key.startswith("tbd|"):
            found, status = None, f"TBD – no target subnet yet – need {ips}"
        else:
            found = by_id.get(key) if pe_type == "PE-1" else None
            if found is None and pe_type == "PE-2":
                matches = by_name.get(key, [])
                found = matches[0] if matches else None
            free = found.get("free_ips") if found is not None else None
            if found is None or free is None or pd.isna(free):
                status = f"Not found in inventory – need {ips}"
            elif ips <= free:
                status = f"OK – need {ips}, free {int(free)}"
            else:
                status = f"Insufficient – need {ips}, free {int(free)}"
        rows.append({
            "pe_type": pe_type,
            "target_subnet": e["target_subnet"],
            "region": e["region"],
            "subnet_id": e["subnet_id"] or (found.get("subnet_id") if found is not None else None),
            "subscription": found.get("subscription") if found is not None else None,
            "Azure_Subscription_Type": (found.get("Azure_Subscription_Type")
                                        if found is not None else None),
            "prefix": found.get("prefix") if found is not None else None,
            "private_endpoints": e["private_endpoints"],
            "ips_needed": ips,
            "free_ips": found.get("free_ips") if found is not None else None,
            "status": status,
            "caches": len(e["caches"]),
            "cache_names": ";".join(sorted(e["caches"])),
        })
    return pd.DataFrame(rows)


def network_summary(df: pd.DataFrame, cap: pd.DataFrame) -> list[tuple[str, pd.DataFrame]]:
    live = df[df["amr_instances"] > 0]
    st = cap["status"].astype(str) if not cap.empty else pd.Series(dtype=str)
    totals = pd.DataFrame({
        "metric": ["amr instances", "pe-2 private endpoints (3.0 shared pe subnets)",
                   "pe-1 private endpoints (1.0 spoke subnets)",
                   "pe-1 still without a target subnet (tbd)",
                   "caches needing pe-1 review (public / unreadable pe subscription)",
                   "target subnets checked", "subnets at risk (insufficient)",
                   "subnets not found in inventory",
                   "az2.0-only caches needing a 1.0 host spoke"],
        "value": [int(live["amr_instances"].sum()),
                  int(live["PE2_Count"].fillna(0).sum()),
                  int(live["PE1_Count"].fillna(0).sum()),
                  int(cap.loc[st.str.startswith("TBD"), "private_endpoints"].sum())
                  if not cap.empty else 0,
                  int((live["PE1_Required"] == "Review").sum()),
                  int((~st.str.startswith("TBD")).sum()),
                  int(st.str.startswith("Insufficient").sum()),
                  int(st.str.startswith("Not found").sum()),
                  int(live["PE1_Targets"].astype(str).str.contains("needs 1.0 host spoke").sum())],
    })
    blocks = [("Network totals", totals)]
    by_sub = (live.groupby("amr_target_subscription")
              .agg(amr_instances=("amr_instances", "sum"),
                   pe2=("PE2_Count", "sum"), pe1=("PE1_Count", "sum"))
              .reset_index())
    blocks.append(("By target subscription", by_sub))
    if not cap.empty:
        risk = cap[st.str.startswith(("Insufficient", "Not found"))]
        blocks.append(("Subnets at risk", risk[["pe_type", "target_subnet", "region",
                                                "subscription", "ips_needed", "free_ips",
                                                "status", "caches"]]
                       if not risk.empty else pd.DataFrame({"note": ["none"]})))
    az2 = live[live["PE1_Targets"].astype(str).str.contains("needs 1.0 host spoke")]
    cols = [c for c in ["name", "environment", "humana_application_id", "amr_target_subscription",
                        "amr_primary_location", "amr_secondary_location", "PE_Subscriptions",
                        "PE_VNets"] if c in az2.columns]
    blocks.append(("AZ2.0-only caches still needing a 1.0 host spoke",
                   az2[cols] if not az2.empty else pd.DataFrame({"note": ["none"]})))
    return blocks


def write_blocks(path: str, sheet: str, blocks: list[tuple[str, pd.DataFrame]]) -> None:
    """Add a sheet of stacked titled tables to an existing workbook."""
    from openpyxl.styles import Font, PatternFill
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1F4E78")
    with pd.ExcelWriter(path, engine="openpyxl", mode="a", if_sheet_exists="overlay") as xw:
        pd.DataFrame().to_excel(xw, sheet_name=sheet)
        ws = xw.sheets[sheet]
        row = 0
        for title, block in blocks:
            ws.cell(row=row + 1, column=1, value=title).font = Font(bold=True, size=12)
            block.to_excel(xw, sheet_name=sheet, startrow=row + 1, index=False)
            for c in range(1, len(block.columns) + 1):
                cell = ws.cell(row=row + 2, column=c)
                cell.font, cell.fill = header_font, header_fill
            row += len(block) + 4
        ws.column_dimensions["A"].width = 58
        for col in "BCDEFGHI":
            ws.column_dimensions[col].width = 22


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
    ap.add_argument("--inventory", default="acr_inventory.xlsx",
                    help="inventory workbook with the 'subnets' sheet (free IPs)")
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
    net_blocks = None
    if has_network(df):
        ni = network_instances(df)
        cap = pe_subnet_capacity(df, load_inventory_subnets(args.inventory))
        sheets["instances_by_cache_type"] = by_type(ni, consumer=False)
        sheets["instances_by_consumer_type"] = by_type(ni, consumer=True)
        sheets["pe_subnet_capacity"] = cap
        net_blocks = network_summary(df, cap)
    else:
        print("  note: mapping has no network columns; rerun the latest acr_inventory.py and "
              "amr_mapping.py for the PE-1 / PE-2 capacity sheets")
    write(sheets, args.out)
    if net_blocks:
        write_blocks(args.out, "network_summary", net_blocks)
        st = cap["status"].astype(str) if not cap.empty else pd.Series(dtype=str)
        print(f"  PE-1 / PE-2: {int(st.str.startswith('Insufficient').sum())} subnets short "
              f"of IPs, {int(st.str.startswith('Not found').sum())} not found, "
              f"{int(st.str.startswith('TBD').sum())} TBD targets")
    print(f"{len(inst)} AMR instances, {int(df['amr_pe_total'].sum())} private endpoints "
          f"-> {args.out}")


if __name__ == "__main__":
    main()
