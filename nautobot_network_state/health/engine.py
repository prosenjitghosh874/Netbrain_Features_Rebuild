"""Database side of the Site Health Check: plan commands, run Nornir in batches, evaluate checks, store results."""

import logging
from datetime import timedelta

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.utils import timezone

from ..models import DeviceCollectionStatus, HealthCheckResult, StateSnapshot
from ..sshutil import error_summary, first_line
from .checks import ALERT, CHECKS_BY_ID, DEFAULT_THRESHOLDS, SKIPPED, DeviceContext, plan_commands, sort_findings

logger = logging.getLogger(__name__)

SUPPORTED = ("cisco_ios", "cisco_xe", "cisco_nxos")


def health_settings():
    """Thresholds: DEFAULT_THRESHOLDS overridden by PLUGINS_CONFIG["nautobot_network_state"]["health_check"]."""
    merged = dict(DEFAULT_THRESHOLDS)
    merged.update(settings.PLUGINS_CONFIG.get("nautobot_network_state", {}).get("health_check", {}) or {})
    return merged


def wan_circuits(device):
    """{interface name: commit rate kbps or None} for interfaces cabled to a circuit in Nautobot.

    A failure here never stops the health check: the WAN check falls back to interface descriptions.
    """
    from nautobot.circuits.models import CircuitTermination  # pylint: disable=import-outside-toplevel

    try:
        links = _circuit_links(device)
    except Exception:  # pylint: disable=broad-except
        logger.warning("Could not read circuit cables for %s; WAN interfaces are taken from descriptions", device,
                       exc_info=True)
        return {}
    result = {}
    for term in CircuitTermination.objects.filter(pk__in=links).select_related("circuit"):
        result[links[term.pk]] = term.circuit.commit_rate or term.port_speed or None
    return result


def _circuit_links(device):
    """{circuit termination pk: interface name} for this device's interfaces cabled straight to a circuit.

    Nautobot 3.2+ keeps cable ends in the CableToCableTermination table (the old termination_a / termination_b
    columns are gone, and not every 3.2 build accepts them as legacy lookups), so read that table when it exists.
    """
    try:
        from nautobot.dcim.models.cables import CableToCableTermination  # pylint: disable=import-outside-toplevel
    except ImportError:
        return _circuit_links_legacy(device)
    ends = list(CableToCableTermination.objects.filter(interface__device=device).values(
        "cable_id", "cable_end", "interface__name"))
    if not ends:
        return {}
    by_cable = {}
    for row in ends:
        by_cable.setdefault(row["cable_id"], []).append(row)
    links = {}
    for row in CableToCableTermination.objects.filter(
        cable_id__in=list(by_cable), circuit_termination__isnull=False
    ).values("cable_id", "cable_end", "circuit_termination_id"):
        for end in by_cable[row["cable_id"]]:
            if end["cable_end"] != row["cable_end"]:
                links[row["circuit_termination_id"]] = end["interface__name"]
                break
    return links


def _circuit_links_legacy(device):
    """Same as _circuit_links for Nautobot releases whose Cable model still has termination_a / termination_b."""
    from nautobot.circuits.models import CircuitTermination  # pylint: disable=import-outside-toplevel
    from nautobot.dcim.models import Cable, Interface  # pylint: disable=import-outside-toplevel

    interfaces = dict(Interface.objects.filter(device=device, cable__isnull=False).values_list("pk", "name"))
    if not interfaces:
        return {}
    intf_ct = ContentType.objects.get_for_model(Interface)
    term_ct = ContentType.objects.get_for_model(CircuitTermination)
    links = {}
    cables = Cable.objects.filter(
        Q(termination_a_type=intf_ct, termination_a_id__in=interfaces)
        | Q(termination_b_type=intf_ct, termination_b_id__in=interfaces)
    )
    for cable in cables:
        if cable.termination_a_type_id == intf_ct.pk and cable.termination_b_type_id == term_ct.pk:
            links[cable.termination_b_id] = interfaces[cable.termination_a_id]
        elif cable.termination_b_type_id == intf_ct.pk and cable.termination_a_type_id == term_ct.pk:
            links[cable.termination_a_id] = interfaces[cable.termination_b_id]
    return links


def history_as_of(device, hours):
    """{"interfaces"|"cdp"|"routes": {"rows", "captured_at"}} as the collector saw them `hours` ago."""
    cutoff = timezone.now() - timedelta(hours=hours)
    out = {}
    for data_type in ("interfaces", "cdp", "routes"):
        snap = (StateSnapshot.objects.filter(device=device, data_type=data_type, captured_at__lte=cutoff)
                .order_by("-captured_at").first())
        if snap and isinstance(snap.data, list):
            out[data_type] = {"rows": snap.data, "captured_at": snap.captured_at}
    return out


