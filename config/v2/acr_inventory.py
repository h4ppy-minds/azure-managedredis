#!/usr/bin/env python3
"""
Azure Cache for Redis (ACR) inventory for the Azure Managed Redis (AMR) migration.

Lists every Azure Cache for Redis instance (Basic / Standard / Premium) and every
legacy Enterprise / Enterprise Flash cache across all subscriptions you can read,
normalises tags, adds migration-readiness flags and writes an Excel workbook
(plus CSVs) for analysis.

Requirements
------------
    pip install azure-identity azure-mgmt-resource-subscriptions azure-mgmt-resourcegraph \
                azure-mgmt-monitor azure-mgmt-redis azure-mgmt-redisenterprise \
                pandas openpyxl

Permissions: Reader on the subscriptions (Monitoring Reader for --metrics).
Sign in first with `az login` (DefaultAzureCredential picks it up).

Usage
-----
    python acr_inventory.py                       # all subscriptions, full run
    python acr_inventory.py --fast                # skip metrics + firewall calls
    python acr_inventory.py --subscriptions <id1> <id2>
    python acr_inventory.py --metric-days 30 --out acr_inventory.xlsx
"""
from __future__ import annotations

import argparse
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pandas as pd

from az_env import az_type, join_types   # shared AZ1.0 / AZ2.0 / AZ3.0 rule

# --------------------------------------------------------------------------- #
# Editable settings
# --------------------------------------------------------------------------- #
ENV_TAG_KEYS = ["environment", "env"]            # checked in this order, case-insensitive
RESOURCE_ID_TAG = "humana-resource-id"
APPLICATION_ID_TAG = "humana-application-id"

# Order matters: "preprod" is checked before "prod" so "pre-prod" is not read as prod.
# Values are compared after lowercasing and removing everything but letters/digits,
# then matched by prefix ("Prod-East" -> "prodeast" -> prod).
ENV_RULES = [
    ("preprod", ("preprod", "preprd", "pprd")),
    ("npe",     ("npe",)),
    ("prod",    ("production", "prod", "prd", "live")),
    ("stage",   ("staging", "stage", "stg")),
    ("uat",     ("uat", "useracceptance")),
    ("qa",      ("qa", "sit", "qual")),
    ("dev",     ("development", "dev", "test", "tst", "poc", "sandbox", "sbx", "lab")),
]

# Memory per cache (per shard for clustered Premium), in GB.
SKU_SIZE_GB = {
    "c0": 0.25, "c1": 1, "c2": 2.5, "c3": 6, "c4": 13, "c5": 26, "c6": 53,
    "p1": 6, "p2": 13, "p3": 26, "p4": 53, "p5": 120,
}

METRICS = {  # Azure Monitor metric name -> output column
    "usedmemorypercentage": "peak_used_memory_pct",
    "usedmemory": "peak_used_memory_gb",
    "connectedclients": "peak_connected_clients",
    "serverLoad": "peak_server_load_pct",
}

# Key metrics, read per shard (ShardId) and added up so clustered caches report the whole cache
KEY_METRICS = {  # metric -> (aggregation, output column, how to combine over time)
    "totalkeys": ("Maximum", "peak_total_keys", "max"),     # highest key count in the window
    "evictedkeys": ("Total", "evicted_keys", "sum"),        # keys evicted in the window
    "expiredkeys": ("Total", "expired_keys", "sum"),        # keys expired (TTL) in the window
}

MAX_WORKERS = 8



# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def lower(v):
    return v.lower() if isinstance(v, str) else v


def get_ci(d: dict | None, key: str):
    """Case-insensitive dict lookup that also treats '_' and '-' as the same."""
    if not d:
        return None
    norm = key.lower().replace("_", "-")
    for k, v in d.items():
        if k.lower().replace("_", "-") == norm:
            return v
    return None


def blank_to_none(v):
    if v is None:
        return None
    if isinstance(v, str) and not v.strip():
        return None
    return v


def is_true(v) -> bool:
    return str(v).strip().lower() in ("true", "yes", "1", "enabled")


def normalize_env(raw):
    """Return (normalised env, raw value). Unknown values -> 'other'; missing -> None."""
    raw = blank_to_none(raw)
    if raw is None:
        return None, None
    compact = re.sub(r"[^a-z0-9]", "", str(raw).lower())
    for env, prefixes in ENV_RULES:
        if compact.startswith(prefixes):
            return env, str(raw)
    return "other", str(raw)


def env_from_tags(tags):
    for key in ENV_TAG_KEYS:
        val = blank_to_none(get_ci(tags, key))
        if val is not None:
            return normalize_env(val)
    return None, None


MEMORY_BANDS = [  # (upper limit %, label) — a value lands in the first band it fits
    (20, "0-20%"),
    (50, "21-50%"),
    (70, "51-70%"),
    (90, "71-90%"),
    (float("inf"), "91-100%"),
]


def memory_band(pct):
    """Group peak used memory % into bands; None when there is no metric data."""
    if pct is None or pd.isna(pct):
        return None
    for limit, label in MEMORY_BANDS:
        if pct <= limit:
            return label


def approved_private_endpoints(props) -> int:
    conns = props.get("privateEndpointConnections") or []
    count = 0
    for c in conns:
        p = c.get("properties", c)
        state = (p.get("privateLinkServiceConnectionState") or {}).get("status", "")
        if str(state).lower() == "approved":
            count += 1
    return count


