"""Jobs: Collect Network State, Index Config IPs, Purge Old State. All are read-only on devices."""

from datetime import timedelta

from django.conf import settings
from django.utils import timezone
from nautobot.apps.jobs import (
    BooleanVar, IntegerVar, Job, MultiChoiceVar, MultiObjectVar, ObjectVar, StringVar, register_jobs,
)
from nautobot.dcim.models import Device, Location
from nautobot.extras.models import Role

from .collector.indexer import reindex
from .collector.profiles import DATA_TYPES, DEFAULT_DATA_TYPES, PROFILES, classify_ports, get_profile
from .health.checks import ALERT, CHECKS, LEVEL_CHOICES, checks_for
from .models import ArpEntry, DeviceCollectionStatus, HealthCheckRun, HostLocation, StateSnapshot
from .sshutil import error_summary, first_line

name = "Network State"  # pylint: disable=invalid-name


def app_settings():
    """This app's PLUGINS_CONFIG merged over its defaults."""
    from . import NetworkStateConfig  # pylint: disable=import-outside-toplevel

    merged = dict(NetworkStateConfig.default_settings)
    merged.update(settings.PLUGINS_CONFIG.get("nautobot_network_state", {}))
    return merged


def device_scope(devices=None, locations=None, roles=None, include_inactive=False):
    """Devices on supported platforms, filtered by the job inputs."""
    queryset = Device.objects.filter(platform__network_driver__in=list(PROFILES))
    queryset = queryset.exclude(primary_ip4__isnull=True, primary_ip6__isnull=True)
    # Panorama is a management server, not a firewall: it has no ARP or routing table to collect.
    queryset = queryset.exclude(device_type__model__icontains="panorama")
    if not include_inactive:
        queryset = queryset.filter(status__name="Active")
    if devices:
        queryset = queryset.filter(pk__in=[d.pk for d in devices])
    if locations:
        location_ids = set()
        for location in locations:
            location_ids.update(location.descendants(include_self=True).values_list("pk", flat=True))
        queryset = queryset.filter(location__in=location_ids)
    if roles:
        queryset = queryset.filter(role__in=roles)
    return queryset.select_related("location", "platform").order_by("location__name", "name")


def exclusion_reason(device, locations=None, roles=None, include_inactive=False, location_ids=None):
    """Why device_scope() leaves this device out, in words for the job log. None if it is in scope."""
    driver = device.platform.network_driver if device.platform else ""
    if not device.platform:
        return "it has no platform set in Nautobot"
    if driver not in PROFILES:
        return (f"its platform {device.platform.name} has network driver {driver or '(empty)'!r}, which the "
                f"collector does not support (supported: {', '.join(sorted(PROFILES))})")
    if device.primary_ip4_id is None and device.primary_ip6_id is None:
        return "it has no primary IP in Nautobot, so there is no address to SSH to"
    if device.device_type and "panorama" in (device.device_type.model or "").lower():
        return "it is a Panorama management server, which has no ARP or routing table"
    if not include_inactive and (device.status is None or device.status.name != "Active"):
        return (f"its status is {device.status.name if device.status else '(none)'}, not Active (tick "
                f"'Include inactive' to collect it anyway)")
    if locations:
        if location_ids is None:
            location_ids = set()
            for location in locations:
                location_ids.update(location.descendants(include_self=True).values_list("pk", flat=True))
        if device.location_id not in location_ids:
            return f"it is at {device.location}, outside the locations chosen"
    if roles and device.role_id not in {role.pk for role in roles}:
        return f"its role {device.role} is not one of the roles chosen"
    return None


def log_excluded(logger, scope, devices=None, locations=None, roles=None, include_inactive=False, limit=50):
    """Log, per device, why devices the user picked (or devices at the chosen locations) were left out."""
    in_scope = {device.pk for device in scope}
    if devices:
        candidates = [device for device in devices if device.pk not in in_scope]
    elif locations:
        location_ids = set()
        for location in locations:
            location_ids.update(location.descendants(include_self=True).values_list("pk", flat=True))
        candidates = list(Device.objects.filter(location__in=location_ids).exclude(pk__in=in_scope)
                          .select_related("platform", "status", "device_type", "location", "role").order_by("name"))
    else:
        return 0
    # Devices the user picked by name are warnings; other devices at a chosen site (patch panels, APs) are info.
    log = logger.warning if devices else logger.info
    for device in candidates[:limit]:
        reason = exclusion_reason(device, locations, roles, include_inactive)
        log("Skipped: %s.", reason or "it did not match the job filters", extra={"object": device})
    if len(candidates) > limit:
        log("%d more devices were skipped for the same kinds of reasons.", len(candidates) - limit)
    return len(candidates)


