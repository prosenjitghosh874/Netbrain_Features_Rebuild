"""Tables for list views."""

import django_tables2 as tables
from nautobot.apps.tables import BaseTable, ToggleColumn

from .models import ArpEntry, ConfigIPIndex, DeviceCollectionStatus, HostLocation, StateSnapshot


class HostLocationTable(BaseTable):
    pk = ToggleColumn()
    mac = tables.Column(linkify=True, verbose_name="MAC", accessor="mac_display", order_by=("mac",))
    vlan = tables.Column(verbose_name="VLAN")
    device = tables.Column(linkify=True, verbose_name="Switch")
    location = tables.Column(accessor="device__location", linkify=True, verbose_name="Location")
    interface_name = tables.Column(verbose_name="Port")
    port_description = tables.Column(verbose_name="Port description")
    first_seen = tables.DateTimeColumn()
    last_seen = tables.DateTimeColumn()

    class Meta(BaseTable.Meta):
        model = HostLocation
        fields = ("pk", "mac", "vlan", "device", "location", "interface_name", "port_description", "first_seen",
                  "last_seen")


class ArpEntryTable(BaseTable):
    pk = ToggleColumn()
    ip_address = tables.Column(linkify=True, verbose_name="IP address")
    mac = tables.Column(verbose_name="MAC", accessor="mac_display", order_by=("mac",))
    device = tables.Column(linkify=True, verbose_name="Seen on")
    interface_name = tables.Column(verbose_name="Interface")
    vrf = tables.Column(verbose_name="VRF")
    first_seen = tables.DateTimeColumn()
    last_seen = tables.DateTimeColumn()

    class Meta(BaseTable.Meta):
        model = ArpEntry
        fields = ("pk", "ip_address", "mac", "device", "interface_name", "vrf", "first_seen", "last_seen")


class ConfigIPIndexTable(BaseTable):
    pk = ToggleColumn()
    device = tables.Column(linkify=True)
    ip_address = tables.Column(linkify=True, verbose_name="IP")
    category = tables.Column()
    parent = tables.Column(verbose_name="Block")
    line = tables.TemplateColumn("<code>{{ record.line }}</code>")
    config_source = tables.Column(verbose_name="Source")
    config_date = tables.DateTimeColumn(verbose_name="Config date")

    class Meta(BaseTable.Meta):
        model = ConfigIPIndex
        fields = ("pk", "device", "ip_address", "category", "parent", "line", "config_source", "config_date")


class StateSnapshotTable(BaseTable):
    pk = ToggleColumn()
    device = tables.Column(linkify=True)
    data_type = tables.Column(linkify=lambda record: record.get_absolute_url())
    row_count = tables.Column(verbose_name="Rows / lines")
    captured_at = tables.DateTimeColumn(verbose_name="First seen")
    last_confirmed = tables.DateTimeColumn(verbose_name="Last confirmed")

    class Meta(BaseTable.Meta):
        model = StateSnapshot
        fields = ("pk", "device", "data_type", "row_count", "captured_at", "last_confirmed")


class DeviceCollectionStatusTable(BaseTable):
    pk = ToggleColumn()
    device = tables.Column(linkify=True)
    last_attempt = tables.DateTimeColumn()
    last_success = tables.DateTimeColumn()
    last_error = tables.Column(linkify=lambda record: record.get_absolute_url())

    class Meta(BaseTable.Meta):
        model = DeviceCollectionStatus
        fields = ("pk", "device", "last_attempt", "last_success", "last_error")
