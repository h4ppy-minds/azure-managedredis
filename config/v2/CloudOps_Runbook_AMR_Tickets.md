# CloudOps runbook for Azure Managed Redis tickets

Dec 31, 2026 · Sifu

You do not need to know Redis to use this runbook. For each ticket, decide whether the problem is the app, the network or Redis, then send it to the right team.

## Redis in five lines

- Redis is a fast in-memory data store that apps use as a cache. Azure Managed Redis (AMR) is Microsoft's hosted version, and de_imdg (L3) runs ours.
- Every cache has a hostname, `<amr>.<region>.redis.azure.net`, and always uses port 10000 with TLS. Some caches, called OSS cluster, also need ports 8500-8599.
- Public access is off. Apps reach a cache only through a private endpoint (PE).
- Apps in AZ 1.0 and AZ 2.0 use PE-1. Apps in AZ 3.0 use PE-2. The same hostname returns a different IP depending on the zone, and that is correct.
- The caches are in the `az3-dps-npe` (non-production) and `az3-dps-prd` (production) subscriptions.

The subscription name of the app gives its zone: `az3-*` is AZ 3.0, `fws-*` is AZ 2.0, and anything else is AZ 1.0.

## Check the ticket, then route it

**If production is down for several apps on the same cache, escalate to de_imdg now.** Run the checks below while they join.

For any other ticket, make sure it includes:

- [ ] AMR hostname
- [ ] App subscription and zone (AZ 1.0, 2.0 or 3.0)
- [ ] Output of `amr_check.py`, run from where the app runs
- [ ] Exact error message and start time
- [ ] Source IP, and whether other apps are affected

