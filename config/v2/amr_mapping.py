#!/usr/bin/env python3
"""
Map Azure Cache for Redis (ACR) caches to Azure Managed Redis (AMR) targets.

Reads the output of acr_inventory.py (the .xlsx or the _acr.csv) and writes
amr_mapping.xlsx with a suggested AMR SKU, tier, topology, HA, clustering,
eviction and persistence per cache — in the values the AMR onboarding
template expects. No Azure calls; re-run it as often as you like after
changing the rules below.

Requirements
------------
    pip install pandas openpyxl

Usage
-----
    python amr_mapping.py                                  # reads acr_inventory.xlsx
    python amr_mapping.py --in acr_inventory_acr.csv --out amr_mapping.xlsx
"""
from __future__ import annotations

import argparse
import sys

import pandas as pd

from az_env import AZ1, AZ2, AZ3, UNKNOWN, split_list, split_types   # shared AZ rule

# --------------------------------------------------------------------------- #
# Editable rules
# --------------------------------------------------------------------------- #
# AMR SKUs and total memory (GB). AMR keeps ~20% for overhead, so
# usable memory = total x AMR_USABLE_RATIO (B10: 12 GB total, ~9.6 GB usable).
AMR_SKUS = {   # (sku, total GB, vCPUs) from the Azure Managed Redis pricing page
    "Balanced": [("Balanced_B0", 0.5, 2), ("Balanced_B1", 1, 2), ("Balanced_B3", 3, 2),
                 ("Balanced_B5", 6, 2), ("Balanced_B10", 12, 4), ("Balanced_B20", 24, 8),
                 ("Balanced_B50", 60, 16), ("Balanced_B100", 120, 32),
                 ("Balanced_B150", 175, 48), ("Balanced_B250", 235, 64),
                 ("Balanced_B350", 360, 96), ("Balanced_B500", 480, 128),
                 ("Balanced_B700", 720, 192), ("Balanced_B1000", 960, 256)],
    "MemoryOptimized": [("MemoryOptimized_M10", 12, 2), ("MemoryOptimized_M20", 24, 4),
                        ("MemoryOptimized_M50", 60, 8), ("MemoryOptimized_M100", 120, 16),
                        ("MemoryOptimized_M150", 175, 24), ("MemoryOptimized_M250", 235, 32),
                        ("MemoryOptimized_M350", 360, 48), ("MemoryOptimized_M500", 480, 64),
                        ("MemoryOptimized_M700", 720, 96), ("MemoryOptimized_M1000", 960, 128),
                        ("MemoryOptimized_M1500", 1440, 192),
                        ("MemoryOptimized_M2000", 1920, 256)],
    "ComputeOptimized": [("ComputeOptimized_X3", 3, 4), ("ComputeOptimized_X5", 6, 4),
                         ("ComputeOptimized_X10", 12, 8), ("ComputeOptimized_X20", 24, 16),
                         ("ComputeOptimized_X50", 60, 32), ("ComputeOptimized_X100", 120, 64),
                         ("ComputeOptimized_X150", 175, 96), ("ComputeOptimized_X250", 235, 128),
                         ("ComputeOptimized_X350", 360, 192), ("ComputeOptimized_X500", 480, 256),
                         ("ComputeOptimized_X700", 720, 320)],
}
SKU_GB = {sku: gb for tier in AMR_SKUS.values() for sku, gb, _ in tier}
SKU_VCPU = {sku: cpu for tier in AMR_SKUS.values() for sku, _, cpu in tier}
AMR_USABLE_RATIO = 0.80
AMR_PREVIEW_ABOVE_GB = 350        # sizes over 350 GB are preview
GEO_REPLICATION_MIN_GB = 12       # active geo-replication needs B10 or larger
NOCLUSTER_MAX_GB = 25             # NoCluster policy is only available up to 25 GB

