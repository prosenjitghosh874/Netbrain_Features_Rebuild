"""Plain-text report of a run, in the same style as the NetBrain chatbot, for pasting into Google Chat."""

from collections import OrderedDict

from .checks import CHECKS

_TAG = {"alert": "[ALERT]", "warning": "[WARN]", "ok": "[OK]", "info": "[INFO]", "skipped": "[N/A]"}


def text_report(run, results):
    """results: HealthCheckResult rows. Returns a string."""
    target = str(run.location) if run.location else "selected devices"
    lines = [f"Site Health Check - {target} - {run.created:%Y-%m-%d %H:%M} UTC"]
    counts = OrderedDict((s, sum(1 for r in results if r.status == s)) for s in ("alert", "warning", "ok"))
    lines.append(", ".join(f"{n} {s}" for s, n in counts.items()))
    order = {c.id: i for i, c in enumerate(CHECKS)}
    special = [r for r in results if r.check_id in ("reachability", "platform") and r.status != "skipped"]
    if special:
        lines.append("")
        lines += [f"{_TAG.get(r.status, '')} {r.device_name} - {r.message}" for r in special]
    for level in (1, 2):
        rows = [r for r in results if r.level == level]
        if not rows:
            continue
        lines += ["", f"Level {level} Checks"]
        by_check = OrderedDict()
        for row in sorted(rows, key=lambda r: (order.get(r.check_id, 99), r.device_name)):
            by_check.setdefault(row.check_name, []).append(row)
        for number, (name, check_rows) in enumerate(by_check.items(), start=1):
            lines += ["", f"{number}. {name}"]
            for row in check_rows:
                if row.status == "skipped":
                    continue
                lines.append(f"{_TAG.get(row.status, '')} {row.device_name} - {row.message}")
            if all(r.status == "skipped" for r in check_rows):
                lines.append("Not applicable to these devices.")
    return "\n".join(lines) + "\n"
