# Azure Managed Redis outage guide for consumers

Dec 30, 2026 · Sifu

## Start here: find the first check that fails

Run the checks in order, from the same place the app runs. The first one that fails tells you which side the problem is on. If all five pass and the app still fails, the problem is in the app's code or settings.

| Check | Passes when | If it fails, look at | Who acts first |
| --- | --- | --- | --- |
| 1. DNS | The AMR hostname returns the private endpoint IP for your zone | Wrong hostname in the app, then DNS forwarding or a missing record | App team, then DNS team |
| 2. TCP | Port 10000 opens | Firewall, NSG, routing or the private endpoint | Network team |
| 3. TLS | The handshake completes on TLS 1.2 or 1.3 with a trusted certificate | TLS turned off in the client, old trust store, or a proxy inspecting traffic | App team |
| 4. Login | Redis accepts the username and password | Wrong or rotated key, wrong Entra identity | App team |
| 5. PING | Redis answers `PONG` | The Redis service | Redis support team |

One script runs all five; it is under "Prove whether the code is the problem". Do not use the network `ping` command. It is blocked by the company, so a failed ping says nothing about Redis. The Redis `PING` command in check 5 is different and works.

Then ask who else is affected:

- **Only your app, or only some of its pods:** app side. Start with recent deployments, configuration changes and key rotation.
- **Several apps in one zone, while other zones work:** network or DNS for that zone.
- **Every app using the same cache, in every zone:** the Redis service. Call the Redis support team.

## Know your network path

Every zone uses the same hostname, `<amr>.<region>.redis.azure.net`, on port 10000. The private endpoint (PE) behind that name depends on the zone. Public access is off, so there is no other way in.

```mermaid
flowchart LR
    subgraph AZ1["AZ 1.0 - legacy subscriptions"]
        A1["AZ 1.0 app"]
        PE1["PE-1<br/>serves 1.0 and 2.0"]
    end
    subgraph AZ2["AZ 2.0 - fws-* subscriptions"]
        A2["AZ 2.0 app"]
    end
    ER["ExpressRoute transit<br/>on-prem WAN, 1.0 hub"]
    subgraph AZ3["AZ 3.0 - az3-* subscriptions"]
        A3["AZ 3.0 app"]
        MESH["AVNM global mesh<br/>no on-prem hop"]
        PE2["PE-2<br/>serves 3.0"]
        AMR["Azure Managed Redis<br/>TLS, port 10000"]
    end
    A1 -->|"stays inside AZ 1.0"| PE1
    A2 --> ER
    ER --> PE1
    A3 --> MESH
    MESH --> PE2
    PE1 -->|"Private Link"| AMR
    PE2 -->|"Private Link"| AMR
    style ER fill:#e5eef9,stroke:#2a78d6,stroke-width:2px,color:#1a1a1a
```

AZ 2.0 has the longest path to AMR, through on-prem to PE-1. One region is shown.

Your subscription name tells you your zone: `az3-*` is AZ 3.0, `fws-*` is AZ 2.0, and anything else is AZ 1.0.

| Zone | DNS path | Hostname should return | If only this zone fails, suspect |
| --- | --- | --- | --- |
| AZ 1.0 | On-prem DNS, then the 1.0 hub resolver, then the shared 1.0/2.0 zone | PE-1 IP | On-prem forwarding of `redis.azure.net`; NSG or firewall in front of PE-1 |
| AZ 2.0 | Windows DNS VMs in the 2.0 hub, then the shared 1.0/2.0 zone | PE-1 IP | ExpressRoute, on-prem firewall, or the route to PE-1 |
| AZ 3.0 | Infoblox, then the common-services resolver, then the 3.0 zone | PE-2 IP | 3.0 private DNS record; the app VNet's AVNM membership |

Use the pattern of failures to narrow it down:

- **1.0 and 2.0 fail, 3.0 works:** PE-1 or the shared 1.0/2.0 DNS zone.
- **Only 2.0 fails:** the ExpressRoute and on-prem path.
- **Only 3.0 fails:** PE-2, 3.0 DNS or the AVNM mesh.
- **All three fail:** the cache itself. Call the Redis support team.

Caches with the OSS clustering policy also need ports 8500-8599 open along the whole path. Caches used from AZ 2.0 should use the Enterprise clustering policy, which needs only port 10000.