# Self-service topologies (onboarding template):
#   STANDALONE       NoCluster / EnterpriseCluster, no HA            -> 1 instance, 1 node
#   HA               EnterpriseCluster / OSSCluster, HA              -> 1 instance, 2 nodes
#   DR-ActiveActive  EnterpriseCluster / OSSCluster, HA, geo-repl.   -> 2 instances (2 regions)
#   DR-ActivePassive EnterpriseCluster / OSSCluster, HA, no geo-repl -> 2 instances (2 regions)
BASIC_TOPOLOGY = "STANDALONE"     # ACR Basic (no replica, no SLA)
DEFAULT_TOPOLOGY = "HA"           # ACR Standard / Premium
GEO_TOPOLOGY = "DR-ActiveActive"  # ACR geo-replicated pair: replicated data -> active geo-replication
GROWTH_HEADROOM = 1.20            # size for peak used memory + 20%
FULL_CACHE_PCT = 90               # at/above this the cache was full: real demand unknown
FULL_CACHE_UPSIZE = 1.25          # so size for its usable memory + 25%
HIGH_SERVER_LOAD_PCT = 70         # above this: flag for load test + show a compute option
LOW_SERVER_LOAD_PCT = 30          # below this (non-prod, >= 12 GB): Memory Optimized
MEMORY_OPTIMIZED_ENVS_EXCLUDED = {"prod"}   # MO is aimed at dev/test, keep prod on Balanced
# Balanced is the default for every cache. Compute Optimized is never picked automatically:
# at the same vCPU count it lists only ~7% cheaper than Balanced but has half the memory,
# and AMR spreads work over all vCPUs (ACR "server load" measures one Redis thread).

EVICTION_MAP = {
    "volatile-lru": "VolatileLRU", "allkeys-lru": "AllKeysLRU",
    "volatile-lfu": "VolatileLFU", "allkeys-lfu": "AllKeysLFU",
    "volatile-random": "VolatileRandom", "allkeys-random": "AllKeysRandom",
    "volatile-ttl": "VolatileTTL", "noeviction": "NoEviction",
}

# --------------------------------------------------------------------------- #
# Landing zone placement (editable)
# --------------------------------------------------------------------------- #
# Target subscription by environment. Anything not listed goes to the default.
ENV_SUBSCRIPTION = {
    "prod": "az3-dps-prd",
    # "preprod": "az3-dps-prd",   # uncomment if preprod belongs in the prod landing zone
}
DEFAULT_SUBSCRIPTION = "az3-dps-npe"

# Landing zone regions. Every AMR instance gets one private endpoint in each.
LZ_REGIONS = ["eastus2", "centralus"]
# Source ACR region -> AMR primary region. Unlisted regions use DEFAULT_PRIMARY_REGION.
REGION_MAP = {
    "eastus2": "eastus2", "eastus": "eastus2",
    "centralus": "centralus", "northcentralus": "centralus",
    "southcentralus": "centralus", "westcentralus": "centralus",
}
DEFAULT_PRIMARY_REGION = "eastus2"

# --------------------------------------------------------------------------- #
# Network design: dual-PE pattern (editable)
# --------------------------------------------------------------------------- #
# Environment suffix of each landing-zone subscription, used in 3.0 shared PE names
LZ_ENV = {"az3-dps-npe": "npe", "az3-dps-prd": "prd"}
PE2_SUBNET = "az3-private-endpoint-{region}-{env}-snet"     # 3.0 shared PE subnet
PE2_RG = "az3-shared-pe-{region}-{env}-rg"
PE2_DNS = "privatelink.redis.azure.net (3.0 zone)"
PE2_APPROVAL = "auto"
PE1_DNS = "privatelink.redis.azure.net (shared 1.0/2.0 zone)"
PE1_DNS_RG = "cfes-cft-network-{region}-prd-rg"
PE1_APPROVAL = "cross-subscription (3.0 owner)"
PE1_TBD_HOST_SPOKE = "TBD – needs 1.0 host spoke"
PORTS_OSS = "10000 + 8500-8599"
PORTS_DEFAULT = "10000"

# Inventory network columns carried to the end of the mapping sheet
NETWORK_CONTEXT_COLUMNS = [
    "Azure_Subscription_Type", "Network_Mode", "Consumer_Env_Types",
    "PE_Subscriptions", "PE_Subscription_Types", "PE_Locations", "PE_VNets", "PE_Subnets",
    "VNet_Name", "VNet_Subnet", "VNet_Subscription_Type",
]

