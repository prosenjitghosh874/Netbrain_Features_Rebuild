"""Captured Cisco IOS command output used by tests and the local fake SSH device."""

from pathlib import Path

FIXTURES = Path(__file__).parent

COMMAND_FILES = {
    "show ip arp": "show_ip_arp.txt",
    "show vrf": "show_vrf.txt",
    "show ip arp vrf MGMT": "show_ip_arp_vrf_mgmt.txt",
    "show mac address-table": "show_mac_address_table.txt",
    "show interfaces status": "show_interfaces_status.txt",
    "show cdp neighbors detail": "show_cdp_neighbors_detail.txt",
    "show ip route": "show_ip_route.txt",
    "show running-config": "running_config.txt",
    "show startup-config": "running_config.txt",
    # Palo Alto PAN-OS
    "show arp all": "panos_show_arp_all.txt",
    "show routing route": "panos_show_routing_route.txt",
}


def fixture(name):
    return (FIXTURES / name).read_text()


