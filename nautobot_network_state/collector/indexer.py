"""Choose the freshest running config per device (Golden Config backup or the collector's own capture)
and rebuild the ConfigIPIndex for devices whose config is newer than what is indexed."""

from django.apps import apps
from django.db.models import Max

from ..models import ConfigIPIndex, StateSnapshot
from .store import index_device_config


def golden_config_installed():
    """True when the Golden Config app is installed in this Nautobot."""
    return apps.is_installed("nautobot_golden_config")


def latest_configs(devices):
    """{device_id: (config_text, source, config_date)} using whichever source is newer per device."""
    device_ids = [device.pk for device in devices]
    best = {}

    if golden_config_installed():
        from nautobot_golden_config.models import GoldenConfig  # pylint: disable=import-outside-toplevel

        for device_id, text, date in GoldenConfig.objects.filter(
            device_id__in=device_ids, backup_last_success_date__isnull=False
        ).values_list("device_id", "backup_config", "backup_last_success_date"):
            if text:
                best[device_id] = (text, "golden_config", date)

    # Collector captures (only present when the running_config data type is collected).
    latest = (
        StateSnapshot.objects.filter(device_id__in=device_ids, data_type="running_config")
        .order_by("device_id", "-captured_at")
        .distinct("device_id")
        .values_list("device_id", "data", "last_confirmed")
    )
    for device_id, text, date in latest:
        current = best.get(device_id)
        if text and (current is None or date > current[2]):
            best[device_id] = (text, "collector", date)
    return best


def reindex(devices, force=False, logger=None):
    """Rebuild the IP index for devices whose chosen config is newer than the indexed one.

    Returns (indexed_devices, total_rows, missing_devices).
    """
    devices = list(devices)
    configs = latest_configs(devices)
    indexed_dates = dict(
        ConfigIPIndex.objects.filter(device__in=devices)
        .values("device_id")
        .annotate(latest=Max("config_date"))
        .values_list("device_id", "latest")
    )
    indexed, rows, missing = 0, 0, []
    for device in devices:
        chosen = configs.get(device.pk)
        if not chosen:
            missing.append(device)
            continue
        text, source, date = chosen
        previous = indexed_dates.get(device.pk)
        if not force and previous is not None and date is not None and date <= previous:
            continue
        rows += index_device_config(device, text, source, date)
        indexed += 1
        if logger:
            logger.debug("Indexed config IPs from %s", source, extra={"object": device})
    return indexed, rows, missing
