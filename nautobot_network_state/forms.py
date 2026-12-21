"""Forms for the Site Health Check page and the One-IP Table filters."""

from django import forms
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
