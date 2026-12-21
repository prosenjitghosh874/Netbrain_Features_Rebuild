"""Reverse DNS (PTR) lookups for the One-IP Table's DNS Name column."""

from concurrent.futures import ThreadPoolExecutor

import dns.exception
import dns.resolver
import dns.reversename
from django.utils import timezone

from .models import ArpEntry


def _resolver(servers=None, timeout=2.0):
    resolver = dns.resolver.Resolver(configure=not servers)
    if servers:
        resolver.nameservers = list(servers)
    resolver.timeout = timeout
    resolver.lifetime = timeout
    return resolver


def resolve_ptr(ip, servers=None, timeout=2.0, resolver=None):
    """Return the PTR name for an IP without the trailing dot, or "" when there is none or the lookup fails."""
    resolver = resolver or _resolver(servers, timeout)
    try:
        answer = resolver.resolve(dns.reversename.from_address(str(ip)), "PTR")
    except (dns.exception.DNSException, ValueError, OSError):
        return ""
    for record in answer:
        return str(record.target).rstrip(".")
    return ""


def resolve_many(ips, servers=None, timeout=2.0, workers=20):
    """{ip: name} for many IPs, looked up in parallel. Missing names map to ""."""
    ips = list(dict.fromkeys(str(ip) for ip in ips))
    resolver = _resolver(servers, timeout)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        names = pool.map(lambda ip: resolve_ptr(ip, resolver=resolver), ips)
        return dict(zip(ips, names))


def save_names(names, now=None):
    """Write resolved names to every ArpEntry row with that IP. Returns the number of IPs that got a name."""
    now = now or timezone.now()
    named = 0
    for ip, name in names.items():
        ArpEntry.objects.filter(ip_address=ip).update(dns_name=name[:255], dns_resolved_at=now)
        named += int(bool(name))
    return named