# Inventory columns carried into the mapping sheet for context
CONTEXT_COLUMNS = [
    "name", "subscription", "resource_group", "location", "environment",
    "humana_application_id", "humana_resource_id",
    "sku", "size", "shard_count", "replicas_per_primary", "clustered", "total_memory_gb", "usable_memory_gb",
    "peak_used_memory_pct", "memory_usage_band", "peak_used_memory_gb",
    "peak_server_load_pct", "peak_connected_clients",
    "peak_total_keys", "evicted_keys", "expired_keys", "avg_bytes_per_key",
    "geo_replication", "geo_role", "geo_partner_name", "geo_partner_location",
    "data_persistence", "maxmemory_policy", "auth",
    "private_endpoints", "ms_tool_eligible",
]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def num(v):
    """Float or None (handles blanks/NaN from Excel and CSV)."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if pd.isna(f) else f


def truthy(v) -> bool:
    return str(v).strip().lower() in ("true", "1", "yes")


def text(v) -> str:
    return "" if v is None or (isinstance(v, float) and pd.isna(v)) else str(v).strip().lower()


def smallest_sku(tier: str, need_usable_gb: float, min_vcpu: int = 0):
    """Smallest SKU in `tier` whose usable memory covers the need (and vCPUs, if given)."""
    for sku, total, cpu in AMR_SKUS[tier]:
        if total * AMR_USABLE_RATIO >= need_usable_gb and cpu >= min_vcpu:
            return sku, total
    return AMR_SKUS[tier][-1][:2]


# --------------------------------------------------------------------------- #
# Mapping rules
# --------------------------------------------------------------------------- #
def map_cache(row: dict) -> dict:
    notes = []
    tier = text(row.get("sku"))
    usable = num(row.get("usable_memory_gb")) or num(row.get("total_memory_gb"))
    peak_gb = num(row.get("peak_used_memory_gb"))
    peak_pct = num(row.get("peak_used_memory_pct"))
    load = num(row.get("peak_server_load_pct"))

    # ---- how much usable memory the AMR instance needs
    if usable is None:
        need, basis = None, "unknown sku size"
    elif peak_pct is not None and peak_pct >= FULL_CACHE_PCT:
        need, basis = usable * FULL_CACHE_UPSIZE, "cache was full: usable +25%"
        evicted = num(row.get("evicted_keys"))
        if evicted:
            notes.append(f"peaked >= 90% and evicted {int(evicted):,} keys in 30 days: "
                         f"cache was full, real demand is higher")
        elif evicted == 0:
            notes.append("peaked >= 90% but no evictions: full but not losing keys")
        else:
            notes.append("peaked >= 90%: check evicted keys, demand may be higher")
    elif peak_gb is not None:
        need, basis = max(peak_gb * GROWTH_HEADROOM, 0.1), "peak used +20%"
    else:
        need, basis = usable, "no metrics: like-for-like"

    # ---- tier: Balanced by default; Memory Optimized only for quiet non-prod caches
    env = text(row.get("environment"))
    amr_tier = "Balanced"
    if (load is not None and load < LOW_SERVER_LOAD_PCT and need is not None
            and need >= 12 * AMR_USABLE_RATIO and env not in MEMORY_OPTIMIZED_ENVS_EXCLUDED):
        amr_tier = "MemoryOptimized"
        notes.append("low server load, non-prod, >= 12 GB: memory optimized (cheaper per GB)")

    like_sku = like_total = sku = total = None
    if usable is not None:
        like_sku, like_total = smallest_sku("Balanced", usable)
    if need is not None:
        if amr_tier != "Balanced" and need < AMR_SKUS[amr_tier][0][1] * AMR_USABLE_RATIO:
            amr_tier = "Balanced"                     # too small for MO: fall back
        sku, total = smallest_sku(amr_tier, need)

    # ---- busy caches: keep Balanced, show the compute option for comparison
    compute_sku = None
    if load is not None and load >= HIGH_SERVER_LOAD_PCT and need is not None:
        compute_sku, _ = smallest_sku("ComputeOptimized", need)
        notes.append(f"server load peaked {load:.0f}%: load-test {sku} in sandbox; "
                     f"if cpu-bound compare {compute_sku} ({SKU_VCPU[compute_sku]} vCPU) "
                     f"with the next balanced size")

    # ---- topology / HA (onboarding template values)
    geo = text(row.get("geo_replication")) not in ("", "none")
    if tier == "basic":
        topology, ha = BASIC_TOPOLOGY, False
    elif geo:
        topology, ha = GEO_TOPOLOGY, True
        notes.append(f"acr passive geo-replication -> {GEO_TOPOLOGY}: review")
        if (GEO_TOPOLOGY == "DR-ActiveActive" and total is not None
                and total < GEO_REPLICATION_MIN_GB):
            sku, total = smallest_sku("Balanced", GEO_REPLICATION_MIN_GB * AMR_USABLE_RATIO)
            notes.append("geo-replication needs B10 or larger")
    else:
        topology, ha = DEFAULT_TOPOLOGY, True

    if total is not None and total > AMR_PREVIEW_ABOVE_GB:
        notes.append("target size is preview (> 350 GB)")

    # ---- clustering
    if truthy(row.get("clustered")):
        clustering = "OSSCluster"
    elif topology == "STANDALONE" and (total is None or total <= NOCLUSTER_MAX_GB):
        clustering = "NoCluster"                   # like-for-like for a single Basic node
    else:
        clustering = "EnterpriseCluster"
        notes.append("not clustered today: enterprise policy unless client is cluster-aware")

    # ---- persistence / eviction / auth
    persistence = text(row.get("data_persistence")) or "none"
    if topology == "DR-ActiveActive" and persistence != "none":
        notes.append("persistence not allowed with active geo-replication")
        persistence = "none"
    policy = text(row.get("maxmemory_policy")).split(" ")[0]
    auth = text(row.get("auth"))

    sizing = None
    if like_total is not None and total is not None:
        sizing = ("downsize" if total < like_total else
                  "upsize" if total > like_total else "same")

    return {
        "amr_sizing_basis": basis,
        "amr_need_usable_gb": round(need, 2) if need is not None else None,
        "amr_like_for_like_sku": like_sku,
        "amr_suggested_sku": sku,
        "amr_suggested_total_gb": total,
        "amr_suggested_usable_gb": round(total * AMR_USABLE_RATIO, 1) if total else None,
        "amr_suggested_vcpus": SKU_VCPU.get(sku),
        "amr_compute_option_sku": compute_sku,
        "amr_compute_option_vcpus": SKU_VCPU.get(compute_sku),
        "amr_sizing_change": sizing,
        "amr_deployment_topology": topology,
        "amr_high_availability": ha,
        "amr_clustering_policy": clustering,
        "amr_eviction_policy": EVICTION_MAP.get(policy, "VolatileLRU"),
        "amr_persistence": persistence,
        "amr_auth": "MicrosoftEntraID" if auth == "entra id" else "AccessKey (review)",
        "amr_mapping_notes": "; ".join(notes) or None,
    }


def region(loc) -> str | None:
    """'East US 2' / 'eastus2' -> 'eastus2'."""
    t = text(loc).replace(" ", "")
    return t or None


def lz_region(loc) -> str:
    return REGION_MAP.get(region(loc) or "", DEFAULT_PRIMARY_REGION)


def other_region(r: str) -> str:
    return next(x for x in LZ_REGIONS if x != r)


def place_in_landing_zone(inv: pd.DataFrame) -> pd.DataFrame:
    """Target subscription, primary/secondary region, instance and PE counts.

    A geo-replicated ACR pair becomes ONE AMR DR pair: the primary cache's row
    carries both instances (primary + secondary region); the secondary cache's
    row is marked as covered and adds nothing.
    """
    rows = inv.to_dict("records")
    by_name = {}
    for r in rows:
        by_name.setdefault(text(r.get("name")), []).append(r)

    def partner_of(r):
        cands = by_name.get(text(r.get("geo_partner_name")), [])
        loc = region(r.get("geo_partner_location"))
        for c in cands:                      # prefer the one in the expected location
            if loc is None or region(c.get("location")) == loc:
                return c
        return cands[0] if cands else None

    out = []
    for r in rows:
        notes = []
        env = text(r.get("environment"))
        sub = ENV_SUBSCRIPTION.get(env, DEFAULT_SUBSCRIPTION)
        if not env:
            notes.append(f"no environment tag: assumed {sub}")
        elif env not in ENV_SUBSCRIPTION and env not in (
                "npe", "dev", "qa", "uat", "stage", "preprod"):
            notes.append(f"environment '{env}': assumed {sub}")

        own = region(r.get("location"))
        primary = lz_region(own)
        if own not in REGION_MAP:
            notes.append(f"source region {own} not in landing zone: placed in {primary}")
        secondary, role, instances = None, "standalone", 1

        if text(r.get("geo_replication")) not in ("", "none"):
            partner = partner_of(r)
            geo_role = text(r.get("geo_role"))
            if not geo_role:                  # role unknown: infer
                p_role = text(partner.get("geo_role")) if partner is not None else ""
                if p_role:
                    geo_role = "secondary" if p_role == "primary" else "primary"
                elif partner is not None:
                    # the cache in DEFAULT_PRIMARY_REGION is primary; tie -> name order
                    mine = primary == DEFAULT_PRIMARY_REGION
                    theirs = lz_region(partner.get("location")) == DEFAULT_PRIMARY_REGION
                    if mine != theirs:
                        geo_role = "primary" if mine else "secondary"
                    else:
                        geo_role = ("primary" if text(r.get("name")) <= text(partner.get("name"))
                                    else "secondary")
                else:
                    geo_role = "primary"
                notes.append(f"geo role not reported: assumed {geo_role}")

            if geo_role == "secondary" and partner is not None:
                role, instances = "geo secondary (covered by primary)", 0
                p_primary = lz_region(partner.get("location"))
                primary, secondary = p_primary, (lz_region(own) if lz_region(own) != p_primary
                                                 else other_region(p_primary))
                sub = ENV_SUBSCRIPTION.get(text(partner.get("environment")), DEFAULT_SUBSCRIPTION)
                notes.append(f"covered by AMR DR pair of {text(partner.get('name'))}")
            else:
                if geo_role == "secondary":
                    notes.append("geo secondary but primary not in inventory: planned as primary")
                role, instances = "geo primary (dr pair)", 2
                p_loc = r.get("geo_partner_location")
                if region(p_loc) is None and partner is not None:
                    p_loc = partner.get("location")
                secondary = lz_region(p_loc) if region(p_loc) else other_region(primary)
                if secondary == primary:
                    secondary = other_region(primary)

        out.append({
            "amr_target_subscription": sub,
            "amr_primary_location": primary,
            "amr_secondary_location": secondary,
            "amr_geo_pair_role": role,
            "amr_instances": instances,
            **{f"amr_pe_{reg}": instances for reg in LZ_REGIONS},
            "amr_pe_total": instances * len(LZ_REGIONS),
            "_lz_notes": "; ".join(notes) or None,
        })
    return pd.DataFrame(out)


def _az1_pe_subnets(row: dict) -> list[dict]:
    """Today's AZ1.0 private-endpoint subnets of a cache: region, vnet, subnet, subnet id."""
    types = split_list(row.get("PE_Subscription_Types"))
    vnets, subnets = split_list(row.get("PE_VNets")), split_list(row.get("PE_Subnets"))
    ids, locs = split_list(row.get("PE_Subnet_Ids")), split_list(row.get("PE_Locations"))
    out = []
    for i, t in enumerate(types):
        if t.upper() != AZ1:
            continue
        v = vnets[i] if i < len(vnets) else ""
        sn = subnets[i] if i < len(subnets) else ""
        if not v or v == "?":
            continue
        out.append({"region": region(locs[i] if i < len(locs) else "") or "",
                    "vnet": v, "subnet": sn, "id": ids[i] if i < len(ids) else ""})
    return out


