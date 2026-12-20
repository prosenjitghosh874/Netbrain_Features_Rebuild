"""Regex parsers for the show commands the health checks use (Cisco IOS, IOS-XE, some NX-OS).

Each parser takes raw CLI text and returns plain dicts. They never raise on unexpected text: they return what
they could read, so one odd line does not break a whole site check.
"""

import re
from datetime import datetime, timedelta

_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                       "nov", "dec"), start=1)}

# --------------------------------------------------------------------------------------------- durations / time

_UNIT_SECONDS = {"y": 365 * 86400, "w": 7 * 86400, "d": 86400, "h": 3600, "m": 60, "s": 1}
_WORD_UNITS = {"year": "y", "week": "w", "day": "d", "hour": "h", "minute": "m", "second": "s"}


def parse_uptime(text):
    """'42 weeks, 2 days, 11 hours, 2 minutes' or '120 day(s), 3 hour(s)' -> timedelta, or None."""
    total, found = 0, False
    for number, word in re.findall(r"(\d+)\s+(year|week|day|hour|minute|second)", text or "", re.I):
        total += int(number) * _UNIT_SECONDS[_WORD_UNITS[word.lower()]]
        found = True
    return timedelta(seconds=total) if found else None


def parse_short_duration(text):
    """Cisco short ages: '7w2d', '1d03h', '2y3w', '00:12:33', '1:02:30:11' (d:h:m:s) -> timedelta, or None."""
    text = (text or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(:\d+){1,3}", text):
        parts = [int(p) for p in text.split(":")]
        while len(parts) < 4:
            parts.insert(0, 0)
        days, hours, minutes, seconds = parts
        return timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
    pairs = re.findall(r"(\d+)([ywdhms])", text.lower())
    if not pairs or "".join(n + u for n, u in pairs) != text.lower():
        return None
    return timedelta(seconds=sum(int(n) * _UNIT_SECONDS[u] for n, u in pairs))


def human_duration(delta):
    """timedelta -> '2d 3h', '45m', '7w 2d'."""
    if delta is None:
        return "unknown"
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return f"{seconds}s"
    parts = []
    for unit, size in (("w", 604800), ("d", 86400), ("h", 3600), ("m", 60)):
        value, seconds = divmod(seconds, size)
        if value:
            parts.append(f"{value}{unit}")
    return " ".join(parts[:2])


_CLOCK = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})(?:\.\d+)?\s+(\S+)\s+\w{3}\s+(\w{3})\s+(\d{1,2})\s+(\d{4})")


def parse_clock(text):
    """'*10:22:01.123 UTC Sun Dec 20 2026' -> (naive datetime, tz name) in the device's own time, or (None, '')."""
    match = _CLOCK.search(text or "")
    if not match:
        return None, ""
    hour, minute, second, tz_name, month, day, year = match.groups()
    month_no = _MONTHS.get(month.lower()[:3])
    if not month_no:
        return None, ""
    return datetime(int(year), month_no, int(day), int(hour), int(minute), int(second)), tz_name


# ----------------------------------------------------------------------------------------------- show version

def parse_version(text):
    """{hostname, uptime (timedelta|None), uptime_text, serials [..], reload_reason}."""
    text = text or ""
    out = {"hostname": "", "uptime": None, "uptime_text": "", "serials": [], "reload_reason": ""}
    match = re.search(r"^(\S+) uptime is (.+)$", text, re.M) or re.search(r"^Kernel uptime is (.+)$", text, re.M)
    if match:
        if len(match.groups()) == 2:
            out["hostname"], out["uptime_text"] = match.group(1), match.group(2).strip()
        else:
            out["uptime_text"] = match.group(1).strip()
        out["uptime"] = parse_uptime(out["uptime_text"])
    serials = re.findall(r"System Serial Number\s*:\s*(\S+)", text)
    serials += re.findall(r"Processor [Bb]oard ID\s+(\S+)", text)
    seen = []
    for serial in serials:
        serial = serial.strip(",")
        if serial not in seen:
            seen.append(serial)
    out["serials"] = seen
    match = re.search(r"(?:Last reload reason|Reason)\s*:\s*(.+)$", text, re.M) or re.search(
        r"System returned to ROM by (.+)$", text, re.M
    )
    if match:
        out["reload_reason"] = match.group(1).strip()
    return out


# ------------------------------------------------------------------------------------------------ CPU / memory

