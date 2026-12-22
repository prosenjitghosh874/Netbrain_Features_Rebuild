"""The health checks behind the Site Health Check page.

Each check says which show commands it needs per platform and turns their output into findings. Checks are pure
Python: the job collects the output (health/runner.py), builds a DeviceContext, and calls Check.evaluate.

A finding is a dict:
    {"check": id, "status": "alert"|"warning"|"ok"|"info"|"skipped", "message": str, "details": [str],
     "metrics": {...}}
Metrics are stored with the result and handed back to the same check on the next run as ctx.previous, which is
how "previous drops 628, current drops 1077" style comparisons work across runs.

To add or replace a check (for example with another team's job), add a Check to CHECKS.
"""

import re
from dataclasses import dataclass, field
from datetime import timedelta

from . import parsers as p

ALERT, WARNING, OK, INFO, SKIPPED = "alert", "warning", "ok", "info", "skipped"
STATUS_ORDER = {ALERT: 0, WARNING: 1, INFO: 2, OK: 3, SKIPPED: 4}
STATUS_LABELS = {ALERT: "Alert", WARNING: "Warning", OK: "OK", INFO: "Info", SKIPPED: "Not applicable"}

# Defaults for app setting "health_check". Any key can be overridden in PLUGINS_CONFIG.
DEFAULT_THRESHOLDS = {
    "reboot_window_hours": 24,
    "cpu_warning_pct": 70,
    "cpu_alert_pct": 90,
    "memory_warning_pct": 80,
    "memory_alert_pct": 90,
    "wan_warning_pct": 70,
    "wan_alert_pct": 90,
    # Interfaces whose description matches are treated as WAN links, in addition to interfaces that have a
    # circuit attached in Nautobot.
    "wan_description_regex": r"WAN|MPLS|\bDIA\b|INTERNET|\bISP\b|BROADBAND|\bLTE\b",
    "config_change_window_hours": 24,
    # Seconds between the two counter samples (interface errors and QFP drops) taken in the same run.
    # 0 compares with the previous run only, like NetBrain did.
    "counter_sample_seconds": 30,
    "stp_window_hours": 24,
    "flap_window_hours": 12,
    "flap_alert_count": 3,
    "ping_target": "8.8.8.8",
    "ping_vrf": "",
    "ping_rtt_warning_ms": 150,
    "bfd_reset_window_minutes": 60,
    "qfp_alert_packets": 100,
    "qfp_ignore_causes": [],
    "changes_lookback_hours": 24,
    "log_window_hours": 24,
    # Log messages to leave out of "Serious log messages" (regex on FACILITY-SEV-MNEMONIC).
    "log_ignore_regex": r"^LINK-3-UPDOWN$",
    "neighbor_recent_hours": 24,
    "poe_warning_pct": 90,
}

_CLI_ERROR = re.compile(r"^\s*% ?(Invalid input|Incomplete command|Ambiguous command|Unknown command|"
                        r"Invalid command|Cmd exec error)", re.M)

IOS = ("cisco_ios", "cisco_xe")
IOS_NXOS = ("cisco_ios", "cisco_xe", "cisco_nxos")

SHOW_CLOCK = "show clock"
SHOW_VERSION = "show version"
SHOW_CPU = "show processes cpu sorted"
SHOW_MEMORY = "show processes memory sorted | include Processor Pool"
NXOS_RESOURCES = "show system resources"
SHOW_INTERFACES = "show interfaces"
CONFIG_HEADER = ("show running-config | include Last configuration change|NVRAM config last updated|"
                 "No configuration change")
STP_DETAIL = "show spanning-tree detail | include ieee|occurr|from|is exec"
LOG_UPDOWN = "show logging | include UPDOWN"
BFD_SESSIONS = "show sdwan bfd sessions"
QFP_DROPS = "show platform hardware qfp active statistics drop"
INTF_STATUS = {"cisco_ios": "show interfaces status", "cisco_xe": "show interfaces status",
               "cisco_nxos": "show interface status"}
CDP_DETAIL = "show cdp neighbors detail"
# Level 3: device deep-dive (all read-only show commands)
SHOW_ENVIRONMENT = {"cisco_ios": "show environment all", "cisco_xe": "show environment all",
                    "cisco_nxos": "show environment"}
SHOW_SWITCH = "show switch"
ERR_DISABLED = "show interfaces status err-disabled"
LOG_SERIOUS = "show logging | include -[0-3]-"
OSPF_NEIGHBORS = "show ip ospf neighbor"
BGP_SUMMARY = "show ip bgp summary"
EIGRP_NEIGHBORS = "show ip eigrp neighbors"
_BGP_FIELDS = "include BGP neighbor is|Description|BGP state|Last reset|Connections established|Local host"
BGP_NEIGHBORS = f"show ip bgp neighbors | {_BGP_FIELDS}"
BGP_VPN_NEIGHBORS = f"show ip bgp vpnv4 all neighbors | {_BGP_FIELDS}"
SHOW_IP_ROUTE = "show ip route"
MAX_DIAGNOSED_PEERS = 5
MAX_ROUTES_SHOWN = 15
NTP_STATUS = "show ntp status"
POWER_INLINE = "show power inline"
STP_INCONSISTENT = "show spanning-tree inconsistentports"


@dataclass
class DeviceContext:
    """Everything a check may look at for one device."""

    name: str
    platform: str
    outputs: dict  # command -> text (first sample)
    second: dict = field(default_factory=dict)  # command -> text (second sample, counter commands only)
    sample_seconds: float = 0
    thresholds: dict = field(default_factory=lambda: dict(DEFAULT_THRESHOLDS))
    previous: dict = field(default_factory=dict)  # check id -> {"metrics": {...}, "age": timedelta}
    wan_interfaces: dict = field(default_factory=dict)  # interface name -> commit rate kbps or None
    history: dict = field(default_factory=dict)  # data type -> {"rows": [...], "captured_at": datetime}
    errors: dict = field(default_factory=dict)  # command -> why it failed (timeout, session lost)
    targets: list = field(default_factory=list)  # interface names asked about ("check Te1/1/1 on X")

    def out(self, command):
        return self.outputs.get(command, "")

    def unsupported(self, command):
        """True when the device rejected the command or it was not run."""
        text = self.outputs.get(command)
        return text is None or bool(_CLI_ERROR.search(text))

    def device_now(self):
        return p.parse_clock(self.out(SHOW_CLOCK))[0]


def finding(check, status, message, details=None, metrics=None):
    return {"check": check, "status": status, "message": message, "details": list(details or []),
            "metrics": metrics or {}}


