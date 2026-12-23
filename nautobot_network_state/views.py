"""UI views: Host Lookup (One IP Table), Config IP Search, the Device tab, and read-only list/detail views."""

import json
from collections import OrderedDict
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.mixins import PermissionRequiredMixin
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.http import QueryDict, StreamingHttpResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.generic import View
from nautobot.apps import ui
from nautobot.apps.views import ObjectDetailViewMixin, ObjectListViewMixin
from nautobot.dcim.models import Device, Location
from nautobot.dcim.views import DeviceUIViewSet
from nautobot.extras.models import Job as JobModel, JobResult

from . import filters, models, tables
from .api import serializers
from .collector.indexer import golden_config_installed
from .config_index import CATEGORY_LABELS
from . import forms
from .forms import HealthCheckForm, TopologyMapForm
from .health.checks import CHECKS, STATUS_ORDER, checks_for
from .health.intent import parse_request
from .health.report import text_report
from .lookup import config_ip_search, host_lookup
from .one_ip import annotate_one_ip
from .topology.layout import STYLES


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


CHECK_ORDER = {check.id: index for index, check in enumerate(CHECKS)}
CHECK_ORDER.update({"reachability": -2, "platform": -1})


def sort_findings_rows(rows):
    return sorted(rows, key=lambda r: (STATUS_ORDER.get(r.status, 9), r.device_name, r.level,
                                       CHECK_ORDER.get(r.check_id, 99)))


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
    """The One-IP Table: every IP seen in ARP tables with its switch port, vendor, DNS name and gateway."""

    queryset = annotate_one_ip(models.ArpEntry.objects.all())
    filterset_class = filters.ArpEntryFilterSet
    filterset_form_class = forms.OneIPFilterForm
    table_class = tables.ArpEntryTable
    serializer_class = serializers.ArpEntrySerializer

    def get_extra_context(self, request, instance=None):
        context = super().get_extra_context(request, instance)
        if self.action == "list":
            job = JobModel.objects.filter(module_name="nautobot_network_state.jobs", job_class_name="ResolveDNSNames").first()
            context["resolve_all_job"] = job
            from .dnslookup import dns_servers  # pylint: disable=import-outside-toplevel
            from .jobs import app_settings  # pylint: disable=import-outside-toplevel

            context["dns_servers"] = dns_servers(app_settings())
            context["dns_servers_missing"] = not context["dns_servers"]
            context["unknown_only"] = request.GET.get("unknown_only") in ("true", "True", "on", "1")
            context["search_q"] = request.GET.get("q", "")
        return context


class OneIPExportView(PermissionRequiredMixin, View):
    """CSV of the One-IP Table with the same search and filters as the page, all rows (not just one page)."""

    permission_required = ["nautobot_network_state.view_arpentry"]

    def get(self, request):
        import csv  # pylint: disable=import-outside-toplevel

        from .one_ip import EXPORT_COLUMNS  # pylint: disable=import-outside-toplevel

        queryset = annotate_one_ip(models.ArpEntry.objects.restrict(request.user, "view"))
        params = request.GET.copy()
        for key in ("page", "per_page", "sort"):
            params.pop(key, None)
        queryset = filters.ArpEntryFilterSet(params, queryset).qs.order_by("ip_address", "device__name")

        class _Echo:
            def write(self, value):
                return value

        writer = csv.writer(_Echo())

        def rows():
            yield writer.writerow([label for label, _ in EXPORT_COLUMNS])
            for row in queryset.iterator(chunk_size=2000):
                yield writer.writerow([getter(row) for _, getter in EXPORT_COLUMNS])

        response = StreamingHttpResponse(rows(), content_type="text/csv")
        stamp = timezone.now().strftime("%Y%m%d-%H%M")
        response["Content-Disposition"] = f'attachment; filename="one-ip-table-{stamp}.csv"'
        return response


class OneIPResolveDNSView(PermissionRequiredMixin, View):
    """Resolve DNS for one row of the One-IP Table (NetBrain's per-row "Resolve DNS")."""

    permission_required = ["nautobot_network_state.view_arpentry"]

    def post(self, request, pk):
        from .dnslookup import dns_servers, lookup_ptr, save_names  # pylint: disable=import-outside-toplevel
        from .jobs import app_settings  # pylint: disable=import-outside-toplevel

        entry = get_object_or_404(models.ArpEntry.objects.restrict(request.user, "view"), pk=pk)
        cfg = app_settings()
        servers = dns_servers(cfg)
        name, problem = lookup_ptr(entry.ip_address, servers, float(cfg["dns_timeout"]))
        if not problem.startswith("error"):
            save_names({entry.ip_address: name})
        if name:
            messages.success(request, f"{entry.ip_address} resolves to {name}.")
        else:
            messages.warning(request, dns_problem_text(entry.ip_address, problem, servers, cfg["dns_timeout"]))
        return_url = request.POST.get("return_url") or ""
        if not url_has_allowed_host_and_scheme(return_url, allowed_hosts={request.get_host()}):
            return_url = reverse("plugins:nautobot_network_state:arpentry_list")
        return redirect(return_url)