def previous_metrics(device, check_ids, exclude_run=None):
    """{check id: {"metrics", "age"}} from the newest completed run that stored metrics for that check."""
    queryset = (HealthCheckResult.objects.filter(device=device, check_id__in=check_ids, run__status="completed")
                .exclude(metrics={}).select_related("run"))
    if exclude_run is not None:
        queryset = queryset.exclude(run=exclude_run)
    out, now = {}, timezone.now()
    for row in queryset.order_by("check_id", "-run__created").distinct("check_id"):
        out[row.check_id] = {"metrics": row.metrics, "age": now - (row.run.finished or row.run.created)}
    return out


def _store(run, device, check, rows):
    HealthCheckResult.objects.bulk_create([
        HealthCheckResult(run=run, device=device, device_name=device.name, check_id=row["check"],
                          check_name=check.name if check else check_name(row["check"]), level=check.level if check else 0,
                          status=row["status"], message=row["message"][:5000], details=row["details"][:50],
                          metrics=row["metrics"])
        for row in rows
    ])


def execute(run, devices, checks, logger, batch_size=100, read_timeout=120):
    """Run `checks` on `devices` and store HealthCheckResult rows. Returns the findings as a list of dicts with a
    "device" key added."""
    from .runner import run_health_batch  # pylint: disable=import-outside-toplevel
    from nautobot.dcim.models import Device  # pylint: disable=import-outside-toplevel

    thresholds = health_settings()
    findings = []
    supported, unsupported = [], []
    for device in devices:
        driver = device.platform.network_driver if device.platform else ""
        (supported if driver in SUPPORTED else unsupported).append(device)
    for device in unsupported:
        driver = device.platform.network_driver if device.platform else "none"
        row = {"check": "platform", "status": SKIPPED, "details": [], "metrics": {},
               "message": f"Health checks are not built for platform {driver} yet."}
        _store(run, device, None, [row])
        findings.append(dict(row, device=device.name))

    for start in range(0, len(supported), max(batch_size, 1)):
        batch = supported[start: start + batch_size]
        followup_ids = [c.id for c in checks if c.followup]
        plans = {}
        for d in batch:
            commands, sampled = plan_commands(checks, d.platform.network_driver, thresholds)
            previous = previous_metrics(d, followup_ids, exclude_run=run) if followup_ids else {}
            plans[d.name] = (commands, sampled, {"checks": followup_ids, "previous": previous})
        try:
            results = run_health_batch(Device.objects.filter(pk__in=[d.pk for d in batch]), plans,
                                       thresholds["counter_sample_seconds"], read_timeout, thresholds=thresholds)
        except Exception as err:  # pylint: disable=broad-except
            logger.error("Could not start the device sessions: %s", err)
            results = {}
        for device in batch:
            multi = results.get(device.name)
            if multi is None or multi.failed or not isinstance(multi[0].result, dict):
                if multi is not None and multi[0].exception is not None:
                    error = error_summary(multi[0].exception, limit=2000)
                elif multi is not None:
                    error = str(multi[0].result)
                else:
                    error = "device was not run"
                status = DeviceCollectionStatus.objects.filter(device=device).first()
                details = [first_line(error)[:500] or "unknown error"]
                if status and status.last_success:
                    details.append(f"Last successful collection: {status.last_success:%Y-%m-%d %H:%M}")
                login = not error.startswith("No command worked")
                message = ("Could not log in to the device over SSH." if login
                           else "Logged in, but the device did not answer the health check commands.")
                row = {"check": "reachability", "status": ALERT, "details": details, "metrics": {},
                       "message": message}
                logger.warning("%s %s", message, details[0], extra={"object": device})
                _store(run, device, None, [row])
                findings.append(dict(row, device=device.name))
                continue
            data = multi[0].result
            ctx = DeviceContext(
                name=device.name,
                platform=device.platform.network_driver,
                outputs=data["outputs"],
                second=data["second"],
                sample_seconds=data["sample_seconds"],
                thresholds=thresholds,
                previous=previous_metrics(device, [c.id for c in checks], exclude_run=run),
                wan_interfaces=wan_circuits(device) if any(c.id == "wan_bandwidth" for c in checks) else {},
                history=history_as_of(device, thresholds["changes_lookback_hours"])
                if any(c.needs_history for c in checks) else {},
                errors=data.get("errors") or {},
                targets=list(getattr(run, "interfaces", None) or []),
            )
            for command, message in ctx.errors.items():
                logger.warning("Command failed: %s", message, extra={"object": device})
            for check in checks:
                rows = sort_findings(check.run(ctx))
                _store(run, device, check, rows)
                findings.extend(dict(row, device=device.name) for row in rows)
    return findings


def summarize(run):
    counts = {}
    for status in run.results.values_list("status", flat=True):
        counts[status] = counts.get(status, 0) + 1
    return counts


def check_name(check_id):
    check = CHECKS_BY_ID.get(check_id)
    return check.name if check else {"reachability": "Device reachability", "platform": "Platform"}.get(
        check_id, check_id)