def parse_cpu(text):
    """{five_sec, one_min, five_min (ints or None), top: [{process, five_sec, one_min, five_min}]}.

    IOS 'show processes cpu sorted' or NX-OS 'show system resources'.
    """
    text = text or ""
    out = {"five_sec": None, "one_min": None, "five_min": None, "top": []}
    match = re.search(r"five seconds: (\d+)%.*?one minute: (\d+)%.*?five minutes: (\d+)%", text, re.S)
    if match:
        out["five_sec"], out["one_min"], out["five_min"] = (int(v) for v in match.groups())
        for line in text.splitlines():
            row = re.match(r"^\s*\d+\s+\d+\s+\d+\s+\d+\s+([\d.]+)%\s+([\d.]+)%\s+([\d.]+)%\s+\d+\s+(.+?)\s*$", line)
            if row:
                out["top"].append({"process": row.group(4), "five_sec": float(row.group(1)),
                                   "one_min": float(row.group(2)), "five_min": float(row.group(3))})
        out["top"] = out["top"][:3]
        return out
    match = re.search(r"CPU states\s*:.*?([\d.]+)% idle", text)
    if match:
        busy = round(100 - float(match.group(1)))
        out["five_sec"] = out["one_min"] = out["five_min"] = busy
    return out


def parse_memory(text):
    """{total, used, percent} from IOS 'show processes memory sorted' (Processor Pool) or NX-OS
    'show system resources'. Values in bytes or KB as the device prints them; percent is what matters."""
    text = text or ""
    match = re.search(r"Processor Pool Total:\s*(\d+)\s+Used:\s*(\d+)", text)
    if not match:
        match = re.search(r"Memory usage:\s*(\d+)K total,\s*(\d+)K used", text)
    if not match:
        return {"total": None, "used": None, "percent": None}
    total, used = int(match.group(1)), int(match.group(2))
    return {"total": total, "used": used, "percent": round(used * 100 / total) if total else None}


# --------------------------------------------------------------------------------------------- show interfaces

_INTF_HEAD = re.compile(r"^(\S+) is (up|down|administratively down|deleted)(?: \([^)]*\))?, line protocol is (\S+)")
_COUNTERS = {
    "input_errors": re.compile(r"(\d+) input errors"),
    "crc": re.compile(r"(\d+) CRC"),
    "output_errors": re.compile(r"(\d+) output errors"),
    "output_drops": re.compile(r"Total output drops: (\d+)"),
    "input_drops": re.compile(r"Input queue: \d+/\d+/(\d+)/"),
    "resets": re.compile(r"(\d+) interface resets"),
}


def parse_interfaces(text):
    """{name: {status, protocol, description, bandwidth_kbps, in_bps, out_bps, counters...}} from IOS
    'show interfaces'."""
    result, current = {}, None
    for line in (text or "").splitlines():
        head = _INTF_HEAD.match(line)
        if head:
            current = {"status": head.group(2), "protocol": head.group(3).strip(","), "description": "",
                       "bandwidth_kbps": None, "in_bps": None, "out_bps": None}
            current.update({key: None for key in _COUNTERS})
            result[head.group(1)] = current
            continue
        if current is None:
            continue
        stripped = line.strip()
        if stripped.startswith("Description:"):
            current["description"] = stripped[len("Description:"):].strip()
            continue
        match = re.search(r"\bBW (\d+) Kbit", stripped)
        if match:
            current["bandwidth_kbps"] = int(match.group(1))
        match = re.search(r"input rate (\d+) bits/sec", stripped)
        if match:
            current["in_bps"] = int(match.group(1))
        match = re.search(r"output rate (\d+) bits/sec", stripped)
        if match:
            current["out_bps"] = int(match.group(1))
        for key, pattern in _COUNTERS.items():
            match = pattern.search(stripped)
            if match:
                current[key] = int(match.group(1))
    return result


# ----------------------------------------------------------------------------------------------- spanning tree

def parse_stp_changes(text):
    """[{vlan, changes, last_change (timedelta|None), last_change_text, from_port}] from
    'show spanning-tree detail | include ieee|occurr|from|is exec'."""
    out, current = [], None
    for line in (text or "").splitlines():
        match = re.match(r"^\s*(VLAN\d+|MST\d+|Vlan\d+)\s+is executing", line)
        if match:
            current = {"vlan": match.group(1).upper(), "changes": 0, "last_change": None, "last_change_text": "",
                       "from_port": ""}
            out.append(current)
            continue
        if current is None:
            continue
        match = re.search(r"Number of topology changes (\d+) last change occurred (\S+) ago", line)
        if match:
            current["changes"] = int(match.group(1))
            current["last_change_text"] = match.group(2)
            current["last_change"] = parse_short_duration(match.group(2))
            continue
        match = re.match(r"^\s*from (\S+)", line)
        if match:
            current["from_port"] = match.group(1)
    return out


# --------------------------------------------------------------------------------------------- logging (flaps)

_LOG_TIME = re.compile(r"(?:^|\s|\*|\.)(\w{3})\s+(\d{1,2})\s+(?:(\d{4})\s+)?(\d{1,2}):(\d{2}):(\d{2})")
_LINK_EVENT = re.compile(r"%LINK-\d-UPDOWN: Interface ([^,]+), changed state to (\S+)")