def dns_problem_text(ip, problem, servers, timeout):
    """Why there is no DNS name, in words for the page."""
    from .dnslookup import CONFIG_HINT  # pylint: disable=import-outside-toplevel

    hint = CONFIG_HINT if not servers else ""
    where = ", ".join(servers) if servers else "Nautobot's own resolver (no DNS servers are set)"
    if problem == "placeholder":
        return (f"No real DNS name for {ip}: {where} only gave a cloud placeholder name (like ip-10-1-2-3.ec2.internal), "
                f"which is not stored. {hint}").strip()
    if problem.startswith("error"):
        return (f"DNS lookup for {ip} failed on {where} ({problem[7:]}, timeout {timeout}s). "
                + (hint or "Check that the VPN lets Nautobot reach those servers on port 53, or change them under "
                           "Admin > Configuration, section Network State."))
    return f"No DNS name (PTR record) for {ip} on {where}. {hint}".strip()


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


class HealthCheckView(PermissionRequiredMixin, View):
    """Site Health Check: type a problem or pick a site and devices, then run the level 1 / level 2 checks."""

    permission_required = ["nautobot_network_state.view_healthcheckrun"]
    template_name = "nautobot_network_state/health_check.html"

    def _context(self, request, form, **extra):
        runs = models.HealthCheckRun.objects.select_related("location").order_by("-created")[:25]
        return {"title": "Site Health Check", "form": form, "runs": runs, **extra}

    def get(self, request):
        levels = [v for v in request.GET.getlist("levels") if v in {"1", "2", "3"}]
        initial = {"levels": levels or ["1"], "escalate": not levels}
        if request.GET.get("location"):
            initial["location"] = request.GET["location"]
        if request.GET.getlist("devices"):
            initial["devices"] = request.GET.getlist("devices")
        if request.GET.get("query"):
            initial["query"] = request.GET["query"]
        return render(request, self.template_name, self._context(request, HealthCheckForm(initial=initial)))

    def post(self, request):  # pylint: disable=too-many-return-statements
        if not request.user.has_perm("nautobot_network_state.add_healthcheckrun"):
            messages.error(request, "You do not have permission to start a health check.")
            return redirect("plugins:nautobot_network_state:health_check")
        form = HealthCheckForm(request.POST)
        if not form.is_valid():
            return render(request, self.template_name, self._context(request, form))
        data = form.cleaned_data
        location, devices = data.get("location"), list(data.get("devices") or [])
        levels = [int(v) for v in data.get("levels") or []]
        check_ids, escalate, query = list(data.get("check_ids") or []), data.get("escalate", False), data["query"]
        interfaces = [i.strip() for i in (data.get("interfaces") or "").split(",") if i.strip()]
        note = ""
        if not location and not devices:
            if not query:
                form.add_error(None, "Type a problem description or pick a site.")
                return render(request, self.template_name, self._context(request, form))
            req = parse_request(
                query,
                list(Location.objects.restrict(request.user, "view").values_list("pk", "name")),
                list(Device.objects.restrict(request.user, "view").values_list("pk", "name", "location_id")),
            )
            if req.error or not req.resolved or (req.candidates and not req.device_ids and len(req.candidates) > 1):
                return render(request, self.template_name,
                              self._context(request, form, intent_error=req.error or "More than one site matches.",
                                            candidates=req.candidates))
            location = Location.objects.filter(pk=req.location_id).first() if req.location_id else None
            devices = list(Device.objects.filter(pk__in=req.device_ids))
            if not location and devices:
                location = devices[0].location
            # Show what was understood; the person runs it from there (or changes the text).
            picked = checks_for(req.levels or ([] if req.check_ids else [1]), req.check_ids)
            return render(request, self.template_name, self._context(request, form, preview={
                "query": query, "location": location, "devices": devices, "interfaces": req.interfaces,
                "checks": picked, "levels": req.levels, "check_ids": req.check_ids, "escalate": req.escalate,
                "notes": req.notes,
                "scope": (", ".join(d.name for d in devices) if devices else f"every device at {location}"),
            }))
        if not levels and not check_ids:
            levels = [1]

        job_model = JobModel.objects.filter(module_name="nautobot_network_state.jobs",
                                            job_class_name="SiteHealthCheck").first()
        if job_model is None or not job_model.enabled:
            messages.error(request, "The Site Health Check job is not enabled. An administrator can enable it under "
                                    "Jobs > Jobs > Network State > Site Health Check.")
            return redirect("plugins:nautobot_network_state:health_check")
        run = models.HealthCheckRun.objects.create(
            query=query or "", location=location, levels=levels, check_ids=check_ids, escalate=escalate,
            interfaces=interfaces, requested_by=request.user.get_username(),
        )
        if devices:
            run.devices.set(devices)
        try:
            job_class = job_model.job_class
            job_result = JobResult.enqueue_job(
                job_model, request.user,
                job_kwargs=job_class.serialize_data({"run_id": str(run.pk), "escalate": escalate}),
            )
        except Exception as err:  # pylint: disable=broad-except
            run.status, run.error = "failed", f"Could not start the job: {err}"
            run.save()
            messages.error(request, run.error)
            return redirect(run.get_absolute_url())
        run.job_result = job_result
        run.save()
        if note:
            messages.info(request, note)
        return redirect(run.get_absolute_url())