If something is missing, send the ticket back with a link to the [consumer outage guide](https://claude.ai/artifact/HJiZcrHK75X6nzDwDie2UG), which contains the script.

The script runs five checks in order and stops at the first failure. Route the ticket on that result:

| Script result | Meaning | What you do |
| --- | --- | --- |
| `FAIL 1 DNS` | The hostname does not resolve | Run the DNS check below |
| `PASS 1 DNS` with an unexpected IP | Wrong DNS zone or an old record | Run the DNS check below |
| `FAIL 2 TCP` | Port 10000 is blocked | Run the private endpoint and network path checks below |
| `FAIL 3 TLS` | The secure connection failed | Certificate from a company proxy, a timeout or a reset: firewall team. Any other certificate error: back to the app team |
| `FAIL 4 AUTH` | Redis rejected the login | Back to the app team. If a freshly copied key also fails: de_imdg |
| `FAIL 5 PING` | Redis is reachable but not answering | de_imdg |
| All five pass, one app fails | The app's code or settings | Back to the app team |
| All five pass, several apps are slow or timing out | The cache may be overloaded | Run the cache health check below, then de_imdg |

Who is affected also points to the cause:

- **One app only:** the app.
- **Several apps in one zone, other zones fine:** the network or DNS for that zone.
- **Only AZ 2.0:** ExpressRoute or the on-prem network, because AZ 2.0 reaches PE-1 through on-prem.
- **Every zone:** the cache. Escalate to de_imdg.

Ignore failed `ping` results. The company blocks ping, so it always fails. Check 5 is a Redis command, not a network ping.

## Run the Azure checks

These checks only read settings. Record what you find in the ticket.

### Private endpoint

1. In the Azure portal, open the cache in `az3-dps-npe` or `az3-dps-prd`. Its resource group is named like `dps-amr-<region>-<env>-rg`.
2. Confirm the cache status is **Running**.
3. Open **Private endpoint connections** and find the endpoint for the app's zone: PE-1 for AZ 1.0 and 2.0, PE-2 for AZ 3.0.
4. Confirm its state is **Approved**.
5. Open the endpoint and write down its private IP. You need it for the next two checks.

If the cache is not running, or the endpoint is missing, pending, rejected or disconnected, escalate to de_imdg.

### DNS

Find the record named `<amr>.<region>` in the `privatelink.redis.azure.net` zone for the app's zone:

| App zone | Where the DNS zone is | Record should point to |
| --- | --- | --- |
| AZ 1.0 and 2.0 | Subscription `cfes-cft-management-hub`, resource group `cfes-cft-network-<region>-prd-rg` | PE-1 IP |
| AZ 3.0 | Resource group `az3-private-dns-<region>-<env>-rg` | PE-2 IP |

Then run this from a VM in the app's network and compare:

```text
nslookup <amr>.<region>.redis.azure.net
```

| What you find | Action |
| --- | --- |
| Record is missing, or its IP does not match the private endpoint | de_imdg. Do not add or edit it by hand |
| Record is right, but `nslookup` fails or returns a public IP | Check DNS forwarding and the zone's VNet links |
| Record and `nslookup` both match | DNS is fine. Go to the network path check |

DNS forwarding runs through on-prem DNS and the 1.0 hub resolver for AZ 1.0, Windows DNS VMs for AZ 2.0, and Infoblox and the common-services resolver for AZ 3.0.

### Network path

1. From a VM in the app's network, test the port. Read only `TcpTestSucceeded`:

```powershell
Test-NetConnection -ComputerName <amr>.<region>.redis.azure.net -Port 10000
```

2. In Network Watcher, run **Connection troubleshoot** from that VM to the private endpoint IP, using TCP and port 10000. It reports NSG blocks and missing routes. If you get a permission error, ask your Azure network admin to run it.
3. Check the path for the zone:

| App zone | Check |
| --- | --- |
| AZ 1.0 | NSGs on the app and PE subnets, route tables, peering to the VNet that holds PE-1 |
| AZ 2.0 | The same, plus ExpressRoute status and the on-prem firewall |
| AZ 3.0 | NSGs, route tables, and that the app VNet is a member of the AVNM mesh |

4. If NSGs and routes are correct, send the ticket to the firewall team with the source IP, the private endpoint IP and port 10000. For OSS cluster caches, add ports 8500-8599.

**Databricks:** if the VM test passes but a notebook fails, check the cluster's access mode. Standard (shared) mode blocks port 10000 when the private endpoint is inside the workspace VNet's address range. Send it to the Databricks admin.

### Cache health

Open the cache, then **Metrics**. Look at the hour before the problem started and keep the default aggregation. Start with CPU, because Server Load can go above 100% and is harder to read.

| Metric | Warning sign | What it means |
| --- | --- | --- |
| CPU | Stays above 80% | The cache is overloaded |
| Server Load | Stays above 80% | The cache is overloaded |
| Used Memory Percentage | Close to 100% | The cache is full |
| Evicted Keys | Rising from zero | The cache is deleting data to make room |
| Connected Clients | Climbs without dropping, or falls to near zero | Apps are leaking connections, or have lost access |

Short spikes are normal. If a warning sign lasts, add a screenshot to the ticket and escalate to de_imdg. Also check **Resource health** and Azure **Service Health** for a Microsoft outage in the region.

## Leave these actions to de_imdg

A cache is often shared, so one change can break every app that uses it. Only de_imdg does the following, even if an app team asks you:

| Action | Why it is risky |
| --- | --- |
| Regenerate an access key | Every app using that key loses access |
| Flush the cache | Deletes all data for every app |
| Scale or resize | Can drop connections during the change |
| Change the clustering policy | Can stop every app's client from working |
| Delete or recreate the cache or a private endpoint | Causes an outage and possible data loss |
| Edit a Redis DNS record by hand | Terraform manages these resources, so a manual change can be overwritten |

Never ask for an access key or token, and never paste one into a ticket. If an app team sends one, tell de_imdg so they can replace it.

## Escalate to de_imdg

Copy this into the escalation and fill in what you have. For a production outage, send it with gaps rather than wait.

```text
Severity and business impact:
AMR hostname:
Apps and zones affected:
Started at (with time zone), still happening? (yes / no):
amr_check.py output:
Exact error:
Private endpoint state and IP:
DNS record IP and nslookup result:
Port 10000 test result, and from where:
CPU, Server Load, memory, evicted keys (screenshot):
Azure Service Health issue? (yes / no):
Recent changes (network, firewall, app):
```

### Severity

Response times have not been agreed yet.

| Severity | Use when | de_imdg response time |
| --- | --- | --- |
| 1 | Production is down for several apps, or one business-critical app | To be added |
| 2 | Production is slow or failing at times, or one app is down | To be added |
| 3 | A non-production problem, a question or a planned change | To be added |

### Contacts

| Team | Handles | Ticket queue | Urgent contact |
| --- | --- | --- | --- |
| de_imdg (L3) | The cache, private endpoints, keys, Redis DNS records | To be added | To be added |
| Firewall team | Blocked ports, TLS inspection | To be added | To be added |
| Databricks admin | Cluster access mode, serverless private endpoints | To be added | To be added |
| ExpressRoute and on-prem DNS owner | The AZ 2.0 path, on-prem forwarding | To be added | To be added |

## Sources

Network names and paths come from the AMR production architecture diagram and migration README. Azure behavior comes from Microsoft Learn: [AMR metrics](https://learn.microsoft.com/en-my/azUre/redis/monitor-cache-reference), [server load guidance](https://learn.microsoft.com/en-my/azUre/redis/best-practices-server-load) and [Connection troubleshoot](https://learn.microsoft.com/lt-lt/Azure/network-watcher/connection-troubleshoot-overview).
