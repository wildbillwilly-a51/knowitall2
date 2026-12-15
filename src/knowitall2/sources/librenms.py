"""The LibreNMS connector: devices, their addresses, ports, neighbors, services and open alerts, read-only.

It reads LibreNMS's REST API (``/api/v0``) with an API token (header ``X-Auth-Token``). Only GET requests are
made. The plan chooses the collections and how device fields fill the Inventory's fields; volatile values (the
exact uptime, when it was last polled) are left out, so an unchanged device writes nothing.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from .http import JsonClient, SourceError

API = "/api/v0"
# What a device record holds, as LibreNMS names it, and what each is.
DEVICE_FIELDS: dict[str, str] = {
    "hostname": "the name or address LibreNMS polls", "sysName": "the name the device reports",
    "display": "the display name set in LibreNMS", "ip": "the IP address it is polled at",
    "os": "LibreNMS's OS family (linux, ios, windows…)", "version": "the OS or firmware version",
    "hardware": "the hardware model", "features": "OS features or edition", "serial": "the serial number",
    "location": "the location set in LibreNMS", "type": "the device type (server, network, wireless…)",
    "sysDescr": "the system description", "sysContact": "the contact", "purpose": "the purpose set in LibreNMS",
    "notes": "notes in LibreNMS", "icon": "the vendor icon", "up_since": "the day it last booted",
}
COLLECTIONS: dict[str, str] = {
    "devices": "every device LibreNMS monitors, with its status and the fields above",
    "addresses": "the IPv4 and IPv6 addresses on each device's interfaces",
    "ports": "each device's interfaces: name, description, status, speed, VLAN and MAC",
    "neighbors": "CDP/LLDP neighbors: which device and port each port connects to",
    "services": "the services LibreNMS checks on each device, with their status",
    "alerts": "alerts open now",
}
SUGGESTED_FIELDS: dict[str, list[str]] = {
    "hostname": ["sysName"], "ip": ["ip"], "os": ["os", "version"], "model": ["hardware"],
    "serial": ["serial"], "location": ["location"], "type": ["type"], "role": ["purpose"],
}
PORT_COLUMNS = "port_id,ifName,ifAlias,ifDescr,ifType,ifSpeed,ifOperStatus,ifAdminStatus,ifPhysAddress,ifVlan"
MAX_PORTS = 96
_SKIP_PORT_TYPES = {"softwareloopback", "tunnel", "other"}


def _speed(value: Any) -> str:
    try:
        bits = int(value)
    except (TypeError, ValueError):
        return ""
    for unit, size in (("Tbps", 10 ** 12), ("Gbps", 10 ** 9), ("Mbps", 10 ** 6), ("Kbps", 10 ** 3)):
        if bits >= size:
            return f"{bits / size:g} {unit}"
    return f"{bits} bps" if bits else ""


def _mac(value: Any) -> str:
    text = "".join(ch for ch in str(value or "") if ch.isalnum()).lower()
    return ":".join(text[index:index + 2] for index in range(0, 12, 2)) if len(text) == 12 else ""


def _text(value: Any, limit: int = 200) -> str:
    return " ".join(str(value).split())[:limit] if value not in (None, "") else ""


def _up_since(uptime: Any, now: datetime) -> str:
    try:
        seconds = int(uptime)
    except (TypeError, ValueError):
        return ""
    return (now - timedelta(seconds=seconds)).strftime("%Y-%m-%d") if seconds > 0 else ""


def _list(data: Any, key: str) -> list[dict[str, Any]]:
    """A list from an API answer, flattening LibreNMS's lists of lists (the services route groups by device)."""

    found = data.get(key) if isinstance(data, dict) else None
    out: list[dict[str, Any]] = []
    for item in found if isinstance(found, list) else []:
        if isinstance(item, dict):
            out.append(item)
        elif isinstance(item, list):
            out.extend(entry for entry in item if isinstance(entry, dict))
    return out


def _key(value: Any) -> str:
    """A LibreNMS id as text, so ``5`` and ``"5"`` are the same device. Never trimmed: the text is the record's key,
    and a key that changed would read as one device gone and another new."""

    return str(value) if value is not None else ""