Each region has its own hostname and its own private endpoints. If the central region fails and East US 2 works, report the region as well as the zone.

## Look up your error

Read the innermost message in the stack trace; client libraries often wrap the real error in a general "cannot connect". Wording varies a little by library.

### App-side errors

The app team fixes these. The app has a wrong setting, or it reached Redis and used it incorrectly.

| Error | What it means | Fix |
| --- | --- | --- |
| `WRONGPASS invalid username-password pair` | Wrong or rotated key, a key from another cache, or a wrong or expired Entra login | Reload the current key from Key Vault and restart. For Entra, check the username is the identity's object ID |
| `NOAUTH Authentication required`, or `HELLO must be called with the client already authenticated` | The app sent no password | Check that the secret or app setting is present and not empty at runtime |
| Works, then logins fail on a regular cycle | The Entra token expired and was not refreshed | Refresh the token at least 3 minutes before it expires |
| `MOVED 12182 <ip>:85xx` | A standalone client is talking to an OSS cluster cache | Switch to the library's cluster client |
| `CLUSTER NODES` or `CLUSTER SLOTS` rejected, or "cluster cannot be connected" | A cluster client is talking to an Enterprise or non-clustered cache | Switch to the standard client |
| `CROSSSLOT Keys in request don't hash to the same slot` | One command uses keys stored on different shards | Give the keys a shared hash tag, such as `{user42}:cart`, or split the command |
| Error on `SELECT`, or `DB index is out of range` | The app uses a database other than 0 | Use database 0 and separate data with key prefixes |
| `Connection reset by peer` or `I/O error` straight after connecting | The client is not using TLS | Turn on TLS (`ssl=True`, `rediss://` or `--tls`) |
| `certificate verify failed`, `RemoteCertificateNameMismatch`, `PKIX path building failed` | The app connects by IP or `privatelink` name, has an old trust store, or a proxy replaced the certificate | Use the normal hostname and update the trust store. If the issuer is a company proxy, call the network team |
| `No such host is known` for `*.redis.cache.windows.net` | The app still uses the old Azure Cache for Redis hostname | Change the hostname and the port |
| StackExchange.Redis timeout where IOCP or WORKER `Busy` is above `Min` | The app ran out of threads | Raise the minimum thread count and remove blocking calls |

### Network errors

The app team confirms the hostname and port first, then calls the DNS or network team.

| Error | What it means | Next step |
| --- | --- | --- |
| `No such host is known`, `Name or service not known`, `NXDOMAIN` for the correct AMR name | DNS forwarding is broken, or the zone has no record for this cache | DNS team, with the `nslookup` output |
| The name returns a public IP, or another zone's PE | The query went to the wrong DNS zone | DNS team |
| `connection timed out`, `ETIMEDOUT`, `TcpTestSucceeded : False` | A firewall, NSG or route is dropping traffic | Network team, with source IP, target IP and port |
| `Connection refused` | The host answered but nothing listens on that port | Check for old ports 6379 or 6380 first |
| Port opens but the TLS handshake times out or resets | A firewall or proxy is interfering after the connection opens | Network team |
| Connects on 10000, then times out on `85xx` | OSS cluster cache with the shard ports blocked | Network team, to open 8500-8599 |

### Redis service errors

| Error | What it means | Next step |
| --- | --- | --- |
| `OOM command not allowed when used memory > 'maxmemory'` | The cache is full and cannot evict keys | Delete or expire data, then ask the Redis support team about size |
| Connections drop for a short time, then recover | Likely maintenance or a failover | Confirm the app retries. Call only if it does not recover |
| New connections rejected while existing ones work | The connection limit or connection rate was reached | Check for connection leaks, then call the Redis support team |
| Timeouts in many apps on the same cache at once | High server load or a service fault | Call the Redis support team |

## Check the app's settings

Most connection failures after moving from Azure Cache for Redis come from four settings that changed.

| Setting | Azure Cache for Redis | Azure Managed Redis |
| --- | --- | --- |
| Hostname | `<name>.redis.cache.windows.net` | `<amr>.<region>.redis.azure.net` |
| Port | 6380 | 10000 |
| Database number | 0 to 15 or higher | 0 only |
| Client type | Depends on the old cache | Must match the clustering policy |

