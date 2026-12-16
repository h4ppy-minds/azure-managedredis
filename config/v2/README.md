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
 
**Cross-environment access (proposed, mirrors the storage team's dual-PE template)**
- AMR lives only in AZ 3.0 (`az3-*`). AZ 1.0 (legacy) and AZ 2.0 (`fws-*`) consumers reach it through private endpoints; AMR has no VNet injection.
- **PE-2** in the 3.0 shared PE subnet (`az3-shared-pe-<region>-<env>-rg`) serves 3.0 consumers. A record in the 3.0 `privatelink.redis.azure.net` zone.
- **PE-1** in a 1.0 spoke PE subnet serves 1.0 and 2.0. Cross-subscription connection, approved by the 3.0 owner; `Microsoft.Cache` provider registered in the 1.0 subscription. A record in one `privatelink.redis.azure.net` zone shared by 1.0 and 2.0 (`cfes-cft-network-<region>-prd-rg`, linked to the mgmt and cfes-cft hubs).
- 2.0 consumers reach PE-1 over ExpressRoute transit through on-prem; there is no 2.0 PE because the shared zone can hold one A record per name.
- One PE-1 per regional AMR instance (each region has its own hostname), including both members of an active-active pair.
- Lab-validated (2026-12-15, personal subscriptions): same hostname resolved to PE-1 (10.10.2.4) from AZ 1.0 and AZ 2.0 and to PE-2 (10.30.2.4) from AZ 3.0; all three reached AMR on port 10000. Manual: https://claude.ai/artifact/AqRmVfAWaX6Yx1edykAhTb
- To verify: zone exists in both DNS domains, on-prem/Infoblox forwards `redis.azure.net`, ports 10000 (+8500–8599) open across ER and on-prem firewalls, 2.0 latency over the ER hairpin, OSS cluster behaviour through PE-1.
 
**Key dates**
- **Mar 31, 2027:** ACR Enterprise retires. Migrate the Enterprise cache first.
- **Apr 7, 2027:** all caches migrated.
 
---
 
## Production requirements (dual-PE design)
 
**Approval and clustering decisions**
- **PE-2** is auto-approved (created by the 3.0 Terraform identity, which owns the AMR).
- **PE-1** is auto-approved if its creator holds the AMR private-endpoint approval action (same Terraform identity via a provider alias, or a custom role scoped to AMR instances); otherwise the 3.0 owner approves it. The portal's "connect by resource ID or alias" path always creates a manual request.
- **Clustering is per cache, not per consumer.** `EnterpriseCluster` for any cache with AZ 2.0 consumers (one port, 10000). `OSSCluster` only for AZ 1.0-only or AZ 3.0-only caches that are clustered today, with a cluster-aware client, after a lab test. For AZ 1.0-only OSS caches, prefer PE-1 only (no PE-2) so the cache can return only one shard IP.
- **OSS discovery:** client connects on 10000, runs `CLUSTER NODES`, then opens direct shard connections to `<PE IP>:85xx` through the same private endpoint. 8500–8599 must be open end to end; ports can change, so open the whole range.
 
**Access (RBAC)**
 
| Who | Needs | Scope |
|---|---|---|
| 3.0 platform (Terraform SP) | Create AMR and PE-2; write A records | AMR RG, `az3-shared-pe-*` RG, `az3-private-dns-*` RG |
| PE-1 creator (pipeline or app team) | Create the PE; join the PE subnet | 1.0 consumer subscription RG + its spoke PE subnet |
| PE-1 creator | Write A records in the shared zone | `privatelink.redis.azure.net` in `cfes-cft-network-*-prd-rg` |
| PE-1 approval | 3.0 owner approves by hand, or the creator holds the AMR private-endpoint approval action (auto-approve) | Each AMR instance |
| 1.0 subscriptions | `Microsoft.Cache` resource provider registered | Every 1.0 subscription hosting a PE-1 |
| App identities | Data access: Entra ID access policy assignment, or access keys from Key Vault (lift-and-shift) | Each AMR instance |
| Azure Policy owners | Check DNS auto-registration policies: one that writes every Redis PE into the 3.0 zone would put PE-1 in the wrong zone | Tenant / management groups |
 
**Network**
 
| Item | Requirement |
|---|---|
| PE subnets | Free IPs in each 1.0 spoke PE subnet (PE-1) and each 3.0 shared PE subnet (PE-2) |
| Ports | TCP 10000 (+8500–8599 for OSS) from consumer subnets: NSGs, 1.0/2.0/3.0 hub firewalls, on-prem firewalls on the 2.0 path |
| Routing | 1.0 spoke PE prefix reachable from 2.0 over ExpressRoute (already true where a storage PE-1 sits in the same spoke). Nothing new to build for 2.0 |
| Hub firewall | If 1.0 traffic to PEs is inspected, enable network policies on the PE subnet so UDRs apply |
| DNS: new zone | New `privatelink.redis.azure.net` zone in the 1.0/2.0 domain (the storage zone does not cover Redis), linked to the mgmt and cfes-cft hubs |
| DNS: forwarding | On-prem/Infoblox forwards `redis.azure.net` to the right hub resolvers (confirm with DNS team) |
| DNS: no fallback | Once linked, every AMR used from 1.0/2.0 must have a PE-1 record; a cache without one won't resolve there |
| Public access | Disabled on every AMR |
| AZ 2.0 latency | Test p50/p99 from a real 2.0 VM to PE-1 over ExpressRoute before moving prod 2.0 workloads |
 
**Capacity**
 
| Item | How to size it |
|---|---|
| Instances | Count by `Azure_Subscription_Type` of consumers (capacity plan) |
| Private endpoints | Per regional instance: 1 PE-2, plus 1 PE-1 if any 1.0/2.0 consumers; double for two regions and active-active pairs |
| IPs per subnet | 1 per PE + 5 Azure-reserved per subnet; compare with free IPs and flag subnets that are short |
| AMR quota | SKU / instance quota per region in `az3-dps-npe` / `az3-dps-prd`; request increases before the waves |
| Private Link limits | Check per-VNet and per-subscription PE limits against the PE-2 count in the shared 3.0 subnet (it holds every cache's PE-2) |
| ExpressRoute bandwidth | Sum current network in/out (ACR metrics) for caches with 2.0 consumers; that traffic now transits on-prem |
| Open decision | Which 1.0 spoke hosts PE-1 for AZ 2.0-only caches |
 
---
 
## Diagrams as code (Lucidchart)
 
**Production layout diagram (matches the storage team template):** `AMR dual-PE production.drawio` (delivered in chat, 2026-12-15) has AZ 1.0 top-left, the shared 1.0/2.0 zone middle-left, AZ 2.0 bottom-left, on-prem/ExpressRoute in the middle, AZ 3.0 on the right, plus key design points and legend. Import into Lucidchart via **Import → diagrams.net** (rename to `.xml` if the extension is refused). The Mermaid blocks below are quick auto-laid-out versions.
 
Lucidchart imports Mermaid: in a Lucidchart document, open **Diagram as code** (search "diagram as code" in the left panel, or the `</>` icon), click **New diagram**, and paste one block below (without the ```` ```mermaid ```` fence lines). The code is kept plain (no styling) because Lucidchart supports a subset of Mermaid; colour and layout can be adjusted on the canvas afterwards.
 
### 1. Cross-environment access to AMR (dual-PE pattern, one region shown)
 
```mermaid
flowchart LR
    subgraph AZ1["Azure 1.0 - legacy subscriptions"]
        C1["1.0 consumer app"]
        PE1["PE-1 in 1.0 spoke PE subnet<br/>serves 1.0 and 2.0"]
        DNS12["Shared 1.0/2.0 zone privatelink.redis.azure.net<br/>cfes-cft-network-REGION-prd-rg"]
    end
    subgraph AZ2["Azure 2.0 - fws subscriptions"]
        C2["2.0 consumer app<br/>no dedicated 2.0 PE"]
    end
    subgraph ONPREM["On-premises"]
        ER["ExpressRoute and Core WAN"]
        ONDNS["On-prem DNS / Infoblox<br/>forwards redis.azure.net"]
    end
    subgraph AZ3["Azure 3.0 - az3 subscriptions"]
        AMR["Azure Managed Redis<br/>az3-dps-npe / az3-dps-prd"]
        PE2["PE-2 in az3-private-endpoint-REGION-ENV-snet<br/>RG az3-shared-pe-REGION-ENV-rg"]
        C3["3.0 consumer app"]
        DNS3["3.0 zone privatelink.redis.azure.net"]
    end
    C1 -->|"port 10000"| PE1
    C2 -->|"port 10000"| ER
    ER --> PE1
    PE1 -.->|"Private Link, cross-subscription, approved by 3.0 owner"| AMR
    C3 -->|"port 10000"| PE2
    PE2 -.->|"Private Link, auto-approved"| AMR
    DNS12 -.->|"A record to PE-1 IP"| PE1
    DNS3 -.->|"A record to PE-2 IP"| PE2
    ONDNS -.->|"conditional forward"| DNS12
```
 
### 2. Target design decision per cache
 
```mermaid
flowchart TD
    A["ACR cache from inventory"] --> B{"Geo-replicated secondary?"}
    B -->|"Yes"| B1["Covered by the primary's DR pair<br/>no new instance"]
    B -->|"No"| C["Size: Balanced, peak used memory +20%<br/>full cache +25%"]
    C --> D{"Source tier"}
    D -->|"Basic"| D1["STANDALONE, no HA<br/>NoCluster up to 25 GB"]
    D -->|"Standard / Premium"| D2["HA"]
    D -->|"Premium geo pair"| D3["DR-ActiveActive<br/>East US 2 + Central US"]
    D1 --> E["Place: prod to az3-dps-prd<br/>everything else to az3-dps-npe"]
    D2 --> E
    D3 --> E
    E --> F["PE-2 in 3.0 shared PE subnet, always"]
    F --> G{"Consumer_Env_Types"}
    G -->|"includes AZ1.0"| G1["PE-1 in today's 1.0 PE subnet"]
    G -->|"AZ2.0 only"| G2["PE-1 TBD: needs 1.0 host spoke"]
    G -->|"AZ3.0 only"| G3["No PE-1"]
    G -->|"Public or UNKNOWN"| G4["Review consumers"]
    G1 --> H{"Clustering"}
    G2 --> H
    G3 --> H
    G4 --> H
    H -->|"AZ2.0 consumers"| H1["EnterpriseCluster<br/>port 10000"]
    H -->|"OSS today, single network"| H2["OSSCluster, lab test<br/>ports 10000 + 8500-8599"]
    H -->|"otherwise"| H3["EnterpriseCluster or NoCluster<br/>port 10000"]
```
 
### 3. Migration flow (tooling to decommission)
 
```mermaid
flowchart LR
    S1["acr_inventory.py"] --> S2["amr_mapping.py"]
    S2 --> S3["amr_capacity_plan.py"]
    S2 --> S4["amr_pricing.py"]
    S3 --> P["Reserve subnets, PEs and SKUs"]
    S4 --> P
    P --> W["Self-service request<br/>onboarding JSON, PR, Terraform"]
    W --> T["Consumer tests on AMR"]
    T --> X["Cutover: new hostname, port 10000"]
    X --> Y["Decommission ACR<br/>clean Terraform state"]
    X -.->|"rollback"| R["Point app back to ACR"]
```
 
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
| `az_env.py` | (shared helper) | Subscription name → AZ type: `az3-` = AZ3.0, `fws-` = AZ2.0, else AZ1.0 |
 
Network outputs (dual-PE design): the inventory adds per-cache PE/VNet detail, `Consumer_Env_Types` and a `subnets` sheet with free IPs; the mapping adds PE-1 / PE-2 targets, DNS, approval, `Final_Clustering_Policy` and `Ports`; the capacity plan adds `pe_subnet_capacity` (need vs free IPs per target subnet) and `network_summary`.
 
Requires Reader + Monitoring Reader on the source subscriptions. Rules (headroom, thresholds, region and subscription mapping) are editable at the top of each script.
 
 