@dataclass
class Check:
    id: str
    name: str
    level: int
    platforms: tuple
    evaluate: object  # callable(Check, DeviceContext) -> list[finding]
    commands: object = None  # callable(platform, thresholds) -> [commands]
    sampled: tuple = ()  # commands that are run twice, counter_sample_seconds apart
    needs_history: bool = False
    on_request: bool = False  # only runs when asked for by id, never as part of a level
    # callable(platform, outputs, thresholds, previous) -> [commands] run in the same session after the first
    # pass, to look closer at what it found (for example the route to a BGP neighbour that is down).
    followup: object = None

    def commands_for(self, platform, thresholds):
        return list(self.commands(platform, thresholds)) if self.commands else []

    def run(self, ctx):
        if ctx.platform not in self.platforms:
            return [finding(self.id, SKIPPED, f"Not built for platform {ctx.platform or 'unknown'} yet.")]
        failed = [c for c in self.commands_for(ctx.platform, ctx.thresholds) if c in ctx.errors]
        if failed:
            return [finding(self.id, WARNING, f"Could not run '{failed[0]}', so this check was not evaluated.",
                            details=[ctx.errors[c] for c in failed])]
        missing = [c for c in self.commands_for(ctx.platform, ctx.thresholds) if ctx.unsupported(c)]
        if missing and len(missing) == len(self.commands_for(ctx.platform, ctx.thresholds)):
            return [finding(self.id, SKIPPED, f"Device does not support '{missing[0]}'.")]
        try:
            return self.evaluate(self, ctx)
        except Exception as err:  # pylint: disable=broad-except
            return [finding(self.id, WARNING, f"Could not evaluate this check: {type(err).__name__}: {err}")]


# ------------------------------------------------------------------------------------------- level 1 checks

def _reboot(check, ctx):
    info = p.parse_version(ctx.out(SHOW_VERSION))
    if info["uptime"] is None:
        return [finding(check.id, WARNING, "Could not read the uptime from 'show version'.")]
    window = timedelta(hours=ctx.thresholds["reboot_window_hours"])
    serials = ", ".join(info["serials"]) or "unknown"
    metrics = {"uptime_seconds": int(info["uptime"].total_seconds())}
    details = [f"Serial: {serials}", f"Uptime: {info['uptime_text']}"]
    if info["reload_reason"]:
        details.append(f"Last reload reason: {info['reload_reason']}")
    if info["uptime"] < window:
        return [finding(check.id, ALERT, f"Rebooted {p.human_duration(info['uptime'])} ago "
                        f"(within the last {ctx.thresholds['reboot_window_hours']} hours).", details, metrics)]
    return [finding(check.id, OK, f"Not rebooted in the last {ctx.thresholds['reboot_window_hours']} hours. "
                    f"Uptime {info['uptime_text']}.", details, metrics)]


def _cpu_memory_commands(platform, _thresholds):
    return [NXOS_RESOURCES] if platform == "cisco_nxos" else [SHOW_CPU, SHOW_MEMORY]


def _level(value, warning, alert):
    if value is None:
        return WARNING
    if value >= alert:
        return ALERT
    if value >= warning:
        return WARNING
    return OK


def _cpu_memory(check, ctx):
    t = ctx.thresholds
    cpu_text = ctx.out(NXOS_RESOURCES if ctx.platform == "cisco_nxos" else SHOW_CPU)
    mem_text = ctx.out(NXOS_RESOURCES if ctx.platform == "cisco_nxos" else SHOW_MEMORY)
    cpu, mem = p.parse_cpu(cpu_text), p.parse_memory(mem_text)
    results = []
    busiest = max(v for v in (cpu["five_min"], cpu["one_min"]) if v is not None) if cpu["five_min"] is not None \
        else None
    status = _level(busiest, t["cpu_warning_pct"], t["cpu_alert_pct"])
    if busiest is None:
        results.append(finding(check.id, WARNING, "Could not read CPU usage."))
    else:
        details = [f"5 sec {cpu['five_sec']}%, 1 min {cpu['one_min']}%, 5 min {cpu['five_min']}%"]
        if status != OK:
            details += [f"Top process: {row['process']} ({row['five_min']}% over 5 min)" for row in cpu["top"]]
        word = {OK: "normal", WARNING: "high", ALERT: "very high"}[status]
        results.append(finding(check.id, status, f"CPU usage is {busiest}%, which is {word}.", details,
                               {"cpu_five_min": cpu["five_min"]}))
    status = _level(mem["percent"], t["memory_warning_pct"], t["memory_alert_pct"])
    if mem["percent"] is None:
        results.append(finding(check.id, WARNING, "Could not read memory usage."))
    else:
        word = {OK: "normal", WARNING: "high", ALERT: "very high"}[status]
        results.append(finding(check.id, status, f"Memory usage is {mem['percent']}%, which is {word}.",
                               metrics={"memory_pct": mem["percent"]}))
    return results


def _sample(ctx, command):
    """Second sample if one was taken, else the first."""
    return ctx.second.get(command) or ctx.out(command)


def wan_interfaces(ctx, interfaces):
    """{name: commit_kbps|None}: interfaces with a circuit in Nautobot plus those whose description looks like WAN."""
    wanted = dict(ctx.wan_interfaces)
    pattern = re.compile(ctx.thresholds["wan_description_regex"], re.I) if ctx.thresholds["wan_description_regex"] \
        else None
    for name, row in interfaces.items():
        if name in wanted:
            continue
        if pattern and row["description"] and pattern.search(row["description"]) and "." not in name:
            wanted[name] = None
    return wanted


def _wan_bandwidth(check, ctx):
    t = ctx.thresholds
    interfaces = p.parse_interfaces(_sample(ctx, SHOW_INTERFACES))
    wan = wan_interfaces(ctx, interfaces)
    if not wan:
        return [finding(check.id, SKIPPED, "No WAN interfaces found (no circuit in Nautobot and no description "
                        "matching the WAN pattern).")]
    results = []
    for name in sorted(wan):
        row = interfaces.get(name)
        if not row:
            continue
        label = f"Interface {name}" + (f" - {row['description']}" if row["description"] else "")
        if row["status"] != "up":
            results.append(finding(check.id, ALERT, f"{label} is {row['status']}, line protocol {row['protocol']}."))
            continue
        commit = wan[name]
        capacity = commit or row["bandwidth_kbps"]
        peak = max(row["in_bps"] or 0, row["out_bps"] or 0)
        details = [f"BW: {row['bandwidth_kbps']} Kbit/sec" + (f", circuit commit rate {commit} Kbit/sec" if commit
                                                              else ""),
                   f"Input rate: {row['in_bps']} bits/sec", f"Output rate: {row['out_bps']} bits/sec"]
        if not capacity:
            results.append(finding(check.id, INFO, f"{label}: no bandwidth to compare against.", details))
            continue
        pct = round(peak * 100 / (capacity * 1000), 1)
        status = _level(pct, t["wan_warning_pct"], t["wan_alert_pct"])
        word = {OK: "good", WARNING: "high", ALERT: "very high"}[status]
        results.append(finding(check.id, status, f"{label}: BW usage {word} ({pct}% of "
                               f"{'commit rate' if commit else 'interface bandwidth'}).", details,
                               {name: pct}))
    return results or [finding(check.id, SKIPPED, "WAN interfaces from Nautobot were not found on the device.")]


