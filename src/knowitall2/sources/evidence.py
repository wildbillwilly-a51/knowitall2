"""What a source says a record *is*: typed identifiers, checked and normalized (docs/source-identity-design.md).

A connector or recipe reports evidence as ``{"type", "value"}`` items, optionally with the address an interface
carried (``"with"``) and the part of the source it came from (``"part"``). This module decides, for every type,
how strong it can ever be, how its value is written, and which values are not identifiers at all (placeholders,
error text, virtual or locally administered addresses). A source cannot promote a value: the strength belongs to
the type, and only the types below exist.

- *strong*: a hardware serial or service tag, an SMBIOS system UUID; equal values in two sources are the same
  machine, provided each value is held by one record of its source only (``unique_per_source``), or by one machine
  and management interfaces of it (an iDRAC reports its host's service tag; the resolver keeps the tag the host's).
- *mac*: the MAC address of a real interface; joins only with corroboration (``pair``).
- *weak*: names of any kind and IP addresses; never enough to join on their own.
- *native*: a source's own key or its own UUIDs (vCenter's instance UUID): continuity inside that link only.
- *sighting*: a MAC address another system saw at an IP address (a router's ARP table, DHCP leases, a wireless
  controller's clients). It is never the identity of the record that reports it; it corroborates a MAC that two
  other records hold (docs/source-identity-design.md, "Nobody has to sort records by hand").

A record may also say what *form* of machine it is (``form``): a recipe declares it, and the resolver's own word
lists are only a fallback for sources that do not.
"""

from __future__ import annotations

import re
import uuid
from functools import lru_cache
from ipaddress import ip_address
from typing import Any

STRONG, MAC, WEAK, NATIVE, SIGHTING = "strong", "mac", "weak", "native", "sighting"
TYPES: dict[str, str] = {
    "serial": STRONG,          # a hardware serial number or service tag
    "smbios_uuid": STRONG,     # the system UUID the firmware reports (vCenter's bios_uuid, the guest's DMI UUID)
    "instance_uuid": NATIVE,   # vCenter's own id of a VM: one vCenter only
    "mac": MAC,                # a real interface's MAC address
    "name": WEAK,              # a display name
    "fqdn": WEAK,              # a fully qualified name (the polling host name, a guest host name)
    "sysname": WEAK,           # the name a machine reports about itself
    "ip": WEAK,                # an address it is reached at or carries
    "sighting": SIGHTING,      # a MAC this source saw at an address (value: the MAC; with: the address)
}
# Types a recipe may declare (the others come from the record itself: its name and match lists).
RECIPE_TYPES = ("serial", "smbios_uuid", "instance_uuid", "mac", "fqdn", "sysname", "ip")
# What form of machine a record is. Forms in one group can be the same machine as seen by two sources (a NAS one
# source calls an appliance and another a physical server); a VM is never a physical machine, and a management
# interface is only ever itself.
FORMS = ("vm", "host", "appliance", "network", "management")
FORM_GROUPS = {"vm": "virtual", "host": "physical", "appliance": "physical", "network": "physical",
               "management": "management"}
_FORM_WORDS = (
    ("management", ("management", "bmc", "idrac", "drac", "ilo", "ipmi", "cimc", "imm", "xclarity", "oob")),
    ("vm", ("vm", "virtual machine", "virtual", "guest", "container vm", "instance")),
    ("network", ("network", "switch", "router", "firewall", "access point", "wireless", "network device")),
    ("appliance", ("appliance", "nas", "storage", "camera", "printer", "ups", "pdu", "iot")),
    ("host", ("host", "hypervisor", "physical", "bare metal", "baremetal", "server", "workstation", "hardware")),
)