def _devices(data: Any) -> list[dict[str, Any]]:
    """The device list of a ``/devices`` answer, or an error: a poll marks every device it does not see as gone, so
    an answer it cannot fully trust (no list, an entry that is not a device, a missing or repeated ``device_id``)
    must fail the poll rather than read as "no devices"."""

    if not isinstance(data, dict) or not isinstance(data.get("devices"), list):
        raise SourceError("LibreNMS's device list was missing from its answer, so nothing was changed.")
    # LibreNMS says "ok" with every answer it means; anything else (an error, null, nothing) is not a device list.
    status = data.get("status")
    if not isinstance(status, str) or status.strip().casefold() != "ok":
        raise SourceError(f"LibreNMS answered with status {_text(status, 40) or 'none'!r} for its device list, so "
                          "nothing was changed.")
    # Its count is the length of the list it sent; one that disagrees means the list is not whole.
    count = data.get("count")
    if count is not None and (isinstance(count, bool) or not isinstance(count, int) or count != len(data["devices"])):
        raise SourceError(f"LibreNMS said it sent {repr(count)[:20]} devices but listed {len(data['devices'])}, "
                          "so nothing was changed.")
    seen: set[str] = set()
    for device in data["devices"]:
        if not isinstance(device, dict):
            raise SourceError("LibreNMS's device list held an entry that is not a device, so nothing was changed.")
        identifier = device.get("device_id")
        if isinstance(identifier, bool) or not isinstance(identifier, (int, str)) or not str(identifier).strip():
            raise SourceError("A device in LibreNMS's list had no device_id, so nothing was changed.")
        key = _key(identifier)
        if key in seen:
            raise SourceError(f"LibreNMS listed device_id {_text(key, 20)} twice, so nothing was changed.")
        seen.add(key)
    return data["devices"]


def _status(device: dict[str, Any]) -> str:
    """Up, Down (with LibreNMS's reason) or Unknown: a missing or unrecognised status is never read as Up."""

    value = str(device.get("status")).strip().casefold() if device.get("status") is not None else ""
    if value in ("1", "true"):
        return "Up"
    if value in ("0", "false"):
        reason = _text(device.get("status_reason"), 40)
        return "Down" + (f" ({reason})" if reason else "")
    return "Unknown"