# --------------------------------------------------------------------------- #
# Azure collection
# --------------------------------------------------------------------------- #
class CachedCredential:
    """Wraps a credential so each token is fetched once and shared by all threads.

    AzureCliCredential starts a new `az` process for every token request and does
    not cache, so hundreds of parallel calls (metrics, firewall rules) overwhelm
    the CLI on Windows ("Failed to invoke the Azure CLI"). This fetches one token
    per scope under a lock and reuses it until 5 minutes before it expires.
    """

    def __init__(self, inner):
        import threading
        self._inner = inner
        self._lock = threading.Lock()
        self._cache = {}

    def get_token(self, *scopes, claims=None, tenant_id=None, **kwargs):
        import time
        key = (scopes, claims, tenant_id)
        with self._lock:
            tok = self._cache.get(key)
            if tok is None or tok.expires_on - 300 < time.time():
                tok = self._inner.get_token(*scopes, claims=claims,
                                            tenant_id=tenant_id, **kwargs)
                self._cache[key] = tok
            return tok

    def close(self):
        if hasattr(self._inner, "close"):
            self._inner.close()


def get_credential():
    from azure.identity import DefaultAzureCredential
    # process_timeout: give a slow Windows `az` call 60s instead of the 10s default
    return CachedCredential(DefaultAzureCredential(process_timeout=60))


def list_subscriptions(cred, only: list[str] | None) -> dict[str, str]:
    try:  # azure-mgmt-resource >= 26 moved it to azure-mgmt-resource-subscriptions
        from azure.mgmt.resource.subscriptions import SubscriptionClient
    except ImportError:  # older azure-mgmt-resource (<= 25)
        from azure.mgmt.resource import SubscriptionClient
    subs = {}
    for s in SubscriptionClient(cred).subscriptions.list():
        if only and s.subscription_id not in only:
            continue
        subs[s.subscription_id] = s.display_name
    return subs


def resource_graph(cred, subscription_ids: list[str], query: str) -> list[dict]:
    from azure.mgmt.resourcegraph import ResourceGraphClient
    from azure.mgmt.resourcegraph.models import QueryRequest, QueryRequestOptions

    client = ResourceGraphClient(cred)
    rows: list[dict] = []
    for i in range(0, len(subscription_ids), 1000):          # API limit per request
        chunk = subscription_ids[i:i + 1000]
        skip_token = None
        while True:
            opts = QueryRequestOptions(result_format="objectArray", top=1000,
                                       skip_token=skip_token)
            resp = client.resources(QueryRequest(subscriptions=chunk, query=query,
                                                 options=opts))
            rows.extend(resp.data)
            skip_token = resp.skip_token
            if not skip_token:
                break
    return rows


ACR_QUERY = """
resources
| where type =~ 'microsoft.cache/redis'
| project id, name, location, resourceGroup, subscriptionId, tags, zones, identity, properties
"""

ENTERPRISE_QUERY = """
resources
| where type =~ 'microsoft.cache/redisenterprise'
| project id, name, location, resourceGroup, subscriptionId, tags, zones, sku, identity, properties
"""


# Private endpoints that point at an Azure Cache for Redis (auto- or manual-approval)
PE_QUERY = """
resources
| where type =~ 'microsoft.network/privateendpoints'
| extend auto = iff(isnull(properties.privateLinkServiceConnections), dynamic([]),
                    properties.privateLinkServiceConnections)
| extend manual = iff(isnull(properties.manualPrivateLinkServiceConnections), dynamic([]),
                      properties.manualPrivateLinkServiceConnections)
| mv-expand c = array_concat(auto, manual)
| extend target = tolower(tostring(c.properties.privateLinkServiceId))
| where target has '/providers/microsoft.cache/redis/'
| project peId = tolower(id), peName = name, peSub = subscriptionId, peLocation = location,
          target, subnetId = tolower(tostring(properties.subnet.id)),
          dnsConfigs = properties.customDnsConfigs
"""

# Private IPs of Redis private endpoint NICs
PE_NIC_QUERY = """
resources
| where type =~ 'microsoft.network/networkinterfaces'
| where isnotempty(properties.privateEndpoint.id)
| mv-expand ipc = properties.ipConfigurations
| where tostring(ipc.properties.privateLinkConnectionProperties.groupId) =~ 'redisCache'
| project peId = tolower(tostring(properties.privateEndpoint.id)),
          ip = tostring(ipc.properties.privateIPAddress)
"""

SUBNET_QUERY = """
resources
| where type =~ 'microsoft.network/virtualnetworks'
{where}
| mv-expand s = properties.subnets
| extend prefixes = iff(isnull(s.properties.addressPrefixes), pack_array(s.properties.addressPrefix),
                        s.properties.addressPrefixes)
| project subnetId = tolower(tostring(s.id)), subnetName = tostring(s.name), vnet = name,
          vnetSub = subscriptionId, vnetLocation = location,
          prefix = tostring(prefixes[0]), prefixCount = array_length(prefixes),
          used = iff(isnull(s.properties.ipConfigurations), 0,
                     array_length(s.properties.ipConfigurations))
"""
SHARED_PE_SUBNET_PREFIX = "az3-private-endpoint-"   # 3.0 shared PE subnets, also collected
AZURE_RESERVED_IPS = 5


def subnet_size(prefix) -> int | None:
    """'10.1.2.0/27' -> 32 addresses (IPv4 only)."""
    try:
        bits = int(str(prefix).split("/")[1])
    except (IndexError, ValueError):
        return None
    return 2 ** (32 - bits) if ":" not in str(prefix) else None


