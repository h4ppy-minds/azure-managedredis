# Azure Cache for Redis (ACR) → Azure Managed Redis (AMR) Migration

**Target:** all caches migrated by **April 7, 2027**  ·  **Scope:** ~487 Basic/Standard/Premium caches + 1 Enterprise cache  ·  **Landing zones:** `az3-dps-npe`, `az3-dps-prd` (East US 2 + Central US)

---

## Migration options

| | **Option 1: Microsoft in-place tool** | **Option 2: Side-by-side + self-service (chosen)** |
|---|---|---|
| **How it works** | Pre-create AMR, the tool repoints the ACR hostname to AMR | Provision new AMR via self-service, consumers switch connection, decommission ACR |
| **Technical feasibility** | ❌ Blocked for most caches: no private endpoints, no VNet injection, no geo-replication. Preview only | ✅ Works for every cache, including private endpoint and geo-replicated ones |
| **Consumer impact** | All apps on a cache cut over at once; no per-app control | Each app moves on its own schedule; can test first |
| **Code / config changes** | None at first, but the old hostname is eventually deleted, so changes come later anyway | New hostname, port 10000 (+8500–8599 for OSS cluster), auth if moving to Entra ID |
| **Downtime** | Brief reconnect at switch; **data is not copied** (cold cache) | Near zero: new instance runs in parallel; cutover = app restart/redeploy |
| **Data migration** | Not supported | Optional: cold start (most caches), export/import RDB (Premium only), or app dual-write |
| **Rollback** | Limited | Easy: point the app back to ACR until decommission |
| **Automation** | Manual per cache, outside Terraform | ✅ Existing self-service (onboarding JSON → PR → Terraform) |
| **Operational complexity** | Low per cache, but Terraform state drift and hostnames change later | Medium: parallel run, wave tracking, consumer comms |

---

## Chosen approach: Option 2, in waves

1. **Inventory and map.** Run the scripts below to size every cache, place it in a landing zone and price it.
2. **Prepare.** Reserve subnets and SKUs, publish consumer SOPs (hostname, ports, Zscaler/firewall, Entra ID, connection pooling), and stand up a sandbox AMR.
3. **Migrate in waves.** Dev/QA → UAT/preprod → prod. Consumers raise a self-service request, test, cut over, then request decommission.
4. **Decommission.** Remove the ACR cache and clean up Terraform state.

**Target design rules**

| Source ACR | AMR topology | Clustering | HA |
|---|---|---|---|
| Basic | `STANDALONE` | `NoCluster` (≤ 25 GB) | No |
| Standard / Premium | `HA` | `EnterpriseCluster` (`OSSCluster` if clustered today) | Yes |
| Premium geo-replicated pair | `DR-ActiveActive` (one pair replaces both caches) | as above | Yes |

- **Sizing:** Balanced tier by default, sized to peak used memory + 20%. Caches that were full are sized up 25%.
- **Memory Optimized:** quiet non-prod caches of 12 GB or more.
- **Compute Optimized:** only if a sandbox load test shows the cache is CPU-bound.
- **Placement:** prod → `az3-dps-prd`, everything else → `az3-dps-npe`. Each instance gets one private endpoint in each region.

**Requirements for consumers**
- Cluster-aware client for `OSSCluster`. Any client works with `EnterpriseCluster`.
- Network: allow AMR private endpoints on port 10000 (and 8500–8599 for OSS cluster). AMR has no IP firewall rules.
- Auth: Entra ID recommended. Access keys allowed for lift-and-shift.
- Active geo-replication: no data persistence, and FLUSHALL / FLUSHDB are blocked (use the portal or CLI).

**Key dates**
- **Mar 31, 2027:** ACR Enterprise retires. Migrate the Enterprise cache first.
- **Apr 7, 2027:** all caches migrated.

---

## Tooling

```powershell
az login
python run_all.py            # runs all 4 steps in order
python run_all.py --from 2   # rerun mapping/plan/pricing without calling Azure
```

| Script | Output | Purpose |
|---|---|---|
| `acr_inventory.py` | `acr_inventory.xlsx` | All caches: SKU, tags, auth, network, geo pairs, 30-day peak memory / load / keys |
| `amr_mapping.py` | `amr_mapping.xlsx` | AMR SKU, topology, clustering, landing zone, region per cache |
| `amr_capacity_plan.py` | `amr_capacity_plan.xlsx` | Private endpoints, subnet sizes, SKUs to reserve |
| `amr_pricing.py` | `amr_pricing.xlsx` | ACR vs AMR monthly/annual cost (list prices) |

Requires Reader + Monitoring Reader on the source subscriptions. Rules (headroom, thresholds, region and subscription mapping) are editable at the top of each script.