class HealthCheckRunView(PermissionRequiredMixin, View):
    """Results of one health check run: alerts and warnings first, then what passed."""

    permission_required = ["nautobot_network_state.view_healthcheckrun"]

    def get(self, request, pk):
        run = get_object_or_404(models.HealthCheckRun.objects.select_related("location", "job_result"), pk=pk)
        results = list(run.results.select_related("device").all())
        problems = sort_findings_rows([r for r in results if r.status in ("alert", "warning")])
        by_device = OrderedDict()
        for row in sorted(results, key=lambda r: (r.device_name, r.level, CHECK_ORDER.get(r.check_id, 99))):
            by_device.setdefault(row.device_name, {"device": row.device, "checks": OrderedDict()})
            by_device[row.device_name]["checks"].setdefault((row.level, row.check_name), []).append(row)
        context = {
            "title": "Health Check Results",
            "run": run,
            "problems": problems,
            "by_device": by_device,
            "counts": {s: sum(1 for r in results if r.status == s) for s in ("alert", "warning", "ok", "info",
                                                                             "skipped")},
            "running": run.status in ("pending", "running"),
            "report": text_report(run, results),
            "devices": list(run.devices.all()),
        }
        return render(request, "nautobot_network_state/health_check_run.html", context)


class TopologyMapView(PermissionRequiredMixin, View):
    """Topology map of a site or around a device, drawn from Nautobot cables and collected CDP / LLDP tables."""

    permission_required = ["dcim.view_device", "nautobot_network_state.view_statesnapshot"]
    template_name = "nautobot_network_state/topology_map.html"

    def get(self, request):
        from .topology.data import MAX_DEVICES, build_map, expand_by_hops  # pylint: disable=import-outside-toplevel
        from .topology.graph import LINK_STATES, STATE_LABELS  # pylint: disable=import-outside-toplevel

        query, saved = request.GET.copy(), None
        if query.get("saved"):
            saved = _saved_map(request, query["saved"])
            if saved is None:
                messages.error(request, "That saved map does not exist or you cannot view it.")
                return redirect("plugins:nautobot_network_state:saved_maps")
            query = saved_map_query(saved, query)
        form = TopologyMapForm(query or None)
        legend = [(state, STATE_LABELS[state], text) for state, text in LINK_STATES.items()
                  if state != "gone" or query.get("compare_to")]
        context = {"title": "Topology Map", "form": form, "graph": None, "error": "", "legend": legend,
                   "max_devices": MAX_DEVICES, "saved_map": saved, "styles": STYLES}
        if not query or not form.is_valid():
            return render(request, self.template_name, context)
        data = form.cleaned_data
        location, device = data.get("location"), data.get("device")
        devices = Device.objects.restrict(request.user, "view")
        if location:
            location_ids = location.descendants(include_self=True).values_list("pk", flat=True)
            scope = set(devices.filter(location__in=location_ids).values_list("pk", flat=True))
            label = f"Site {location}"
        elif device:
            if not devices.filter(pk=device.pk).exists():
                context["error"] = "You do not have permission to view that device."
                return render(request, self.template_name, context)
            hops = data.get("hops") or 1
            scope = expand_by_hops(request.user, {device.pk}, hops, as_of=data.get("as_of"))
            label = f"{device} and neighbors within {hops} hop{'s' if hops > 1 else ''}"
        else:
            context["error"] = "Pick a site or a device."
            return render(request, self.template_name, context)
        if not scope:
            context["error"] = f"No devices found for {label.lower()}."
            return render(request, self.template_name, context)
        if len(scope) > MAX_DEVICES:
            context["error"] = (f"{label} has {len(scope)} devices; a map shows at most {MAX_DEVICES}. "
                                f"Pick a smaller location or start from a device.")
            return render(request, self.template_name, context)
        style = data.get("layout") or "layered"
        graph = build_map(request.user, scope, as_of=data.get("as_of"), compare_to=data.get("compare_to"),
                          include_endpoints=data.get("endpoints", False), highlight=device.pk if device else None,
                          style=style)
        positions_used = False
        if saved and saved.style == style and saved.positions:
            positions_used = apply_positions(graph, saved.positions)
        if data.get("as_of_was_now"):
            graph["warnings"].insert(0, f"'As of' was now or later (dates are read in the server time zone, "
                                        f"{timezone.get_current_timezone_name()}), so the map shows the current "
                                        f"state, Nautobot cables included.")
        params = query.copy()
        params.pop("saved", None)
        if saved:
            new_nodes = len(graph["nodes"]) - positions_used
            if saved.style != style:
                graph["warnings"].insert(0, f"Showing the saved map in the {dict(STYLES).get(style, style)} layout. "
                                            f"Its saved arrangement is for {dict(STYLES).get(saved.style)}.")
            elif saved.positions and new_nodes > 0:
                graph["warnings"].insert(0, f"{new_nodes} device(s) are new since the map was saved and were placed "
                                            f"by the layout. Drag them where you want and save the changes.")
        attach_location = location or (device.location if device else None)
        context.update({
            "style": style,
            "attach_location": attach_location,
            "save_query": json.dumps(_map_query(params)),
            "map_maps": _attached_maps(request, attach_location),
            "graph": graph,
            "scope_label": label,
            "as_of": data.get("as_of"),
            "compare_to": data.get("compare_to"),
            "map_key": (f"saved:{saved.pk}:{saved.last_updated:%s}:{style}" if saved else params.urlencode()),
            "link_rows": _link_rows(graph),
            "node_count": len(graph["nodes"]),
        })
        return render(request, self.template_name, context)


