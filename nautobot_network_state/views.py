"""UI views: Host Lookup (One IP Table), Config IP Search, the Device tab, and read-only list/detail views."""

from collections import OrderedDict

from django.contrib.auth.mixins import PermissionRequiredMixin
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, render
from django.views.generic import View
from nautobot.apps import ui
from nautobot.apps.views import ObjectDetailViewMixin, ObjectListViewMixin
from nautobot.dcim.models import Device
from nautobot.dcim.views import DeviceUIViewSet

from . import filters, models, tables
from .api import serializers
from .collector.indexer import golden_config_installed
from .config_index import CATEGORY_LABELS
from .lookup import config_ip_search, host_lookup


class HostLookupView(PermissionRequiredMixin, View):
    """One IP Table: search an IP or MAC, get the switch, port and VLAN where it was last seen, with history."""

    permission_required = ["nautobot_network_state.view_hostlocation", "nautobot_network_state.view_arpentry"]

    def get(self, request):
        result = host_lookup(request.GET.get("q", ""))
        return render(request, "nautobot_network_state/host_lookup.html", {"result": result, "title": "Host Lookup"})


class ConfigIPSearchView(PermissionRequiredMixin, View):
    """Search an IP or prefix across the latest running config of every device."""

    permission_required = ["nautobot_network_state.view_configipindex"]

    def get(self, request):
        query = request.GET.get("q", "").strip()
        containing = request.GET.get("containing", "on" if not request.GET else "") == "on"
        groups, error, total, devices = OrderedDict(), "", 0, 0
        if query:
            queryset, error = config_ip_search(query, include_containing=containing)
            if not error:
                hits = list(queryset.restrict(request.user, "view")[:2000])
                total = len(hits)
                devices = len({hit.device_id for hit in hits})
                for key, label in CATEGORY_LABELS.items():
                    rows = [hit for hit in hits if hit.category == key]
                    if rows:
                        groups[label] = rows
        context = {
            "title": "Config IP Search",
            "query": query,
            "containing": containing,
            "groups": groups,
            "error": error,
            "total": total,
            "device_count": devices,
            "truncated": total >= 2000,
            "golden_config": golden_config_installed(),
            "indexed_devices": models.ConfigIPIndex.objects.values("device").distinct().count(),
        }
        return render(request, "nautobot_network_state/config_ip_search.html", context)


class DeviceNetworkStateTabView(PermissionRequiredMixin, View):
    """Network State tab on the Device page: collection status, latest tables and hosts on this switch."""

    permission_required = ["dcim.view_device", "nautobot_network_state.view_hostlocation"]

    def get(self, request, pk):
        device = get_object_or_404(Device.objects.restrict(request.user, "view"), pk=pk)
        latest = (
            models.StateSnapshot.objects.filter(device=device)
            .order_by("data_type", "-captured_at")
            .distinct("data_type")
        )
        hosts = models.HostLocation.objects.filter(device=device).order_by("interface_name", "-last_seen")
        paginator = Paginator(hosts, 100)
        context = {
            "object": device,
            "device": device,
            "verbose_name": "Device",
            "object_detail_content": DeviceUIViewSet.object_detail_content,
            "active_tab": request.GET.get("tab", "network_state"),
            "status": models.DeviceCollectionStatus.objects.filter(device=device).first(),
            "snapshots": latest,
            "hosts_page": paginator.get_page(request.GET.get("page")),
            "host_count": paginator.count,
        }
        return render(request, "nautobot_network_state/device_tab.html", context)


def _detail(*extra_panels):
    return ui.ObjectDetailContent(
        panels=(ui.ObjectFieldsPanel(section=ui.SectionChoices.LEFT_HALF, weight=100, fields="__all__"),)
        + extra_panels
    )


class _ReadOnlyViewSet(ObjectListViewMixin, ObjectDetailViewMixin):
    """List and detail only: these tables are written by the jobs, never edited by hand."""

    lookup_field = "pk"
    action_buttons = ("export",)
    object_detail_content = _detail()


class HostLocationUIViewSet(_ReadOnlyViewSet):
    queryset = models.HostLocation.objects.select_related("device", "device__location", "interface")
    filterset_class = filters.HostLocationFilterSet
    table_class = tables.HostLocationTable
    serializer_class = serializers.HostLocationSerializer


class ArpEntryUIViewSet(_ReadOnlyViewSet):
    queryset = models.ArpEntry.objects.select_related("device")
    filterset_class = filters.ArpEntryFilterSet
    table_class = tables.ArpEntryTable
    serializer_class = serializers.ArpEntrySerializer


class ConfigIPIndexUIViewSet(_ReadOnlyViewSet):
    queryset = models.ConfigIPIndex.objects.select_related("device")
    filterset_class = filters.ConfigIPIndexFilterSet
    table_class = tables.ConfigIPIndexTable
    serializer_class = serializers.ConfigIPIndexSerializer


class StateSnapshotUIViewSet(_ReadOnlyViewSet):
    queryset = models.StateSnapshot.objects.select_related("device")
    filterset_class = filters.StateSnapshotFilterSet
    table_class = tables.StateSnapshotTable
    serializer_class = serializers.StateSnapshotSerializer


class DeviceCollectionStatusUIViewSet(_ReadOnlyViewSet):
    queryset = models.DeviceCollectionStatus.objects.select_related("device")
    filterset_class = filters.DeviceCollectionStatusFilterSet
    table_class = tables.DeviceCollectionStatusTable
    serializer_class = serializers.DeviceCollectionStatusSerializer