_SERIAL_PLACEHOLDERS = {
    "0", "00000000", "none", "null", "n/a", "na", "unknown", "not specified", "not available", "default string",
    "to be filled by o.e.m.", "to be filled by oem", "system serial number", "chassis serial number", "0123456789",
    "123456789", "1234567890", "serial", "invalid", "empty", "oem", "o.e.m.", "xxxxxxxx",
}
_SERIAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{3,39}")
_VMWARE_SERIAL = re.compile(r"vmware-((?:[0-9a-f]{2}[ -]?){16})", re.IGNORECASE)
_UUID_PLACEHOLDERS = {
    "00000000-0000-0000-0000-000000000000", "ffffffff-ffff-ffff-ffff-ffffffffffff",
    "03000200-0400-0500-0006-000700080009", "00020003-0004-0005-0006-000700080009",
    "12345678-1234-5678-90ab-cddeefaabbcc",
}
# MACs that are not one interface's: VRRP (v4, v6), HSRP (v1, v2), and Cisco GLBP.
_SHARED_MAC_PREFIXES = ("00:00:5e:00:01:", "00:00:5e:00:02:", "00:00:0c:07:ac:", "00:00:0c:9f:f", "00:07:b4:00:")
# Interfaces whose MAC belongs to no machine: bridges, container and tunnel interfaces, loopbacks.
_VIRTUAL_INTERFACE = re.compile(
    r"^(lo|docker|br-|bridge|veth|virbr|vnet|vmnet|tun|tap|wg|tailscale|zt|cni|flannel|cali|vxlan|kube|"
    r"genev|dummy|ip6tnl|sit|gre|teql|ifb|lxc|lxd|podman|vboxnet|ovs|nat64)", re.IGNORECASE)
_VIRTUAL_INTERFACE_TYPES = {"softwareloopback", "tunnel", "bridge", "other", "l2vlan", "propvirtual", "ieee8023adlag",
                            "l3ipvlan", "mpls"}
_NAME_PLACEHOLDERS = {"localhost", "localhost.localdomain", "(none)", "none", "unknown", "default", "host", "-"}


def strength(kind: str) -> str:
    return TYPES[kind]


def serial(value: Any) -> str | None:
    """A serial number as written, or None for a placeholder, error text or anything that is not one."""

    text = " ".join(str(value or "").split())
    if not text or text.casefold() in _SERIAL_PLACEHOLDERS or not _SERIAL.fullmatch(text):
        return None
    if address(text) is not None or mac(text) is not None or re.fullmatch(r"[0-9.]+", text):
        return None   # an address or a MAC read where a serial was expected
    if len(set(text.replace("-", "").casefold())) <= 1:   # 00000000, XXXXXXXX
        return None
    return text.upper()


def vmware_serial_uuid(value: Any) -> str | None:
    """The SMBIOS UUID a VMware VM's serial spells ("VMware-42 1c 4a 3b ... 8e 52"), or None."""

    found = _VMWARE_SERIAL.fullmatch(" ".join(str(value or "").split()))
    if not found:
        return None
    digits = re.sub(r"[^0-9a-fA-F]", "", found.group(1))
    return smbios_uuid(digits)


def smbios_uuid(value: Any) -> str | None:
    try:
        found = str(uuid.UUID(str(value or "").strip().strip("{}")))
    except ValueError:
        return None
    return None if found in _UUID_PLACEHOLDERS else found


def mac(value: Any, *, interface: str = "", interface_type: str = "") -> str | None:
    """A real interface's MAC as aa:bb:cc:dd:ee:ff, or None: not 48 bits, multicast or broadcast, locally
    administered (Docker, veth, randomized), shared by a redundancy protocol, or on a virtual interface."""

    text = "".join(ch for ch in str(value or "") if ch.isalnum()).lower()
    if len(text) != 12 or any(ch not in "0123456789abcdef" for ch in text):
        return None
    first = int(text[:2], 16)
    if first & 0x01 or first & 0x02 or text in ("000000000000", "ffffffffffff"):
        return None
    found = ":".join(text[index:index + 2] for index in range(0, 12, 2))
    if found.startswith(_SHARED_MAC_PREFIXES):
        return None
    if interface and _VIRTUAL_INTERFACE.match(interface.strip()):
        return None
    if interface_type and interface_type.strip().casefold() in _VIRTUAL_INTERFACE_TYPES:
        return None
    return found


def address(value: Any) -> str | None:
    """An IP address a machine can be told apart by: not loopback, link-local, multicast or unspecified."""

    return _address(str(value or ""))


