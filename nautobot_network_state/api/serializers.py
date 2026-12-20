"""REST API serializers (read-only)."""

from nautobot.apps.api import BaseModelSerializer

from ..models import ArpEntry, ConfigIPIndex, DeviceCollectionStatus, HostLocation, StateSnapshot


class HostLocationSerializer(BaseModelSerializer):
    class Meta:
        model = HostLocation
        fields = "__all__"


class ArpEntrySerializer(BaseModelSerializer):
    class Meta:
        model = ArpEntry
        fields = "__all__"


class ConfigIPIndexSerializer(BaseModelSerializer):
    class Meta:
        model = ConfigIPIndex
        fields = "__all__"


class StateSnapshotSerializer(BaseModelSerializer):
    class Meta:
        model = StateSnapshot
        fields = "__all__"


class DeviceCollectionStatusSerializer(BaseModelSerializer):
    class Meta:
        model = DeviceCollectionStatus
        fields = "__all__"
