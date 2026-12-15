#!/usr/bin/env python3
"""
ACR vs AMR cost comparison (pay-as-you-go list prices).

Reads amr_mapping.xlsx (from amr_mapping.py), pulls current prices from the
public Azure Retail Prices API (https://prices.azure.com, no sign-in needed)
and writes amr_pricing.xlsx:

  summary     monthly / annual totals: ACR today vs AMR, saving or extra spend,
              split by target subscription, environment and topology
  per_cache   cost per cache: ACR today, AMR target, difference and %
  price_list  every per-node price used, by region and SKU
  per_cache_geo_merged   per_cache without geo secondaries (their cost is in the primary
              row), with acr_topology, secondary name and the compute option priced
  tier_comparison_<region>  Balanced vs Compute vs Memory Optimized: cost per vCPU / GB

How cost is calculated (price = one node per hour, x 730 hours a month)
  ACR Basic      1 node                    ("Cache" meter, Basic)
  ACR Standard   2 nodes                   (primary + replica)
  ACR Premium    shards x (1 + replicas)   (one shard if not clustered)
  AMR            1 node without HA, 2 nodes with HA, x instances
                 (DR pair = 2 instances: primary region + secondary region)

A geo-replicated ACR pair is compared as one unit: the primary's row holds both
ACR caches and both AMR instances; the covered secondary row shows 0 / 0.

Prices are list (retail) prices in USD; your EA / MCA discounts and reservations
are not applied. Geo-replication data transfer is not included.

Requirements:  pip install pandas openpyxl
Usage:
    python amr_pricing.py                               # live prices
    python amr_pricing.py --prices-file prices.json     # offline, from a saved run
    python amr_pricing.py --currency USD --hours 730
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
import urllib.request

import pandas as pd

API = "https://prices.azure.com/api/retail/prices"
HOURS_PER_MONTH = 730
PRICE_CACHE = "azure_redis_prices.json"     # written after every live download

ACR_PRODUCT = {"basic": "Azure Redis Cache Basic",
               "standard": "Azure Redis Cache Standard",
               "premium": "Azure Redis Cache Premium"}
AMR_PRODUCT = {"Balanced": "Azure Managed Redis - Balanced",
               "MemoryOptimized": "Azure Managed Redis - Memory Optimized",
               "ComputeOptimized": "Azure Managed Redis - Compute Optimized"}


# --------------------------------------------------------------------------- #
# Prices
# --------------------------------------------------------------------------- #
def _use_os_certificates():
    """Trust the Windows/macOS certificate store (needed behind Zscaler), if available."""
    try:
        import truststore                       # pip install truststore
        truststore.inject_into_ssl()
    except ImportError:
        pass


def download_prices(regions: list[str], currency: str) -> list[dict]:
    _use_os_certificates()
    items = []
    for region in regions:
        flt = (f"serviceName eq 'Redis Cache' and priceType eq 'Consumption' "
               f"and armRegionName eq '{region}'")
        url = f"{API}?currencyCode='{currency}'&$filter={urllib.parse.quote(flt)}"
        while url:
            with urllib.request.urlopen(url, timeout=60) as resp:
                page = json.load(resp)
            items.extend(page.get("Items", []))
            url = page.get("NextPageLink")
        print(f"  {region}: prices loaded")
    return items


def build_price_index(items: list[dict]) -> dict:
    """(region, productName, meterName) -> hourly price, latest effective date wins."""
    best = {}
    for it in items:
        if it.get("type") != "Consumption" or it.get("unitOfMeasure") != "1 Hour":
            continue
        meter = it.get("meterName", "")
        if "internal" in meter.lower() or "low priority" in meter.lower():
            continue
        key = (it.get("armRegionName", "").lower(), it.get("productName"), meter)
        date = it.get("effectiveStartDate", "")
        if key not in best or date >= best[key][0]:
            best[key] = (date, float(it.get("retailPrice", 0)))
    return {k: v[1] for k, v in best.items()}


def acr_node_price(idx, region, tier, size):
    tier, size = str(tier).lower(), str(size).upper()
    product = ACR_PRODUCT.get(tier)
    if not product:
        return None
    meter = f"{size} Cache" if tier == "basic" else f"{size} Cache Instance"
    return idx.get((region, product, meter))


def amr_node_price(idx, region, amr_sku):
    if not isinstance(amr_sku, str) or "_" not in amr_sku:
        return None
    tier, size = amr_sku.split("_", 1)
    product = AMR_PRODUCT.get(tier)
    return idx.get((region, product, f"{size} Cache Instance")) if product else None


# --------------------------------------------------------------------------- #
# Cost model
# --------------------------------------------------------------------------- #
def num(v, default=None):
    try:
        f = float(v)
        return default if pd.isna(f) else f
    except (TypeError, ValueError):
        return default


def region_of(v) -> str:
    return str(v or "").lower().replace(" ", "")


def acr_nodes(row) -> int:
    tier = str(row.get("sku", "")).lower()
    if tier == "basic":
        return 1
    if tier == "standard":
        return 2
    shards = max(int(num(row.get("shard_count"), 0)), 1)
    replicas = int(num(row.get("replicas_per_primary"), 1)) or 1
    return shards * (1 + replicas)


def acr_monthly(idx, row, hours):
    price = acr_node_price(idx, region_of(row.get("location")), row.get("sku"), row.get("size"))
    if price is None:
        return None, None, None
    nodes = acr_nodes(row)
    return price, nodes, price * nodes * hours


def amr_monthly(idx, row, hours):
    """AMR cost for this row's instances (0 for a covered geo secondary)."""
    instances = int(num(row.get("amr_instances"), 0))
    if instances == 0:
        return None, 0, 0.0
    ha = str(row.get("amr_high_availability")).lower() in ("true", "1")
    nodes = 2 if ha else 1
    sku = row.get("amr_suggested_sku")
    regions = [region_of(row.get("amr_primary_location"))]
    if instances >= 2:
        regions.append(region_of(row.get("amr_secondary_location")))
    total, price0 = 0.0, None
    for reg in regions:
        p = amr_node_price(idx, reg, sku)
        if p is None:
            return None, nodes, None
        price0 = price0 if price0 is not None else p
        total += p * nodes * hours
    return price0, nodes, total


