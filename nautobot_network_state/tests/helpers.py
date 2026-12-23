"""Shared test fixtures: captured Cisco IOS output and a small device inventory."""

from django.contrib.contenttypes.models import ContentType
from nautobot.dcim.models import Device, DeviceType, Interface, Location, LocationType, Manufacturer, Platform
from nautobot.extras.models import Role, Status

from .fixtures import COMMAND_FILES, fixture


class FakeConnection:
    """Stands in for a Netmiko connection: returns captured output per command."""

    RETURN = "\n"

    def __init__(self, overrides=None, prompt_ok=True):
        self.overrides = overrides or {}
        self.sent = []
        self.prompt_ok = prompt_ok

    def send_command(self, command, **kwargs):  # pylint: disable=unused-argument
        self.sent.append(command)
        if command in self.overrides:
            value = self.overrides[command]
            if isinstance(value, Exception):
                raise value
            return value
        if command in COMMAND_FILES:
            return fixture(COMMAND_FILES[command])
        return "% Invalid input detected at '^' marker."

    def write_channel(self, text):  # pylint: disable=unused-argument
        return None

    def clear_buffer(self):
        return ""

    def find_prompt(self):
        if not self.prompt_ok:
            raise OSError("Socket is closed")
        return "switch#"


def make_device(name="access-sw-01", driver="cisco_ios", with_interfaces=True):
    """Create a device with the objects Nautobot requires."""
    device_ct = ContentType.objects.get_for_model(Device)
    status, _ = Status.objects.get_or_create(name="Active", defaults={"color": "4caf50"})
    status.content_types.add(device_ct, ContentType.objects.get_for_model(Location),
                             ContentType.objects.get_for_model(Interface))
    location_type, _ = LocationType.objects.get_or_create(name="Site")
    location_type.content_types.add(device_ct)
    location, _ = Location.objects.get_or_create(name="HQ", location_type=location_type, defaults={"status": status})
    role, _ = Role.objects.get_or_create(name="Access Switch")
    role.content_types.add(device_ct)
    manufacturer, _ = Manufacturer.objects.get_or_create(name="Cisco")
    device_type, _ = DeviceType.objects.get_or_create(model="C9300-48P", manufacturer=manufacturer)
    platform, _ = Platform.objects.get_or_create(name=f"Cisco {driver}", defaults={"network_driver": driver})
    device = Device.objects.create(
        name=name, location=location, role=role, device_type=device_type, platform=platform, status=status
    )
    if with_interfaces:
        intf_status = status
        for port in ("GigabitEthernet1/0/5", "GigabitEthernet1/0/6", "GigabitEthernet1/0/10"):
            Interface.objects.create(device=device, name=port, type="1000base-t", status=intf_status)
    return device
