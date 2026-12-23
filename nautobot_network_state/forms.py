"""Forms for the Site Health Check page and the One-IP Table filters."""

from datetime import timedelta

from django import forms
from django.utils import timezone
from nautobot.apps.forms import (
    BootstrapMixin,
    DynamicModelChoiceField,
    DynamicModelMultipleChoiceField,
    NautobotFilterForm,
    StaticSelect2,
)
from nautobot.core.forms.constants import BOOLEAN_WITH_BLANK_CHOICES
from nautobot.dcim.models import Device, Location

from .health.checks import CHECKS, LEVEL_CHOICES
from .models import ArpEntry
from .topology.layout import STYLES

django_forms = forms


class HealthCheckForm(BootstrapMixin, forms.Form):
    """Either a plain-text request or a site (and optionally devices) picked from the lists."""

    query = forms.CharField(
        required=False, max_length=500, label="Describe the problem",
        widget=forms.TextInput(attrs={"placeholder": "network issue at AZ93   /   check STP on AZ93-CORE   /   "
                                                     "level 2 at AZ93"}),
    )
    location = DynamicModelChoiceField(queryset=Location.objects.all(), required=False, label="Site")
    devices = DynamicModelMultipleChoiceField(queryset=Device.objects.all(), required=False,
                                              query_params={"location": "$location"},
                                              help_text="Leave empty to check every device at the site.")
    levels = forms.MultipleChoiceField(choices=LEVEL_CHOICES, required=False, initial=["1"],
                                       widget=forms.CheckboxSelectMultiple)
    check_ids = forms.MultipleChoiceField(
        choices=[(c.id, f"L{c.level}: {c.name}") for c in CHECKS], required=False, label="Only these checks",
        widget=forms.CheckboxSelectMultiple,
    )
    escalate = forms.BooleanField(required=False, initial=True, label="Run Level 2 if Level 1 finds an alert")
    # Filled from the "I understood" step of a typed request.
    interfaces = forms.CharField(required=False, widget=forms.HiddenInput)
    confirm = forms.BooleanField(required=False, widget=forms.HiddenInput)


class OneIPFilterForm(NautobotFilterForm):
    """Filter panel for the One-IP Table."""

    model = ArpEntry
    q = django_forms.CharField(required=False, label="Search", help_text="IP, partial IP, subnet, MAC or DNS name")
    unknown_only = django_forms.NullBooleanField(
        required=False, label="Unknown end systems only (not in Nautobot IPAM)",
        widget=StaticSelect2(choices=BOOLEAN_WITH_BLANK_CHOICES),
    )
    has_dns_name = django_forms.NullBooleanField(
        required=False, label="Has DNS name", widget=StaticSelect2(choices=BOOLEAN_WITH_BLANK_CHOICES)
    )
    vendor = django_forms.CharField(required=False)
    lan_segment = django_forms.CharField(required=False, label="LAN segment")
    location = DynamicModelMultipleChoiceField(queryset=Location.objects.all(), to_field_name="name", required=False)
    device = DynamicModelMultipleChoiceField(
        queryset=Device.objects.all(), to_field_name="name", required=False, label="Gateway device"
    )


AS_OF_IS_NOW = timedelta(minutes=15)


class TopologyMapForm(BootstrapMixin, forms.Form):
    """What to draw: a site (with its child locations) or the neighborhood of one device, now or at a past date."""

    location = DynamicModelChoiceField(queryset=Location.objects.all(), required=False, label="Site",
                                       help_text="Every device at this location and its child locations.")
    device = DynamicModelChoiceField(queryset=Device.objects.all(), required=False, label="Or around a device",
                                     help_text="This device and its neighbors, out to the number of hops.")
    hops = forms.TypedChoiceField(choices=[(1, "1 hop"), (2, "2 hops"), (3, "3 hops")], coerce=int, initial=1,
                                  required=False, widget=StaticSelect2)
    as_of = forms.DateTimeField(required=False, label="As of",
                                widget=forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
                                input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"],
                                help_text="Empty for now. A past date draws CDP/LLDP as collected then.")
    compare_to = forms.DateTimeField(required=False, label="Compare with",
                                     widget=forms.DateTimeInput(attrs={"type": "datetime-local"},
                                                                format="%Y-%m-%dT%H:%M"),
                                     input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"],
                                     help_text="Optional. Links that appeared or disappeared since this date.")
    endpoints = forms.BooleanField(required=False, label="Show APs, phones and hosts")
    layout = forms.ChoiceField(choices=STYLES, required=False, initial="layered", label="Layout",
                               widget=StaticSelect2, help_text="How the devices are arranged. Drag any device "
                               "afterwards.")

    def clean(self):
        data = super().clean()
        if data.get("location") and data.get("device"):
            raise forms.ValidationError("Pick a site or a device, not both.")
        # "As of" now (or later, e.g. a local time read in the server's UTC zone) means the live map with cables.
        if data.get("as_of") and data["as_of"] >= timezone.now() - AS_OF_IS_NOW:
            data["as_of"] = None
            data["as_of_was_now"] = True
        if data.get("as_of") and data.get("compare_to") and data["compare_to"] >= data["as_of"]:
            raise forms.ValidationError("'Compare with' must be earlier than 'As of'.")
        return data


class SaveTopologyMapForm(forms.Form):
    """Save the map on screen, or the changes to a saved map."""

    name = forms.CharField(max_length=200)
    description = forms.CharField(max_length=500, required=False)
    attach = forms.BooleanField(required=False, label="Attach to the site")
    query = forms.CharField(max_length=2000, widget=forms.HiddenInput)
    positions = forms.CharField(required=False, widget=forms.HiddenInput)
    saved = forms.UUIDField(required=False, widget=forms.HiddenInput)
    as_new = forms.BooleanField(required=False, widget=forms.HiddenInput)