def fetch_network(cred, scope_subs: list[str], acr_rows: list[dict]) -> dict:
    """Private endpoints, their IPs and subnets (with IP usage) for every cache."""
    pes = resource_graph(cred, scope_subs, PE_QUERY)
    ips: dict[str, list] = {}
    for n in resource_graph(cred, scope_subs, PE_NIC_QUERY):
        if n.get("ip"):
            ips.setdefault(n["peId"], []).append(n["ip"])
    pe_map = {}
    for p in pes:
        dns_ips = [ip for d in (p.get("dnsConfigs") or []) for ip in (d.get("ipAddresses") or [])]
        pe_map[p["peId"]] = {**p, "ips": sorted(set(ips.get(p["peId"], []) or dns_ips))}

    # subnets we need: PE subnets, VNet-injected subnets, and the 3.0 shared PE subnets
    wanted = {p["subnetId"] for p in pes if p.get("subnetId")}
    wanted |= {str((r.get("properties") or {}).get("subnetId") or "").lower()
               for r in acr_rows} - {""}
    vnet_ids = sorted({w.split("/subnets/")[0] for w in wanted})
    subnet_rows = []
    for i in range(0, len(vnet_ids), 100):
        ids = ", ".join(f"'{v}'" for v in vnet_ids[i:i + 100])
        subnet_rows += resource_graph(cred, scope_subs,
                                      SUBNET_QUERY.format(where=f"| where tolower(id) in~ ({ids})"))
    subnet_rows += resource_graph(cred, scope_subs, SUBNET_QUERY.format(where="").replace(
        "| project subnetId",
        f"| where tostring(s.name) startswith '{SHARED_PE_SUBNET_PREFIX}'\n| project subnetId"))

    subnet_map = {}
    for s in subnet_rows:
        size = subnet_size(s.get("prefix"))
        used = int(s.get("used") or 0)
        subnet_map[s["subnetId"]] = {
            **s, "total_ips": size, "used_ips": used,
            "free_ips": (size - AZURE_RESERVED_IPS - used) if size else None,
        }
    return {"pe_map": pe_map, "subnet_map": subnet_map}


def fetch_metrics(cred, rows: list[dict], days: int) -> dict[str, dict]:
    """Peak values over the last `days` days, per resource id."""
    from azure.mgmt.monitor import MonitorManagementClient

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    timespan = f"{start:%Y-%m-%dT%H:%M:%SZ}/{end:%Y-%m-%dT%H:%M:%SZ}"
    clients: dict[str, MonitorManagementClient] = {}

    def client_for(sub):
        if sub not in clients:
            clients[sub] = MonitorManagementClient(cred, sub)
        return clients[sub]

    def peak(client, rid, names):
        resp = client.metrics.list(resource_uri=rid, timespan=timespan,
                                   interval="PT1H",  # must be ISO 8601 text in azure-mgmt-monitor 7.x
                                   metricnames=",".join(names), aggregation="Maximum")
        out = {}
        for m in resp.value:
            vals = [d.maximum for ts in m.timeseries for d in ts.data
                    if d.maximum is not None]
            out[m.name.value] = max(vals) if vals else None
        return out

    def one(row):
        rid, sub = row["id"], row["subscriptionId"]
        client = client_for(sub)
        try:
            return rid, peak(client, rid, list(METRICS))
        except Exception:                          # fall back one metric at a time
            result = {}
            for name in METRICS:
                try:
                    result.update(peak(client, rid, [name]))
                except Exception as e:             # noqa: BLE001
                    result[name] = None
                    result.setdefault("_error", str(e)[:200])
            return rid, result

    def key_metrics(client, rid):
        """Per-shard key metrics, summed across shards."""
        out = {}
        for name, (agg, _, combine) in KEY_METRICS.items():
            try:
                resp = client.metrics.list(resource_uri=rid, timespan=timespan,
                                           interval="PT1H", metricnames=name,
                                           aggregation=agg, filter="ShardId eq '*'")
            except Exception:                      # noqa: BLE001 - no shard split: whole cache
                try:
                    resp = client.metrics.list(resource_uri=rid, timespan=timespan,
                                               interval="PT1H", metricnames=name,
                                               aggregation=agg)
                except Exception as e:             # noqa: BLE001
                    out[name] = None
                    out.setdefault("_error", str(e)[:200])
                    continue
            per_time: dict = {}
            attr = "maximum" if agg == "Maximum" else "total"
            for m in resp.value:
                for ts in m.timeseries:            # one series per shard
                    for d in ts.data:
                        v = getattr(d, attr)
                        if v is not None:
                            per_time[d.time_stamp] = per_time.get(d.time_stamp, 0) + v
            if not per_time:
                out[name] = None
            else:
                out[name] = max(per_time.values()) if combine == "max" else sum(per_time.values())
        return out

    def one_with_keys(row):
        rid, res = one(row)
        res = dict(res)
        keys = key_metrics(client_for(row["subscriptionId"]), rid)
        if keys.get("_error") and not res.get("_error"):
            res["_error"] = keys["_error"]
        keys.pop("_error", None)
        res.update(keys)
        return rid, res

    for sub in {r["subscriptionId"] for r in rows}:   # create clients up front
        client_for(sub)
    with ThreadPoolExecutor(MAX_WORKERS) as pool:
        results = dict(pool.map(one_with_keys, rows))

    # Report failures instead of silently leaving blank cells
    errors = {rid: r["_error"] for rid, r in results.items() if r.get("_error")}
    if errors:
        print(f"  warning: metrics failed for {len(errors)} of {len(rows)} caches. "
              f"First errors:", file=sys.stderr)
        for rid, err in list(errors.items())[:3]:
            print(f"    {rid.rsplit('/', 1)[-1]}: {err}", file=sys.stderr)
    return results


def fetch_firewall_counts(cred, rows: list[dict]) -> dict[str, int | None]:
    from azure.mgmt.redis import RedisManagementClient
    clients = {s: RedisManagementClient(cred, s) for s in {r["subscriptionId"] for r in rows}}

    def one(row):
        try:
            rules = clients[row["subscriptionId"]].firewall_rules.list(
                row["resourceGroup"], row["name"])
            return row["id"], sum(1 for _ in rules)
        except Exception:                          # noqa: BLE001
            return row["id"], None

    with ThreadPoolExecutor(MAX_WORKERS) as pool:
        return dict(pool.map(one, rows))