def _config_change(check, ctx):
    header = p.parse_config_header(ctx.out(CONFIG_HEADER))
    now = ctx.device_now()
    window = timedelta(hours=ctx.thresholds["config_change_window_hours"])
    if header["no_change_since_restart"] and not header["last_change"]:
        return [finding(check.id, OK, "No config change since the last restart.")]
    if not header["last_change"]:
        return [finding(check.id, INFO, "The running config does not show a last-change time.")]
    by = f" by {header['changed_by']}" if header["changed_by"] else ""
    when = header["last_change"].strftime("%Y-%m-%d %H:%M")
    results = []
    if now is not None:
        age = now - header["last_change"]
        if age < window:
            results.append(finding(check.id, WARNING, f"Config changed {p.human_duration(age)} ago{by} "
                                   f"(device time {when}).",
                                   ["Compare configs with the config diff tool to see what changed."]))
        else:
            results.append(finding(check.id, OK, f"No config change in the last "
                                   f"{ctx.thresholds['config_change_window_hours']} hours (last change {when}{by})."))
    else:
        results.append(finding(check.id, INFO, f"Last config change at {when}{by} (device clock not readable)."))
    if header["saved"] and header["last_change"] > header["saved"] + timedelta(minutes=1):
        results.append(finding(check.id, WARNING, "Running config has unsaved changes (changed after the last "
                               f"'write memory' at {header['saved']:%Y-%m-%d %H:%M})."))
    return results


_COUNTER_LABELS = {"crc": "CRC errors", "input_errors": "Input errors", "output_errors": "Output errors",
                   "output_drops": "Output drops", "input_drops": "Input queue drops"}
_ERROR_COUNTERS = ("crc", "input_errors", "output_errors")


def _counters(interfaces):
    """{intf: {counter: value}} keeping only non-zero values, to keep stored metrics small."""
    out = {}
    for name, row in interfaces.items():
        values = {k: row[k] for k in _COUNTER_LABELS if row.get(k)}
        if values:
            out[name] = values
    return out


def _increase_finding(check, name, row, changes, period):
    """One finding per interface listing every counter that went up."""
    status = ALERT if any(key in _ERROR_COUNTERS for key, _, _ in changes) else WARNING
    desc = f" ({row['description']})" if row.get("description") else ""
    parts = [f"{_COUNTER_LABELS[key]} {old} to {new}" for key, old, new in changes]
    return finding(check.id, status, f"{name}{desc}: {', '.join(parts)} {period}.")


def _interface_errors(check, ctx):
    first = p.parse_interfaces(ctx.out(SHOW_INTERFACES))
    if not first:
        return [finding(check.id, WARNING, "Could not read 'show interfaces'.")]
    second = p.parse_interfaces(ctx.second[SHOW_INTERFACES]) if ctx.second.get(SHOW_INTERFACES) else None
    latest = second or first
    current = _counters(latest)
    results, live_names = [], set()
    if second:
        for name, row in second.items():
            before = first.get(name, {})
            changes = [(key, before.get(key) or 0, row.get(key) or 0) for key in _COUNTER_LABELS
                       if (row.get(key) or 0) > (before.get(key) or 0)]
            if changes:
                live_names.add(name)
                results.append(_increase_finding(check, name, row, changes,
                                                 f"in {int(ctx.sample_seconds)} seconds (increasing now)"))
    previous = ctx.previous.get(check.id)
    if previous:
        old_counters = previous["metrics"].get("counters", {})
        since = f"since the last check {p.human_duration(previous['age'])} ago"
        for name, values in current.items():
            if name in live_names:
                continue
            old_values = old_counters.get(name, {})
            if any(values.get(key, 0) < old for key, old in old_values.items()):
                results.append(finding(check.id, INFO, f"{name}: counters were cleared since the last check."))
                continue
            changes = [(key, old_values.get(key, 0), new) for key, new in values.items()
                       if new > old_values.get(key, 0)]
            if changes:
                results.append(_increase_finding(check, name, latest[name], changes, since))
    if not results:
        note = f"in {int(ctx.sample_seconds)} seconds" if second else ""
        if previous:
            note = (note + " or " if note else "") + f"since the last check {p.human_duration(previous['age'])} ago"
        if not note:
            note = "(first run: counters saved, the next run will compare against them)"
        results.append(finding(check.id, OK, f"No interface errors or drops increasing {note}."))
    results = sort_findings(results)
    results[0]["metrics"] = {"counters": current}
    return results


def _rate(bps):
    if bps is None:
        return "unknown"
    for unit, size in (("Gbit/s", 1e9), ("Mbit/s", 1e6), ("kbit/s", 1e3)):
        if bps >= size:
            return f"{bps / size:.1f} {unit}"
    return f"{bps} bit/s"


def _interface_usage(check, ctx):
    """One finding per interface asked about: status, in/out use against its bandwidth, errors and drops."""
    from netutils.interface import canonical_interface_name  # pylint: disable=import-outside-toplevel

    if not ctx.targets:
        return [finding(check.id, SKIPPED, "No interface named. Type it in the request, for example: "
                        "check Te1/1/1 on ZIN110-CORE.")]
    first = p.parse_interfaces(ctx.out(SHOW_INTERFACES))
    if not first:
        return [finding(check.id, WARNING, "Could not read 'show interfaces'.")]
    second = p.parse_interfaces(ctx.second[SHOW_INTERFACES]) if ctx.second.get(SHOW_INTERFACES) else {}

    def key(name):
        try:
            return canonical_interface_name(name).lower()
        except Exception:  # pylint: disable=broad-except
            return name.lower()

    by_key = {key(name): name for name in first}
    t = ctx.thresholds
    results, metrics = [], {}
    for target in ctx.targets:
        name = by_key.get(key(target))
        if not name:
            close = [n for n in first if key(n).endswith(key(target)[-5:])][:3]
            results.append(finding(check.id, WARNING, f"{target} was not found on this device.",
                                   [f"Similar names: {', '.join(close)}"] if close else []))
            continue
        row = second.get(name) or first[name]
        label = name + (f" ({row['description']})" if row["description"] else "")
        bw = row["bandwidth_kbps"]
        details = [f"Status: {row['status']}, line protocol {row['protocol']}",
                   f"Bandwidth: {_rate(bw * 1000) if bw else 'unknown'}",
                   f"Input: {_rate(row['in_bps'])}", f"Output: {_rate(row['out_bps'])}",
                   "Rates are the device's own average (load-interval, 5 minutes unless changed)."]
        if row["status"] != "up" or row["protocol"] != "up":
            results.append(finding(check.id, ALERT, f"{label} is {row['status']}, line protocol {row['protocol']}.",
                                   details))
            continue
        pct_in = round((row["in_bps"] or 0) * 100 / (bw * 1000), 1) if bw else None
        pct_out = round((row["out_bps"] or 0) * 100 / (bw * 1000), 1) if bw else None
        changes = []
        if second.get(name):
            before = first[name]
            changes = [(k, before.get(k) or 0, second[name].get(k) or 0) for k in _COUNTER_LABELS
                       if (second[name].get(k) or 0) > (before.get(k) or 0)]
        for k, old, new in changes:
            details.append(f"{_COUNTER_LABELS[k]}: {old} to {new} in {int(ctx.sample_seconds)} seconds")
        totals = [f"{_COUNTER_LABELS[k]} {row.get(k)}" for k in _COUNTER_LABELS if row.get(k)]
        if totals:
            details.append("Counters since last clear: " + ", ".join(totals))
        peak = max(p_ for p_ in (pct_in, pct_out) if p_ is not None) if bw else None
        status = _level(peak, t["wan_warning_pct"], t["wan_alert_pct"]) if peak is not None else INFO
        if any(k in _ERROR_COUNTERS for k, _, _ in changes):
            status = ALERT
        elif changes and status == OK:
            status = WARNING
        usage = (f"in {_rate(row['in_bps'])} ({pct_in}%), out {_rate(row['out_bps'])} ({pct_out}%) of "
                 f"{_rate(bw * 1000)}" if bw else f"in {_rate(row['in_bps'])}, out {_rate(row['out_bps'])}")
        tail = ("; errors or drops increasing" if changes else
                f"; no errors or drops in {int(ctx.sample_seconds)} seconds" if second.get(name) else "")
        results.append(finding(check.id, status, f"{label}: {usage}{tail}.", details))
        metrics[name] = {"in_pct": pct_in, "out_pct": pct_out, "in_bps": row["in_bps"], "out_bps": row["out_bps"]}
    results = sort_findings(results)
    if results:
        results[0]["metrics"] = metrics
    return results


