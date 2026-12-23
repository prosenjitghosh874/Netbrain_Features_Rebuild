# Network State for Nautobot (NetBrain replacement)

One private Nautobot app, `nautobot_network_state`, that rebuilds the NetBrain troubleshooting features the team
loses. The design is in the project doc "NetBrain replacement app for Nautobot: design".

The app ships these features, all **read-only** on devices:

| Feature | Where in Nautobot | What it does |
|---|---|---|
| Collector (feeds F1 later) | Jobs > Network State > **Collect Network State** | Cisco switches and routers: SSH to devices with the same Nornir credentials Golden Config uses, runs `show ip arp` (and per VRF), `show mac address-table`, `show interfaces status`, `show cdp neighbors detail`, `show ip route`, optionally `show running-config` / `show startup-config`. Stores a new snapshot only when a table changes, so 90 days stays small. |
| One-IP Table (F3) | Apps > Network State > **One-IP Table** | The whole table, like NetBrain's: one row per IP with LAN Segment, MAC Address, Vendor, Switch Port, Possible Switch Port, VLAN ID, DNS Name, Gateway, Description, Data Source and Data Retrieved. Search by IP, partial IP, subnet, MAC (any format or 4+ hex digits) or DNS name; "Show Unknown End System Only"; Resolve DNS per row or Resolve All DNS; Export CSV of every matching row. |
| Host location history (F3) | Apps > Network State > **Host Lookup** | One IP, MAC or DNS name: the last switch, port, VLAN and port description, then its full 90-day history. |
| IP search across configs (F4) | Apps > Network State > **Config IP Search** | Search an IP or prefix and get every device whose running config mentions it, with the line and its block (for example `interface Vlan20: ip address 10.1.20.1 255.255.255.0`), grouped as Interface, ACL, Static route, NAT, SNMP, AAA, Routing protocol, Services, Other. |
| Topology Map (NetBrain maps replacement) | Apps > Network State > **Topology Map**, or the **Topology map** button on a Location or Device page | Draws a site (with its child locations), or a device and its neighbors 1 to 3 hops out, from Nautobot cables plus the CDP and LLDP tables the collector stores. Every link is checked against both sources and coloured by how sure it is. Past dates, "what changed since", SVG, PNG and CSV export. |
| Site Health Check (NetBrain chatbot replacement) | Apps > Network State > **Site Health Check** | Type "network issue at AZ93" (or a device name, or "check STP on AZ93-CORE"), or pick a site and devices from the lists. Runs the Level 1 and Level 2 checks on every device at the site in parallel, shows alerts first, and gives a text report to paste into Google Chat. |

Also included: a **Network State** tab on each Device page (collection status, latest tables, hosts on its access
ports), list views with CSV export, a read-only REST API, and a **Purge Old State** job for the 90-day window.

**Palo Alto firewalls (PAN-OS, from 0.1.1):** the collector runs `show arp all` and `show routing route` on
devices whose platform network driver is `paloalto_panos`, so IPs behind firewalls show up in Host Lookup with the
firewall and interface that saw them. Firewall MAC tables are not used for host locations, and Panorama is skipped.
Firewalls on the Advanced Routing Engine answer `show routing route` with an error, so only their ARP is stored.
Prisma Access (cloud) has no SSH or ARP API and is not collected.

**LLDP (from 0.4.0):** the collector also runs `show lldp neighbors detail` (IOS, IOS-XE, NX-OS) and
`show lldp neighbors all` (PAN-OS), so the map sees non-Cisco neighbors and firewalls that run LLDP. A device with
LLDP switched off is skipped for LLDP only, and output the parser cannot read never fails the rest of the
device's collection. LLDP uplinks also count as uplinks for host locations, like CDP ones. If you scheduled
*Collect Network State* with data types ticked explicitly, edit the schedule and tick *LLDP neighbors*.

Not in Release 1: State Diff pages (Release 2), port bounce and SNMP write (deferred). Config diffing is covered
by Rasul's custom jobs and is not part of this app.

## Site Health Check

Replaces the NetBrain troubleshooting chatbot. Everything it runs on devices is a read-only show command or a
ping. It logs in with the same Nornir credentials as the collector and Golden Config.

**Starting a check.** Type what is going on, for example *network issue at AZ93*, *level 2 at AZ93*, *check STP on
AZ93-CORE* or *CRC errors at AZ93*. From 0.5.0 the text box is more forgiving, still with no AI and nothing sent to
an outside service:

