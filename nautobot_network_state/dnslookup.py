"""Reverse DNS (PTR) lookups for the One-IP Table's DNS Name column."""

import re
from concurrent.futures import ThreadPoolExecutor

import dns.exception
import dns.resolver
import dns.reversename
from django.conf import settings
from django.utils import timezone

from .models import ArpEntry

# Names a cloud provider's own resolver makes up for any private IP. They say nothing about the host, so they are
# never stored: AWS (ip-10-1-2-3.ec2.internal, ip-10-1-2-3.eu-west-1.compute.internal,
# ec2-1-2-3-4.compute-1.amazonaws.com), Azure (*.internal.cloudapp.net), GCP (*.c.<project>.internal).
PLACEHOLDER = re.compile(
    r"(\.ec2\.internal|\.compute\.internal|\.compute(-\d+)?\.amazonaws\.com|\.internal\.cloudapp\.net"
    r"|\.c\.[a-z0-9-]+\.internal|\.google\.internal)$",
    re.I,
)
# Same rule for the database (PostgreSQL ~*), to clear names stored by earlier versions.
PLACEHOLDER_SQL = PLACEHOLDER.pattern


def _as_list(value):
    if isinstance(value, str):
        value = re.split(r"[\s,;]+", value)
    return [str(server).strip() for server in value or [] if str(server).strip()]


def dns_servers(cfg=None):
    """DNS servers to ask, as a list: a non-empty dns_servers in the app config (PLUGINS_CONFIG) wins, otherwise
    the value set in Nautobot's Configuration page (default 10.9.9.9). Strings may be comma-separated."""
    if cfg is not None and _as_list(cfg.get("dns_servers")):
        return _as_list(cfg.get("dns_servers"))
    configured = settings.PLUGINS_CONFIG.get("nautobot_network_state", {}).get("dns_servers")
    if _as_list(configured):
        return _as_list(configured)
    try:
        from constance import config  # pylint: disable=import-outside-toplevel

        return _as_list(getattr(config, "nautobot_network_state__dns_servers"))
    except Exception:  # pylint: disable=broad-except  # Constance table not ready (fresh install)
        return []


CONFIG_PAGE = "/admin/constance/config/"
CONFIG_HINT = ("Set DNS servers in Nautobot under Admin > Configuration, section Network State "
               f"({CONFIG_PAGE}), or on the Resolve DNS Names job form.")


def is_placeholder(name):
    return bool(name and PLACEHOLDER.search(name.rstrip(".")))


def _resolver(servers=None, timeout=2.0):
    resolver = dns.resolver.Resolver(configure=not servers)
    if servers:
        resolver.nameservers = list(servers)
    resolver.timeout = timeout
    resolver.lifetime = timeout
    return resolver


def lookup_ptr(ip, servers=None, timeout=2.0, resolver=None):
    """(name, problem) for an IP. problem is "" (found), "none" (no PTR record), "placeholder" (only a cloud
    placeholder name came back, not returned) or "error: ..." (the server did not answer or failed)."""
    resolver = resolver or _resolver(servers, timeout)
    try:
        answer = resolver.resolve(dns.reversename.from_address(str(ip)), "PTR")
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return "", "none"
    except (dns.exception.DNSException, ValueError, OSError) as err:
        return "", f"error: {type(err).__name__}"
    for record in answer:
        name = str(record.target).rstrip(".")
        if is_placeholder(name):
            return "", "placeholder"
        return name, ""
    return "", "none"


def resolve_ptr(ip, servers=None, timeout=2.0, resolver=None):
    """Return the PTR name for an IP without the trailing dot, or "" when there is none or the lookup fails."""
    return lookup_ptr(ip, servers, timeout, resolver)[0]


def resolve_many(ips, servers=None, timeout=2.0, workers=20, problems=None):
    """{ip: name} for many IPs, looked up in parallel. Missing names map to "".

    If problems is a dict, it is filled with {problem: count} for the IPs that got no name.
    """
    ips = list(dict.fromkeys(str(ip) for ip in ips))
    resolver = _resolver(servers, timeout)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = list(pool.map(lambda ip: lookup_ptr(ip, resolver=resolver), ips))
    if problems is not None:
        for _, problem in results:
            if problem:
                key = "error" if problem.startswith("error") else problem
                problems[key] = problems.get(key, 0) + 1
    return {ip: name for ip, (name, _) in zip(ips, results)}


def clear_placeholders():
    """Blank DNS names that are cloud placeholders (stored before 0.4.5). Returns the number of rows changed."""
    return ArpEntry.objects.filter(dns_name__iregex=PLACEHOLDER_SQL).update(dns_name="", dns_resolved_at=None)


def save_names(names, now=None):
    """Write resolved names to every ArpEntry row with that IP. Returns the number of IPs that got a name."""
    now = now or timezone.now()
    named = 0
    for ip, name in names.items():
        name = "" if is_placeholder(name) else name
        ArpEntry.objects.filter(ip_address=ip).update(dns_name=name[:255], dns_resolved_at=now)
        named += int(bool(name))
    return named
