"""Filter sets for list views and the REST API."""

import django_filters
from nautobot.apps.filters import BaseFilterSet, NaturalKeyOrPKMultipleChoiceFilter, SearchFilter
from nautobot.dcim.models import Device, Location

from .models import ArpEntry, ConfigIPIndex, DeviceCollectionStatus, HostLocation, StateSnapshot
from .utils import mac_fragment


class _DeviceFilterMixin(django_filters.FilterSet):
    device = NaturalKeyOrPKMultipleChoiceFilter(
        queryset=Device.objects.all(), to_field_name="name", label="Device (name or ID)"
    )
    location = NaturalKeyOrPKMultipleChoiceFilter(
        field_name="device__location", queryset=Location.objects.all(), to_field_name="name",
        label="Location (name or ID)",
    )


class MACFilter(django_filters.CharFilter):
    """Match any MAC format, full or partial."""

    def filter(self, qs, value):
        fragment = mac_fragment(value)
        if not fragment:
            return qs
        return qs.filter(**{f"{self.field_name}__contains": fragment})


class HostLocationFilterSet(_DeviceFilterMixin, BaseFilterSet):
    q = SearchFilter(filter_predicates={"mac": "icontains", "interface_name": "icontains",
                                        "port_description": "icontains", "device__name": "icontains"})
    mac = MACFilter()

    class Meta:
        model = HostLocation
        fields = ["id", "vlan", "interface_name", "first_seen", "last_seen"]


class ArpEntryFilterSet(_DeviceFilterMixin, BaseFilterSet):
    q = SearchFilter(filter_predicates={"ip_address": "exact", "mac": "icontains", "device__name": "icontains"})
    mac = MACFilter()

    class Meta:
        model = ArpEntry
        fields = ["id", "ip_address", "vrf", "interface_name", "first_seen", "last_seen"]


class ConfigIPIndexFilterSet(_DeviceFilterMixin, BaseFilterSet):
    q = SearchFilter(filter_predicates={"ip_address": "exact", "line": "icontains", "parent": "icontains"})

    class Meta:
        model = ConfigIPIndex
        fields = ["id", "ip_address", "ip_version", "category", "config_source"]


class StateSnapshotFilterSet(_DeviceFilterMixin, BaseFilterSet):
    q = SearchFilter(filter_predicates={"device__name": "icontains"})

    class Meta:
        model = StateSnapshot
        fields = ["id", "data_type", "captured_at", "last_confirmed"]


class DeviceCollectionStatusFilterSet(_DeviceFilterMixin, BaseFilterSet):
    q = SearchFilter(filter_predicates={"device__name": "icontains", "last_error": "icontains"})
    has_error = django_filters.BooleanFilter(method="filter_has_error")

    class Meta:
        model = DeviceCollectionStatus
        fields = ["id", "last_attempt", "last_success"]

    def filter_has_error(self, queryset, name, value):  # pylint: disable=unused-argument
        return queryset.exclude(last_error="") if value else queryset.filter(last_error="")
