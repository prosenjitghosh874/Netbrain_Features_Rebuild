"""Menu entries under Apps > Network State."""

from nautobot.apps.ui import NavMenuGroup, NavMenuItem, NavMenuTab

menu_items = (
    NavMenuTab(
        name="Apps",
        groups=(
            NavMenuGroup(
                name="Network State",
                weight=200,
                items=(
                    NavMenuItem(link="plugins:nautobot_network_state:health_check", name="Site Health Check",
                                permissions=["nautobot_network_state.view_healthcheckrun"], weight=50),
                    NavMenuItem(link="plugins:nautobot_network_state:topology_map", name="Topology Map",
                                permissions=["nautobot_network_state.view_statesnapshot"], weight=70),
                    NavMenuItem(link="plugins:nautobot_network_state:saved_maps", name="Saved Topology Maps",
                                permissions=["nautobot_network_state.view_savedtopologymap"], weight=75),
                    NavMenuItem(link="plugins:nautobot_network_state:arpentry_list", name="One-IP Table",
                                permissions=["nautobot_network_state.view_arpentry"], weight=90),
                    NavMenuItem(link="plugins:nautobot_network_state:host_lookup", name="Host Lookup (location history)",
                                permissions=["nautobot_network_state.view_hostlocation"], weight=100),
                    NavMenuItem(link="plugins:nautobot_network_state:config_ip_search", name="Config IP Search",
                                permissions=["nautobot_network_state.view_configipindex"], weight=200),
                    NavMenuItem(link="plugins:nautobot_network_state:hostlocation_list", name="Host Locations",
                                permissions=["nautobot_network_state.view_hostlocation"], weight=300),
                    NavMenuItem(link="plugins:nautobot_network_state:statesnapshot_list", name="State Snapshots",
                                permissions=["nautobot_network_state.view_statesnapshot"], weight=500),
                    NavMenuItem(link="plugins:nautobot_network_state:devicecollectionstatus_list",
                                name="Collection Status",
                                permissions=["nautobot_network_state.view_devicecollectionstatus"], weight=600),
                ),
            ),
        ),
    ),
)