MAP_PARAMS = ("location", "device", "hops", "endpoints")


def _map_query(params):
    """The part of the map's URL that says what it shows (not the dates or the layout)."""
    return {key: params.get(key) for key in MAP_PARAMS if params.get(key)}


def saved_map_query(saved, request_query):
    """GET parameters that draw a saved map; dates and a different layout may come from the request."""
    query = QueryDict(mutable=True)
    for key, value in (saved.params or {}).items():
        if key in MAP_PARAMS and value not in (None, ""):
            query[key] = str(value)
    query["layout"] = request_query.get("layout") or saved.style
    for key in ("as_of", "compare_to"):
        if request_query.get(key):
            query[key] = request_query[key]
    query["saved"] = str(saved.pk)
    return query


def apply_positions(graph, positions):
    """Put nodes where they were when the map was saved. Returns how many nodes were placed."""
    placed = 0
    for node in graph["nodes"]:
        spot = positions.get(str(node["id"]))
        if isinstance(spot, (list, tuple)) and len(spot) == 2:
            try:
                node["x"], node["y"] = float(spot[0]), float(spot[1])
            except (TypeError, ValueError):
                continue
            placed += 1
    return placed


def _saved_map(request, pk):
    try:
        return models.SavedTopologyMap.objects.restrict(request.user, "view").select_related("location").get(pk=pk)
    except (models.SavedTopologyMap.DoesNotExist, ValueError, ValidationError):
        return None


def _attached_maps(request, location):
    if location is None or not request.user.has_perm("nautobot_network_state.view_savedtopologymap"):
        return []
    return list(models.SavedTopologyMap.objects.restrict(request.user, "view").filter(location=location))


