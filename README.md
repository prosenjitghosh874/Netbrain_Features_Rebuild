# Network State for Nautobot (NetBrain replacement, Release 1)

One private Nautobot app, `nautobot_network_state`, that rebuilds the NetBrain troubleshooting features the team
loses. The design is in the project doc "NetBrain replacement app for Nautobot: design".

Release 1 ships three things, all **read-only** on devices:

| Feature | Where in Nautobot | What it does |
|---|---|---|
| Collector (feeds F1 later) | Jobs > Network State > **Collect Network State** | Cisco switches and routers: SSH to devices with the same Nornir credentials Golden Config uses, runs `show ip arp` (and per VRF), `show mac address-table`, `show interfaces status`, `show cdp neighbors detail`, `show ip route`, optionally `show running-config` / `show startup-config`. Stores a new snapshot only when a table changes, so 90 days stays small. |
| One IP Table / MAC tracking (F3) | Apps > Network State > **Host Lookup (One IP Table)** | Search an IP or a MAC in any format (or 4+ hex digits) and get the last switch, port, VLAN and port description it was seen on, then its history. |
| IP search across configs (F4) | Apps > Network State > **Config IP Search** | Search an IP or prefix and get every device whose running config mentions it, with the line and its block (for example `interface Vlan20: ip address 10.1.20.1 255.255.255.0`), grouped as Interface, ACL, Static route, NAT, SNMP, AAA, Routing protocol, Services, Other. |

Also included: a **Network State** tab on each Device page (collection status, latest tables, hosts on its access
ports), list views with CSV export, a read-only REST API, and a **Purge Old State** job for the 90-day window.

**Palo Alto firewalls (PAN-OS, from 0.1.1):** the collector runs `show arp all` and `show routing route` on
devices whose platform network driver is `paloalto_panos`, so IPs behind firewalls show up in Host Lookup with the
firewall and interface that saw them. Firewall MAC tables are not used for host locations, and Panorama is skipped.
Firewalls on the Advanced Routing Engine answer `show routing route` with an error, so only their ARP is stored.
Prisma Access (cloud) has no SSH or ARP API and is not collected.

Not in Release 1: State Diff pages (Release 2), port bounce and SNMP write (deferred). Config diffing and the
level 1 / level 2 health checks are covered by Rasul's custom jobs and are not part of this app.

## How it decides where a host is

* The location comes from MAC tables on **access ports only**. A port is treated as an uplink, and ignored, when
  `show interfaces status` shows it as `trunk`, when CDP sees a switch or router on it, or when it has more than
  `max_macs_per_access_port` MACs (default 50, catches unmanaged switches). Ports with a Cisco AP or phone stay in,
  since the AP is often what people look for.
* The IP comes from ARP tables on routers and L3 switches, joined by MAC. The device's own interface addresses are
  left out.

## Where configs come from for Config IP Search

Golden Config is installed and backs up every device **weekly**, so by default the search uses
`GoldenConfig.backup_config` and can be up to a week old. If you tick *Running config* in the collector's data types,
the collector also captures configs itself, and for each device the search uses whichever copy is newer.
The page shows the config date on every hit.

## Install on Nautobot Cloud

1. Build the package (or download it from the pull request / release): `python -m build --sdist` gives
   `dist/nautobot_network_state-0.1.1.tar.gz`.
2. In the Nautobot Cloud console open the instance, **Apps > Install Apps > Custom > Uploaded Package**, and drop in
   the `.tar.gz`. Module name: `nautobot_network_state`.
3. In **Configure App** you can leave everything empty to use the defaults, or paste for example:
   ```json
   {"retention_days": 90, "batch_size": 100, "collect_vrf_arp": true, "command_read_timeout": 120,
    "mac_display_format": "cisco", "max_macs_per_access_port": 50}
   ```
4. Choose **Update Now**. Installing builds a new image; if the build fails the instance stays on its current image.
   Do it on a non-production instance first if you have one.
5. It needs `nautobot-plugin-nornir` (already installed, 3.2.5) and pulls `ntc-templates` and `netutils` from PyPI.

## First run (pilot)

1. **Jobs > Jobs**: enable *Collect Network State*, *Index Config IPs* and *Purge Old State* (Nautobot installs jobs
   disabled).
2. Run *Collect Network State* on one pilot location. Devices are picked when they have a platform with network
   driver `cisco_ios`, `cisco_xe`, `cisco_nxos` or `paloalto_panos`, a primary IP, and status Active (tick *Include inactive* to widen).
3. Check the Job log: every device that failed is listed with its error, and *Apps > Network State > Collection
   Status* shows last attempt, last success and last error per device.
4. Exit check from the design: look up a host you know in **Host Lookup** and compare the switch and port with
   NetBrain.
5. Run *Index Config IPs* once to index all Golden Config backups (no device access), then try **Config IP Search**.

## Schedules (suggested, adjust after the pilot run times)

| Job | Schedule | Notes |
|---|---|---|
| Collect Network State | every 4 hours | ARP, MAC, interfaces, CDP, routes. Re-indexes changed configs at the end. |
| Index Config IPs | daily, after the Golden Config backup | Only re-indexes devices whose backup is newer. |
| Purge Old State | daily | Keeps 90 days; the newest snapshot per device and table is always kept as a baseline. |

At about 1,414 devices the collector works in batches of `batch_size` devices (default 100) and writes each batch
to the database before starting the next. Parallel SSH sessions per batch come from the Nornir app's runner setting
(`num_workers`), the same one Golden Config uses. The job has a 3-hour soft limit.

## Permissions

Read-only pages use the normal view permissions on the app's models: `view_hostlocation` and `view_arpentry` for
Host Lookup, `view_configipindex` for Config IP Search. Running the jobs needs the usual Job run permission.

## REST API

* `GET /api/plugins/network-state/host-locations/lookup/?q=<ip or mac>`
* `GET /api/plugins/network-state/config-ip-index/search/?q=<ip or prefix>[&containing=false]`
* Read-only lists: `host-locations/`, `arp-entries/`, `config-ip-index/`, `state-snapshots/`, `collection-status/`

## Development

```bash
python -m venv venv && . venv/bin/activate
pip install "nautobot==3.2.9" "nautobot-golden-config==3.0.8" "nautobot-plugin-nornir==3.2.5" -e .
export NAUTOBOT_CONFIG=$PWD/development/nautobot_config.py   # needs local PostgreSQL and Redis
nautobot-server migrate
nautobot-server test nautobot_network_state
```

`development/fake_ios_ssh.py` is a small SSH server that answers like a Cisco IOS switch from the test fixtures,
for checking the real Nornir and Netmiko path without a lab.