TLS is required on every cache. Never put an IP address or a `privatelink` name in the connection string, because the certificate check will fail.

### Connection string

```text
.NET (StackExchange.Redis)
<amr>.<region>.redis.azure.net:10000,password=<key>,ssl=True,abortConnect=False

Python, Java (Lettuce), Node.js
rediss://:<url-encoded key>@<amr>.<region>.redis.azure.net:10000
```

- `rediss://` has two s's. With one, the client does not use TLS.
- In a URL, encode special characters in the key. `=` becomes `%3D`, `+` becomes `%2B` and `/` becomes `%2F`.
- Print the hostname, port and TLS setting the app loaded at startup. Never print the key.

### Username and password

- **Access key:** the username is `default` or blank, and the password is the key. This is the self-service default.
- **Entra ID:** the username is the object ID of the managed identity or service principal, not its name or client ID. The password is a token for `https://redis.azure.com/.default`. That identity must be granted access on the cache, and Entra groups are not supported.
- **After a key rotation:** restart the app if it reads the key only at startup.

### Cluster or standalone client

Find your cache's clustering policy first: it is under Properties on the cache in the Azure portal, or ask the Redis support team. Do not assume it from the old cache. Then use the matching client:

| Library | Enterprise or non-clustered | OSS cluster |
| --- | --- | --- |
| StackExchange.Redis (.NET) | `ConnectionMultiplexer` | `ConnectionMultiplexer` |
| redis-py (Python) | `redis.Redis` | `redis.RedisCluster` |
| Lettuce (Java) | `RedisClient` | `RedisClusterClient` |
| Jedis (Java) | `RedisClient` | `RedisClusterClient`, or `JedisCluster` in older versions |
| node-redis (Node.js) | `createClient` | `createCluster` |
| ioredis (Node.js) | `new Redis` | `new Redis.Cluster` |
| go-redis (Go) | `NewClient` | `NewClusterClient` |

An OSS client connects to 10000 first and then discovers the shard ports. Never hardcode an `85xx` port, because those can change.

If an OSS client passes on 10000 but fails the certificate check on `85xx`, it is probably connecting to the shard by IP. Set the client's TLS server name to the AMR hostname. Do not turn certificate checking off.

## Prove whether the code is the problem

Run this script where the app runs, with the same hostname and key. It uses only standard Python, so it bypasses your app code and Redis library. **If it passes and the app fails, the problem is in the app's code, library or settings.**

Save it as `amr_check.py`:

```python
import getpass, os, socket, ssl, sys

host = sys.argv[1]
port = int(sys.argv[2]) if len(sys.argv) > 2 else 10000
user = os.environ.get("AMR_USER", "default")   # Entra ID: the identity's object ID
key = os.environ.get("AMR_KEY") or getpass.getpass("Access key or Entra token: ")
step = "1 DNS"
try:
    ip = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
    print("PASS 1 DNS  ", host, "->", ip)
    step = "2 TCP"
    raw = socket.create_connection((ip, port), timeout=5)
    print("PASS 2 TCP   port", port)
    step = "3 TLS"
    tls = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
    print("PASS 3 TLS  ", tls.version())
    replies = tls.makefile("rb")

    def send(*args):
        out = b"*%d\r\n" % len(args)
        for a in args:
            b = a.encode()
            out += b"$%d\r\n%s\r\n" % (len(b), b)
        tls.sendall(out)
        reply = replies.readline().decode().strip()
        if not reply or reply.startswith("-"):
            raise RuntimeError(reply or "connection closed by server")
        return reply

    step = "4 AUTH"
    send("AUTH", user, key)
    print("PASS 4 AUTH  user", user)
    step = "5 PING"
    print("PASS 5 PING ", send("PING"))
except Exception as e:
    sys.exit(f"FAIL {step}: {type(e).__name__}: {e}")
```

Run it with `python3 amr_check.py <amr>.<region>.redis.azure.net`. It asks for the key without showing it. A healthy result ends with `PASS 5 PING  +PONG`. The script tests port 10000 only, so for an OSS cache also test the shard ports.

### App on AKS

Test from inside the pod. A test from your laptop or the node takes a different path.

1. Check pod health and recent errors:

```bash
kubectl get pods -n <namespace>
kubectl logs <pod> -n <namespace> --since=30m
```

2. Run the script in the failing pod, using the key the app already has. Replace `REDIS_KEY` with your app's variable name:

```bash
kubectl exec -i <pod> -n <namespace> -- sh -c 'AMR_KEY="$REDIS_KEY" python3 - <amr>.<region>.redis.azure.net' < amr_check.py
```

3. If the image has no Python, start a test pod in the same namespace from your approved registry, then run the network commands in the next section:

```bash
kubectl run amr-check -it --rm --restart=Never -n <namespace> --image=<approved-debug-image> -- sh
```

| Result | Where the problem is |
| --- | --- |
| Passes in the pod, app still fails | App code, library or settings |
| Fails in one pod, passes in another | That pod or its node: check CPU, memory and restarts |
| Fails in every pod, passes from a VM in the same VNet | The cluster: CoreDNS, network policy or egress rules |
| Fails in every pod and on the VM | Network or DNS for the zone |

### App on Azure Functions

1. Check the hosting plan. The Consumption plan cannot join a VNet, so it can never reach AMR. Flex Consumption, Elastic Premium and Dedicated plans can.
2. Check that VNet integration is active: `WEBSITE_PRIVATE_IP` should have a value at `https://<app>.scm.azurewebsites.net/Env`.
3. Test from the app's Kudu console, under Advanced Tools:

```text
Windows
nameresolver.exe <amr>.<region>.redis.azure.net
tcpping.exe <amr>.<region>.redis.azure.net:10000

Linux
curl -v https://<amr>.<region>.redis.azure.net:10000
```

On Linux, look for `Connected to` in the output, then stop the command. Redis does not speak HTTP, so any error after that line is expected. Do not rely on `nslookup` here: it does not use the VNet's DNS servers. A TCP timeout of about 21 seconds usually means a firewall.

If DNS and TCP pass, check the code:

- Create one shared Redis connection outside the function handler. Opening one per call exhausts connections under load.
- Check that the Redis app setting has a value, and that any Key Vault reference shows as resolved.
- Look in Application Insights for the inner exception.

### App on Databricks

Check the compute type first, because it decides whether port 10000 can work at all.

| Compute | Path to AMR | Known blocker |
| --- | --- | --- |
| Classic, dedicated access mode | The workspace VNet, then your zone's PE | None specific to Databricks |
| Classic, standard (shared) access mode | The workspace VNet, then your zone's PE | If the PE's IP is inside the workspace VNet's address range, only ports 53, 80, 443 and 5432 are allowed, so 10000 is blocked |
| Serverless | A separate private endpoint managed in the Databricks account console | It cannot use PE-1 or PE-2. It needs its own private endpoint rule, approved on the AMR side |

1. Save `amr_check.py` as a workspace file and run it from a notebook. This tests the driver:

```python
import os, subprocess, sys
host = "<amr>.<region>.redis.azure.net"
key = dbutils.secrets.get("<scope>", "<key-name>")
r = subprocess.run([sys.executable, "/Workspace/<path>/amr_check.py", host],
                   env={**os.environ, "AMR_KEY": key}, capture_output=True, text=True)
print(r.stdout, r.stderr)
```

2. Test the workers in a second cell. Spark code that writes to Redis from a UDF or `foreachPartition` connects from the workers, not the driver:

```python
from pyspark.sql.functions import lit, udf

@udf("string")
def check_worker(host):
    import socket
    try:
        ip = socket.gethostbyname(host)
        socket.create_connection((ip, 10000), timeout=5).close()
        return f"{socket.gethostname()}: PASS {ip}"
    except Exception as e:
        return f"{socket.gethostname()}: FAIL {e}"

spark.range(32).repartition(32).select(check_worker(lit(host)).alias("result")).distinct().show(100, False)
```

| Result | Where the problem is |
| --- | --- |
| Driver and workers pass, job still fails | Job code, Redis library or settings |
| Driver passes, workers fail | Worker networking, or compute access mode limits |
| TCP fails on standard access mode, passes on dedicated | The port restriction above. Use dedicated compute, or a PE in a peered VNet outside the workspace range |
| Fails on serverless, passes on classic | The serverless private endpoint rule is missing or not `ESTABLISHED`. Ask the Databricks admin to check it and the Redis support team to approve it |
| Fails everywhere at DNS or TCP | Network or DNS for the zone |
| Getting an Entra token fails before Redis is called | Conditional Access may be blocking sign-in from Databricks. Call the identity team, not Redis |