class SaveTopologyMapView(PermissionRequiredMixin, View):
    """Save the map on screen as a new saved map, or save the changes to the saved map it came from."""

    permission_required = ["nautobot_network_state.view_savedtopologymap"]

    def post(self, request):
        form = forms.SaveTopologyMapForm(request.POST)
        if not form.is_valid():
            messages.error(request, "Could not save the map: " + "; ".join(
                f"{k}: {' '.join(v)}" for k, v in form.errors.items()))
            return redirect(request.META.get("HTTP_REFERER") or "plugins:nautobot_network_state:topology_map")
        data = form.cleaned_data
        try:
            params = _map_query(json.loads(data["query"]))
            positions = json.loads(data["positions"] or "{}")
        except (TypeError, ValueError):
            messages.error(request, "Could not save the map: the page sent damaged data. Reload and try again.")
            return redirect("plugins:nautobot_network_state:topology_map")
        check = TopologyMapForm(dict(params))
        if not params or not check.is_valid():
            messages.error(request, "Could not save the map: draw a map of a site or around a device first.")
            return redirect("plugins:nautobot_network_state:topology_map")
        style = request.POST.get("style") or "layered"
        if style not in dict(STYLES):
            style = "layered"
        clean_positions = {}
        for key, spot in (positions.items() if isinstance(positions, dict) else []):
            if isinstance(spot, list) and len(spot) == 2 and all(isinstance(v, (int, float)) for v in spot):
                clean_positions[str(key)[:100]] = [round(spot[0], 1), round(spot[1], 1)]
        site = check.cleaned_data.get("location") or getattr(check.cleaned_data.get("device"), "location", None)
        saved = None
        if data.get("saved") and not data.get("as_new"):
            saved = models.SavedTopologyMap.objects.restrict(request.user, "change").filter(pk=data["saved"]).first()
            if saved is None:
                messages.error(request, "You do not have permission to change that saved map.")
                return redirect(reverse("plugins:nautobot_network_state:topology_map") + f"?saved={data['saved']}")
        elif not request.user.has_perm("nautobot_network_state.add_savedtopologymap"):
            messages.error(request, "You do not have permission to save maps.")
            return redirect(reverse("plugins:nautobot_network_state:topology_map") + "?" + urlencode(params))
        if saved is None:
            saved = models.SavedTopologyMap(created_by=request.user.get_username())
        saved.name, saved.description = data["name"], data.get("description") or ""
        saved.params, saved.style, saved.positions = params, style, clean_positions
        saved.location = site if data.get("attach") else None
        saved.updated_by = request.user.get_username()
        saved.validated_save()
        attached = f" and attached it to {site}" if saved.location else ""
        messages.success(request, f"Saved map '{saved.name}'{attached}.")
        return redirect(saved.get_absolute_url())


class SavedTopologyMapListView(PermissionRequiredMixin, View):
    """Every saved map the user can see, with the site it is attached to."""

    permission_required = ["nautobot_network_state.view_savedtopologymap"]

    def get(self, request):
        maps = models.SavedTopologyMap.objects.restrict(request.user, "view").select_related("location")
        if request.GET.get("location"):
            maps = maps.filter(location_id=request.GET["location"])
        return render(request, "nautobot_network_state/saved_maps.html",
                      {"title": "Saved Topology Maps", "maps": maps, "styles": dict(STYLES)})


class SavedTopologyMapDeleteView(PermissionRequiredMixin, View):
    permission_required = ["nautobot_network_state.view_savedtopologymap"]

    def post(self, request, pk):
        saved = models.SavedTopologyMap.objects.restrict(request.user, "delete").filter(pk=pk).first()
        if saved is None:
            messages.error(request, "You do not have permission to delete that map.")
        else:
            saved.delete()
            messages.success(request, f"Deleted map '{saved.name}'.")
        return redirect("plugins:nautobot_network_state:saved_maps")


def _link_rows(graph):
    """Links as table rows for the page and CSV, worst state first."""
    from .topology.graph import STATE_LABELS  # pylint: disable=import-outside-toplevel

    names = {node["id"]: node for node in graph["nodes"]}
    order = {"mismatch": 0, "down": 1, "not_seen": 2, "gone": 3, "seen": 4, "documented": 5, "verified": 6}
    rows = []
    for link in graph["links"]:
        rows.append({
            "a": names[link["a"]], "a_port": link["a_port"], "b": names[link["b"]], "b_port": link["b_port"],
            "state": link["state"], "state_label": STATE_LABELS.get(link["state"], link["state"]), "sources": link["sources"], "seen_from": link["seen_from"],
            "notes": link["notes"], "changed": link.get("changed", ""), "cable": link.get("cable"),
            "matched_by": link.get("matched_by", []),
        })
    rows.sort(key=lambda r: (order.get(r["state"], 9), r["a"]["name"].lower(), r["a_port"]))
    return rows