def price_rows(df: pd.DataFrame, idx: dict, hours: int) -> pd.DataFrame:
    recs = df.to_dict("records")
    by_name = {str(r.get("name", "")).lower(): r for r in recs}
    out = []
    for r in recs:
        acr_p, acr_n, acr_m = acr_monthly(idx, r, hours)
        amr_p, amr_n, amr_m = amr_monthly(idx, r, hours)
        role = str(r.get("amr_geo_pair_role", ""))
        note = None

        unit_acr = acr_m
        if role.startswith("geo primary"):            # add the partner ACR cache to the unit
            partner = by_name.get(str(r.get("geo_partner_name", "")).lower())
            if partner is not None:
                _, _, p_m = acr_monthly(idx, partner, hours)
                if p_m is not None and unit_acr is not None:
                    unit_acr += p_m
                note = f"includes geo partner {partner.get('name')}"
        elif role.startswith("geo secondary"):
            unit_acr, amr_m = 0.0, 0.0
            note = "counted in its geo primary's row"

        missing = [n for n, v in (("acr price", acr_p), ("amr price", amr_m)) if v is None
                   and not role.startswith("geo secondary")]
        diff = (amr_m - unit_acr) if unit_acr is not None and amr_m is not None else None
        out.append({
            "acr_node_price_hr": acr_p,
            "acr_nodes": acr_n,
            "acr_monthly": round(unit_acr, 2) if unit_acr is not None else None,
            "amr_node_price_hr": amr_p,
            "amr_nodes_per_instance": amr_n,
            "amr_monthly": round(amr_m, 2) if amr_m is not None else None,
            "monthly_difference": round(diff, 2) if diff is not None else None,
            "difference_pct": (round(diff / unit_acr * 100, 1)
                               if diff is not None and unit_acr else None),
            "result": ("in geo primary row" if role.startswith("geo secondary")
                       else None if diff is None else "saving" if diff < -0.005
                       else "spend more" if diff > 0.005 else "same"),
            "annual_difference": round(diff * 12, 2) if diff is not None else None,
            "pricing_notes": "; ".join(filter(None, [note] + [f"no {m}" for m in missing]))
                             or None,
        })
    return pd.DataFrame(out)