def _changes_commands(platform, _thresholds):
    return [INTF_STATUS[platform], CDP_DETAIL]


def _changes_since_yesterday(check, ctx):
    from ..collector.profiles import normalize_cdp, normalize_interfaces, parse  # pylint: disable=import-outside-toplevel

    hours = ctx.thresholds["changes_lookback_hours"]
    intf_cmd = INTF_STATUS[ctx.platform]
    ntc = "cisco_nxos" if ctx.platform == "cisco_nxos" else "cisco_ios"
    old_intf, old_cdp = ctx.history.get("interfaces"), ctx.history.get("cdp")
    if not old_intf and not old_cdp:
        return [finding(check.id, INFO, f"No stored state from {hours} hours ago to compare with. Schedule the "
                        "Collect Network State job to get this comparison.")]
    results = []
    if old_cdp and not ctx.unsupported(CDP_DETAIL):
        now_cdp = normalize_cdp(parse(ntc, CDP_DETAIL, ctx.out(CDP_DETAIL)))
        key = lambda r: (r["local_port"], r["neighbor"].split(".")[0].lower())  # noqa: E731
        current = {key(r) for r in now_cdp}
        stamp = f"{old_cdp['captured_at']:%Y-%m-%d %H:%M}"
        for row in old_cdp["rows"]:
            if key(row) not in current:
                results.append(finding(check.id, ALERT, f"CDP neighbor {row['neighbor']} on {row['local_port']} is "
                                       f"gone (was there at {stamp})."))
        before = {key(r) for r in old_cdp["rows"]}
        for row in now_cdp:
            if key(row) not in before:
                results.append(finding(check.id, INFO, f"New CDP neighbor {row['neighbor']} on {row['local_port']}."))
    if old_intf and not ctx.unsupported(intf_cmd):
        now_intf = {r["port"]: r for r in normalize_interfaces(parse(ntc, intf_cmd, ctx.out(intf_cmd)))}
        went_down = []
        for row in old_intf["rows"]:
            new = now_intf.get(row["port"])
            if row["status"] == "connected" and new and new["status"] != "connected":
                went_down.append((row["port"], row["description"], new["status"]))
        for port, desc, status in went_down[:15]:
            label = ALERT if status.startswith("err") else WARNING
            results.append(finding(check.id, label, f"{port}{' (' + desc + ')' if desc else ''} was connected "
                                   f"{hours} hours ago and is now {status}."))
        if len(went_down) > 15:
            results.append(finding(check.id, WARNING, f"{len(went_down) - 15} more ports went down."))
    if not [r for r in results if r["status"] != INFO]:
        results.insert(0, finding(check.id, OK, f"No CDP neighbors lost and no ports went down compared with "
                                  f"{hours} hours ago."))
    return results


# ------------------------------------------------------------------------------------------- level 2 checks

def _qfp_drops(check, ctx):
    t = ctx.thresholds
    ignore = {c.lower() for c in t["qfp_ignore_causes"]}
    first = p.parse_qfp_drops(ctx.out(QFP_DROPS))
    second = p.parse_qfp_drops(ctx.second[QFP_DROPS]) if ctx.second.get(QFP_DROPS) else None
    current = second or first
    if second is not None:
        base, period = first, f"in {int(ctx.sample_seconds)} seconds"
    elif ctx.previous.get(check.id):
        base = ctx.previous[check.id]["metrics"].get("drops", {})
        period = f"since the last check {p.human_duration(ctx.previous[check.id]['age'])} ago"
    else:
        return [finding(check.id, INFO, "First run: QFP drop counters saved, the next run will compare.",
                        metrics={"drops": current})]
    deltas = {cause: value - base.get(cause, 0) for cause, value in current.items()
              if value > base.get(cause, 0) and cause.lower() not in ignore}
    total = sum(deltas.values())
    if not deltas:
        return [finding(check.id, OK, f"No increasing QFP drops observed {period}.", metrics={"drops": current})]
    details = [f"{cause}: +{delta} packets" for cause, delta in sorted(deltas.items(), key=lambda i: -i[1])[:8]]
    status = ALERT if total >= t["qfp_alert_packets"] else WARNING
    return [finding(check.id, status, f"QFP drops increasing {period}: {total} packets.", details,
                    {"drops": current})]


def _bfd(check, ctx):
    sessions = p.parse_bfd_sessions(ctx.out(BFD_SESSIONS))
    if not sessions:
        return [finding(check.id, SKIPPED, "No SD-WAN BFD sessions on this device.")]
    window = timedelta(minutes=ctx.thresholds["bfd_reset_window_minutes"])
    previous = (ctx.previous.get(check.id) or {}).get("metrics", {}).get("transitions", {})
    results, transitions = [], {}
    for s in sessions:
        key = f"{s['system_ip']} {s['local_color']}->{s['remote_color']}"
        transitions[key] = s["transitions"]
        label = f"BFD to {s['system_ip']} (site {s['site_id']}, {s['local_color']} to {s['remote_color']})"
        if s["state"] != "up":
            results.append(finding(check.id, ALERT, f"{label} is {s['state']}."))
        elif s["uptime"] is not None and s["uptime"] < window:
            results.append(finding(check.id, ALERT, f"{label} reset {p.human_duration(s['uptime'])} ago."))
        elif key in previous and s["transitions"] is not None and previous[key] is not None \
                and s["transitions"] > previous[key]:
            results.append(finding(check.id, WARNING, f"{label} flapped since the last check "
                                   f"({previous[key]} to {s['transitions']} transitions)."))
    up = sum(1 for s in sessions if s["state"] == "up")
    if not results:
        results.append(finding(check.id, OK, f"No BFD session reset seen in the last "
                               f"{ctx.thresholds['bfd_reset_window_minutes']} minutes ({up} of {len(sessions)} "
                               "sessions up)."))
    results[0]["metrics"] = {"transitions": transitions}
    return results