def fetch_linked_servers(cred, rows: list[dict]) -> dict[str, dict]:
    """Geo-replication role and partner for caches that have linked servers."""
    from azure.mgmt.redis import RedisManagementClient
    out = {}
    for row in rows:
        if not (row.get("properties") or {}).get("linkedServers"):
            continue
        client = RedisManagementClient(cred, row["subscriptionId"])
        try:
            links = list(client.linked_server.list(row["resourceGroup"], row["name"]))
        except Exception as e:                     # noqa: BLE001
            print(f"  warning: linked servers for {row['name']}: {e}", file=sys.stderr)
            continue
        if links:
            ln = links[0]
            out[row["id"]] = {
                "role": ln.server_role,                         # Primary / Secondary
                "partner_id": ln.linked_redis_cache_id,
                "partner_location": ln.linked_redis_cache_location,
            }
    return out


def fetch_enterprise_databases(cred, rows: list[dict]) -> dict[str, list]:
    from azure.mgmt.redisenterprise import RedisEnterpriseManagementClient
    out = {}
    for row in rows:
        client = RedisEnterpriseManagementClient(cred, row["subscriptionId"])
        try:
            out[row["id"]] = [db.as_dict() for db in client.databases.list_by_cluster(
                row["resourceGroup"], row["name"])]
        except Exception as e:                     # noqa: BLE001
            print(f"  warning: databases for {row['name']}: {e}", file=sys.stderr)
            out[row["id"]] = []
    return out


# --------------------------------------------------------------------------- #
# Row builders (pure functions — no Azure calls)
# --------------------------------------------------------------------------- #
def build_acr_row(r: dict, sub_names: dict, metrics: dict | None,
                  fw_counts: dict | None, geo_links: dict | None = None) -> dict:
    p = r.get("properties") or {}
    tags = r.get("tags") or {}
    cfg = p.get("redisConfiguration") or {}
    sku = p.get("sku") or {}
    tier = sku.get("name")                                  # Basic / Standard / Premium
    size = f"{sku.get('family', '')}{sku.get('capacity', '')}".lower()  # c1, p2 ...
    shards = p.get("shardCount") or 0
    size_gb = SKU_SIZE_GB.get(size)
    total_gb = size_gb * max(shards, 1) if size_gb is not None else None

    # Reserved memory (MB per shard). Azure's used-memory % is measured against
    # size minus these reservations, not against the full SKU size.
    def mb(key):
        try:
            return float(cfg.get(key))
        except (TypeError, ValueError):
            return None
    reserved_mb = mb("maxmemory-reserved")
    frag_reserved_mb = mb("maxfragmentationmemory-reserved")
    usable_gb = None
    if size_gb is not None:
        per_shard = size_gb - ((reserved_mb or 0) + (frag_reserved_mb or 0)) / 1024
        usable_gb = round(per_shard * max(shards, 1), 2)

    env, env_raw = env_from_tags(tags)

    # Persistence
    aof, rdb = is_true(cfg.get("aof-backup-enabled")), is_true(cfg.get("rdb-backup-enabled"))
    persistence = "aof+rdb" if aof and rdb else "aof" if aof else "rdb" if rdb else "none"

    # Auth
    entra = is_true(cfg.get("aad-enabled"))
    keys = not is_true(p.get("disableAccessKeyAuthentication"))
    auth = ("both" if entra and keys else "entra id" if entra
            else "access keys" if keys else "none")

    # Network
    pe_count = approved_private_endpoints(p)
    vnet_injected = bool(p.get("subnetId"))
    linked = p.get("linkedServers") or []
    geo = "passive geo-replication" if linked else "none"
    zones = r.get("zones") or []
    zonal_policy = p.get("zonalAllocationPolicy")
    zone_redundant = bool(len(zones) > 1 or str(zonal_policy).lower() == "automatic")
    fw = fw_counts.get(r["id"]) if fw_counts is not None else None

    # Microsoft's migration tool (preview) blockers
    blockers = []
    if pe_count:
        blockers.append("private endpoint")
    if vnet_injected:
        blockers.append("vnet injection")
    if linked:
        blockers.append("geo-replication")

    row = {
        # identity
        "name": r.get("name"),
        "subscription": sub_names.get(r.get("subscriptionId"), r.get("subscriptionId")),
        "subscription_id": r.get("subscriptionId"),
        "resource_group": r.get("resourceGroup"),
        "location": r.get("location"),
        # ownership
        "environment": env,
        "environment_tag_raw": env_raw,
        "humana_resource_id": blank_to_none(get_ci(tags, RESOURCE_ID_TAG)),
        "humana_application_id": blank_to_none(get_ci(tags, APPLICATION_ID_TAG)),
        # sizing
        "sku": tier,
        "size": size,
        "size_gb_per_shard": size_gb,
        "shard_count": shards or None,
        "total_memory_gb": total_gb,
        "maxmemory_reserved_mb": reserved_mb,
        "maxfragmentationmemory_reserved_mb": frag_reserved_mb,
        "usable_memory_gb": usable_gb,
        "replicas_per_primary": p.get("replicasPerPrimary") or p.get("replicasPerMaster"),
        "clustered": shards > 0,
        # resilience
        "ha_enabled": str(tier).lower() != "basic",
        "zone_redundant": zone_redundant,
        "zones": ",".join(map(str, zones)) or None,
        "geo_replication": geo,
        "geo_role": None,
        "geo_partner_name": None,
        "geo_partner_location": None,
        # data
        "data_persistence": persistence,
        "maxmemory_policy": cfg.get("maxmemory-policy") or "volatile-lru (default)",
        "keyspace_notifications": blank_to_none(cfg.get("notify-keyspace-events")),
        "redis_version": p.get("redisVersion"),
        # auth / network
        "auth": auth,
        "public_network_access": p.get("publicNetworkAccess"),
        "private_endpoints": pe_count,
        "vnet_injected": vnet_injected,
        "firewall_rules": fw,
        "non_tls_port_enabled": bool(p.get("enableNonSslPort")),
        "min_tls_version": p.get("minimumTlsVersion"),
        "managed_identity": lower((r.get("identity") or {}).get("type")) or None,
        # usage (from Azure Monitor)
        "peak_used_memory_pct": None,
        "memory_usage_band": None,
        "peak_used_memory_gb": None,
        "peak_connected_clients": None,
        "peak_server_load_pct": None,
        "peak_total_keys": None,
        "evicted_keys": None,
        "expired_keys": None,
        "avg_bytes_per_key": None,
        # migration
        "ms_tool_eligible": not blockers,
        "ms_tool_blockers": ", ".join(blockers) or None,
        "hostname": p.get("hostName"),
        "provisioning_state": p.get("provisioningState"),
        "resource_id": r.get("id"),
    }

    if metrics is not None:
        m = metrics.get(r["id"]) or {}
        for name, col in METRICS.items():
            v = m.get(name)
            if v is not None and name == "usedmemory":
                v = v / 1024 ** 3
            row[col] = round(v, 2) if isinstance(v, float) else v
    if metrics is not None:
        m = metrics.get(r["id"]) or {}
        for name, (_, col, _) in KEY_METRICS.items():
            v = m.get(name)
            row[col] = int(v) if v is not None else None
        if row.get("peak_total_keys") and row.get("peak_used_memory_gb"):
            row["avg_bytes_per_key"] = int(row["peak_used_memory_gb"] * 1024 ** 3
                                           / row["peak_total_keys"])
    row["memory_usage_band"] = memory_band(row["peak_used_memory_pct"])

    # Geo-replication partner: name from the linked-server id, role/location from the API
    if linked:
        link = (geo_links or {}).get(r["id"]) or {}
        partner_id = link.get("partner_id") or linked[0].get("id", "")
        row["geo_partner_name"] = partner_id.rstrip("/").rsplit("/", 1)[-1] or None
        row["geo_role"] = link.get("role")
        row["geo_partner_location"] = link.get("partner_location")
    return row