In job code:

- Open one connection per partition, not one per row, and send writes in pipelines. Many workers opening connections together can reach the cache's limit.
- Create the Redis client inside the function that runs on the worker. A client created on the driver cannot be sent to workers.
- Read the key from a secret scope. Never put it in the notebook.

### App running locally

A failure on your laptop does not prove that AMR or the deployed app is down. Your laptop reaches AMR through the company network, and only if that path is allowed.

| Result on your laptop | What it tells you |
| --- | --- |
| Fails at DNS or TCP | Your laptop has no route to AMR. Connect to the company network or test from a VM in the app's VNet |
| Script passes, your code fails | The code or its local settings |
| Your code works locally, fails when deployed | The deployed settings, identity or network, not the code logic |

## Check the network without ping

Use these commands when Python is not available, or when the network team asks for evidence. Run them where the app runs.

### DNS

```text
nslookup <amr>.<region>.redis.azure.net
```

| Result | Meaning |
| --- | --- |
| A `privatelink.redis.azure.net` alias and your zone's PE IP | DNS is healthy |
| `Non-existent domain` or `NXDOMAIN` | Check the spelling. If it is right, the record or the DNS forwarding is missing |
| A public IP | The query did not reach the private DNS zone |
| `DNS request timed out` | The DNS server is unreachable |

### TCP

```powershell
# Windows
Test-NetConnection -ComputerName <amr>.<region>.redis.azure.net -Port 10000
```

```bash
# Linux
nc -vz -w 5 <amr>.<region>.redis.azure.net 10000

# Linux without nc
timeout 5 bash -c '</dev/tcp/<amr>.<region>.redis.azure.net/10000' && echo open || echo blocked
```

Read only `TcpTestSucceeded`. `PingSucceeded : False` is normal here because ping is blocked.

For an OSS cache, repeat the test on the shard ports. List them with `CLUSTER NODES` and test those. An unused port between 8500 and 8599 will fail even when the network is fine.

### TLS

```bash
# Linux
openssl s_client -connect <amr>.<region>.redis.azure.net:10000 -servername <amr>.<region>.redis.azure.net </dev/null
```

```powershell
# Windows
$amr = "<amr>.<region>.redis.azure.net"
$tcp = [Net.Sockets.TcpClient]::new($amr, 10000)
$tls = [Net.Security.SslStream]::new($tcp.GetStream())
$tls.AuthenticateAsClient($amr)
$tls.SslProtocol
$tls.RemoteCertificate.Subject
$tls.RemoteCertificate.Issuer
$tcp.Close()
```

| Result | Meaning |
| --- | --- |
| `Verify return code: 0 (ok)`, or `Tls12` / `Tls13` with no error | TLS is healthy |
| The issuer is your company's proxy | Traffic is being inspected. Ask the network team for a bypass |
| `unable to get local issuer certificate` | The host's trust store is missing a root certificate |
| `protocol version` or `no protocols available` | The client is offering TLS 1.0 or 1.1. AMR accepts only 1.2 and 1.3 |
| Hangs or resets after TCP connects | A firewall or proxy is dropping the handshake |

### Login and PING

```bash
redis-cli -h <amr>.<region>.redis.azure.net -p 10000 --tls --askpass ping
```

Add `-c` for an OSS cache. `PONG` means the network, TLS, login and Redis are all working. On Windows, use WSL to get a `redis-cli` that supports TLS.

## Fix common Redis problems

These appear after the app connects successfully. The app team can fix most of them.