def _stp(check, ctx):
    vlans = p.parse_stp_changes(ctx.out(STP_DETAIL))
    if not vlans:
        return [finding(check.id, SKIPPED, "Spanning tree is not running or not readable.")]
    window = timedelta(hours=ctx.thresholds["stp_window_hours"])
    previous = (ctx.previous.get(check.id) or {}).get("metrics", {}).get("changes", {})
    results = []
    for v in vlans:
        recent = v["last_change"] is not None and v["last_change"] < window
        grew = v["vlan"] in previous and v["changes"] > previous[v["vlan"]]
        if recent or grew:
            source = f" from {v['from_port']}" if v["from_port"] else ""
            extra = f", {v['changes'] - previous[v['vlan']]} since the last check" if grew else ""
            results.append(finding(check.id, ALERT, f"{v['vlan']}: topology change {v['last_change_text']} ago"
                                   f"{source} ({v['changes']} total{extra})."))
    if not results:
        newest = min((v["last_change"] for v in vlans if v["last_change"] is not None), default=None)
        results.append(finding(check.id, OK, f"No spanning tree topology changes in the last "
                               f"{ctx.thresholds['stp_window_hours']} hours across {len(vlans)} VLANs"
                               + (f" (most recent {p.human_duration(newest)} ago)." if newest else ".")))
    results[0]["metrics"] = {"changes": {v["vlan"]: v["changes"] for v in vlans}}
    return results


def _flap_commands(_platform, _thresholds):
    return [LOG_UPDOWN, SHOW_INTERFACES]


def _flaps(check, ctx):
    t = ctx.thresholds
    now = ctx.device_now()
    events = p.parse_link_events(ctx.out(LOG_UPDOWN), now)
    interfaces = p.parse_interfaces(ctx.out(SHOW_INTERFACES))
    window = timedelta(hours=t["flap_window_hours"])
    untimed = [e for e in events if e["time"] is None]
    if now is not None:
        events = [e for e in events if e["time"] is not None and now - window <= e["time"] <= now + timedelta(
            minutes=5)]
    downs = {}
    for event in events:
        if event["state"] == "down":
            downs[event["interface"]] = downs.get(event["interface"], 0) + 1
    results = []
    for name, count in sorted(downs.items(), key=lambda i: -i[1]):
        row = interfaces.get(name, {})
        desc = f" - {row['description']}" if row.get("description") else ""
        state = f" Current state is {row['status']}." if row.get("status") else ""
        status = ALERT if count >= t["flap_alert_count"] else WARNING
        times = "time" if count == 1 else "times"
        results.append(finding(check.id, status, f"{name}{desc} went down {count} {times} in the past "
                               f"{t['flap_window_hours']} hours.{state}"))
    if untimed and now is not None:
        results.append(finding(check.id, INFO, "Some log lines have no timestamp ('service timestamps log "
                               "datetime' is not set), so they were not counted."))
    if not downs:
        scope = "in the logging buffer" if now is None else f"in the past {t['flap_window_hours']} hours"
        results.insert(0, finding(check.id, OK, f"No interface flaps logged {scope}."))
    return results


def _ping_command(platform, thresholds):
    target, vrf = thresholds["ping_target"], thresholds["ping_vrf"]
    if platform == "cisco_nxos":
        return f"ping {target} count 5" + (f" vrf {vrf}" if vrf else "")
    return f"ping {'vrf ' + vrf + ' ' if vrf else ''}{target} repeat 5"


def _ping(check, ctx):
    t = ctx.thresholds
    command = _ping_command(ctx.platform, t)
    result = p.parse_ping(ctx.out(command))
    target = t["ping_target"]
    if result["success_pct"] is None:
        return [finding(check.id, WARNING, f"Could not read ping results to {target}.",
                        [ctx.out(command).strip()[:300]])]
    rtt = f", average RTT is {result['rtt_avg_ms']:g} ms" if result["rtt_avg_ms"] is not None else ""
    text = f"Ping to {target}: success rate {result['success_pct']}%{rtt}."
    metrics = {"success_pct": result["success_pct"], "rtt_avg_ms": result["rtt_avg_ms"]}
    if result["success_pct"] == 0:
        return [finding(check.id, ALERT, text, metrics=metrics)]
    if result["success_pct"] < 100 or (result["rtt_avg_ms"] or 0) > t["ping_rtt_warning_ms"]:
        return [finding(check.id, WARNING, text, metrics=metrics)]
    return [finding(check.id, OK, text.replace(":", " is good:", 1), metrics=metrics)]


# --------------------------------------------------------------------------- level 3: device deep-dive

def _environment(check, ctx):
    command = SHOW_ENVIRONMENT.get(ctx.platform, "show environment all")
    env = p.parse_environment(ctx.out(command))
    if env["bad"]:
        return [finding(check.id, ALERT, f"Hardware problem reported ({len(env['bad'])} line(s)).",
                        env["bad"][:15] + env["warn"][:5])]
    if env["warn"]:
        return [finding(check.id, WARNING, "Hardware reports a warning (or an empty power supply slot).",
                        env["warn"][:15])]
    if not env["lines"]:
        return [finding(check.id, INFO, f"'{command}' returned nothing to read.")]
    return [finding(check.id, OK, "Fans, power supplies and temperature report no problems.")]


def _stack(check, ctx):
    rows = p.parse_switch_stack(ctx.out(SHOW_SWITCH))
    if not rows:
        return [finding(check.id, INFO, "Not a switch stack (no members listed by 'show switch').")]
    details = [f"Switch {r['number']}: {r['role']}, {r['state']}" for r in rows]
    bad = [r for r in rows if r["state"].lower() != "ready"]
    metrics = {"members": len(rows), "not_ready": len(bad)}
    if bad:
        names = ", ".join(f"switch {r['number']} is {r['state']}" for r in bad)
        return [finding(check.id, ALERT, f"Stack member not ready: {names}.", details, metrics)]
    if len(rows) > 1 and not any(r["role"].lower() == "standby" for r in rows):
        return [finding(check.id, WARNING, f"{len(rows)} members ready, but there is no standby switch.", details,
                        metrics)]
    return [finding(check.id, OK, f"All {len(rows)} stack member(s) are ready.", details, metrics)]


def _err_disabled(check, ctx):
    rows = p.parse_errdisabled(ctx.out(ERR_DISABLED))
    if not rows:
        return [finding(check.id, OK, "No ports are err-disabled.")]
    details = [f"{r['interface']}{' - ' + r['description'] if r['description'] else ''}: {r['reason']}"
               for r in rows]
    return [finding(check.id, ALERT, f"{len(rows)} port(s) err-disabled (shut by the switch).", details,
                    {"count": len(rows)})]