# AMR SKU vCPUs and memory (GB), from the Azure Managed Redis pricing page
AMR_SPECS = {
    "B0": (0.5, 2), "B1": (1, 2), "B3": (3, 2), "B5": (6, 2), "B10": (12, 4), "B20": (24, 8),
    "B50": (60, 16), "B100": (120, 32), "B150": (175, 48), "B250": (235, 64),
    "B350": (360, 96), "B500": (480, 128), "B700": (720, 192), "B1000": (960, 256),
    "M10": (12, 2), "M20": (24, 4), "M50": (60, 8), "M100": (120, 16), "M150": (175, 24),
    "M250": (235, 32), "M350": (360, 48), "M500": (480, 64), "M700": (720, 96),
    "M1000": (960, 128), "M1500": (1440, 192), "M2000": (1920, 256),
    "X3": (3, 4), "X5": (6, 4), "X10": (12, 8), "X20": (24, 16), "X50": (60, 32),
    "X100": (120, 64), "X150": (175, 96), "X250": (235, 128), "X350": (360, 192),
    "X500": (480, 256), "X700": (720, 320),
}
TIER_NAME = {"B": "Balanced", "M": "MemoryOptimized", "X": "ComputeOptimized"}


def tier_comparison(idx: dict, region: str, hours: int) -> pd.DataFrame:
    """Balanced vs Compute Optimized vs Memory Optimized: price per vCPU and per GB."""
    rows = []
    for size, (gb, cpu) in AMR_SPECS.items():
        sku = f"{TIER_NAME[size[0]]}_{size}"
        p = amr_node_price(idx, region, sku)
        if p is None:
            continue
        ha_month = p * 2 * hours
        rows.append({"tier": TIER_NAME[size[0]], "sku": sku, "memory_gb": gb, "vcpus": cpu,
                     "gb_per_vcpu": round(gb / cpu, 2), "ha_monthly": round(ha_month, 2),
                     "monthly_per_vcpu": round(ha_month / cpu, 2),
                     "monthly_per_gb": round(ha_month / gb, 2)})
    t = pd.DataFrame(rows)
    if t.empty:
        return t
    # same vCPU count, other tiers: how much more / less
    bal = t[t["tier"] == "Balanced"].set_index("vcpus")
    def vs_bal(r):
        if r["tier"] == "Balanced" or r["vcpus"] not in bal.index:
            return None
        b = bal.loc[[r["vcpus"]]].iloc[0]
        return (f"{b['sku']} has same {r['vcpus']} vCPU, {b['memory_gb']} GB, "
                f"{(r['ha_monthly'] / b['ha_monthly'] - 1) * 100:+.0f}% cost")
    t["vs_balanced_same_vcpu"] = t.apply(vs_bal, axis=1)
    return t.sort_values(["vcpus", "tier"]).reset_index(drop=True)


