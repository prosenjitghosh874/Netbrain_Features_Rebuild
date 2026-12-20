"""Nornir side of the health check: log in, run the planned show commands, take the second counter sample.

No database access happens here, so worker threads never hold database connections.
"""

import time

from nornir import InitNornir
from nornir.core.task import Result, Task
from nautobot_plugin_nornir.constants import NORNIR_SETTINGS

from ..collector import runner as _collector_runner  # noqa: F401  registers the Nautobot inventory plugin


def run_device_commands(task: Task, plans, sample_seconds=30, read_timeout=120) -> Result:
    """Nornir task. plans is {device name: (commands, sampled)}.

    Result.result is {"outputs": {cmd: text}, "second": {cmd: text}, "sample_seconds": float}.
    Counter commands run first, the rest next, then the counter commands again, so the wait overlaps useful work.
    """
    commands, sampled = plans.get(task.host.name, ([], []))
    conn = task.host.get_connection("netmiko", task.nornir.config)
    outputs, second = {}, {}
    ordered = sampled + [c for c in commands if c not in sampled]
    started = time.monotonic()
    for command in ordered:
        timeout = max(read_timeout, 60) if command.startswith("ping") else read_timeout
        outputs[command] = conn.send_command(command, read_timeout=timeout)
    elapsed = 0.0
    if sampled and sample_seconds:
        remaining = sample_seconds - (time.monotonic() - started)
        if remaining > 0:
            time.sleep(remaining)
        elapsed = time.monotonic() - started
        for command in sampled:
            second[command] = conn.send_command(command, read_timeout=read_timeout)
    return Result(host=task.host, result={"outputs": outputs, "second": second, "sample_seconds": elapsed})


def run_health_batch(queryset, plans, sample_seconds, read_timeout):
    """Run run_device_commands on every device in queryset. Returns {device_name: MultiResult}."""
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
            task=run_device_commands,
            name="SITE HEALTH CHECK",
            plans=plans,
            sample_seconds=sample_seconds,
            read_timeout=read_timeout,
            on_failed=True,
        )
        nornir_obj.close_connections(on_failed=True)
    return results