def _log_errors(check, ctx):
    t = ctx.thresholds
    now = ctx.device_now()
    ignore = re.compile(t["log_ignore_regex"]) if t.get("log_ignore_regex") else None
    window = timedelta(hours=t["log_window_hours"])
    groups, untimed = {}, 0
    for msg in p.parse_log_messages(ctx.out(LOG_SERIOUS), now):
        key = f"{msg['facility']}-{msg['severity']}-{msg['mnemonic']}"
        if msg["severity"] > 3 or (ignore and ignore.search(key)):
            continue
        if msg["time"] is None:
            untimed += 1
            if now is not None:
                continue
        elif now is not None and not now - window <= msg["time"] <= now + timedelta(minutes=5):
            continue
        group = groups.setdefault(key, {"count": 0, "severity": msg["severity"], "last": ""})
        group["count"] += 1
        group["last"] = msg["text"][:160]
    scope = f"in the past {t['log_window_hours']} hours" if now is not None else "in the logging buffer"
    if not groups:
        return [finding(check.id, OK, f"No error or worse log messages {scope}.")]
    ordered = sorted(groups.items(), key=lambda i: (i[1]["severity"], -i[1]["count"]))
    details = [f"%{k} x{g['count']}: {g['last']}" for k, g in ordered[:15]]
    worst = ordered[0][1]["severity"]
    total = sum(g["count"] for g in groups.values())
    status = ALERT if worst <= 2 else WARNING
    return [finding(check.id, status, f"{total} error or worse log message(s) {scope}, {len(groups)} kind(s).",
                    details, {"count": total})]


def _recent(age_text, hours):
    age = p.parse_short_duration(age_text)
    return age is not None and age < timedelta(hours=hours)


def _peer_key(peer):
    return f"{peer['proto']} {peer['vrf'] + ':' if peer['vrf'] else ''}{peer['neighbor']}"


def _routing_peers(outputs, hours):
    """Every OSPF, BGP and EIGRP neighbour the device lists: [{proto, vrf, neighbor, interface, state, up, problem,
    info}]. problem is '' when the neighbour is fine, else why it is not."""
    peers = []
    for row in p.parse_ospf_neighbors(outputs.get(OSPF_NEIGHBORS, "")):
        state = row["state"].split("/")[0].upper()
        peers.append({"proto": "OSPF", "vrf": "", "neighbor": row["neighbor"], "address": row["address"],
                      "interface": row["interface"], "state": row["state"], "up": "", "info": {},
                      "problem": "" if state in ("FULL", "2WAY") else f"stuck in {row['state']}"})
    detail = p.parse_bgp_neighbor_detail(outputs.get(BGP_NEIGHBORS, ""))
    detail.update(p.parse_bgp_neighbor_detail(outputs.get(BGP_VPN_NEIGHBORS, "")))
    summary = {row["neighbor"]: row for row in p.parse_bgp_summary(outputs.get(BGP_SUMMARY, ""))}
    seen = set()
    for (vrf, neighbor), info in detail.items():
        row = summary.get(neighbor) if not vrf else None
        state = info["state"] or (row["state"] if row else "")
        up = info["up_for"] or (row["up_down"] if row and state == "Established" else "")
        problem = ""
        if state and state != "Established":
            problem = f"is {state}"
        elif up and _recent(up, hours):
            problem = f"reset {up} ago"
        peers.append({"proto": "BGP", "vrf": vrf, "neighbor": neighbor, "address": neighbor, "interface": "",
                      "state": state, "up": up, "problem": problem,
                      "info": dict(info, prefixes=row["prefixes"] if row else None,
                                   down_for=row["up_down"] if row and state != "Established" else "")})
        seen.add(neighbor)
    for neighbor, row in summary.items():
        if neighbor in seen:
            continue
        problem = f"is {row['state']}" if row["state"] != "Established" else (
            f"reset {row['up_down']} ago" if _recent(row["up_down"], hours) else "")
        peers.append({"proto": "BGP", "vrf": "", "neighbor": neighbor, "address": neighbor, "interface": "",
                      "state": row["state"], "up": row["up_down"] if row["state"] == "Established" else "",
                      "problem": problem, "info": {"asn": row["asn"], "prefixes": row["prefixes"],
                                                   "down_for": "" if row["state"] == "Established" else
                                                   row["up_down"]}})
    for row in p.parse_eigrp_neighbors(outputs.get(EIGRP_NEIGHBORS, "")):
        peers.append({"proto": "EIGRP", "vrf": "", "neighbor": row["neighbor"], "address": row["neighbor"],
                      "interface": row["interface"], "state": "up", "up": row["uptime"], "info": {},
                      "problem": f"reset {row['uptime']} ago" if _recent(row["uptime"], hours) else ""})
    return peers


def _missing_peers(peers, previous):
    """Neighbours the last run saw that the device no longer lists (OSPF and EIGRP drop them from the table)."""
    now = {_peer_key(peer) for peer in peers}
    missing = []
    for old in (previous or {}).get("metrics", {}).get("peers", []):
        if _peer_key(old) not in now:
            missing.append(dict(old, state="gone", up="", info={}, problem="is no longer listed (it was up in the "
                                                                        "last run)"))
    return missing


def _route_command(peer):
    vrf = f"vrf {peer['vrf']} " if peer["vrf"] else ""
    return f"show ip route {vrf}{peer['address']}"


def _routing_followup(_platform, outputs, thresholds, previous):
    """Extra read-only commands once the first pass shows a neighbour problem: how the device reaches each
    affected neighbour now, and the whole routing table to see where traffic goes instead."""
    peers = _routing_peers(outputs, thresholds["neighbor_recent_hours"])
    problems = [peer for peer in peers if peer["problem"]] + _missing_peers(peers, previous)
    if not problems:
        return []
    commands = [_route_command(peer) for peer in problems[:MAX_DIAGNOSED_PEERS] if peer["address"]]
    return commands + [SHOW_IP_ROUTE]


def _current_routes(ctx):
    text = ctx.out(SHOW_IP_ROUTE)
    if not text or ctx.unsupported(SHOW_IP_ROUTE):
        return None
    try:
        from ..collector.profiles import normalize_routes, parse  # pylint: disable=import-outside-toplevel
        return normalize_routes(parse("cisco_ios", SHOW_IP_ROUTE, text), raw_names=True)
    except Exception:  # pylint: disable=broad-except
        return None


def _describe_interface(name, interfaces):
    row = interfaces.get(name)
    if not row:
        return f"{name} (not found in 'show interfaces')"
    desc = f" '{row['description']}'" if row.get("description") else ""
    errors = ", ".join(f"{k.replace('_', ' ')} {row[k]}" for k in ("input_errors", "crc", "output_errors", "resets")
                       if row.get(k))
    return f"{name}{desc} is {row['status']}, line protocol {row['protocol']}{'; counters: ' + errors if errors else ''}"