class _ScopeMixin:
    devices = MultiObjectVar(model=Device, required=False, description="Leave empty for all devices in scope.")
    locations = MultiObjectVar(model=Location, required=False, description="Includes child locations.")
    roles = MultiObjectVar(model=Role, required=False, query_params={"content_types": "dcim.device"})
    include_inactive = BooleanVar(default=False, description="Also include devices whose status is not Active.")


class CollectNetworkState(_ScopeMixin, Job):
    """Log in to devices over SSH (Nornir, the same credentials Golden Config uses) and store ARP, MAC,
    interface, CDP and routing state. Updates the One IP Table and, optionally, the config IP index."""

    data_types = MultiChoiceVar(
        choices=tuple(DATA_TYPES.items()),
        default=DEFAULT_DATA_TYPES,
        required=False,
        description="Running config is optional: Golden Config backups are used for config search otherwise.",
    )
    update_config_index = BooleanVar(default=True, description="Re-index IPs in configs that changed.")
    read_timeout = IntegerVar(required=False, min_value=10, max_value=1800, label="Read timeout (seconds)",
                              description="How long to wait for each device reply, including the short waits after "
                                          "login. Empty uses the app setting command_read_timeout (default 120). "
                                          "Raise it for big stacks or slow links.")

    class Meta:
        name = "Collect Network State"
        description = "Collect ARP, MAC, interface, CDP and route tables from devices (read-only show commands)."
        has_sensitive_variables = False
        soft_time_limit = 3 * 60 * 60
        time_limit = 4 * 60 * 60

    def run(  # pylint: disable=arguments-differ,too-many-arguments,too-many-locals
        self, *, devices=None, locations=None, roles=None, include_inactive=False, data_types=None,
        update_config_index=True, read_timeout=None,
    ):
        from .collector.runner import run_batch  # pylint: disable=import-outside-toplevel
        from .collector.store import save_snapshot, update_arp_entries, update_host_locations  # pylint: disable=import-outside-toplevel

        cfg = app_settings()
        data_types = list(data_types or DEFAULT_DATA_TYPES)
        scope = list(device_scope(devices, locations, roles, include_inactive))
        log_excluded(self.logger, scope, devices, locations, roles, include_inactive)
        if not scope:
            self.logger.warning("No devices matched. Devices need a supported platform network driver "
                                "(%s), a primary IP and Active status.", ", ".join(sorted(PROFILES)))
            return "No devices in scope"
        self.logger.info("Collecting %s from %d devices in batches of %d.", ", ".join(data_types), len(scope),
                         cfg["batch_size"])

        totals = {"ok": 0, "partial": 0, "failed": 0, "snapshots": 0, "hosts_new": 0, "arp_new": 0}
        succeeded = []
        batch_size = max(int(cfg["batch_size"]), 1)
        for start in range(0, len(scope), batch_size):
            batch = scope[start : start + batch_size]
            by_name = {device.name: device for device in batch}
            now = timezone.now()
            DeviceCollectionStatus.objects.bulk_create(
                [DeviceCollectionStatus(device=device) for device in batch], ignore_conflicts=True
            )
            DeviceCollectionStatus.objects.filter(device__in=batch).update(last_attempt=now)
            try:
                results = run_batch(
                    Device.objects.filter(pk__in=[d.pk for d in batch]),
                    data_types,
                    cfg["collect_vrf_arp"],
                    int(read_timeout or cfg["command_read_timeout"]),
                )
            except Exception as err:  # pylint: disable=broad-except
                self.logger.error("Batch %d failed to start: %s", start // batch_size + 1, err)
                totals["failed"] += len(batch)
                continue

            for host_name, multi_result in results.items():
                device = by_name.get(host_name)
                if device is None:
                    continue
                result = multi_result[0]
                if multi_result.failed or not isinstance(result.result, dict):
                    if result.exception is not None:
                        error = error_summary(result.exception, limit=2000)
                    else:
                        error = str(result.result)
                    error = error.strip()[:2000] or "unknown error"
                    self.logger.warning("Collection failed: %s", first_line(error), extra={"object": device})
                    DeviceCollectionStatus.objects.filter(device=device).update(last_error=error)
                    totals["failed"] += 1
                    continue
                data = result.result["data"]
                for data_type, reason in result.result["skipped"].items():
                    self.logger.debug("Skipped %s: %s", data_type, reason, extra={"object": device})
                errors = result.result.get("errors") or {}
                for data_type, message in errors.items():
                    self.logger.warning("Could not collect %s: %s", data_type, message, extra={"object": device})
                for data_type, value in data.items():
                    totals["snapshots"] += int(save_snapshot(device, data_type, value, now))
                profile = get_profile(device.platform.network_driver) or {}
                if "mac" in data and profile.get("host_locations", True):
                    ports = classify_ports(
                        data["mac"], data.get("interfaces", []), data.get("cdp", []) + data.get("lldp", []),
                        cfg["max_macs_per_access_port"],
                    )
                    created, _ = update_host_locations(device, data["mac"], ports, data.get("interfaces", []), now)
                    totals["hosts_new"] += created
                if "arp" in data:
                    created, _ = update_arp_entries(device, data["arp"], now, route_rows=data.get("routes"))
                    totals["arp_new"] += created
                last_error = "\n".join(f"{k}: {v}" for k, v in errors.items())[:2000]
                DeviceCollectionStatus.objects.filter(device=device).update(last_success=now, last_error=last_error)
                totals["ok"] += 1
                totals["partial"] += int(bool(errors))
                succeeded.append(device)
            self.logger.info("Batch %d done: %d of %d devices processed so far.", start // batch_size + 1,
                             min(start + batch_size, len(scope)), len(scope))

        if update_config_index:
            indexed, rows, missing = reindex(scope, logger=self.logger)
            self.logger.info("Config IP index: %d devices re-indexed (%d addresses); %d devices have no config "
                             "backup yet.", indexed, rows, len(missing))

        partial = f" ({totals['partial']} with some commands missing)" if totals["partial"] else ""
        summary = (f"{totals['ok']} devices collected{partial}, {totals['failed']} failed, {totals['snapshots']} changed "
                   f"tables stored, {totals['hosts_new']} new host locations, {totals['arp_new']} new ARP entries.")
        self.logger.info(summary)
        if totals["failed"] and not totals["ok"]:
            raise RuntimeError("Collection failed on every device. " + summary)
        return summary


class IndexConfigIPs(_ScopeMixin, Job):
    """Rebuild the IP-in-config index from the newest running config per device (Golden Config backup or the
    collector's own capture, whichever is newer)."""

    force = BooleanVar(default=False, description="Re-index every device even if its config has not changed.")

    class Meta:
        name = "Index Config IPs"
        description = "Rebuild the index used by Config IP Search from Golden Config backups. No device access."
        has_sensitive_variables = False

    def run(self, *, devices=None, locations=None, roles=None, include_inactive=False, force=False):  # pylint: disable=arguments-differ
        scope = list(device_scope(devices, locations, roles, include_inactive))
        indexed, rows, missing = reindex(scope, force=force, logger=self.logger)
        for device in missing[:50]:
            self.logger.warning("No running config available (no Golden Config backup or collector capture).",
                                extra={"object": device})
        summary = f"{indexed} devices re-indexed, {rows} addresses indexed, {len(missing)} devices without a config."
        self.logger.info(summary)
        return summary


class PurgeOldState(Job):
    """Delete state older than the retention window (default 90 days)."""

    retention_days = IntegerVar(required=False, min_value=1,
                                description="Leave empty to use the app setting (default 90).")

    class Meta:
        name = "Purge Old State"
        description = "Delete snapshots, host locations and ARP entries not seen within the retention window."
        has_sensitive_variables = False

    def run(self, *, retention_days=None):  # pylint: disable=arguments-differ
        days = retention_days or int(app_settings()["retention_days"])
        cutoff = timezone.now() - timedelta(days=days)
        # Keep the newest snapshot per device and type even if old, so "state at time T" still has a baseline.
        deleted_snapshots = 0
        old = StateSnapshot.objects.filter(last_confirmed__lt=cutoff)
        newest_ids = set(
            StateSnapshot.objects.order_by("device_id", "data_type", "-captured_at")
            .distinct("device_id", "data_type")
            .values_list("pk", flat=True)
        )
        deleted_snapshots = old.exclude(pk__in=newest_ids).delete()[0]
        deleted_hosts = HostLocation.objects.filter(last_seen__lt=cutoff).delete()[0]
        deleted_arp = ArpEntry.objects.filter(last_seen__lt=cutoff).delete()[0]
        deleted_runs = HealthCheckRun.objects.filter(created__lt=cutoff).delete()[0]
        summary = (f"Retention {days} days: deleted {deleted_snapshots} snapshots, {deleted_hosts} host locations, "
                   f"{deleted_arp} ARP entries, {deleted_runs} health check records.")
        self.logger.info(summary)
        return summary


class SiteHealthCheck(Job):
    """Run the level 1 / level 2 troubleshooting checks on every device at a site (or on chosen devices).

    Read-only show commands and a ping. Started from Apps > Network State > Site Health Check, or here."""

    location = ObjectVar(model=Location, required=False, description="Site to check. Includes child locations.")
    devices = MultiObjectVar(model=Device, required=False, query_params={"location": "$location"},
                             description="Leave empty for every device at the site.")
    levels = MultiChoiceVar(choices=LEVEL_CHOICES, default=["1"], required=False)
    checks = MultiChoiceVar(choices=tuple((c.id, f"L{c.level}: {c.name}") for c in CHECKS), required=False,
                            description="Run only these checks (in addition to any levels chosen).")
    escalate = BooleanVar(default=True, description="Run Level 2 automatically when Level 1 finds an alert.")
    run_id = StringVar(required=False, description="Filled in by the Site Health Check page. Leave empty.")

    class Meta:
        name = "Site Health Check"
        description = "Level 1 and Level 2 troubleshooting checks for a site or devices (read-only)."
        has_sensitive_variables = False
        soft_time_limit = 30 * 60
        time_limit = 40 * 60

    def run(  # pylint: disable=arguments-differ,too-many-arguments
        self, *, location=None, devices=None, levels=None, checks=None, escalate=True, run_id="",
    ):
        from .health.engine import execute, summarize  # pylint: disable=import-outside-toplevel

        run = HealthCheckRun.objects.filter(pk=run_id).first() if run_id else None
        if run is None:
            run = HealthCheckRun.objects.create(
                location=location, levels=[int(v) for v in (levels or [])], check_ids=list(checks or []),
                escalate=escalate, requested_by=getattr(self.user, "username", "") or "",
            )
            if devices:
                run.devices.set(devices)
        run.job_result = self.job_result
        run.status, run.started = "running", timezone.now()
        run.save()
        try:
            chosen = list(run.devices.select_related("platform", "location"))
            if chosen:
                scope = chosen
            elif run.location:
                scope = list(device_scope(locations=[run.location]))
                log_excluded(self.logger, scope, locations=[run.location])
            else:
                raise ValueError("Choose a site or at least one device.")
            if not scope:
                raise ValueError(f"No devices to check at {run.location}. Devices need a supported platform, a "
                                 "primary IP and Active status.")
            run.device_count = len(scope)
            run.save()
            selected = checks_for(run.levels or ([] if run.check_ids else [1]), run.check_ids)
            self.logger.info("Running %d checks on %d devices.", len(selected), len(scope))
            cfg = app_settings()
            findings = execute(run, scope, selected, self.logger, int(cfg["batch_size"]),
                               int(cfg["command_read_timeout"]))
            if run.escalate and 2 not in run.levels and any(f["status"] == ALERT for f in findings):
                level2 = [c for c in checks_for([2]) if c.id not in run.check_ids]
                if level2:
                    self.logger.info("Level 1 found alerts, running Level 2.")
                    run.escalated = True
                    unreachable = {f["device"] for f in findings if f["check"] in ("reachability", "platform")}
                    execute(run, [d for d in scope if d.name not in unreachable], level2, self.logger,
                            int(cfg["batch_size"]), int(cfg["command_read_timeout"]))
            run.summary = summarize(run)
            run.status = "completed"
        except Exception as err:
            run.status, run.error = "failed", str(err)[:2000]
            raise
        finally:
            run.finished = timezone.now()
            run.save()
        summary = ", ".join(f"{count} {status}" for status, count in sorted(run.summary.items()))
        self.logger.info("Done: %s.", summary or "no findings")
        return f"{run.get_absolute_url()} {summary}"


class ResolveDNSNames(Job):
    """Reverse-DNS every IP in the One-IP Table (NetBrain's "Resolve All DNS")."""

    locations = MultiObjectVar(model=Location, required=False,
                               description="Only IPs learned on gateways at these locations (includes children).")
    only_missing = BooleanVar(default=True, description="Skip IPs that already have a name.")
    older_than_days = IntegerVar(default=7, min_value=0,
                                 description="Re-resolve names looked up more than this many days ago. 0 = all.")
    dns_servers = StringVar(required=False, label="DNS servers",
                            description="Comma-separated, for this run only. Empty uses the DNS servers set under "
                                        "Admin > Configuration, section Network State (default 10.9.9.9).")

    class Meta:
        name = "Resolve DNS Names"
        description = "Reverse DNS (PTR) lookups for the One-IP Table's DNS Name column. No device access."
        has_sensitive_variables = False
        soft_time_limit = 2 * 60 * 60
        time_limit = 3 * 60 * 60

    def run(self, *, locations=None, only_missing=True, older_than_days=7, dns_servers=""):  # pylint: disable=arguments-differ
        from django.db.models import Q  # pylint: disable=import-outside-toplevel

        from .dnslookup import CONFIG_HINT, clear_placeholders, resolve_many, save_names  # pylint: disable=import-outside-toplevel
        from .dnslookup import _as_list  # pylint: disable=import-outside-toplevel
        from .dnslookup import dns_servers as configured_dns  # pylint: disable=import-outside-toplevel

        cfg = app_settings()
        servers = _as_list(dns_servers) or configured_dns(cfg)
        if not servers:
            self.logger.warning("No DNS servers are set, so Nautobot's own resolver is used. On Nautobot Cloud it "
                                "does not know internal names. " + CONFIG_HINT)
        cleared = clear_placeholders()
        if cleared:
            self.logger.info("Cleared %d cloud placeholder names (like ip-10-1-2-3.ec2.internal) stored earlier.",
                             cleared)
        queryset = ArpEntry.objects.all()
        if locations:
            location_ids = set()
            for location in locations:
                location_ids.update(location.descendants(include_self=True).values_list("pk", flat=True))
            queryset = queryset.filter(device__location__in=location_ids)
        stale = Q(dns_resolved_at__isnull=True)
        if older_than_days:
            stale |= Q(dns_resolved_at__lt=timezone.now() - timedelta(days=older_than_days))
        else:
            stale = Q()
        if only_missing:
            queryset = queryset.filter(Q(dns_name="") & stale)
        else:
            queryset = queryset.filter(stale)
        ips = sorted(set(queryset.values_list("ip_address", flat=True)))
        self.logger.info("Resolving %d IPs with %s.", len(ips), ", ".join(servers) if servers else "the system resolvers")
        named, problems = 0, {}
        for start in range(0, len(ips), 2000):
            chunk = ips[start : start + 2000]
            names = resolve_many(chunk, servers, float(cfg["dns_timeout"]), int(cfg["dns_workers"]), problems)
            named += save_names(names)
        if problems.get("placeholder"):
            self.logger.warning("%d IPs only got a cloud placeholder name, which was not stored. " + CONFIG_HINT,
                                problems["placeholder"])
        if problems.get("error"):
            self.logger.warning("%d lookups failed or timed out on %s. Check that the VPN lets Nautobot reach them "
                                "on port 53.", problems["error"], ", ".join(servers) or "the system resolvers")
        summary = f"{len(ips)} IPs looked up, {named} have a DNS name."
        self.logger.info(summary)
        return summary


jobs = [CollectNetworkState, IndexConfigIPs, PurgeOldState, SiteHealthCheck, ResolveDNSNames]
register_jobs(*jobs)