- Site and device names may have spaces, dashes or a small typo: *zin 110*, *zin110 cor*, *az93-acess*, *zin11O*.
  When two names are equally close it asks instead of guessing.
- Symptoms pick the checks that can explain them: *wifi slow*, *internet down*, *phones choppy*, *packet loss*,
  *printer not working*. Level 2 follows if those find an alert.
- Words such as *wan*, *stp*, *flaps*, *bfd*, *qfp*, *crc*, *cpu*, *reboot*, *config*, *ping* run just those checks
  (small typos are fine: *spaning tree*). Without check words or symptoms, Level 1 runs and Level 2 follows when
  Level 1 finds an alert.
- Name an interface and a device to look at just that interface: *check utilization of Te1/1/1 on ZIN110-CORE*,
  *check Po101 and Gi1/0/48 on zin110 core*. It shows in/out use against the interface bandwidth, status, and
  errors or drops going up during the 30 s sample.
- Ask for everything to troubleshoot one device: *run all checks on ZIN110-CORE*, *troubleshoot zin110 cedge, run
  everything*, or the device's *Run all checks* button. That runs levels 1, 2 and 3. *deep dive* runs level 3 only.
- Before anything runs, the page shows what it understood (site, devices, interfaces, checks, any guesses), with
  *Run these checks* and *Change the request*.

Or pick a site, optionally devices, and the levels from the lists. A device's Network State tab has a *Run health
check* button.

