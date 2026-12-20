"""Read-only REST API, plus /host-lookup/ and /config-ip-search/ endpoints."""

from rest_framework.decorators import action
from rest_framework.response import Response
from nautobot.apps.api import ReadOnlyModelViewSet

from .. import filters, models
from ..lookup import config_ip_search, host_lookup
from . import serializers


class HostLocationViewSet(ReadOnlyModelViewSet):  # pylint: disable=too-many-ancestors
    queryset = models.HostLocation.objects.select_related("device", "interface")
    serializer_class = serializers.HostLocationSerializer
    filterset_class = filters.HostLocationFilterSet

    @action(detail=False, methods=["get"], url_path="lookup")
    def lookup(self, request):
        """GET ?q=<ip or mac>: current location and history of a host."""
        result = host_lookup(request.query_params.get("q", ""))
        context = {"request": request}
        return Response(
            {
                "query": result["query"],
                "kind": result["kind"],
                "error": result["error"],
                "current": serializers.HostLocationSerializer(result["current"], context=context).data
                if result["current"] else None,
                "locations": serializers.HostLocationSerializer(result["locations"], many=True, context=context).data,
                "arp": serializers.ArpEntrySerializer(result["arp"], many=True, context=context).data,
            }
        )


class ArpEntryViewSet(ReadOnlyModelViewSet):  # pylint: disable=too-many-ancestors
    queryset = models.ArpEntry.objects.select_related("device")
    serializer_class = serializers.ArpEntrySerializer
    filterset_class = filters.ArpEntryFilterSet


class ConfigIPIndexViewSet(ReadOnlyModelViewSet):  # pylint: disable=too-many-ancestors
    queryset = models.ConfigIPIndex.objects.select_related("device")
    serializer_class = serializers.ConfigIPIndexSerializer
    filterset_class = filters.ConfigIPIndexFilterSet

    @action(detail=False, methods=["get"], url_path="search")
    def search(self, request):
        """GET ?q=<ip or prefix>[&containing=false]: config lines that mention the address."""
        containing = request.query_params.get("containing", "true").lower() != "false"
        queryset, error = config_ip_search(request.query_params.get("q", ""), include_containing=containing)
        if error:
            return Response({"error": error}, status=400)
        page = self.paginate_queryset(queryset.restrict(request.user, "view"))
        data = serializers.ConfigIPIndexSerializer(page, many=True, context={"request": request}).data
        return self.get_paginated_response(data)


class StateSnapshotViewSet(ReadOnlyModelViewSet):  # pylint: disable=too-many-ancestors
    queryset = models.StateSnapshot.objects.select_related("device")
    serializer_class = serializers.StateSnapshotSerializer
    filterset_class = filters.StateSnapshotFilterSet


class DeviceCollectionStatusViewSet(ReadOnlyModelViewSet):  # pylint: disable=too-many-ancestors
    queryset = models.DeviceCollectionStatus.objects.select_related("device")
    serializer_class = serializers.DeviceCollectionStatusSerializer
    filterset_class = filters.DeviceCollectionStatusFilterSet
