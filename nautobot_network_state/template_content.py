"""Network State tab on the Device page, and Topology Map buttons on Device and Location pages."""

from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.html import format_html
from nautobot.apps.ui import DistinctViewTab, TemplateExtension


def _map_button(url, title):
    return format_html(
        '<a href="{}" class="btn btn-sm btn-outline-primary" title="{}">'
        '<span class="mdi mdi-graph-outline" aria-hidden="true"></span> Topology map</a>',
        url, title,
    )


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

    def buttons(self):
        user = self.context["request"].user
        if not user.has_perm("nautobot_network_state.view_statesnapshot"):
            return ""
        device = self.context["object"]
        url = reverse("plugins:nautobot_network_state:topology_map") + f"?device={device.pk}&hops=1"
        return _map_button(url, "This device and its neighbors")


class LocationTopologyButton(TemplateExtension):  # pylint: disable=abstract-method
    model = "dcim.location"

    def buttons(self):
        user = self.context["request"].user
        if not user.has_perm("nautobot_network_state.view_statesnapshot"):
            return ""
        location = self.context["object"]
        url = reverse("plugins:nautobot_network_state:topology_map") + f"?location={location.pk}"
        return _map_button(url, "Every device at this location")

    def right_page(self):
        """Saved maps attached to this site."""
        from .models import SavedTopologyMap  # pylint: disable=import-outside-toplevel

        user = self.context["request"].user
        if not user.has_perm("nautobot_network_state.view_savedtopologymap"):
            return ""
        maps = list(SavedTopologyMap.objects.restrict(user, "view").filter(location=self.context["object"]))
        if not maps:
            return ""
        return render_to_string("nautobot_network_state/inc/location_maps.html",
                                {"maps": maps, "location": self.context["object"]})


template_extensions = [DeviceNetworkStateTab, LocationTopologyButton]