| Level | Check | How | Alert when |
|---|---|---|---|
| 1 | Power cycle | `show version` | Uptime under 24 h. Shows serials (all stack members) and the last reload reason. |
| 1 | CPU and memory | `show processes cpu sorted`, `show processes memory sorted` (NX-OS `show system resources`) | CPU 70 % warning, 90 % alert; memory 80 / 90 %. Lists the top processes when high. |
| 1 | WAN bandwidth | `show interfaces` | Interfaces cabled to a circuit in Nautobot (uses the circuit's commit rate) or whose description matches `WAN, MPLS, DIA, INTERNET, ISP, BROADBAND, LTE`. 70 / 90 % of commit rate or BW; a WAN link that is down is an alert. |
| 1 | Config change | `show running-config \| include Last configuration change...` | Changed in the last 24 h (with who changed it), and running config not saved. |
| 1 | Interface errors and drops | `show interfaces`, twice, 30 s apart | CRC, input or output errors going up is an alert, drops going up a warning. Also compares with the previous run, like NetBrain did. |
| 1 | What changed since yesterday | `show interfaces status`, `show cdp neighbors detail` | CDP neighbours lost and ports that were connected 24 h ago and are not now, compared with the collector's history. Needs *Collect Network State* scheduled. |
| 2 | SD-WAN QFP drops | `show platform hardware qfp active statistics drop`, twice | Drop counters going up (100 packets in the sample is an alert). IOS-XE only. |
| 2 | SD-WAN BFD | `show sdwan bfd sessions` | A session down, reset in the last hour, or more transitions than the last run. |
| 2 | Spanning tree | `show spanning-tree detail \| include ...` | A topology change in the last 24 h, with the port it came from. (NetBrain alerted on changes from weeks ago.) |
| 2 | Interface flaps | `show logging \| include UPDOWN` | An interface went down 3 or more times in 12 h (1 or 2 is a warning). |
| 2 | Internet ping | `ping 8.8.8.8 repeat 5` | No replies is an alert; loss or RTT over 150 ms a warning. |
| 3 | Hardware | `show environment all` (NX-OS `show environment`) | A fan, power supply or temperature reports failed / bad / critical / red; an empty or yellow item is a warning. |
| 3 | Switch stack | `show switch` | A member that is not Ready; no standby in a stack. |
| 3 | Err-disabled ports | `show interfaces status err-disabled` | Any port, with the reason (bpduguard, psecure...). |
| 3 | Serious log messages | `show logging \| include -[0-3]-` | Severity 0 to 2 in the last 24 h is an alert, severity 3 a warning. Grouped by message type. Link up/down is left to the flaps check. |
| 3 | Routing neighbours | `show ip ospf neighbor`, `show ip bgp summary`, `show ip bgp [vpnv4 all] neighbors \| include ...`, `show ip eigrp neighbors` | A neighbour not up, stuck, reset in the last 24 h, or gone since the last run. For each one it then runs `show ip route <neighbour>` and `show ip route` in the same session and reports: reset reason, how often it dropped, the interface toward it and that interface's state and error counters, and the routes that used the neighbour 24 h ago (from the collector) and where each goes now. |
| 3 | Clock and NTP | `show ntp status` | Not synchronised (log times may be wrong). |
| 3 | Half duplex | `show interfaces` | A connected port running half duplex. |
| 3 | Power over Ethernet | `show power inline` | A port faulty, power-deny or err-disabled is an alert; a module using 90 % of its PoE budget a warning. |
| 3 | Spanning tree blocked ports | `show spanning-tree inconsistentports` | Any root, loop or type inconsistent port. |
| on request | Interface usage | `show interfaces`, twice | Only for interfaces named in the request. Down is an alert; use 70 / 90 % of the interface bandwidth (either direction) a warning / alert; errors going up an alert, drops a warning. |

**Read-only.** Every command goes through one function that sends only `show`, `ping` and `traceroute`
commands with no redirect to a file. Anything else is refused before it reaches the device, and a test checks
every command the checks can plan. For a second layer, give the Nornir credentials a read-only privilege level on
the devices (TACACS).

Devices that cannot be reached over SSH show as an alert with the error and the last successful collection.
Palo Alto firewalls are listed as "not built yet" for now.

Every threshold can be changed in the app config, for example:
```json
{"health_check": {"cpu_alert_pct": 85, "ping_target": "1.1.1.1", "ping_vrf": "INET",
                  "counter_sample_seconds": 30, "qfp_ignore_causes": ["SdwanImplicitAclDrop"]}}
```
The full list of keys is `DEFAULT_THRESHOLDS` in `nautobot_network_state/health/checks.py`. To add a check, add a
`Check` to `CHECKS` in that file.

Permissions: `view_healthcheckrun` to see the page and results, `add_healthcheckrun` to start a check. The *Site Health
Check* job must be enabled once under Jobs (like the other jobs). Results are kept for the retention window and
removed by *Purge Old State*.

## Topology Map

Pick a site (all its devices, child locations included), or a device and 1 to 3 hops around it. Optionally a past
date (**As of**) and a date to **Compare with**. Up to 400 devices per map.

**Where links come from, and how each one is checked.** Two independent sources are merged per port:
Nautobot cables (traced end to end through patch panels and circuits) and the newest CDP and LLDP tables the
collector stored for each device. A neighbor name is matched to a Nautobot device by full name, then by short name
without the domain (only when exactly one device has it), then by the serial in NX-OS style names
(`N9K(FOX123)`), then by management IP. Neighbors that match nothing are drawn dashed as "not in Nautobot".

| Colour | State | Meaning |
|---|---|---|
| Green | verified | Both ends report each other over CDP/LLDP, or one end does and a Nautobot cable agrees. |
| Blue | seen one side | One end reports it; the other end was not collected or does not run CDP/LLDP on that port. |
| Red | mismatch | The Nautobot cable on a port goes to a different device or port than CDP/LLDP reports. Fix the cable record or the patching. |
| Orange dashed | not seen | Cabled in Nautobot between two devices that were both collected, and neither reports it. |
| Red dotted | down | Cabled in Nautobot, and the device reports the port as notconnect, disabled or err-disabled. |
| Grey dashed | cable only | Only a Nautobot cable, and the far end has no CDP/LLDP data (circuits, devices never collected). |

A port cabled to a circuit whose CDP/LLDP neighbor is the provider's router is drawn device, circuit, provider
router, not as a mismatch. Devices with no CDP/LLDP data get a red dot, devices whose data is older than
`topology_stale_hours` (default 72) an amber dot, and the page lists both above the map. Devices with no links and
no platform (patch panels, PDUs) are left off. APs, phones and hosts are hidden unless you tick *Show APs, phones
and hosts*; then they hang under their switch.

**Stacks and port-channels (from 0.4.4).** Stack members are drawn as one switch: members of a Nautobot virtual
chassis fold into the master, and devices named `<name>-StackN` fold into `<name>` at the same location. The switch
shows "stack of N" and lists its members. Links whose ports are members of the same port-channel (Nautobot
interface *LAG*) between the same two switches are drawn as one thicker link labelled with the port-channel (Po101);
the member ports are in the link details and the links table, and the bundle takes the worst state of its members.

**Layout.** WAN circuits and outside neighbors on top, then routers, firewalls, core, distribution, access and end
devices, using the device role, then the name (`-RTR-`, `-FW-`, `-CORE-`, `-DIST-`, `-ACCESS-`...), then the model.
Wide rows wrap. Drag devices to tidy up: positions are kept in your browser for that map, and *Reset layout* forgets
them. The links table under the map lists every link, problems first.

Other layouts, picked in the form or from the list above the map (the same devices and links, arranged
differently): *Tree, top-down* (each device under the device above it, starting from the router or core; WAN
circuits above the root), *Tree, left to right*, *Circular* (rings around the root, one ring per hop) and *Organic*
(a spring layout: linked devices pull together). All are deterministic, so the same data gives the same picture.

**Saved maps.** *Save map* keeps what the map shows (site, or device and hops, and whether APs are drawn), the layout
and where every device is, including any you dragged. Tick *Attach to <site>* to list it on the site's page under
*Topology maps*. Opening a saved map draws the current links with the saved arrangement; devices added since are
placed by the layout and named in a note. *Save changes* updates it, *Save as a new map* copies it. All saved maps are
under *Apps > Network State > Saved Topology Maps*. Permissions are the usual Nautobot ones for
*saved topology map* (view, add, change, delete).

**Past dates and changes.** *As of* draws CDP/LLDP as stored at that time (90 days by default); Nautobot keeps no
cable history, so cables are not drawn for past dates. An *As of* within 15 minutes of now, or later, counts as
now (dates are read in the server time zone, often UTC), so cables stay on the map. *Compare with* marks links that appeared (NEW) or disappeared
(dotted grey) since that date. A link is only marked when the devices that report it had neighbor data on both
dates, so a device that was not collected back then does not make everything look new.

Nothing on this page touches the devices. It needs `dcim.view_device` and `view_statesnapshot`.

## How it decides where a host is

* The location comes from MAC tables on **access ports only**. A port is treated as an uplink, and ignored, when
  `show interfaces status` shows it as `trunk`, when CDP sees a switch or router on it, or when it has more than
  `max_macs_per_access_port` MACs (default 50, catches unmanaged switches). Ports with a Cisco AP or phone stay in,
  since the AP is often what people look for.
* The IP comes from ARP tables on routers, L3 switches and firewalls, joined by MAC. The device's own interface
  addresses are left out.

## One-IP Table columns

| Column | Where it comes from |
|---|---|
| LAN Segment | The connected subnet on the gateway that learned the IP (its routing table), else the interface address in its config. |
| Vendor | The MAC's OUI, from the IEEE registry bundled with `netaddr`. Randomized (locally administered) MACs show none. |
| Switch Port | Newest access-port location of the MAC, as `switch.port`. |
| Possible Switch Port | A non-trunk port with more than `max_macs_per_access_port` MACs (default 50): the host is behind it, most likely on an unmanaged switch or hub. |
| VLAN ID | From the switch port, else from a `VlanNN` gateway interface. |
| DNS Name | Reverse DNS (PTR). Filled by **Resolve DNS** on a row or the **Resolve DNS Names** job ("Resolve All DNS"). DNS servers are set in Nautobot under **Admin > Configuration**, section *Network State* (default `10.9.9.9`, from 0.4.7), or per run on the job form; a non-empty `dns_servers` list in the app config overrides both. Without servers, Nautobot Cloud's own AWS resolver answers with placeholders like `ip-10-1-2-3.ec2.internal`; from 0.4.5 those are never stored, the page warns that `dns_servers` is missing, and the job clears placeholders stored earlier. |
| Gateway | `device.interface` that holds the ARP entry, e.g. `ZUK120-CORE.Vlan20`. |
| Unknown End System | The IP is not recorded in Nautobot IPAM (NetBrain meant "not in its End System list"; this is the closest Nautobot equivalent). |

NetBrain's Map, Map VLAN Group, Add to End System and Delete row actions are not included.

## Where configs come from for Config IP Search

Golden Config is installed and backs up every device **weekly**, so by default the search uses
`GoldenConfig.backup_config` and can be up to a week old. If you tick *Running config* in the collector's data types,
the collector also captures configs itself, and for each device the search uses whichever copy is newer.
The page shows the config date on every hit.

## Install on Nautobot Cloud

1. Build the package (or download it from the pull request / release): `python -m build --sdist` gives
   `dist/nautobot_network_state-0.7.0.tar.gz`.
2. In the Nautobot Cloud console open the instance, **Apps > Install Apps > Custom > Uploaded Package**, and drop in
   the `.tar.gz`. Module name: `nautobot_network_state`.
3. In **Configure App** you can leave everything empty to use the defaults, or paste for example:
   ```json
   {"retention_days": 90, "batch_size": 100, "collect_vrf_arp": true, "command_read_timeout": 120,
    "mac_display_format": "cisco", "max_macs_per_access_port": 50,
    "dns_timeout": 2, "dns_workers": 20, "topology_stale_hours": 72}
   ```
4. Choose **Update Now**. Installing builds a new image; if the build fails the instance stays on its current image.
   Do it on a non-production instance first if you have one.
5. It needs `nautobot-plugin-nornir` (already installed, 3.2.5) and pulls `ntc-templates`, `netutils` and
   `dnspython` from PyPI.

## First run (pilot)

1. **Jobs > Jobs**: enable *Collect Network State*, *Index Config IPs*, *Purge Old State* and *Site Health Check* (Nautobot installs jobs
   disabled).
2. Run *Collect Network State* on one pilot location. Devices are picked when they have a platform with network
   driver `cisco_ios`, `cisco_xe`, `cisco_nxos` or `paloalto_panos`, a primary IP, and status Active (tick *Include inactive* to widen).
3. Check the Job log: every device you picked that was left out is listed with the reason (no primary IP,
   unsupported platform driver, status not Active, ...). Every device that failed is listed with its error, and a
   command that timed out is named with its platform; the other commands on that device are still stored
   (from 0.4.3). If a big stack or slow link times out, raise *Read timeout (seconds)* on the job form (from 0.4.6;
   it also covers Netmiko's own short waits after login). *Apps > Network State > Collection Status* shows last attempt, last success and last error per
   device.
4. Exit check from the design: look up a host you know in **Host Lookup** and compare the switch and port with
   NetBrain.
5. Run *Index Config IPs* once to index all Golden Config backups (no device access), then try **Config IP Search**.

## Schedules (suggested, adjust after the pilot run times)

| Job | Schedule | Notes |
|---|---|---|
| Collect Network State | every 4 hours | ARP, MAC, interfaces, CDP, LLDP, routes. Re-indexes changed configs at the end. |
| Index Config IPs | daily, after the Golden Config backup | Only re-indexes devices whose backup is newer. |
| Purge Old State | daily | Keeps 90 days; the newest snapshot per device and table is always kept as a baseline. |
| Resolve DNS Names | daily | Only IPs without a name, or looked up more than 7 days ago. |

At about 1,414 devices the collector works in batches of `batch_size` devices (default 100) and writes each batch
to the database before starting the next. Parallel SSH sessions per batch come from the Nornir app's runner setting
(`num_workers`), the same one Golden Config uses. The job has a 3-hour soft limit.

## Permissions

Read-only pages use the normal view permissions on the app's models: `view_hostlocation` and `view_arpentry` for
Host Lookup, `view_configipindex` for Config IP Search, `view_statesnapshot` (plus `dcim.view_device`) for the
Topology Map. Running the jobs needs the usual Job run permission.

## REST API

* `GET /api/plugins/network-state/host-locations/lookup/?q=<ip or mac>`
* `GET /api/plugins/network-state/config-ip-index/search/?q=<ip or prefix>[&containing=false]`
* Read-only lists: `host-locations/`, `arp-entries/`, `config-ip-index/`, `state-snapshots/`, `collection-status/`

## Development

```bash
python -m venv venv && . venv/bin/activate
pip install "nautobot==3.2.9" "nautobot-golden-config==3.0.8" "nautobot-plugin-nornir==3.2.5" -e .
# The suite also passes on Nautobot 3.3.0 (nautobot-plugin-nornir 3.4.0, golden-config 3.1.0).
export NAUTOBOT_CONFIG=$PWD/development/nautobot_config.py   # needs local PostgreSQL and Redis
nautobot-server migrate
nautobot-server test nautobot_network_state
```

`development/fake_ios_ssh.py` is a small SSH server that answers like a Cisco IOS switch from the test fixtures,
for checking the real Nornir and Netmiko path without a lab.