def parse_link_events(text, device_now):
    """[{time (naive datetime|None), interface, state}] from 'show logging | include UPDOWN'.

    Log lines carry no year, so the year comes from the device clock; a month later than the clock's month is
    taken as last year.
    """
    events = []
    for line in (text or "").splitlines():
        event = _LINK_EVENT.search(line)
        if not event:
            continue
        when = None
        stamp = _LOG_TIME.search(line[: event.start()])
        if stamp and device_now is not None:
            month = _MONTHS.get(stamp.group(1).lower()[:3])
            if month:
                year = int(stamp.group(3)) if stamp.group(3) else device_now.year
                if not stamp.group(3) and month > device_now.month:
                    year -= 1
                try:
                    when = datetime(year, month, int(stamp.group(2)), int(stamp.group(4)), int(stamp.group(5)),
                                    int(stamp.group(6)))
                except ValueError:
                    when = None
        events.append({"time": when, "interface": event.group(1).strip(), "state": event.group(2).strip(".")})
    return events


# ------------------------------------------------------------------------------------------------ ping

def parse_ping(text):
    """{success_pct, sent, received, rtt_avg_ms} from IOS ping output, or Nones if not found."""
    text = text or ""
    out = {"success_pct": None, "sent": None, "received": None, "rtt_avg_ms": None}
    match = re.search(r"Success rate is (\d+) percent \((\d+)/(\d+)\)", text)
    if match:
        out["success_pct"], out["received"], out["sent"] = (int(v) for v in match.groups())
    match = re.search(r"min/avg/max = [\d.]+/([\d.]+)/[\d.]+ ms", text)
    if match:
        out["rtt_avg_ms"] = float(match.group(1))
    # NX-OS: "5 packets transmitted, 5 packets received, 0.00% packet loss", "round-trip min/avg/max = a/b/c ms"
    match = re.search(r"(\d+) packets transmitted, (\d+) packets received", text)
    if match and out["success_pct"] is None:
        out["sent"], out["received"] = int(match.group(1)), int(match.group(2))
        out["success_pct"] = round(out["received"] * 100 / out["sent"]) if out["sent"] else 0
    return out


# ---------------------------------------------------------------------------------------- SD-WAN BFD / QFP

_IPV4 = r"\d+\.\d+\.\d+\.\d+"


def parse_bfd_sessions(text):
    """[{system_ip, site_id, state, local_color, remote_color, uptime (timedelta|None), uptime_text,
    transitions}] from 'show sdwan bfd sessions'."""
    sessions = []
    for line in (text or "").splitlines():
        fields = line.split()
        if len(fields) < 13 or not re.fullmatch(_IPV4, fields[0]):
            continue
        sessions.append({
            "system_ip": fields[0],
            "site_id": fields[1],
            "state": fields[2].lower(),
            "local_color": fields[3],
            "remote_color": fields[4],
            "uptime_text": fields[-2],
            "uptime": parse_short_duration(fields[-2]),
            "transitions": int(fields[-1]) if fields[-1].isdigit() else None,
        })
    return sessions


def parse_qfp_drops(text):
    """{cause: packets} from 'show platform hardware qfp active statistics drop'."""
    drops = {}
    for line in (text or "").splitlines():
        match = re.match(r"^\s*([A-Za-z][\w\-]*)\s+(\d+)\s+(\d+)\s*$", line)
        if match:
            drops[match.group(1)] = int(match.group(2))
    return drops


# ------------------------------------------------------------------------------------------- config change

_LAST_CHANGE = re.compile(
    r"Last configuration change at (\d{1,2}):(\d{2}):(\d{2})\s+(\S+)\s+\w{3}\s+(\w{3})\s+(\d{1,2})\s+(\d{4})"
    r"(?:\s+by\s+(\S+))?"
)
_NVRAM = re.compile(
    r"NVRAM config last updated at (\d{1,2}):(\d{2}):(\d{2})\s+(\S+)\s+\w{3}\s+(\w{3})\s+(\d{1,2})\s+(\d{4})"
)


def _stamp(match):
    hour, minute, second, _tz, month, day, year = match.groups()[:7]
    return datetime(int(year), _MONTHS[month.lower()[:3]], int(day), int(hour), int(minute), int(second))


def parse_config_header(text):
    """{last_change (naive datetime|None), changed_by, saved (naive datetime|None), no_change_since_restart}
    from 'show running-config | include Last configuration change|NVRAM config last updated|No configuration'."""
    text = text or ""
    out = {"last_change": None, "changed_by": "", "saved": None,
           "no_change_since_restart": "No configuration change since last restart" in text}
    match = _LAST_CHANGE.search(text)
    if match:
        try:
            out["last_change"] = _stamp(match)
        except (KeyError, ValueError):
            pass
        out["changed_by"] = match.group(8) or ""
    match = _NVRAM.search(text)
    if match:
        try:
            out["saved"] = _stamp(match)
        except (KeyError, ValueError):
            pass
    return out