def network_design(out: pd.DataFrame, inv: pd.DataFrame) -> pd.DataFrame:
    """Dual-PE network design per cache (PE-2 in 3.0 always, PE-1 for 1.0 / 2.0 consumers)."""
    inv_by_name = {text(r.get("name")): r for r in inv.to_dict("records")}
    rows = []
    for r in out.to_dict("records"):
        src = inv_by_name.get(text(r.get("name")), {})
        mode = str(src.get("Network_Mode") or "")
        types = split_types(src.get("Consumer_Env_Types"))
        instances = int(num(r.get("amr_instances")) or 0)
        regions = [region(r.get("amr_primary_location"))]
        if instances >= 2:
            regions.append(region(r.get("amr_secondary_location")))
        regions = [x for x in regions if x]
        env = LZ_ENV.get(text(r.get("amr_target_subscription")),
                         text(r.get("amr_target_subscription")).rsplit("-", 1)[-1])
        notes = []

        d = {c: src.get(c) for c in NETWORK_CONTEXT_COLUMNS}

        if instances == 0:                      # covered geo secondary
            d.update({"PE2_Required": "No", "PE2_Count": 0, "PE1_Required": "No",
                      "PE1_Count": 0, "PE1_Targets": "covered by geo primary"})
            rows.append(d)
            continue

        # ---- PE-2: always, in the 3.0 shared PE subnet of every landing-zone region
        pe2_regions = LZ_REGIONS
        d.update({
            "PE2_Required": "Yes",
            "PE2_Count": instances * len(pe2_regions),
            "PE2_Subnets": ";".join(PE2_SUBNET.format(region=g, env=env) for g in pe2_regions),
            "PE2_Resource_Groups": ";".join(PE2_RG.format(region=g, env=env) for g in pe2_regions),
            "PE2_DNS_Zone": PE2_DNS,
            "PE2_Approval": PE2_APPROVAL,
        })

        # ---- PE-1: needed for AZ1.0 / AZ2.0 consumers, one per regional instance
        legacy = types & {AZ1, AZ2}
        if legacy:
            pe1_required = "Yes"
        elif mode == "Public":
            pe1_required = "Review"
            notes.append("public cache: consumer networks unknown, confirm whether PE-1 is needed")
        elif UNKNOWN in types:
            pe1_required = "Review"
            notes.append("a private endpoint sits in a subscription we can't read: "
                         "confirm its AZ type")
        else:
            pe1_required = "No"

        targets, target_ids = [], []
        if pe1_required == "Yes":
            candidates = _az1_pe_subnets(src)
            # geo pair: the secondary cache's 1.0 PEs can host the secondary-region PE-1
            partner = inv_by_name.get(text(r.get("geo_partner_name")))
            if partner is not None and str(r.get("amr_geo_pair_role", "")).startswith("geo primary"):
                candidates += _az1_pe_subnets(partner)
            for g in regions:
                if AZ1 not in types:            # AZ2.0 only
                    targets.append(f"{g}: {PE1_TBD_HOST_SPOKE}")
                    target_ids.append("")
                    continue
                match = next((c for c in candidates if c["region"] == g), None)
                if match:
                    targets.append(f"{g}: {match['vnet']}/{match['subnet']}")
                    target_ids.append(match["id"])
                elif mode == "VNetInjection" and src.get("VNet_Name"):
                    targets.append(f"{g}: TBD – PE subnet in 1.0 VNet {src.get('VNet_Name')} "
                                   f"(injected subnet can't host a PE)")
                    target_ids.append("")
                elif candidates:
                    c = candidates[0]
                    targets.append(f"{g}: TBD – no 1.0 PE subnet in {g} today "
                                   f"(current: {c['vnet']}/{c['subnet']} in {c['region'] or '?'})")
                    target_ids.append("")
                else:
                    targets.append(f"{g}: TBD – 1.0 PE subnet not found")
                    target_ids.append("")
            if AZ2 in types and AZ1 not in types:
                notes.append("AZ2.0 only: no 2.0 PE; 2.0 reaches PE-1 over ExpressRoute, "
                             "PE-1 needs a 1.0 host spoke")

        d.update({
            "PE1_Required": pe1_required,
            "PE1_Count": instances if pe1_required == "Yes" else 0,
            "PE1_Regions": ";".join(regions) if pe1_required == "Yes" else None,
            "PE1_Targets": "; ".join(targets) or None,
            "PE1_Target_Subnet_Ids": ";".join(target_ids) if pe1_required == "Yes" else None,
            "PE1_DNS_Zone": PE1_DNS if pe1_required == "Yes" else None,
            "PE1_DNS_Resource_Groups": (";".join(PE1_DNS_RG.format(region=g) for g in regions)
                                        if pe1_required == "Yes" else None),
            "PE1_Approval": PE1_APPROVAL if pe1_required == "Yes" else None,
        })

        # ---- clustering override by consumer network
        base = r.get("amr_clustering_policy")
        oss_today = truthy(r.get("clustered"))
        if AZ2 in types:
            final, why = "EnterpriseCluster", "AZ2.0 consumers: EnterpriseCluster forced"
        elif oss_today and types == {AZ1}:
            final, why = "OSSCluster", "OSS – needs lab test / PE-1 only"
        elif oss_today and types == {AZ3}:
            final, why = "OSSCluster", "OSS – needs lab test / PE-2 only"
        elif oss_today:
            final, why = "EnterpriseCluster", ("OSS today but consumers are mixed or unknown: "
                                               "EnterpriseCluster")
        elif base == "OSSCluster":
            final, why = "EnterpriseCluster", "not OSS today: EnterpriseCluster"
        else:
            final, why = base, None
        d.update({"Final_Clustering_Policy": final, "Clustering_Note": why,
                  "Ports": PORTS_OSS if final == "OSSCluster" else PORTS_DEFAULT,
                  "Network_Notes": "; ".join(notes) or None})
        rows.append(d)
    return pd.DataFrame(rows)


