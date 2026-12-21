"""Nornir side of the collector: log in over SSH, run show commands, parse. No database access happens here,
so worker threads never hold database connections; the job writes results after each batch."""

import re

from nornir import InitNornir
from nornir.core.plugins.inventory import InventoryPluginRegister
from nornir.core.task import Result, Task
from nautobot_plugin_nornir.constants import NORNIR_SETTINGS
from nautobot_plugin_nornir.plugins.inventory.nautobot_orm import NautobotORMInventory

from .profiles import NORMALIZERS, TEXT_TYPES, get_profile, parse, normalize_arp

InventoryPluginRegister.register("nautobot-inventory", NautobotORMInventory)

# Device replies that mean "this command is not supported here", so nothing should be stored for it.
_CLI_ERROR = re.compile(r"^\s*% ?(Invalid input|Incomplete command|Ambiguous command|Unknown command)", re.M)
# "show lldp neighbors detail" when LLDP is switched off ("% LLDP is not enabled"), or PAN-OS rejecting a command.
_NOT_RUNNING = re.compile(r"^\s*%?\s*LLDP is not enabled|^\s*Invalid syntax|^\s*Server error", re.M | re.I)

# Lines in a config that change on every capture without a real change.
_VOLATILE_CONFIG = re.compile(
    r"^(Building configuration.*|Current configuration ?:.*|! Last configuration change.*|"
    r"! NVRAM config last updated.*|! No configuration change since last restart.*|ntp clock-period .*)$",
    re.M,
)


def clean_config(text):
    """Strip volatile header lines so an unchanged config hashes the same between runs."""
    return _VOLATILE_CONFIG.sub("", text or "").strip("\n") + "\n"


def collect_device(task: Task, data_types, collect_vrf_arp=True, read_timeout=120) -> Result:
    """Nornir task: run the show commands for one device and return parsed, normalized data.

    Result.result is {"data": {data_type: rows or text}, "skipped": {data_type: reason}}.
    """
    profile = get_profile(task.host.platform)
    if not profile:
        return Result(host=task.host, failed=True, result=f"Platform {task.host.platform!r} is not supported")
    ntc_platform = profile["ntc_platform"]
    conn = task.host.get_connection("netmiko", task.nornir.config)
    data, skipped = {}, {}

    for data_type in data_types:
        command = profile["commands"].get(data_type)
        if not command:
            skipped[data_type] = "no command for this platform"
            continue
        output = conn.send_command(command, read_timeout=read_timeout)
        if _CLI_ERROR.search(output or ""):
            skipped[data_type] = f"'{command}' not supported on this device"
            continue
        if data_type == "lldp" and _NOT_RUNNING.search(output or ""):
            skipped[data_type] = "LLDP is not enabled on this device"
            continue
        if data_type in TEXT_TYPES:
            data[data_type] = clean_config(output)
            continue
        kwargs = ({"raw_names": True} if profile.get("raw_interface_names") and data_type in ("arp", "routes", "lldp")
                  else {})
        if data_type == "lldp":
            # LLDP is extra: a reply the template cannot read must not fail the rest of the device's collection.
            try:
                parsed = parse(ntc_platform, command, output)
            except Exception as err:  # pylint: disable=broad-except
                skipped[data_type] = f"could not parse '{command}': {err}"
                continue
        else:
            parsed = parse(ntc_platform, command, output)
        rows = NORMALIZERS[data_type](parsed, **kwargs)
        if data_type == "arp" and collect_vrf_arp and profile.get("vrf_list"):
            vrf_output = conn.send_command(profile["vrf_list"], read_timeout=read_timeout)
            if not _CLI_ERROR.search(vrf_output or ""):
                for vrf_row in parse(ntc_platform, profile["vrf_list"], vrf_output):
                    vrf = vrf_row.get("name")
                    if not vrf:
                        continue
                    vrf_command = profile["vrf_arp"].format(vrf=vrf)
                    vrf_arp = conn.send_command(vrf_command, read_timeout=read_timeout)
                    if not _CLI_ERROR.search(vrf_arp or ""):
                        rows.extend(normalize_arp(parse(ntc_platform, "show ip arp", vrf_arp), vrf=vrf))
        data[data_type] = rows

    return Result(host=task.host, result={"data": data, "skipped": skipped})


def run_batch(queryset, data_types, collect_vrf_arp, read_timeout):
    """Run collect_device on every device in queryset. Returns {device_name: MultiResult}."""
    with InitNornir(
        runner=NORNIR_SETTINGS.get("runner"),
        logging={"enabled": False},
        inventory={
            "plugin": "nautobot-inventory",
            "options": {
                "credentials_class": NORNIR_SETTINGS.get("credentials"),
                "params": NORNIR_SETTINGS.get("inventory_params"),
                "queryset": queryset,
            },
        },
    ) as nornir_obj:
        results = nornir_obj.run(
            task=collect_device,
            name="COLLECT NETWORK STATE",
            data_types=data_types,
            collect_vrf_arp=collect_vrf_arp,
            read_timeout=read_timeout,
            on_failed=True,
        )
        # Close SSH sessions before returning.
        nornir_obj.close_connections(on_failed=True)
    return results
