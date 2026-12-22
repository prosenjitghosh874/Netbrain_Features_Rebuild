"""Nornir side of the health check: log in, run the planned show commands, take the second counter sample.

No database access happens here, so worker threads never hold database connections.
"""

import time

from nornir import InitNornir
from nornir.core.task import Result, Task
from nautobot_plugin_nornir.constants import NORNIR_SETTINGS

from ..collector import runner as _collector_runner  # noqa: F401  registers the Nautobot inventory plugin
from ..sshutil import error_summary, resync, send
from .checks import DEFAULT_THRESHOLDS, followup_commands


def run_device_commands(task: Task, plans, sample_seconds=30, read_timeout=120, thresholds=None) -> Result:
    """Nornir task. plans is {device name: (commands, sampled)}.

    Result.result is {"outputs": {cmd: text}, "second": {cmd: text}, "sample_seconds": float, "errors": {cmd: msg}}.
    Counter commands run first, the rest next, then the counter commands again, so the wait overlaps useful work.
    A command that fails or times out is recorded in errors and the rest still run.
    """
    plan = plans.get(task.host.name, ([], []))
    commands, sampled = plan[0], plan[1]
    followup = plan[2] if len(plan) > 2 else {}
    platform = getattr(task.host, "platform", "") or ""
    try:
        conn = task.host.get_connection("netmiko", task.nornir.config)
    except Exception as err:  # pylint: disable=broad-except
        address = getattr(task.host, "hostname", None) or task.host.name
        return Result(host=task.host, failed=True,
                      result=f"Could not open SSH to {address} ({platform}): {error_summary(err)}")
    # Netmiko also waits 10 to 20 s on its own (command echo, prompt checks) whatever read_timeout the commands
    # get. A slow or busy device can miss those, so they follow the job's read timeout too.
    if hasattr(conn, "read_timeout_override"):
        conn.read_timeout_override = read_timeout
    outputs, second, errors = {}, {}, {}
    ordered = sampled + [c for c in commands if c not in sampled]
    started = time.monotonic()
    alive = True
    for command in ordered:
        if not alive:
            errors[command] = "not run: the SSH session stopped responding"
            continue
        timeout = max(read_timeout, 60) if command.startswith("ping") else read_timeout
        output, error = send(conn, command, timeout, platform)
        if error:
            errors[command] = error
            alive = resync(conn)
        else:
            outputs[command] = output
    elapsed = 0.0
    if alive and sampled and sample_seconds:
        remaining = sample_seconds - (time.monotonic() - started)
        if remaining > 0:
            time.sleep(remaining)
        elapsed = time.monotonic() - started
        for command in sampled:
            if command not in outputs:
                continue
            output, error = send(conn, command, read_timeout, platform)
            if error:
                errors.setdefault(command, "second sample " + error)
                if not resync(conn):
                    break
            else:
                second[command] = output
    # Look closer at what the first pass found (for example the route to a neighbour that is down).
    if alive and followup.get("checks"):
        extra = followup_commands(followup["checks"], platform, outputs, thresholds or DEFAULT_THRESHOLDS,
                                  followup.get("previous"))
        for command in extra:
            output, error = send(conn, command, read_timeout, platform)
            if error:
                errors[command] = error
                if not resync(conn):
                    break
            else:
                outputs[command] = output
    if not outputs and errors:
        return Result(host=task.host, failed=True,
                      result="No command worked. " + " | ".join(errors.values()))
    return Result(host=task.host, result={"outputs": outputs, "second": second, "sample_seconds": elapsed,
                                          "errors": errors})


def run_health_batch(queryset, plans, sample_seconds, read_timeout, thresholds=None):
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
            thresholds=thresholds,
            on_failed=True,
        )
        nornir_obj.close_connections(on_failed=True)
    return results