# --------------------------------------------------------------------------- #
# I/O
# --------------------------------------------------------------------------- #
def read_inventory(path: str) -> pd.DataFrame:
    if path.lower().endswith((".xlsx", ".xlsm")):
        return pd.read_excel(path, sheet_name="acr_inventory")
    return pd.read_csv(path)


def build_summary(df: pd.DataFrame) -> list[tuple[str, pd.DataFrame]]:
    blocks = [("Totals", pd.DataFrame({
        "metric": ["caches mapped", "amr instances to build",
                   "private endpoints to create",
                   "acr total memory gb (today)",
                   "amr like-for-like total gb",
                   "amr suggested total gb",
                   "caches flagged for review"],
        "value": [len(df), int(df["amr_instances"].sum()), int(df["amr_pe_total"].sum()),
                  round(df["total_memory_gb"].sum(), 1) if "total_memory_gb" in df else None,
                  round(df["amr_like_for_like_sku"].map(
                      SKU_GB).sum(), 1),
                  round((df["amr_suggested_total_gb"].fillna(0) * df["amr_instances"]).sum(), 1),
                  int(df["amr_mapping_notes"].notna().sum())],
    }))]
    env = df["environment"].fillna("(missing)") if "environment" in df else None
    for col, title in [("amr_target_subscription", "Target subscription"),
                       ("amr_primary_location", "Primary location"),
                       ("amr_geo_pair_role", "Geo pair role"),
                       ("amr_suggested_sku", "Suggested SKU"),
                       ("amr_sizing_change", "Sizing vs like-for-like"),
                       ("amr_sizing_basis", "Sizing basis"),
                       ("amr_deployment_topology", "Deployment topology"),
                       ("amr_clustering_policy", "Clustering policy"),
                       ("amr_auth", "Authentication")]:
        if env is not None:
            t = pd.crosstab(df[col].fillna("(none)"), env, margins=True,
                            margins_name="total").reset_index()
        else:
            t = df[col].fillna("(none)").value_counts().rename_axis(col).reset_index(name="caches")
        blocks.append((title, t))
    return blocks