def _path_text(row):
    via = row["nexthop_ip"] or "connected"
    return f"{row['prefix']} via {via}{' on ' + row['nexthop_if'] if row['nexthop_if'] else ''} ({row['protocol']})"


def _diagnose_peer(peer, ctx, interfaces, old_routes, new_routes):
    """Detail lines for one affected neighbour: what state, why, which interface, what traffic does now."""
    lines, info = [], peer["info"]
    if peer["proto"] == "BGP":
        head = f"Remote AS {info.get('asn') or '?'}"
        if info.get("description"):
            head += f", description '{info['description']}'"
        if info.get("local_host"):
            head += f", session from {info['local_host']}"
        lines.append(head + ".")
        if info.get("down_for"):
            lines.append(f"Down for {info['down_for']}.")
        if info.get("last_reset"):
            lines.append(f"Last reset {info['last_reset']}.")
        if info.get("established") is not None:
            lines.append(f"Sessions established {info['established']} times, dropped {info['dropped']} times.")
        if info.get("prefixes") is not None:
            lines.append(f"Prefixes received now: {info['prefixes']}.")
    # The interface toward the neighbour.
    affected = []
    if peer["interface"]:
        affected.append(peer["interface"])
    route_cmd = _route_command(peer) if peer["address"] else ""
    if route_cmd and ctx.out(route_cmd) and not ctx.unsupported(route_cmd):
        entry = p.parse_route_entry(ctx.out(route_cmd))
        if not entry["found"]:
            if re.search(r"not in table", ctx.out(route_cmd)):
                lines.append(f"No route to {peer['address']} now, so the session cannot come up.")
            else:
                lines.append(f"Could not read the route to {peer['address']}.")
        else:
            paths = "; ".join(f"via {x['nexthop']}{' on ' + x['interface'] if x['interface'] else ''}"
                              for x in entry["paths"]) or "no next hop shown"
            lines.append(f"Reaches {peer['address']} through {entry['prefix']} ({entry['protocol']}): {paths}.")
            affected += [x["interface"] for x in entry["paths"] if x["interface"]]
    for name in dict.fromkeys(affected):
        lines.append("Interface " + _describe_interface(name, interfaces) + ".")
    # Routes that used this neighbour before, and where they go now.
    if old_routes is None:
        lines.append("Routes from 24 h ago are not available (Collect Network State with 'Routing table' has not "
                     "run long enough), so the earlier path cannot be compared.")
    elif peer["vrf"]:
        lines.append(f"The collector keeps the global routing table only, so routes in VRF {peer['vrf']} cannot be "
                     f"compared.")
    else:
        used = [r for r in old_routes["rows"] if r.get("nexthop_ip") == peer["address"]]
        if not used:
            lines.append(f"24 h ago no route pointed at {peer['address']} as next hop.")
        else:
            current = {(r["vrf"], r["prefix"]): r for r in (new_routes or [])}
            default = current.get(("", "0.0.0.0/0"))
            lines.append(f"{len(used)} route(s) used {peer['address']} 24 h ago "
                         f"({old_routes['captured_at']:%Y-%m-%d %H:%M} UTC). Where they go now:")
            for old in used[:MAX_ROUTES_SHOWN]:
                now = current.get((old.get("vrf", ""), old["prefix"]))
                if new_routes is None:
                    lines.append(f"  {old['prefix']}: current table not read.")
                elif now is None:
                    fallback = f", so it follows the default route {_path_text(default)}" if default else \
                        " and there is no default route (unreachable)"
                    lines.append(f"  {old['prefix']}: no longer in the table{fallback}.")
                elif now.get("nexthop_ip") == old.get("nexthop_ip"):
                    lines.append(f"  {old['prefix']}: unchanged, still via {old['nexthop_ip']}.")
                else:
                    lines.append(f"  {old['prefix']}: now {_path_text(now)}.")
            if len(used) > MAX_ROUTES_SHOWN:
                lines.append(f"  ...and {len(used) - MAX_ROUTES_SHOWN} more.")
    return lines


def _routing(check, ctx):
    hours = ctx.thresholds["neighbor_recent_hours"]
    peers = _routing_peers(ctx.outputs, hours)
    missing = _missing_peers(peers, ctx.previous.get(check.id))
    # Remembered for the next run, so a neighbour that drops out of the table is still reported.
    metrics = {"peers": [{k: peer[k] for k in ("proto", "vrf", "neighbor", "address", "interface")}
                         for peer in peers + missing], "neighbors": len(peers)}
    if not peers and not missing:
        return [finding(check.id, INFO, "No OSPF, BGP or EIGRP neighbours on this device.", metrics=metrics)]
    problems = [peer for peer in peers if peer["problem"]] + missing
    if not problems:
        details = [f"{_peer_key(x)}{' on ' + x['interface'] if x['interface'] else ''}: {x['state']}"
                   f"{', up ' + x['up'] if x['up'] else ''}" for x in peers]
        return [finding(check.id, OK, f"All {len(peers)} routing neighbour(s) are up.", details, metrics)]
    interfaces = p.parse_interfaces(ctx.out(SHOW_INTERFACES))
    old_routes = ctx.history.get("routes")
    new_routes = _current_routes(ctx)
    results = []
    for peer in problems[:MAX_DIAGNOSED_PEERS]:
        down = peer["problem"].startswith(("is ", "stuck"))
        where = f" on {peer['interface']}" if peer["interface"] else ""
        results.append(finding(check.id, ALERT if down else WARNING,
                               f"{_peer_key(peer)}{where} {peer['problem']}.",
                               _diagnose_peer(peer, ctx, interfaces, old_routes, new_routes)))
    if len(problems) > MAX_DIAGNOSED_PEERS:
        results.append(finding(check.id, WARNING, f"{len(problems) - MAX_DIAGNOSED_PEERS} more neighbour(s) with "
                               f"problems were not looked at in detail.",
                               [f"{_peer_key(x)} {x['problem']}" for x in problems[MAX_DIAGNOSED_PEERS:]]))
    healthy = len(peers) - len([x for x in peers if x["problem"]])
    results.append(finding(check.id, INFO, f"{healthy} other routing neighbour(s) are up.", metrics=metrics))
    return results


def _ntp(check, ctx):
    status = p.parse_ntp_status(ctx.out(NTP_STATUS))
    if status["synchronized"] is False:
        return [finding(check.id, WARNING, "Clock is not synchronised with NTP, so log times may be wrong.")]
    if status["synchronized"] is None:
        return [finding(check.id, INFO, "Could not read the NTP status.")]
    offset = f", offset {status['offset_ms']:g} ms" if status["offset_ms"] is not None else ""
    return [finding(check.id, OK, f"Clock is synchronised with NTP (reference {status['reference'] or 'unknown'}"
                                  f"{offset}).")]