class LibreNMS:
    type = "librenms"
    label = "LibreNMS"

    def client(self, item: dict[str, Any], secret: str) -> JsonClient:
        return JsonClient(item["url"], headers={"X-Auth-Token": secret}, fingerprint=item.get("fingerprint", ""),
                          secret=secret)

    def needs_credential(self, item: dict[str, Any]) -> bool:
        return True

    def deadline_minutes(self, plan: dict[str, Any]) -> int:
        return 10

    def _get(self, client: JsonClient, path: str, params: dict[str, Any] | None = None, *,
             required: bool = True) -> Any:
        status, data = client.get(API + path, params)
        if status == 401 or status == 403:
            raise SourceError("LibreNMS refused the API token. Create a token in LibreNMS (Settings → API → API "
                              "Settings) and set it again with `knowitall2 source credential`.")
        if status != 200:
            if required:
                raise SourceError(f"LibreNMS answered {status} for {path}.")
            return None
        return data

    # --- scanning ---

    def discover(self, client: JsonClient) -> dict[str, Any]:
        system = self._get(client, "/system", required=False)
        devices = _devices(self._get(client, "/devices"))
        counts: dict[str, dict[str, int]] = {"os": defaultdict(int), "type": defaultdict(int)}
        samples: dict[str, str] = {}
        for device in devices:
            counts["os"][str(device.get("os") or "unknown")] += 1
            counts["type"][str(device.get("type") or "unknown")] += 1
            for name in DEVICE_FIELDS:
                if name not in samples and _text(device.get(name)):
                    samples[name] = _text(device.get(name), 80)
        if "up_since" not in samples and devices:
            samples["up_since"] = _up_since(devices[0].get("uptime"), datetime.now(timezone.utc))
        collections = {"devices": {"available": True, "count": len(devices)}}
        first = next((device for device in devices if not device.get("disabled")), devices[0] if devices else None)
        if first is not None:
            identifier = first.get("device_id")
            addresses = self._get(client, f"/devices/{identifier}/ip", required=False)
            collections["addresses"] = {"available": addresses is not None,
                                        "sample_count": len(_list(addresses, "addresses"))}
            ports = self._get(client, f"/devices/{identifier}/ports", {"columns": PORT_COLUMNS}, required=False)
            collections["ports"] = {"available": ports is not None, "sample_count": len(_list(ports, "ports"))}
        for name, path, key, params in (("neighbors", "/resources/links", "links", None),
                                        ("services", "/services", "services", None),
                                        ("alerts", "/alerts", "alerts", {"state": 1})):
            found = self._get(client, path, params, required=False)
            collections[name] = {"available": found is not None, "count": len(_list(found, key))}
        return {
            "source": self.label,
            "version": _text((_list(system, "system") or [{}])[0].get("local_ver")) if system else "",
            "devices": len(devices),
            "by_os": dict(counts["os"]), "by_type": dict(counts["type"]),
            "collections": {name: {"what": COLLECTIONS[name], **info} for name, info in collections.items()},
            "device_fields": {name: {"what": DEVICE_FIELDS[name], "sample": samples.get(name, "")}
                              for name in DEVICE_FIELDS},
            "device_names": sorted(_text(device.get("sysName") or device.get("hostname"), 60) for device in devices)[:80],
        }

    # --- the plan ---

    def suggested_plan(self) -> dict[str, Any]:
        return {"collections": list(COLLECTIONS), "fields": dict(SUGGESTED_FIELDS),
                "details": ["sysDescr", "features", "up_since"], "skip_disabled": True, "interval_minutes": 30}

    def check_plan(self, plan: Any) -> dict[str, Any]:
        from ..learning.assets import FIELDS

        if not isinstance(plan, dict):
            raise SourceError("The plan must be an object with collections, fields and details.")
        collections = plan.get("collections") or ["devices"]
        if not isinstance(collections, list) or not all(isinstance(item, str) for item in collections):
            raise SourceError("collections must be a list of names.")
        unknown = [item for item in collections if item not in COLLECTIONS]
        if unknown:
            raise SourceError(f"Unknown collections: {', '.join(unknown)}. Known: {', '.join(COLLECTIONS)}.")
        fields = plan.get("fields") or {}
        if not isinstance(fields, dict):
            raise SourceError("fields must map Inventory fields to lists of LibreNMS device fields.")
        checked_fields = {}
        for target, sources in fields.items():
            if target not in FIELDS:
                raise SourceError(f"{target!r} is not an Inventory field. Fields: {', '.join(FIELDS)}.")
            sources = [sources] if isinstance(sources, str) else sources
            if not isinstance(sources, list) or not sources or not all(item in DEVICE_FIELDS for item in sources):
                raise SourceError(f"{target!r} must come from LibreNMS device fields: {', '.join(DEVICE_FIELDS)}.")
            checked_fields[target] = list(sources)
        details = plan.get("details") or []
        if not isinstance(details, list) or not all(item in DEVICE_FIELDS for item in details):
            raise SourceError(f"details must be LibreNMS device fields: {', '.join(DEVICE_FIELDS)}.")
        return {"collections": list(dict.fromkeys(["devices", *collections])), "fields": checked_fields,
                "details": list(dict.fromkeys(details)), "skip_disabled": plan.get("skip_disabled", True) is not False}

    # --- polling ---

    def collect(self, client: JsonClient, plan: dict[str, Any]) -> list[dict[str, Any]]:
        now = datetime.now(timezone.utc)
        collections = set(plan["collections"])
        devices = [device for device in _devices(self._get(client, "/devices"))
                   if not (plan.get("skip_disabled", True) and (device.get("disabled") or device.get("ignore")))]
        by_id = {_key(device["device_id"]): device for device in devices}
        names = {identifier: _text(device.get("sysName") or device.get("hostname"), 80)
                 for identifier, device in by_id.items()}
        neighbors: dict[Any, list[list[str]]] = defaultdict(list)
        services: dict[Any, list[list[str]]] = defaultdict(list)
        alerts: dict[Any, list[list[str]]] = defaultdict(list)
        port_names: dict[Any, str] = {}
        ports_of: dict[Any, list[dict[str, Any]]] = {}
        if "ports" in collections or "neighbors" in collections or "addresses" in collections:
            for identifier in by_id:
                ports = _list(self._get(client, f"/devices/{identifier}/ports", {"columns": PORT_COLUMNS},
                                        required=False), "ports")
                ports_of[identifier] = ports
                port_names.update({port.get("port_id"): _text(port.get("ifName") or port.get("ifDescr"), 60)
                                   for port in ports})
        if "neighbors" in collections:
            for item in _list(self._get(client, "/resources/links", required=False), "links"):
                remote = names.get(_key(item.get("remote_device_id"))) or _text(item.get("remote_hostname"), 80)
                neighbors[_key(item.get("local_device_id"))].append([
                    port_names.get(item.get("local_port_id"), ""), remote, _text(item.get("remote_port"), 60),
                    _text(item.get("protocol"), 12).upper(), _text(item.get("remote_platform"), 80)])
        if "services" in collections:
            for item in _list(self._get(client, "/services", required=False), "services"):
                state = {0: "OK", 1: "Warning", 2: "Critical"}.get(item.get("service_status"), "Unknown")
                services[_key(item.get("device_id"))].append([_text(item.get("service_type"), 40),
                                                              _text(item.get("service_desc"), 80), state])
        if "alerts" in collections:
            for item in _list(self._get(client, "/alerts", {"state": 1}, required=False), "alerts"):
                name = _text(item.get("name") or f"rule {item.get('rule_id')}", 100)
                alerts[_key(item.get("device_id"))].append([name, _text(item.get("severity"), 20),
                                                            _text(item.get("timestamp"), 10)])
        found = []
        for identifier, device in by_id.items():
            values = {name: _text(device.get(name), 300) for name in DEVICE_FIELDS if name != "up_since"}
            values["up_since"] = _up_since(device.get("uptime"), now)
            fields = {target: " ".join(values[name] for name in sources if values.get(name))
                      for target, sources in plan["fields"].items()}
            fields = {key: value for key, value in fields.items() if value}
            fields["status"] = _status(device)
            tables: dict[str, dict[str, Any]] = {}
            addresses: list[str] = []
            if "addresses" in collections:
                rows = []
                for item in _list(self._get(client, f"/devices/{identifier}/ip", required=False), "addresses"):
                    address = _text(item.get("ipv4_address") or item.get("ipv6_address"), 60)
                    prefix = item.get("ipv4_prefixlen") or item.get("ipv6_prefixlen")
                    if address and not address.startswith(("127.", "::1", "fe80")):
                        addresses.append(address)
                        rows.append([address + (f"/{prefix}" if prefix else ""), port_names.get(item.get("port_id"), "")])
                if rows:
                    tables["addresses"] = {"title": "Addresses", "columns": ["Address", "Interface"], "rows": rows}
                    others = [row[0] for row in rows if row[0].split("/")[0] != fields.get("ip")]
                    if others:
                        fields["other_addresses"] = ", ".join(others)[:300]
            if "ports" in collections:
                rows = []
                for port in ports_of.get(identifier, []):
                    if str(port.get("ifType") or "").casefold() in _SKIP_PORT_TYPES:
                        continue
                    oper = _text(port.get("ifOperStatus"), 12)
                    admin = _text(port.get("ifAdminStatus"), 12)
                    rows.append([_text(port.get("ifName") or port.get("ifDescr"), 60), _text(port.get("ifAlias"), 80),
                                 oper if admin != "down" else "disabled", _speed(port.get("ifSpeed")),
                                 _text(port.get("ifVlan"), 10), _mac(port.get("ifPhysAddress"))])
                rows.sort(key=lambda row: (row[2] != "up", row[0]))
                if rows:
                    tables["ports"] = {"title": "Ports", "columns": ["Port", "Description", "Status", "Speed", "VLAN",
                                                                     "MAC"], "rows": rows[:MAX_PORTS]}
                macs = [row[5] for row in rows if row[5] and row[2] == "up"]
                if macs and "mac" not in fields:
                    fields["mac"] = macs[0]
            for name, title, columns, rows in (
                ("neighbors", "Neighbors", ["Port", "Connects to", "Their port", "Protocol", "Platform"],
                 neighbors.get(identifier)),
                ("services", "Checked services", ["Type", "Description", "Status"], services.get(identifier)),
                ("alerts", "Open alerts", ["Alert", "Severity", "Since"], alerts.get(identifier)),
            ):
                if rows:
                    tables[name] = {"title": title, "columns": columns, "rows": sorted(rows)}
            found.append({
                "key": str(identifier),
                "name": _text(device.get("display") or device.get("sysName") or device.get("hostname"), 80),
                "identifiers": {"names": [values[name] for name in ("hostname", "sysName", "display") if values[name]],
                                "addresses": [value for value in (values["ip"], *addresses) if value]},
                "fields": fields,
                "details": {DEVICE_FIELDS[name][4:].capitalize() if DEVICE_FIELDS[name].startswith("the ")
                            else name: values[name] for name in plan.get("details", []) if values.get(name)},
                "tables": tables,
            })
        return found


CONNECTOR = LibreNMS()