def geo_merged_view(df: pd.DataFrame) -> pd.DataFrame:
    """One row per migration unit: covered geo secondaries removed and named on their primary."""
    by_name = {text(r.get("name")): r for r in df.to_dict("records")}
    rows = []
    for r in df.to_dict("records"):
        if int(num(r.get("amr_instances")) or 0) == 0:
            continue                                  # geo secondary, covered by its primary
        geo = str(r.get("amr_geo_pair_role", "")).startswith("geo primary")
        partner = by_name.get(text(r.get("geo_partner_name"))) if geo else None
        tier = text(r.get("sku"))
        rows.append({
            **r,
            "acr_topology": ("geo-replicated (primary read/write, secondary read-only)" if geo
                             else "standalone (single node, no replica)" if tier == "basic"
                             else "ha clustered" if truthy(r.get("clustered"))
                             else "ha (primary + replica)"),
            "secondary_instance_name": r.get("geo_partner_name") if geo else None,
            "secondary_source_location": (partner.get("location") if partner is not None
                                          else r.get("geo_partner_location")) if geo else None,
            "secondary_source_size": partner.get("size") if partner is not None else None,
            "amr_secondary_sku": r.get("amr_suggested_sku") if geo else None,   # DR pair: same SKU
        })
    v = pd.DataFrame(rows)
    if v.empty:
        return v
    first = ["name", "acr_topology", "secondary_instance_name", "secondary_source_location",
             "secondary_source_size", "amr_deployment_topology", "amr_suggested_sku",
             "amr_secondary_sku", "amr_primary_location", "amr_secondary_location"]
    return v[first + [c for c in v.columns if c not in first]]