def _seg(resource_id: str, key: str):
    """Value after '/<key>/' in an Azure resource id (case-insensitive)."""
    parts = str(resource_id or "").split("/")
    low = [x.lower() for x in parts]
    try:
        return parts[low.index(key.lower()) + 1]
    except (ValueError, IndexError):
        return None


NETWORK_KEEP_CASE = {"Azure_Subscription_Type", "Network_Mode", "PE_Subscription_Types",
                     "VNet_Subscription_Type", "Consumer_Env_Types"}


def network_columns(r: dict, all_sub_names: dict, net: dict | None) -> dict:
    """Network detail for one cache. Lists are ';'-separated, one entry per private endpoint."""
    p = r.get("properties") or {}
    net = net or {"pe_map": {}, "subnet_map": {}}
    pe_map, subnet_map = net["pe_map"], net["subnet_map"]

    def sub_name(sid):
        return all_sub_names.get(sid) or all_sub_names.get(str(sid).lower()) or sid

    out = {"Azure_Subscription_Type": az_type(all_sub_names.get(r.get("subscriptionId")))}

    # ---- private endpoints (approved connections on the cache)
    pes = []
    for c in p.get("privateEndpointConnections") or []:
        cp = c.get("properties", c)
        state = (cp.get("privateLinkServiceConnectionState") or {}).get("status", "")
        pe_id = str((cp.get("privateEndpoint") or {}).get("id") or "")
        if str(state).lower() != "approved" or not pe_id:
            continue
        info = pe_map.get(pe_id.lower(), {})
        sid = _seg(pe_id, "subscriptions")
        subnet_id = info.get("subnetId") or ""
        sn = subnet_map.get(subnet_id, {})
        pes.append({
            "name": pe_id.rstrip("/").rsplit("/", 1)[-1],
            "sub": sub_name(sid), "type": az_type(sub_name(sid)),
            "location": info.get("peLocation") or "",
            "vnet": _seg(subnet_id, "virtualNetworks") or ("?" if not info else ""),
            "subnet": _seg(subnet_id, "subnets") or ("?" if not info else ""),
            "subnet_id": subnet_id,
            "prefix": sn.get("prefix") or "",
            "ips": ",".join(info.get("ips") or []),
            "total": sn.get("total_ips"), "used": sn.get("used_ips"), "free": sn.get("free_ips"),
        })

    # ---- VNet injection
    inj_id = str(p.get("subnetId") or "").lower()
    inj = subnet_map.get(inj_id, {})
    inj_sub = sub_name(_seg(inj_id, "subscriptions")) if inj_id else None

    out["Network_Mode"] = ("VNetInjection" if inj_id else
                           "PrivateEndpoint" if pes else "Public")

    def j(key):
        return ";".join("" if e[key] is None else str(e[key]) for e in pes) or None

    out.update({
        "PE_Names": j("name"),
        "PE_Subscriptions": j("sub"),
        "PE_Subscription_Types": j("type"),
        "PE_Locations": j("location"),
        "PE_VNets": j("vnet"),
        "PE_Subnets": j("subnet"),
        "PE_Subnet_Prefixes": j("prefix"),
        "PE_Private_IPs": j("ips"),
        "PE_Subnet_Ids": j("subnet_id"),
        "VNet_Name": _seg(inj_id, "virtualNetworks") if inj_id else None,
        "VNet_Subnet": _seg(inj_id, "subnets") if inj_id else None,
        "VNet_Subnet_Prefix": inj.get("prefix") if inj_id else None,
        "VNet_Subscription": inj_sub,
        "VNet_Subscription_Type": az_type(inj_sub) if inj_id else None,
        "VNet_Subnet_Id": inj_id or None,
    })
    types = [e["type"] for e in pes] + ([out["VNet_Subscription_Type"]] if inj_id else [])
    out["Consumer_Env_Types"] = join_types(types) or None

    # ---- subnet IP usage (one entry per PE subnet, or the injected subnet)
    usage = pes if pes else ([{"total": inj.get("total_ips"), "used": inj.get("used_ips"),
                               "free": inj.get("free_ips")}] if inj_id else [])
    for key, col in (("total", "Subnet_Total_IPs"), ("used", "Subnet_Used_IPs"),
                     ("free", "Subnet_Free_IPs")):
        out[col] = ";".join("" if u[key] is None else str(u[key]) for u in usage) or None
    return out