def geo_merged_pricing(per_cache: pd.DataFrame, mapping: pd.DataFrame, idx: dict,
                       hours: int) -> pd.DataFrame:
    """Geo secondaries removed (cost already in the primary row) + compute option priced."""
    m = mapping.set_index("name")
    rows = []
    for r in per_cache.to_dict("records"):
        if r.get("result") == "in geo primary row":
            continue
        src = m.loc[r["name"]] if r["name"] in m.index else {}
        if isinstance(src, pd.DataFrame):
            src = src.iloc[0]
        geo = str(r.get("amr_geo_pair_role", "")).startswith("geo primary")
        opt_sku = src.get("amr_compute_option_sku") if len(src) else None
        opt_month = None
        if isinstance(opt_sku, str) and opt_sku:
            _, _, opt_month = amr_monthly(idx, {**src.to_dict(), "amr_suggested_sku": opt_sku},
                                          hours)
        rows.append({
            "name": r["name"],
            "acr_topology": ("geo-replicated (primary read/write, secondary read-only)" if geo
                             else "standalone (single node)" if str(r.get("sku")) == "basic"
                             else "ha"),
            "secondary_instance_name": src.get("geo_partner_name") if geo and len(src) else None,
            **{k: v for k, v in r.items() if k != "name"},
            "amr_suggested_vcpus": src.get("amr_suggested_vcpus") if len(src) else None,
            "compute_option_sku": opt_sku if isinstance(opt_sku, str) else None,
            "compute_option_vcpus": src.get("amr_compute_option_vcpus") if len(src) else None,
            "compute_option_monthly": round(opt_month, 2) if opt_month is not None else None,
            "compute_option_extra_monthly": (round(opt_month - r["amr_monthly"], 2)
                                             if opt_month is not None and r.get("amr_monthly")
                                             is not None else None),
        })
    return pd.DataFrame(rows)


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
def totals(df: pd.DataFrame, by: str | None) -> pd.DataFrame:
    d = df.copy()
    keys = [by] if by else []
    if by:
        d[by] = d[by].fillna("(missing)")
    g = d.groupby(keys) if keys else d.assign(_all="all").groupby("_all")
    t = g.agg(caches=("name", "size"),
              acr_monthly=("acr_monthly", "sum"),
              amr_monthly=("amr_monthly", "sum")).reset_index()
    t["monthly_difference"] = t["amr_monthly"] - t["acr_monthly"]
    t["difference_pct"] = (t["monthly_difference"] / t["acr_monthly"] * 100).round(1)
    t["acr_annual"] = t["acr_monthly"] * 12
    t["amr_annual"] = t["amr_monthly"] * 12
    t["annual_difference"] = t["monthly_difference"] * 12
    t["result"] = t["monthly_difference"].map(
        lambda v: "saving" if v < 0 else "spend more" if v > 0 else "same")
    for c in t.columns:
        if c.endswith(("monthly", "annual", "difference")):
            t[c] = t[c].round(2)
    return t.rename(columns={"_all": "scope"})


