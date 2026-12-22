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
]
CHECKS_BY_ID = {check.id: check for check in CHECKS}
LEVEL_CHOICES = (("1", "Level 1"), ("2", "Level 2"))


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


def sort_findings(rows):
    return sorted(rows, key=lambda r: STATUS_ORDER.get(r["status"], 9))
