"""Tables for list views."""

import django_tables2 as tables
from nautobot.apps.tables import BaseTable, ToggleColumn

from .one_ip import vlan_for
from .models import ArpEntry, ConfigIPIndex, DeviceCollectionStatus, HostLocation, StateSnapshot


class HostLocationTable(BaseTable):
    pk = ToggleColumn()
    mac = tables.Column(linkify=True, verbose_name="MAC", accessor="mac_display", order_by=("mac",))
    vlan = tables.Column(verbose_name="VLAN")
    device = tables.Column(linkify=True, verbose_name="Switch")
    location = tables.Column(accessor="device__location", linkify=True, verbose_name="Location")
    interface_name = tables.Column(verbose_name="Port")
    kind = tables.Column(verbose_name="Port type")
    port_description = tables.Column(verbose_name="Port description")
    first_seen = tables.DateTimeColumn()
    last_seen = tables.DateTimeColumn()

    class Meta(BaseTable.Meta):
        model = HostLocation
        fields = ("pk", "mac", "vlan", "device", "location", "interface_name", "kind", "port_description",
                  "first_seen", "last_seen")


class ArpEntryTable(BaseTable):
    """The One-IP Table. Columns follow NetBrain's: switch columns come from annotate_one_ip()."""

    pk = ToggleColumn()
    ip_address = tables.TemplateColumn(
        '<a href="{% url \'plugins:nautobot_network_state:host_lookup\' %}?q={{ record.ip_address }}" '
        'title="Location history">{{ record.ip_address }}</a>',
        verbose_name="IP Address", order_by=("ip_address",),
    )
    lan_segment = tables.Column(verbose_name="LAN Segment")
    mac = tables.Column(verbose_name="MAC Address", accessor="mac_display", order_by=("mac",))
    vendor = tables.Column()
    switch_port = tables.TemplateColumn(
        "{% if record.switch_port %}{{ record.switch_name }}.{{ record.switch_port }}{% else %}&mdash;{% endif %}",
        verbose_name="Switch Port", order_by=("switch_name", "switch_port"),
    )
    possible_switch_port = tables.TemplateColumn(
        "{% if record.possible_port %}{{ record.possible_switch }}.{{ record.possible_port }}"
        "{% else %}&mdash;{% endif %}",
        verbose_name="Possible Switch Port", order_by=("possible_switch", "possible_port"),
    )
    vlan = tables.Column(verbose_name="VLAN ID", empty_values=(), orderable=False)
    dns_name = tables.Column(verbose_name="DNS Name")
    gateway = tables.Column(verbose_name="Gateway", empty_values=(), order_by=("device__name", "interface_name"))
    description = tables.Column(verbose_name="Description", accessor="port_description", order_by=("port_description",))
    data_source = tables.Column(verbose_name="Data Source", empty_values=(), orderable=False)
    vrf = tables.Column(verbose_name="VRF")
    location = tables.Column(accessor="device__location", linkify=True, verbose_name="Location")
    last_seen = tables.DateTimeColumn(verbose_name="Data Retrieved")
    first_seen = tables.DateTimeColumn(verbose_name="First seen")
    actions = tables.TemplateColumn(
        '<form method="post" action="{% url \'plugins:nautobot_network_state:one_ip_resolve_dns\' pk=record.pk %}" '
        'class="d-inline">{% csrf_token %}<input type="hidden" name="return_url" value="{{ request.get_full_path }}">'
        '<button type="submit" class="btn btn-xs btn-outline-secondary" title="Resolve DNS">Resolve DNS</button>'
        "</form>",
        verbose_name="", orderable=False, exclude_from_export=True,
    )

    class Meta(BaseTable.Meta):
        model = ArpEntry
        fields = ("pk", "ip_address", "lan_segment", "mac", "vendor", "switch_port", "possible_switch_port", "vlan",
                  "dns_name", "gateway", "description", "data_source", "vrf", "location", "last_seen", "first_seen",
                  "actions")
        default_columns = ("pk", "ip_address", "lan_segment", "mac", "vendor", "switch_port",
                           "possible_switch_port", "vlan", "dns_name", "gateway", "description", "data_source",
                           "last_seen", "actions")

    def render_vlan(self, record):
        vlan = vlan_for(record)
        return vlan if vlan is not None else "\u2014"

    def render_gateway(self, record):
        return record.gateway

    def render_data_source(self, record):  # pylint: disable=unused-argument
        return "ARP Table"

    def value_vlan(self, record):
        return vlan_for(record)

    def value_gateway(self, record):
        return record.gateway

    def value_data_source(self, record):  # pylint: disable=unused-argument
        return "ARP Table"

    def value_switch_port(self, record):
        return f"{record.switch_name}.{record.switch_port}" if getattr(record, "switch_port", None) else ""

    def value_possible_switch_port(self, record):
        return f"{record.possible_switch}.{record.possible_port}" if getattr(record, "possible_port", None) else ""

    def value_ip_address(self, record):
        return record.ip_address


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