| Symptom | Likely cause | What to do |
| --- | --- | --- |
| Occasional timeouts on some calls | Large values, or slow commands such as `KEYS` | Use `SCAN` instead of `KEYS`, split large values, and check `SLOWLOG GET` |
| Timeouts during traffic peaks | Client CPU above 80%, thread starvation or too few connections | Check the app host first, then scale it out |
| Timeouts for every app on the cache | Server Load staying above 80% | Reduce heavy commands, then call the Redis support team about scaling |
| Keys disappear before their expiry | The cache is full and evicting keys. The self-service default is `AllKeysLRU` | Set expiry times, reduce data, or ask for a larger size |
| All data is gone | A cache without high availability restarted. Persistence is off by default | Reload from the source. Ask for the HA topology if the app cannot tolerate this |
| First call after a quiet period fails | AMR closes connections idle for 10 minutes | Set the client keepalive below 10 minutes |
| Linux app stays stuck for 13 minutes or more after a drop | Default TCP retry settings | Set `net.ipv4.tcp_retries2` to 5 |
| Connection count keeps climbing | The app opens a connection per request | Share one connection or use a pool |
| `FLUSHALL` or `FLUSHDB` rejected | The command is blocked on active geo-replicated caches | Ask the Redis support team to flush the cache |

Every app should ride out a short failover on its own. Use a 5-second connect timeout, retry with exponential backoff, and spread reconnections out so all pods do not reconnect at once.

## When to call the Redis support team

Call straight away, without finishing the checks, if production is down for several apps on the same cache. Otherwise call when one of these is true:

- DNS, TCP, TLS and login pass, but `PING` fails or times out.
- Several apps on the same cache fail at the same time, from more than one zone.
- A correct, freshly copied key is rejected.
- Connections do not recover within 15 minutes of a drop, and the app has retries and has been restarted.
- Server Load stays above 80%, the cache is full, or the connection limit is reached.
- You need a change only the team can make: size, clustering policy, access, key rotation or a flush.

Do not call the Redis support team first for these:

| Situation | Go to |
| --- | --- |
| The script passes but your app fails | Your app team |
| `WRONGPASS`, `NOAUTH`, `MOVED` or `CROSSSLOT` | Your app team, using the error tables above |
| The hostname does not resolve or returns the wrong IP | DNS team |
| Port 10000 times out | Network team |

### What to send

Copy this into the ticket. Never include the access key or a token.

```text
Business impact:
Environment (dev / qa / uat / prod):
AMR hostname:
Zone (AZ 1.0 / 2.0 / 3.0) and subscription:
App platform (AKS / Functions / Databricks and compute type / VM / local) and region:
Started at (with time zone), still happening? (yes / no):
All apps or one app? All pods or some?
Exact error, innermost message:
amr_check.py output:
Source IP and the IP the hostname resolved to:
Client library and version, cluster or standalone client:
Recent changes (deployment, key rotation, network):
```

### Contacts

| Team | Ticket queue | Urgent contact |
| --- | --- | --- |
| Redis support team | To be added | To be added |
| Network team | To be added | To be added |
| DNS team | To be added | To be added |

## Sources

Network details come from the project's AMR production architecture diagram and migration README. Redis and platform behavior comes from these pages:

- [Troubleshoot connectivity](https://learn.microsoft.com/en-us/azure/redis/troubleshoot-connectivity) and [troubleshoot timeouts](https://learn.microsoft.com/et-ee/Azure/redis/troubleshoot-timeouts)
- [Choose a clustering policy](https://learn.microsoft.com/azure/redis/choose-clustering-policy) and [architecture](https://learn.microsoft.com/azure/redis/architecture)
- [Microsoft Entra authentication](https://learn.microsoft.com/azure/redis/entra-for-authentication)
- [TLS configuration](https://learn.microsoft.com/en-us/azure/redis/tls-configuration) and [redis-cli](https://learn.microsoft.com/en-us/azure/redis/how-to-redis-cli-tool)
- [Connection resilience](https://learn.microsoft.com/en-us/azure/redis/best-practices-connection) and [server load](https://learn.microsoft.com/en-my/azUre/redis/best-practices-server-load)
- [App Service VNet integration troubleshooting](https://learn.microsoft.com/troubleshoot/azure/app-service/troubleshoot-vnet-integration-apps) and [Azure Functions networking](https://learn.microsoft.com/en-US/Azure/azure-functions/functions-networking-options)
- [Databricks standard compute limitations](https://docs.azure.cn/en-us/databricks/compute/standard-limitations), [serverless Private Link](https://learn.microsoft.com/en-in/Azure/databricks/security/network/serverless-network-security/serverless-private-link) and [private endpoint rules](https://learn.microsoft.com/en-in/azure/Databricks/security/network/serverless-network-security/manage-private-endpoint-rules)