# The resolver asks about the same few names and addresses once for every machine and known system.
@lru_cache(maxsize=8192)
def _address(value: str) -> str | None:
    text = value.strip().split("/")[0].split("%")[0]
    try:
        found = ip_address(text)
    except ValueError:
        return None
    if found.is_loopback or found.is_link_local or found.is_multicast or found.is_unspecified:
        return None
    return str(found)


def name(value: Any) -> str | None:
    return _name(str(value or ""))


@lru_cache(maxsize=8192)
def _name(value: str) -> str | None:
    text = value.strip().rstrip(".").casefold()
    if not text or text in _NAME_PLACEHOLDERS or len(text) > 253 or any(ch.isspace() for ch in text):
        return None
    if address(text) is not None:
        return None   # an address given as a name is an address, and weak as one
    return text


def normalize(kind: str, value: Any) -> str | None:
    if kind == "serial":
        return serial(value)
    if kind in ("smbios_uuid", "instance_uuid"):
        return smbios_uuid(value)
    if kind == "mac":
        return mac(value)
    if kind == "ip":
        return address(value)
    if kind == "sighting":
        return mac(value)
    if kind in ("name", "fqdn", "sysname"):
        found = name(value)
        if found and kind == "fqdn" and "." not in found:
            return None
        return found
    return None


def item(kind: str, value: Any, *, carried: Any = None, part: str = "") -> dict[str, str] | None:
    """One evidence item, normalized, or None when the value is not evidence of that type."""

    if kind not in TYPES:
        return None
    found = normalize(kind, value)
    if found is None or (kind == "sighting" and carried is None):
        return None   # a sighting is a MAC *at an address*
    out = {"type": kind, "value": found}
    if carried is not None:
        ip = address(carried)
        if ip is None:
            return None
        out["with"] = ip
    if part:
        out["part"] = part
    return out


def clean(items: Any) -> list[dict[str, str]]:
    """A record's evidence list: every item checked again (a source's output is untrusted), duplicates dropped,
    in a stable order."""

    found: dict[tuple[str, str, str], dict[str, str]] = {}
    for entry in items if isinstance(items, list) else []:
        if not isinstance(entry, dict):
            continue
        checked = item(str(entry.get("type") or ""), entry.get("value"), carried=entry.get("with"),
                       part=str(entry.get("part") or ""))
        if checked is not None:
            found.setdefault((checked["type"], checked["value"], checked.get("with", "")), checked)
    return [found[key] for key in sorted(found)]


def unique_per_source(records: list[dict[str, Any]], kinds: tuple[str, ...] = ("serial", "smbios_uuid", "mac")
                      ) -> dict[tuple[str, str], list[str]]:
    """The strong and MAC values that two or more records of one poll share (clones, an iDRAC sharing its host's
    service tag, a MAC a template copied): none of them is evidence of identity. Maps (type, value) to keys."""

    holders: dict[tuple[str, str], set[str]] = {}
    for record in records:
        for entry in record.get("evidence") or []:
            if entry.get("type") in kinds:
                holders.setdefault((entry["type"], entry["value"]), set()).add(str(record.get("key")))
    return {key: sorted(owners) for key, owners in holders.items() if len(owners) > 1}


def form(value: Any) -> str:
    """The form a recipe declares, as one of ``FORMS``, or "" when the text says none of them."""

    text = " ".join(str(value or "").casefold().replace("_", " ").replace("-", " ").split())
    if not text:
        return ""
    if text in FORMS:
        return text
    for found, words in _FORM_WORDS:
        if any(text == word or text.startswith(word + " ") or text.endswith(" " + word) for word in words):
            return found
    return ""


def compatible_forms(first: str, second: str) -> bool:
    """Whether two records of these forms can be one machine; an unknown form is compatible with all but a
    management interface, which is only ever the same as another management interface."""

    if not first or first == "unknown" or not second or second == "unknown":
        return "management" not in (first, second) or first == second
    return FORM_GROUPS.get(first) == FORM_GROUPS.get(second)