def _duplex(check, ctx):
    rows = p.parse_duplex(ctx.out(SHOW_INTERFACES))
    if not rows:
        return [finding(check.id, OK, "No connected port is running half duplex.")]
    return [finding(check.id, WARNING, f"{len(rows)} connected port(s) running half duplex (often a speed or duplex "
                    f"mismatch, which causes slowness).", [f"{k}: {v}" for k, v in sorted(rows.items())],
                    {"count": len(rows)})]


def _poe(check, ctx):
    data = p.parse_power_inline(ctx.out(POWER_INLINE))
    if not data["ports"] and not data["modules"]:
        return [finding(check.id, INFO, "No Power over Ethernet on this device.")]
    results = []
    bad = [r for r in data["ports"] if r["oper"] in ("faulty", "power-deny", "err-disable", "errdisable")]
    if bad:
        results.append(finding(check.id, ALERT, f"{len(bad)} port(s) cannot power their device (PoE "
                               f"{', '.join(sorted({r['oper'] for r in bad}))}).",
                               [f"{r['interface']}: {r['oper']}{' - ' + r['device'] if r['device'] else ''}"
                                for r in bad]))
    for module in data["modules"]:
        if module["available"] and module["used"] / module["available"] * 100 >= ctx.thresholds["poe_warning_pct"]:
            results.append(finding(check.id, WARNING, f"PoE budget on module {module['module']} is nearly used up: "
                                   f"{module['used']:g} of {module['available']:g} W."))
    powered = sum(1 for r in data["ports"] if r["oper"] == "on")
    if not results:
        results.append(finding(check.id, OK, f"PoE is fine: {powered} port(s) powering a device, none faulty or "
                               f"denied.", metrics={"powered": powered}))
    return results


def _stp_inconsistent(check, ctx):
    rows = p.parse_inconsistent_ports(ctx.out(STP_INCONSISTENT))
    if not rows:
        return [finding(check.id, OK, "No spanning tree inconsistent (blocked) ports.")]
    return [finding(check.id, ALERT, f"{len(rows)} port(s) blocked by spanning tree as inconsistent.",
                    [f"{r['interface']} ({r['vlan']}): {r['reason']}" for r in rows], {"count": len(rows)})]


CHECKS = [
    Check("reboot", "Power cycle check", 1, IOS_NXOS, _reboot, lambda *_: [SHOW_VERSION]),
    Check("cpu_memory", "CPU and memory usage", 1, IOS_NXOS, _cpu_memory, _cpu_memory_commands),
    Check("wan_bandwidth", "WAN bandwidth utilisation", 1, IOS, _wan_bandwidth, lambda *_: [SHOW_INTERFACES],
          sampled=(SHOW_INTERFACES,)),
    Check("config_change", "Configuration change", 1, IOS, _config_change, lambda *_: [CONFIG_HEADER]),
    Check("interface_errors", "Incrementing interface errors and drops", 1, IOS, _interface_errors,
          lambda *_: [SHOW_INTERFACES], sampled=(SHOW_INTERFACES,)),
    Check("changes", "What changed since yesterday", 1, IOS_NXOS, _changes_since_yesterday, _changes_commands,
          needs_history=True),
    Check("qfp_drops", "SD-WAN QFP drops", 2, ("cisco_xe",), _qfp_drops, lambda *_: [QFP_DROPS],
          sampled=(QFP_DROPS,)),
    Check("bfd", "SD-WAN BFD sessions", 2, ("cisco_xe",), _bfd, lambda *_: [BFD_SESSIONS]),
    Check("stp", "Spanning tree topology changes", 2, IOS_NXOS, _stp, lambda *_: [STP_DETAIL]),
    Check("flaps", "Interface flaps", 2, IOS, _flaps, _flap_commands),
    Check("internet_ping", "Internet health (ping)", 2, IOS_NXOS, _ping, lambda platform, t: [_ping_command(platform, t)]),
    Check("interface_usage", "Interface usage, errors and drops", 1, IOS, _interface_usage,
          lambda *_: [SHOW_INTERFACES], sampled=(SHOW_INTERFACES,), on_request=True),
    Check("hardware", "Hardware: fans, power, temperature", 3, IOS_NXOS, _environment,
          lambda platform, _t: [SHOW_ENVIRONMENT.get(platform, "show environment all")]),
    Check("stack", "Switch stack members", 3, IOS, _stack, lambda *_: [SHOW_SWITCH]),
    Check("err_disabled", "Err-disabled ports", 3, IOS, _err_disabled, lambda *_: [ERR_DISABLED]),
    Check("log_errors", "Serious log messages", 3, IOS_NXOS, _log_errors, lambda *_: [LOG_SERIOUS]),
    Check("routing", "Routing neighbours (OSPF, BGP, EIGRP)", 3, IOS, _routing,
          lambda *_: [OSPF_NEIGHBORS, BGP_SUMMARY, BGP_NEIGHBORS, BGP_VPN_NEIGHBORS, EIGRP_NEIGHBORS,
                      SHOW_INTERFACES], needs_history=True, followup=_routing_followup),
    Check("ntp", "Clock and NTP", 3, IOS, _ntp, lambda *_: [NTP_STATUS]),
    Check("duplex", "Half duplex ports", 3, IOS, _duplex, lambda *_: [SHOW_INTERFACES]),
    Check("poe", "Power over Ethernet", 3, IOS, _poe, lambda *_: [POWER_INLINE]),
    Check("stp_inconsistent", "Spanning tree blocked ports", 3, IOS_NXOS, _stp_inconsistent,
          lambda *_: [STP_INCONSISTENT]),
]
CHECKS_BY_ID = {check.id: check for check in CHECKS}
LEVEL_CHOICES = (("1", "Level 1"), ("2", "Level 2"), ("3", "Level 3: device deep-dive"))


def checks_for(levels=None, check_ids=None):
    """Checks selected by level and/or explicit ids, in display order."""
    levels = {int(level) for level in (levels or [])}
    ids = set(check_ids or [])
    return [c for c in CHECKS if c.id in ids or (c.level in levels and not c.on_request)]


def plan_commands(checks, platform, thresholds):
    """(commands in run order, commands to sample twice) for one device. The clock always comes first."""
    commands, sampled = [SHOW_CLOCK], []
    for check in checks:
        if platform not in check.platforms:
            continue
        for command in check.commands_for(platform, thresholds):
            if command not in commands:
                commands.append(command)
        for command in check.sampled:
            if command not in sampled:
                sampled.append(command)
    return commands, [c for c in sampled if c in commands]


def followup_commands(check_ids, platform, outputs, thresholds, previous=None):
    """Extra commands the checks want after seeing the first pass. Never raises."""
    commands = []
    for check_id in check_ids or []:
        check = CHECKS_BY_ID.get(check_id)
        if not check or not check.followup or platform not in check.platforms:
            continue
        try:
            extra = check.followup(platform, outputs, thresholds, (previous or {}).get(check_id))
        except Exception:  # pylint: disable=broad-except
            extra = []
        commands += [c for c in extra if c not in commands and c not in outputs]
    return commands


def sort_findings(rows):
    return sorted(rows, key=lambda r: STATUS_ORDER.get(r["status"], 9))