def subnets_sheet(net: dict | None, acr: pd.DataFrame, all_sub_names: dict) -> pd.DataFrame:
    """Every subnet found (cache PE subnets, injected subnets, 3.0 shared PE subnets)."""
    if not net:
        return pd.DataFrame()
    users: dict[str, set] = {}
    for col in ("PE_Subnet_Ids", "VNet_Subnet_Id"):
        if col not in acr:
            continue
        for name, ids in zip(acr["name"], acr[col]):
            for sid in str(ids or "").split(";"):
                if sid.strip() and sid.strip() != "nan":
                    users.setdefault(sid.strip().lower(), set()).add(str(name))
    rows = []
    for sid, sn in net["subnet_map"].items():
        sub = all_sub_names.get(sn.get("vnetSub"), sn.get("vnetSub"))
        purpose = ("3.0 shared pe subnet" if str(sn.get("subnetName", "")).lower()
                   .startswith(SHARED_PE_SUBNET_PREFIX) else
                   "redis vnet injection" if any(
                       sid == str(v).lower() for v in acr.get("VNet_Subnet_Id", [])) else
                   "redis private endpoints")
        rows.append({
            "subnet_id": sid, "subnet": sn.get("subnetName"), "vnet": sn.get("vnet"),
            "subscription": sub, "Azure_Subscription_Type": az_type(sub),
            "location": sn.get("vnetLocation"), "prefix": sn.get("prefix"),
            "extra_prefixes": (int(sn.get("prefixCount") or 1) - 1) or None,
            "total_ips": sn.get("total_ips"), "azure_reserved_ips": AZURE_RESERVED_IPS,
            "used_ips": sn.get("used_ips"), "free_ips": sn.get("free_ips"),
            "purpose": purpose, "redis_caches_using": len(users.get(sid, ())),
            "redis_cache_names": ";".join(sorted(users.get(sid, ()))) or None,
        })
    df = pd.DataFrame(rows)
    return df.sort_values(["Azure_Subscription_Type", "subscription", "vnet", "subnet"]) \
        if not df.empty else df


def build_enterprise_row(r: dict, sub_names: dict, dbs: list[dict]) -> dict:
    p = r.get("properties") or {}
    tags = r.get("tags") or {}
    sku = r.get("sku") or {}
    env, env_raw = env_from_tags(tags)
    db = dbs[0] if dbs else {}
    persist = db.get("persistence") or {}
    aof, rdb = persist.get("aof_enabled"), persist.get("rdb_enabled")
    geo = db.get("geo_replication") or {}
    linked = geo.get("linked_databases") or []
    modules = [m.get("name") for m in (db.get("modules") or [])]
    keys_auth = db.get("access_keys_authentication")
    zones = r.get("zones") or []

    return {
        "name": r.get("name"),
        "subscription": sub_names.get(r.get("subscriptionId"), r.get("subscriptionId")),
        "subscription_id": r.get("subscriptionId"),
        "resource_group": r.get("resourceGroup"),
        "location": r.get("location"),
        "environment": env,
        "environment_tag_raw": env_raw,
        "humana_resource_id": blank_to_none(get_ci(tags, RESOURCE_ID_TAG)),
        "humana_application_id": blank_to_none(get_ci(tags, APPLICATION_ID_TAG)),
        "sku": sku.get("name"),
        "capacity": sku.get("capacity"),
        "clustering_policy": db.get("clustering_policy"),
        "eviction_policy": db.get("eviction_policy"),
        "data_persistence": ("aof+rdb" if aof and rdb else "aof" if aof
                             else "rdb" if rdb else "none" if db else None),
        "geo_replication": "active geo-replication" if len(linked) > 1 else "none",
        "modules": ", ".join(filter(None, modules)) or None,
        "auth": ("access keys" if str(keys_auth).lower() != "disabled" else "entra id")
                if db else None,
        "zone_redundant": len(zones) > 1,
        "private_endpoints": approved_private_endpoints(p),
        "min_tls_version": p.get("minimumTlsVersion"),
        "redis_version": p.get("redisVersion"),
        "hostname": p.get("hostName"),
        "retires": "2027-03-31",
        "resource_id": r.get("id"),
    }


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
def lowercase_frame(df: pd.DataFrame) -> pd.DataFrame:
    for col in df.columns:
        s = df[col]
        if pd.api.types.is_bool_dtype(s) or pd.api.types.is_numeric_dtype(s):
            continue
        if col in NETWORK_KEEP_CASE:             # AZ1.0 / PrivateEndpoint stay as written
            continue
        df[col] = s.map(lower)
    return df


