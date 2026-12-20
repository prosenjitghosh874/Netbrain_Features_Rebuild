"""Network State tab on the Device page."""

from nautobot.apps.ui import DistinctViewTab, TemplateExtension


class DeviceNetworkStateTab(TemplateExtension):  # pylint: disable=abstract-method
    model = "dcim.device"
    object_detail_tabs = [
        DistinctViewTab(
            weight=900,
            tab_id="network_state",
            label="Network State",
            url_name="plugins:nautobot_network_state:device_tab",
            related_object_attribute="network_state_snapshots",
            hide_if_empty=True,
        )
    ]


template_extensions = [DeviceNetworkStateTab]
