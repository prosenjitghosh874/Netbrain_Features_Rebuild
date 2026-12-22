"""Network State: NetBrain replacement features for Nautobot."""

from importlib import metadata

from nautobot.apps import ConstanceConfigItem, NautobotAppConfig

try:
    __version__ = metadata.version("nautobot-network-state")
except metadata.PackageNotFoundError:  # pragma: no cover - running from a source tree
    __version__ = "0.0.0"


class NetworkStateConfig(NautobotAppConfig):
    """App configuration for the nautobot_network_state app."""

    name = "nautobot_network_state"
    verbose_name = "Network State"
    version = __version__
    author = "Network Engineering"
    description = (
        "Collects ARP, MAC, interface, CDP, LLDP and routing state from devices, keeps 90 days of changes, "
        "adds the One IP Table (IP/MAC host lookup), IP search across running configs, the Site Health Check and "
        "topology maps."
    )
    base_url = "network-state"
    required_settings = []
    min_version = "3.2.0"
    max_version = "3.99"
    default_settings = {
        # Days of history kept by the Purge Old State job.
        "retention_days": 90,
        # Devices per Nornir run inside the collector job. Each batch is written to the DB before the next starts.
        "batch_size": 100,
        # Also collect ARP from every VRF ("show ip arp vrf X"), not only the global table.
        "collect_vrf_arp": True,
        # Netmiko read timeout (seconds) per show command; MAC tables on big access stacks can be slow.
        "command_read_timeout": 120,
        # Display format for MAC addresses in the UI: "cisco" (aabb.ccdd.eeff), "colon" or "dash".
        "mac_display_format": "cisco",
        # If a port has more MACs than this, its MACs are shown as a "Possible Switch Port" instead of the
        # host's switch port (likely an unmanaged switch or hub behind it). 0 disables the check.
        "max_macs_per_access_port": 50,
        # Site Health Check thresholds. Any key of health/checks.py DEFAULT_THRESHOLDS can be set here, for
        # example {"cpu_alert_pct": 85, "ping_target": "1.1.1.1", "counter_sample_seconds": 30}.
        "health_check": {},
        # Reverse DNS for the One-IP Table. dns_servers is set in Nautobot's own Configuration page (see
        # constance_config below); a non-empty "dns_servers" list here overrides it.
        "dns_timeout": 2,
        "dns_workers": 20,
        # Topology Map: a device's CDP/LLDP data older than this is flagged as stale on the map.
        "topology_stale_hours": 72,
    }
    # Settings people can change in Nautobot itself (Admin > Configuration, section "Network State"),
    # without a new app configuration.
    constance_config = {
        "dns_servers": ConstanceConfigItem(
            default="10.9.9.9",
            help_text="DNS servers for Resolve DNS in the One-IP Table, comma-separated, reachable from Nautobot "
                      "over the VPN. Empty uses Nautobot's own resolver, which on Nautobot Cloud does not know "
                      "internal names.",
            field_type=str,
        ),
    }


config = NetworkStateConfig  # pylint: disable=invalid-name
