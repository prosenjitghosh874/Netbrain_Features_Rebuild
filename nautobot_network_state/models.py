"""Data models for the Network State app."""

from django.db import models
from django.urls import reverse
from nautobot.apps.models import BaseModel

from .collector.profiles import DATA_TYPES
from .config_index import CATEGORY_LABELS
from .utils import format_mac


def _mac_style():
    from django.conf import settings  # pylint: disable=import-outside-toplevel

    return settings.PLUGINS_CONFIG.get("nautobot_network_state", {}).get("mac_display_format", "cisco")


class StateSnapshot(BaseModel):
    """One captured table (ARP, MAC, interfaces, CDP, routes) or config for one device.

    A new row is written only when the content changes; otherwise last_confirmed moves forward. So the state
    of a device at time T is the newest snapshot with captured_at <= T.
    """

    device = models.ForeignKey("dcim.Device", on_delete=models.CASCADE, related_name="network_state_snapshots")
    data_type = models.CharField(max_length=32, choices=sorted(DATA_TYPES.items()))
    data = models.JSONField(blank=True, null=True, help_text="Parsed rows (tables) or text (configs).")
    data_hash = models.CharField(max_length=64)
    row_count = models.PositiveIntegerField(default=0)
    captured_at = models.DateTimeField(help_text="When this content was first seen.")
    last_confirmed = models.DateTimeField(help_text="Most recent collection that returned the same content.")

    class Meta:
        ordering = ["device", "data_type", "-captured_at"]
        indexes = [models.Index(fields=["device", "data_type", "-captured_at"])]
        verbose_name = "state snapshot"

    def __str__(self):
        return f"{self.device} {self.get_data_type_display()} @ {self.captured_at:%Y-%m-%d %H:%M}"

    def get_absolute_url(self, api=False):
        if api:
            return reverse("plugins-api:nautobot_network_state-api:statesnapshot-detail", kwargs={"pk": self.pk})
        return reverse("plugins:nautobot_network_state:statesnapshot", kwargs={"pk": self.pk})


class HostLocation(BaseModel):
    """Where a MAC address was seen: switch, access port and VLAN, with first and last time seen (F3)."""

    mac = models.CharField(max_length=12, db_index=True, help_text="12 lowercase hex digits.")
    vlan = models.PositiveIntegerField(null=True, blank=True)
    device = models.ForeignKey("dcim.Device", on_delete=models.CASCADE, related_name="network_state_hosts")
    interface_name = models.CharField(max_length=100)
    interface = models.ForeignKey(
        "dcim.Interface", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    port_description = models.CharField(max_length=255, blank=True)
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ["-last_seen"]
        unique_together = [["device", "mac", "vlan", "interface_name"]]
        verbose_name = "host location"

    def __str__(self):
        return f"{self.mac_display} on {self.device} {self.interface_name}"

    @property
    def mac_display(self):
        return format_mac(self.mac, _mac_style())

    def get_absolute_url(self, api=False):
        if api:
            return reverse("plugins-api:nautobot_network_state-api:hostlocation-detail", kwargs={"pk": self.pk})
        return reverse("plugins:nautobot_network_state:hostlocation", kwargs={"pk": self.pk})


class ArpEntry(BaseModel):
    """IP-to-MAC binding seen in a router or L3 switch ARP table. Joined to HostLocation by MAC (F3)."""

    ip_address = models.GenericIPAddressField(db_index=True)
    mac = models.CharField(max_length=12, db_index=True)
    device = models.ForeignKey("dcim.Device", on_delete=models.CASCADE, related_name="network_state_arp")
    interface_name = models.CharField(max_length=100, blank=True)
    vrf = models.CharField(max_length=100, blank=True)
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ["-last_seen"]
        unique_together = [["device", "ip_address", "mac", "vrf"]]
        verbose_name = "ARP entry"
        verbose_name_plural = "ARP entries"

    def __str__(self):
        return f"{self.ip_address} -> {self.mac_display}"

    @property
    def mac_display(self):
        return format_mac(self.mac, _mac_style())

    def get_absolute_url(self, api=False):
        if api:
            return reverse("plugins-api:nautobot_network_state-api:arpentry-detail", kwargs={"pk": self.pk})
        return reverse("plugins:nautobot_network_state:arpentry", kwargs={"pk": self.pk})


class ConfigIPIndex(BaseModel):
    """One IP address found in a device's latest running config, with the line and parent block (F4)."""

    device = models.ForeignKey("dcim.Device", on_delete=models.CASCADE, related_name="network_state_config_ips")
    ip_address = models.CharField(max_length=45)
    ip_version = models.PositiveSmallIntegerField()
    ip_hex = models.CharField(max_length=32, help_text="Fixed-width hex, so prefix searches are range lookups.")
    prefix_length = models.PositiveSmallIntegerField(null=True, blank=True)
    net_start_hex = models.CharField(max_length=32, blank=True)
    net_end_hex = models.CharField(max_length=32, blank=True)
    line = models.CharField(max_length=500)
    parent = models.CharField(max_length=255, blank=True)
    category = models.CharField(max_length=20, choices=sorted(CATEGORY_LABELS.items()))
    line_number = models.PositiveIntegerField(default=0)
    config_source = models.CharField(max_length=20, help_text="golden_config or collector")
    config_date = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["device", "line_number"]
        indexes = [
            models.Index(fields=["ip_version", "ip_hex"]),
            models.Index(fields=["ip_version", "net_start_hex", "net_end_hex"]),
        ]
        verbose_name = "config IP index entry"
        verbose_name_plural = "config IP index entries"

    def __str__(self):
        return f"{self.device}: {self.line}"

    def get_absolute_url(self, api=False):
        if api:
            return reverse("plugins-api:nautobot_network_state-api:configipindex-detail", kwargs={"pk": self.pk})
        return reverse("plugins:nautobot_network_state:configipindex", kwargs={"pk": self.pk})


class DeviceCollectionStatus(BaseModel):
    """Last collection attempt and success per device, so gaps in coverage are visible."""

    device = models.OneToOneField("dcim.Device", on_delete=models.CASCADE, related_name="network_state_status")
    last_attempt = models.DateTimeField(null=True, blank=True)
    last_success = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)

    class Meta:
        ordering = ["device"]
        verbose_name = "device collection status"
        verbose_name_plural = "device collection statuses"

    def __str__(self):
        return str(self.device)

    def get_absolute_url(self, api=False):
        if api:
            return reverse(
                "plugins-api:nautobot_network_state-api:devicecollectionstatus-detail", kwargs={"pk": self.pk}
            )
        return reverse("plugins:nautobot_network_state:devicecollectionstatus", kwargs={"pk": self.pk})