def build_summary(acr: pd.DataFrame, ent: pd.DataFrame) -> list[tuple[str, pd.DataFrame]]:
    blocks = []
    if not acr.empty:
        a = acr.copy()
        a["environment"] = a["environment"].fillna("(missing)")
        blocks.append(("Totals", pd.DataFrame({
            "metric": ["acr caches (basic/standard/premium)", "enterprise caches",
                       "total provisioned memory gb (acr)",
                       "missing environment tag", "missing humana-application-id",
                       "missing humana-resource-id",
                       "eligible for microsoft migration tool",
                       "blocked from microsoft migration tool"],
            "value": [len(acr), len(ent), round(acr["total_memory_gb"].sum(), 1),
                      int(acr["environment"].isna().sum()),
                      int(acr["humana_application_id"].isna().sum()),
                      int(acr["humana_resource_id"].isna().sum()),
                      int(acr["ms_tool_eligible"].sum()),
                      int((~acr["ms_tool_eligible"]).sum())],
        })))
        blocks.append(("Caches by environment and SKU",
                       pd.crosstab(a["environment"], a["sku"], margins=True,
                                   margins_name="total").reset_index()))
        blocks.append(("Memory (GB) by environment and SKU",
                       pd.crosstab(a["environment"], a["sku"], values=a["total_memory_gb"],
                                   aggfunc="sum", margins=True, margins_name="total")
                       .round(1).fillna(0).reset_index()))
        for col, title in [("auth", "Authentication"),
                           ("data_persistence", "Data persistence"),
                           ("geo_replication", "Geo-replication"),
                           ("ms_tool_blockers", "Migration tool blockers"),
                           ("maxmemory_policy", "Max memory policy"),
                           ("redis_version", "Redis version"),
                           ("subscription", "Caches per subscription")]:
            vc = (a[col].fillna("(none)").value_counts().rename_axis(col)
                  .reset_index(name="caches"))
            blocks.append((title, vc))
        if a["memory_usage_band"].notna().any():
            order = [label for _, label in MEMORY_BANDS] + ["(no data)"]
            band = a["memory_usage_band"].fillna("(no data)")
            blocks.append(("Peak memory used: caches by environment",
                           pd.crosstab(band, a["environment"], margins=True,
                                       margins_name="total")
                           .reindex(order + ["total"]).dropna(how="all").fillna(0)
                           .astype(int).rename_axis("memory_usage_band").reset_index()))
    return blocks


PREFERRED_PRIMARY_REGION = "eastus2"   # tie-breaker when Azure doesn't report geo roles


def geo_merged_view(acr: pd.DataFrame) -> pd.DataFrame:
    """One row per primary/standalone cache; geo secondaries folded into their primary.

    Adds acr_topology and the secondary's name, location, subscription and SKU.
    Passive geo-replication: primary = read/write, secondary = read-only replica.
    """
    if acr.empty:
        return acr
    rows = acr.to_dict("records")
    by_name = {}
    for r in rows:
        by_name.setdefault(str(r.get("name")), []).append(r)

    def partner_of(r):
        cands = by_name.get(str(r.get("geo_partner_name")), [])
        loc = str(r.get("geo_partner_location") or "").replace(" ", "").lower()
        for c in cands:
            if not loc or str(c.get("location")).lower() == loc:
                return c
        return cands[0] if cands else None

    def role_of(r, partner):
        role = str(r.get("geo_role") or "").lower()
        if role in ("primary", "secondary"):
            return role, "reported by azure"
        if partner is not None:
            p_role = str(partner.get("geo_role") or "").lower()
            if p_role in ("primary", "secondary"):
                return ("secondary" if p_role == "primary" else "primary"), "inferred from partner"
            mine = str(r.get("location")).lower() == PREFERRED_PRIMARY_REGION
            theirs = str(partner.get("location")).lower() == PREFERRED_PRIMARY_REGION
            if mine != theirs:
                return ("primary" if mine else "secondary"), f"assumed: {PREFERRED_PRIMARY_REGION} is primary"
            return ("primary" if str(r["name"]) <= str(partner["name"]) else "secondary"), \
                "assumed: name order"
        return "primary", "partner not in inventory"

    out = []
    for r in rows:
        tier = str(r.get("sku") or "").lower()
        geo = str(r.get("geo_replication") or "none") != "none"
        new = dict(r)
        new.update({"acr_topology": None, "geo_role_resolved": None, "geo_role_source": None,
                    "secondary_instance_name": None, "secondary_location": None,
                    "secondary_subscription": None, "secondary_sku": None,
                    "secondary_size": None, "secondary_same_size": None})
        if geo:
            partner = partner_of(r)
            role, source = role_of(r, partner)
            if role == "secondary" and partner is not None:
                continue                              # folded into its primary's row
            new["acr_topology"] = "geo-replicated (primary read/write, secondary read-only)"
            new["geo_role_resolved"], new["geo_role_source"] = role, source
            new["secondary_instance_name"] = r.get("geo_partner_name")
            if partner is not None:
                new["secondary_location"] = partner.get("location")
                new["secondary_subscription"] = partner.get("subscription")
                new["secondary_sku"] = partner.get("sku")
                new["secondary_size"] = partner.get("size")
                new["secondary_same_size"] = (partner.get("size") == r.get("size")
                                              and partner.get("shard_count") == r.get("shard_count"))
            else:
                new["secondary_location"] = r.get("geo_partner_location")
        elif tier == "basic":
            new["acr_topology"] = "standalone (single node, no replica)"
        elif r.get("clustered"):
            new["acr_topology"] = f"ha clustered ({int(r.get('shard_count') or 0)} shards)"
        else:
            new["acr_topology"] = "ha (primary + replica)"
        out.append(new)

    df = pd.DataFrame(out)
    # put the new columns right after the identity columns
    first = ["name", "acr_topology", "geo_role_resolved", "secondary_instance_name",
             "secondary_location", "secondary_subscription", "secondary_sku", "secondary_size",
             "secondary_same_size", "geo_role_source"]
    return df[first + [c for c in df.columns if c not in first]]