def write(path: str, sheets: dict[str, pd.DataFrame], summary_blocks) -> None:
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    hf, fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F4E78")
    green, red = PatternFill("solid", fgColor="C6EFCE"), PatternFill("solid", fgColor="FFC7CE")
    money = '"$"#,##0.00;[Red]-"$"#,##0.00'

    def style(ws, df, start_row=1):
        for i, col in enumerate(df.columns, 1):
            c = ws.cell(row=start_row, column=i)
            c.font, c.fill = hf, fill
            if any(k in col for k in ("monthly", "annual", "difference", "price")) \
                    and not col.endswith("pct"):
                for rr in range(start_row + 1, start_row + 1 + len(df)):
                    ws.cell(row=rr, column=i).number_format = money
            if col == "result":
                for rr in range(start_row + 1, start_row + 1 + len(df)):
                    cell = ws.cell(row=rr, column=i)
                    if cell.value == "saving":
                        cell.fill = green
                    elif cell.value == "spend more":
                        cell.fill = red

    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        pd.DataFrame().to_excel(xw, sheet_name="summary")
        ws = xw.sheets["summary"]
        row = 0
        for title, block in summary_blocks:
            ws.cell(row=row + 1, column=1, value=title).font = Font(bold=True, size=12)
            block.to_excel(xw, sheet_name="summary", startrow=row + 1, index=False)
            style(ws, block, start_row=row + 2)
            row += len(block) + 4
        for i in range(1, 14):
            ws.column_dimensions[get_column_letter(i)].width = 18
        ws.column_dimensions["A"].width = 28

        for name, df in sheets.items():
            df.to_excel(xw, sheet_name=name, index=False)
            ws = xw.sheets[name]
            ws.freeze_panes = "B2"
            ws.auto_filter.ref = ws.dimensions
            style(ws, df)
            for i, col in enumerate(df.columns, 1):
                width = max([len(str(col))] + [len(str(v)) for v in df[col].head(500)])
                ws.column_dimensions[get_column_letter(i)].width = min(max(width + 2, 10), 45)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--in", dest="inp", default="amr_mapping.xlsx")
    ap.add_argument("--out", default="amr_pricing.xlsx")
    ap.add_argument("--prices-file", help="use a saved price file instead of the live API")
    ap.add_argument("--currency", default="USD")
    ap.add_argument("--hours", type=int, default=HOURS_PER_MONTH, help="hours per month")
    args = ap.parse_args()

    df = (pd.read_excel(args.inp, sheet_name="amr_mapping")
          if args.inp.lower().endswith((".xlsx", ".xlsm")) else pd.read_csv(args.inp))
    for col in ("amr_instances", "amr_primary_location", "amr_high_availability"):
        if col not in df.columns:
            sys.exit(f"'{col}' missing: rerun the latest amr_mapping.py first.")

    regions = sorted({region_of(v) for v in pd.concat([
        df["location"], df["amr_primary_location"], df["amr_secondary_location"]]).dropna()
        if region_of(v)})

    if args.prices_file:
        items = json.load(open(args.prices_file))
    else:
        print(f"Downloading Redis prices for {len(regions)} regions...")
        try:
            items = download_prices(regions, args.currency)
        except Exception as e:                                   # noqa: BLE001
            sys.exit(f"Could not reach {API}: {e}\n"
                     f"Behind a proxy (Zscaler)? Try: pip install truststore, then rerun. "
                     f"Or rerun with --prices-file {PRICE_CACHE} from a machine that can reach it.")
        json.dump(items, open(PRICE_CACHE, "w"))
        print(f"  saved to {PRICE_CACHE} (reuse with --prices-file)")

    idx = build_price_index(items)
    priced = pd.concat([df.reset_index(drop=True), price_rows(df, idx, args.hours)], axis=1)

    keep = ["name", "subscription", "environment", "humana_application_id", "location",
            "sku", "size", "shard_count", "replicas_per_primary",
            "amr_target_subscription", "amr_geo_pair_role", "amr_deployment_topology",
            "amr_suggested_sku", "amr_high_availability", "amr_instances",
            "amr_primary_location", "amr_secondary_location",
            "acr_node_price_hr", "acr_nodes", "acr_monthly",
            "amr_node_price_hr", "amr_nodes_per_instance", "amr_monthly",
            "monthly_difference", "difference_pct", "result", "annual_difference",
            "pricing_notes"]
    per_cache = priced[[c for c in keep if c in priced.columns]].sort_values(
        "monthly_difference", na_position="last")

    price_list = pd.DataFrame([{"region": k[0], "product": k[1], "meter": k[2],
                                "price_per_node_hr": v,
                                "monthly_per_node": round(v * args.hours, 2)}
                               for k, v in idx.items()
                               if k[1] in set(ACR_PRODUCT.values()) | set(AMR_PRODUCT.values())])
    if not price_list.empty:
        price_list = price_list.sort_values(["region", "product", "price_per_node_hr"])

    unpriced = int(per_cache["pricing_notes"].fillna("").str.contains("no ").sum())
    blocks = [
        (f"Total ({args.currency}, list prices, {args.hours} h/month)", totals(per_cache, None)),
        ("By target subscription", totals(per_cache, "amr_target_subscription")),
        ("By environment", totals(per_cache, "environment")),
        ("By AMR topology", totals(per_cache, "amr_deployment_topology")),
        ("By AMR SKU", totals(per_cache, "amr_suggested_sku")),
        ("Caches saving vs spending more",
         per_cache["result"].fillna("not priced").value_counts()
         .rename_axis("result").reset_index(name="caches")),
    ]
    compare_region = "eastus2" if "eastus2" in regions else regions[0]
    write(args.out, {"per_cache": per_cache, "price_list": price_list,
                     "per_cache_geo_merged": geo_merged_pricing(per_cache, df, idx, args.hours),
                     f"tier_comparison_{compare_region}": tier_comparison(idx, compare_region,
                                                                          args.hours)},
          blocks)

    t = totals(per_cache, None).iloc[0]
    word = "saving" if t["monthly_difference"] < 0 else "extra spend"
    print(f"ACR ${t['acr_monthly']:,.0f}/month -> AMR ${t['amr_monthly']:,.0f}/month: "
          f"{word} ${abs(t['monthly_difference']):,.0f}/month "
          f"(${abs(t['annual_difference']):,.0f}/year)")
    if unpriced:
        print(f"  {unpriced} caches could not be priced: see pricing_notes in per_cache")
    print(f"-> {args.out}")


if __name__ == "__main__":
    main()