def write_outputs(df: pd.DataFrame, path: str) -> None:
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1F4E78")
    amr_fill = PatternFill("solid", fgColor="385723")      # green headers for AMR columns
    title_font = Font(bold=True, size=12)

    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        pd.DataFrame().to_excel(xw, sheet_name="summary")
        ws = xw.sheets["summary"]
        row = 0
        for title, block in build_summary(df):
            ws.cell(row=row + 1, column=1, value=title).font = title_font
            block.to_excel(xw, sheet_name="summary", startrow=row + 1, index=False)
            for c in range(1, len(block.columns) + 1):
                cell = ws.cell(row=row + 2, column=c)
                cell.font, cell.fill = header_font, header_fill
            row += len(block) + 4
        ws.column_dimensions["A"].width = 40
        for i in range(2, 14):
            ws.column_dimensions[get_column_letter(i)].width = 13

        for name, sheet in [("amr_mapping", df), ("amr_mapping_geo_merged", geo_merged_view(df))]:
            if sheet.empty:
                sheet = pd.DataFrame({"note": ["nothing to show"]})
            sheet.to_excel(xw, sheet_name=name, index=False)
            ws = xw.sheets[name]
            ws.freeze_panes = "B2"
            ws.auto_filter.ref = ws.dimensions
            for i, col in enumerate(sheet.columns, 1):
                cell = ws.cell(row=1, column=i)
                cell.font = header_font
                cell.fill = amr_fill if col.startswith("amr_") else header_fill
                width = max([len(str(col))] + [len(str(v)) for v in sheet[col].head(500)])
                ws.column_dimensions[get_column_letter(i)].width = min(max(width + 2, 10), 60)

    df.to_csv(path.rsplit(".", 1)[0] + ".csv", index=False)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--in", dest="inp", default="acr_inventory.xlsx",
                    help="acr_inventory.xlsx or acr_inventory_acr.csv")
    ap.add_argument("--out", default="amr_mapping.xlsx")
    args = ap.parse_args()

    inv = read_inventory(args.inp)
    if inv.empty or "name" not in inv.columns:
        sys.exit(f"No caches found in {args.inp}")

    inv = inv.reset_index(drop=True)
    mapped = pd.DataFrame([map_cache(r) for r in inv.to_dict("records")])
    placed = place_in_landing_zone(inv)
    # merge landing-zone notes into the mapping notes
    notes = [("; ".join(x for x in (a, b) if isinstance(x, str) and x) or None)
             for a, b in zip(mapped["amr_mapping_notes"], placed.pop("_lz_notes"))]
    mapped["amr_mapping_notes"] = notes
    context = inv[[c for c in CONTEXT_COLUMNS if c in inv.columns]]
    out = pd.concat([context, placed, mapped], axis=1)
    # a covered geo secondary gets no instance of its own
    covered = out["amr_instances"] == 0
    for col in ["amr_suggested_sku", "amr_suggested_total_gb", "amr_suggested_usable_gb",
                "amr_sizing_change", "amr_like_for_like_sku", "amr_suggested_vcpus",
                "amr_compute_option_sku", "amr_compute_option_vcpus"]:
        out.loc[covered, col] = None

    # network design columns go at the end (existing columns unchanged)
    if "Network_Mode" in inv.columns:
        out = pd.concat([out.reset_index(drop=True),
                         network_design(out, inv).reset_index(drop=True)], axis=1)
    else:
        print("  note: inventory has no network columns; rerun the latest acr_inventory.py "
              "to get the PE-1 / PE-2 design")

    write_outputs(out, args.out)
    print(f"Mapped {len(out)} caches -> {args.out}")


if __name__ == "__main__":
    main()