def write_outputs(acr: pd.DataFrame, ent: pd.DataFrame, path: str,
                  subnets: pd.DataFrame | None = None) -> None:
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    unmapped = pd.concat([acr, ent])[["environment", "environment_tag_raw"]] \
        if not (acr.empty and ent.empty) else pd.DataFrame()
    if not unmapped.empty:
        unmapped = (unmapped[unmapped["environment"] == "other"]["environment_tag_raw"]
                    .value_counts().rename_axis("environment_tag_raw")
                    .reset_index(name="caches"))

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1F4E78")
    title_font = Font(bold=True, size=12)

    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        # Summary sheet: stacked blocks
        row = 0
        blocks = build_summary(acr, ent)
        pd.DataFrame().to_excel(xw, sheet_name="summary")
        ws = xw.sheets["summary"]
        for title, df in blocks:
            ws.cell(row=row + 1, column=1, value=title).font = title_font
            df.to_excel(xw, sheet_name="summary", startrow=row + 1, index=False)
            for c in range(1, len(df.columns) + 1):
                cell = ws.cell(row=row + 2, column=c)
                cell.font, cell.fill = header_font, header_fill
            row += len(df) + 4
        ws.column_dimensions["A"].width = 42
        for c in "BCDEFG":
            ws.column_dimensions[c].width = 14

        sheets = [("acr_inventory", acr), ("enterprise_inventory", ent),
                  ("unmapped_env_tags", unmapped), ("acr_geo_merged", geo_merged_view(acr))]
        if subnets is not None:
            sheets.append(("subnets", subnets))
        for name, df in sheets:
            if df.empty:
                df = pd.DataFrame({"note": ["none found"]})
            df.to_excel(xw, sheet_name=name, index=False)
            ws = xw.sheets[name]
            ws.freeze_panes = "B2"
            ws.auto_filter.ref = ws.dimensions
            for i, col in enumerate(df.columns, 1):
                cell = ws.cell(row=1, column=i)
                cell.font, cell.fill = header_font, header_fill
                width = max([len(str(col))] + [len(str(v)) for v in df[col].head(500)])
                ws.column_dimensions[get_column_letter(i)].width = min(max(width + 2, 10), 50)

    base = path.rsplit(".", 1)[0]
    acr.to_csv(f"{base}_acr.csv", index=False)
    ent.to_csv(f"{base}_enterprise.csv", index=False)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--subscriptions", nargs="*", help="limit to these subscription ids")
    ap.add_argument("--out", default="acr_inventory.xlsx")
    ap.add_argument("--metric-days", type=int, default=30)
    ap.add_argument("--fast", action="store_true",
                    help="skip Azure Monitor metrics and firewall rule lookups")
    args = ap.parse_args()

    cred = get_credential()
    print("Listing subscriptions...")
    subs = list_subscriptions(cred, args.subscriptions)
    print(f"  {len(subs)} subscriptions")

    print("Querying Azure Resource Graph...")
    acr_rows = resource_graph(cred, list(subs), ACR_QUERY)
    ent_all = resource_graph(cred, list(subs), ENTERPRISE_QUERY)
    # redisEnterprise also holds AMR (Balanced/MemoryOptimized/...); keep legacy tiers only
    ent_rows = [r for r in ent_all
                if str((r.get("sku") or {}).get("name", "")).startswith("Enterprise")]
    print(f"  {len(acr_rows)} basic/standard/premium caches, "
          f"{len(ent_rows)} enterprise caches, "
          f"{len(ent_all) - len(ent_rows)} existing azure managed redis instances")

    metrics = fw = None
    if not args.fast and acr_rows:
        print(f"Reading peak metrics for the last {args.metric_days} days...")
        metrics = fetch_metrics(cred, acr_rows, args.metric_days)
        print("Counting firewall rules...")
        fw = fetch_firewall_counts(cred, acr_rows)

    print("Reading geo-replication links...")
    geo_links = fetch_linked_servers(cred, acr_rows)
    ent_dbs = fetch_enterprise_databases(cred, ent_rows) if ent_rows else {}

    # names of ALL readable subscriptions: consumers' PEs can sit outside --subscriptions
    all_sub_names = subs if not args.subscriptions else list_subscriptions(cred, None)
    print("Reading private endpoints and subnets...")
    net = fetch_network(cred, list(all_sub_names), acr_rows) if acr_rows else None
    if net:
        print(f"  {len(net['pe_map'])} redis private endpoints, "
              f"{len(net['subnet_map'])} subnets")

    acr = pd.DataFrame([{**build_acr_row(r, subs, metrics, fw, geo_links),
                         **network_columns(r, all_sub_names, net)} for r in acr_rows])
    ent = pd.DataFrame([build_enterprise_row(r, subs, ent_dbs.get(r["id"], []))
                        for r in ent_rows])
    if not acr.empty:
        acr = lowercase_frame(acr).sort_values(["environment", "subscription", "name"],
                                               na_position="last")
    if not ent.empty:
        ent = lowercase_frame(ent).sort_values(["environment", "subscription", "name"],
                                               na_position="last")

    write_outputs(acr, ent, args.out, subnets=subnets_sheet(net, acr, all_sub_names))
    print(f"Done: {args.out}")


if __name__ == "__main__":
    main()
