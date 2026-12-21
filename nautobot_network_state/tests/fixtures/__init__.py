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
    "show lldp neighbors detail": "show_lldp_neighbors_detail.txt",
    "show ip route": "show_ip_route.txt",
    "show running-config": "running_config.txt",
    "show startup-config": "running_config.txt",
    # Site Health Check
    "show clock": "hc_show_clock.txt",
    "show version": "hc_show_version.txt",
    "show processes cpu sorted": "hc_show_processes_cpu.txt",
    "show processes memory sorted | include Processor Pool": "hc_show_processes_memory.txt",
    "show interfaces": "hc_show_interfaces.txt",
    "show running-config | include Last configuration change|NVRAM config last updated|No configuration change":
        "hc_config_header.txt",
    "show spanning-tree detail | include ieee|occurr|from|is exec": "hc_stp.txt",
    "show logging | include UPDOWN": "hc_logging_updown.txt",
    "ping 8.8.8.8 repeat 5": "hc_ping.txt",
    "show sdwan bfd sessions": "hc_bfd.txt",
    "show platform hardware qfp active statistics drop": "hc_qfp.txt",
    # Palo Alto PAN-OS
    "show arp all": "panos_show_arp_all.txt",
    "show routing route": "panos_show_routing_route.txt",
    "show lldp neighbors all": "panos_show_lldp_neighbors_all.txt",
}


def fixture(name):
    return (FIXTURES / name).read_text()


