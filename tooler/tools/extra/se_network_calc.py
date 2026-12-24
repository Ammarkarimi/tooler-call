"""Offline network helpers for software engineers: CIDR math, an HTTP status/header reference, and a URL parser.

* CIDR_Calculator_Tool: IPv4/IPv6 subnet math with the standard ``ipaddress`` module.
* HTTP_Status_Reference_Tool: embedded reference of the IANA status codes, common vendor codes (nginx, IIS,
  Cloudflare, AWS ELB) and about 75 common headers, plus an explainer/auditor for a pasted header block.
* URL_Parser_Tool: parse, normalize, build, encode/decode URLs, convert IDN hosts, and flag suspicious URLs.

No network access and no keys: everything is computed locally from the standard library and embedded data. The
HTTP reference follows RFC 9110 and the IANA registry as of 2025; vendor codes can change between products.
"""

from __future__ import annotations

import difflib
import ipaddress
import json
import re
import unicodedata
from itertools import islice
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, quote, quote_plus, unquote, unquote_plus, urlsplit

from ..base import BaseTool
from ._common import ToolError, clip, error_result

MAX_LIST = 256
MAX_NETWORKS = 500
BUDGET = 8000


# --------------------------------------------------------------------------- #
# Shared coercion helpers
# --------------------------------------------------------------------------- #
def _as_int(value: Any, name: str) -> Optional[int]:
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    match = re.fullmatch(r"\s*/?\s*([+-]?\d{1,6})(?:\.0*)?\s*", str(value))
    if not match:
        raise ToolError(f"{name} must be a whole number, got {clip(value, 40)!r}.")
    return int(match.group(1))


def _as_bool(value: Any, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, (bool, int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("true", "yes", "1", "on", "y"):
        return True
    if text in ("false", "no", "0", "off", "n", "none"):
        return False
    return default


def _as_items(value: Any, pattern: str = r"[,;\n]+") -> List[Any]:
    """A list from a list, a dict (as 'key=value'), a JSON string or a separated string."""
    if value is None or value == "":
        return []
    if isinstance(value, dict):
        return [f"{k}={v}" for k, v in value.items()]
    if isinstance(value, (list, tuple, set)):
        return [v for v in value if str(v).strip()]
    text = str(value).strip()
    if text[:1] in "[{":
        try:
            return _as_items(json.loads(text), pattern)
        except ValueError:
            pass
    return [part.strip() for part in re.split(pattern, text) if part.strip()]


def _fit(result: Dict[str, Any], budget: int = BUDGET) -> Dict[str, Any]:
    """Halve the biggest lists until the JSON form of ``result`` fits ``budget`` characters."""
    shortened: Dict[str, int] = {}
    for _ in range(16):
        if len(json.dumps(result, ensure_ascii=False, default=str)) <= budget:
            break
        best = None
        for key, value in result.items():
            holders = [(result, key, value)]
            if isinstance(value, dict):
                holders += [(value, k, v) for k, v in value.items()]
            for holder, k, v in holders:
                if isinstance(v, list) and len(v) > 1:
                    weight = len(json.dumps(v, ensure_ascii=False, default=str))
                    if best is None or weight > best[0]:
                        best = (weight, holder, k, v)
        if best is None:
            break
        _, holder, k, v = best
        shortened.setdefault(k, len(v))
        holder[k] = v[: max(1, len(v) // 2)]
    if shortened:
        notes = result.get("notes") if isinstance(result.get("notes"), list) else []
        notes.append("Shortened to stay compact: " + ", ".join(f"{k} (of {n})" for k, n in shortened.items()) + ".")
        result["notes"] = notes
    return result


def _num(n: int) -> Any:
    """Large counts as strings so JSON consumers do not lose precision."""
    return n if n <= 2 ** 53 else str(n)


# --------------------------------------------------------------------------- #
# CIDR calculator
# --------------------------------------------------------------------------- #
_SPECIAL = [(ipaddress.ip_network(c), kind, desc) for c, kind, desc in [
    ("0.0.0.0/8", "reserved", "'This network' (RFC 1122)"),
    ("10.0.0.0/8", "private", "Private-Use (RFC 1918)"),
    ("100.64.0.0/10", "shared", "Shared Address Space / carrier-grade NAT (RFC 6598)"),
    ("127.0.0.0/8", "loopback", "Loopback (RFC 1122)"),
    ("169.254.0.0/16", "link-local", "Link-local (RFC 3927); 169.254.169.254 is the cloud metadata service"),
    ("172.16.0.0/12", "private", "Private-Use (RFC 1918)"),
    ("192.0.0.0/24", "reserved", "IETF Protocol Assignments (RFC 6890)"),
    ("192.0.2.0/24", "documentation", "TEST-NET-1 documentation (RFC 5737)"),
    ("192.88.99.0/24", "reserved", "Deprecated 6to4 relay anycast (RFC 7526)"),
    ("192.168.0.0/16", "private", "Private-Use (RFC 1918)"),
    ("198.18.0.0/15", "reserved", "Benchmarking (RFC 2544)"),
    ("198.51.100.0/24", "documentation", "TEST-NET-2 documentation (RFC 5737)"),
    ("203.0.113.0/24", "documentation", "TEST-NET-3 documentation (RFC 5737)"),
    ("224.0.0.0/4", "multicast", "Multicast (RFC 5771)"),
    ("240.0.0.0/4", "reserved", "Reserved for future use (RFC 1112)"),
    ("255.255.255.255/32", "broadcast", "Limited broadcast (RFC 919)"),
    ("::/128", "unspecified", "Unspecified address (RFC 4291)"),
    ("::1/128", "loopback", "Loopback (RFC 4291)"),
    ("::ffff:0:0/96", "ipv4-mapped", "IPv4-mapped addresses (RFC 4291)"),
    ("64:ff9b::/96", "translation", "NAT64 well-known prefix (RFC 6052)"),
    ("64:ff9b:1::/48", "translation", "Local-use IPv4/IPv6 translation (RFC 8215)"),
    ("100::/64", "reserved", "Discard-only (RFC 6666)"),
    ("2001::/23", "reserved", "IETF Protocol Assignments (RFC 2928)"),
    ("2001::/32", "tunnel", "Teredo (RFC 4380)"),
    ("2001:db8::/32", "documentation", "Documentation (RFC 3849)"),
    ("2002::/16", "tunnel", "6to4 (RFC 3056)"),
    ("3fff::/20", "documentation", "Documentation (RFC 9637)"),
    ("fc00::/7", "private", "Unique Local Addresses, ULA (RFC 4193)"),
    ("fe80::/10", "link-local", "Link-local unicast (RFC 4291)"),
    ("fec0::/10", "reserved", "Deprecated site-local (RFC 3879)"),
    ("ff00::/8", "multicast", "Multicast (RFC 4291)"),
]]
_GLOBAL_V6 = ipaddress.ip_network("2000::/3")
_RANGE_RE = re.compile(r"^\s*([0-9A-Fa-f:.]+)(?:/\d+)?\s*(?:-|–|\bto\b)\s*([0-9A-Fa-f:.]+)(?:/\d+)?\s*$")
_LABEL_RE = re.compile(r"^\s*([^=\s][^=]*?)\s*=\s*(\S.*)$")
_COLON_LABEL_RE = re.compile(r"^\s*([A-Za-z_][\w.-]*)\s*:\s+(\S.*)$")
_DOTTED_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


def _parse_network(text: Any) -> Tuple[Any, List[str], Any]:
    """(network, notes, host address or None) from '10.0.0.0/8', '10.0.0.0 255.0.0.0', '10.1.2.3/8' or an address."""
    raw = str(text if text is not None else "").strip()
    if not raw:
        raise ToolError("Give a network, e.g. cidr='10.0.0.0/16'.")
    if len(raw) > 120:
        raise ToolError("That network is too long to be an address or CIDR.")
    value = re.sub(r"\b(?:netmask|mask)\b", " ", raw, flags=re.I)
    value = re.sub(r"\[([0-9A-Fa-f:.%]+)\]", r"\1", value)
    value = re.sub(r"\s*/\s*", "/", value.strip())
    tokens = value.split()
    if len(tokens) == 2 and "/" not in tokens[0]:
        value = f"{tokens[0]}/{tokens[1]}"
    elif len(tokens) > 1:
        raise ToolError(f"Could not read {raw!r} as one network; use e.g. '10.0.0.0/8' or '10.0.0.0 255.0.0.0'.")
    notes: List[str] = []
    address, _, mask = value.partition("/")
    if mask and _DOTTED_RE.match(mask) and mask.startswith("0.") and mask != "0.0.0.0":
        notes.append(f"Read {mask} as a wildcard (host) mask.")
    host = None
    try:
        net = ipaddress.ip_network(value, strict=True)
    except ValueError as exc:
        if "host bits set" not in str(exc):
            raise ToolError(f"{raw!r} is not a valid IPv4/IPv6 network ({exc}). Use e.g. '10.0.0.0/8', "
                            "'10.0.0.0 255.0.0.0' or '2001:db8::/32'.") from None
        net = ipaddress.ip_network(value, strict=False)
        host = ipaddress.ip_address(address)
        notes.append(f"{address} has host bits set for /{net.prefixlen}; calculated for its network {net} "
                     "(non-strict parsing).")
    if not mask:
        host = net.network_address
        notes.append(f"No prefix given: treated as the single address {net}.")
    return net, notes, host


def _usable(net: Any) -> Tuple[Any, Any, int]:
    bits, prefix, total = net.max_prefixlen, net.prefixlen, net.num_addresses
    if prefix == bits:
        return net.network_address, net.network_address, 1
    if prefix == bits - 1:
        return net[0], net[1], 2
    if net.version == 4:
        return net[1], net[-2], total - 2
    return net[1], net[-1], total - 1


def _classify(net: Any) -> Dict[str, Any]:
    same = [(n, k, d) for n, k, d in _SPECIAL if n.version == net.version]
    inside = [s for s in same if net.subnet_of(s[0])]
    if inside:
        n, kind, desc = max(inside, key=lambda s: s[0].prefixlen)
        return {"type": kind, "range": str(n), "description": desc, "internet_routable": False}
    contained = [s for s in same if s[0].subnet_of(net)]
    if contained:
        return {"type": "mixed", "description": "Covers public space and special-purpose ranges",
                "special_ranges_inside": [f"{n} {k}" for n, k, _ in contained[:8]], "internet_routable": "partly"}
    if net.version == 6 and not net.subnet_of(_GLOBAL_V6):
        return {"type": "reserved", "description": "Outside 2000::/3 global unicast (IANA reserved)",
                "internet_routable": False}
    return {"type": "public", "description": "Public, globally routable address space", "internet_routable": True}


def _zone_name(net: Any) -> str:
    if net.version == 4:
        labels = str(net.network_address).split(".")[: net.prefixlen // 8]
        suffix = "in-addr.arpa"
    else:
        labels = list(net.network_address.exploded.replace(":", "")[: net.prefixlen // 4])
        suffix = "ip6.arpa"
    return ".".join(list(reversed(labels)) + [suffix])


def _reverse_dns(net: Any) -> Dict[str, Any]:
    bits, step = (32, 8) if net.version == 4 else (128, 4)
    if net.prefixlen == bits:
        return {"ptr": net.network_address.reverse_pointer}
    if net.version == 4 and net.prefixlen > 24:
        zone = _zone_name(net.supernet(new_prefix=24))
        last = str(net.network_address).split(".")[-1]
        return {"zones": [zone], "note": f"Smaller than a /24: delegate with RFC 2317 classless delegation, "
                                         f"e.g. {last}/{net.prefixlen}.{zone} plus CNAMEs in {zone}."}
    zone_prefix = -(-net.prefixlen // step) * step
    count = 2 ** (zone_prefix - net.prefixlen)
    out: Dict[str, Any] = {"zones": [_zone_name(s) for s in islice(net.subnets(new_prefix=zone_prefix), 16)]}
    if count > 1:
        out["zone_count"] = _num(count)
        out["note"] = f"/{net.prefixlen} is not on a {step}-bit boundary: it spans {count} /{zone_prefix} zones."
    return out


def _row(net: Any) -> Dict[str, Any]:
    first, last, _ = _usable(net)
    row = {"network": str(net), "first_usable": str(first), "last_usable": str(last)}
    if net.version == 4 and net.prefixlen < 31:
        row["broadcast"] = str(net.broadcast_address)
    return row


def _expand(item: Any) -> List[Tuple[Optional[str], Any]]:
    """[(label, network)] for one list entry: 'name=cidr', 'name: cidr', a range 'a - b', a dict or a CIDR."""
    if isinstance(item, dict):
        label = item.get("name") or item.get("label") or item.get("id")
        body = item.get("cidr") or item.get("network") or item.get("block") or item.get("range") or ""
        return [(str(label) if label else None, net) for _, net in _expand(body)]
    text = str(item).strip()
    match = _LABEL_RE.match(text) or _COLON_LABEL_RE.match(text)
    label, body = (match.group(1).strip(), match.group(2).strip()) if match else (None, text)
    ranged = _RANGE_RE.match(body)
    if ranged:
        first, last = ipaddress.ip_address(ranged.group(1)), ipaddress.ip_address(ranged.group(2))
        if first.version != last.version:
            raise ToolError(f"{body!r} mixes IPv4 and IPv6.")
        first, last = min(first, last), max(first, last)
        return [(label, n) for n in ipaddress.summarize_address_range(first, last)]
    tokens = body.split()
    if len(tokens) == 2 and "/" not in tokens[0] and _DOTTED_RE.match(tokens[1]):
        return [(label, _parse_network(body)[0])]
    return [(label if len(tokens) == 1 else None, _parse_network(tok)[0]) for tok in tokens]


def _parse_many(value: Any) -> Tuple[List[Tuple[Optional[str], Any]], List[str]]:
    items = _as_items(value)
    if len(items) > MAX_NETWORKS:
        raise ToolError(f"Give at most {MAX_NETWORKS} networks per call (got {len(items)}).")
    entries: List[Tuple[Optional[str], Any]] = []
    skipped: List[str] = []
    for item in items:
        try:
            entries.extend(_expand(item))
        except (ToolError, ValueError) as exc:
            skipped.append(f"{clip(item, 60)}: {clip(exc, 160)}")
    return entries, skipped


def _name(label: Optional[str], net: Any) -> str:
    return f"{label} ({net})" if label else str(net)


class CIDR_Calculator_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="CIDR_Calculator_Tool",
            tool_description="Offline IPv4/IPv6 subnet calculator: network/broadcast/netmask/wildcard, usable host "
                             "range and counts, private/public/reserved type and reverse DNS zone of a CIDR; checks "
                             "whether IPs are in a network; splits, summarizes (route aggregation), finds overlapping "
                             "or free blocks (VPC/subnet planning) and converts address ranges to CIDRs. Pure math, "
                             "no DNS or network lookups.",
            tool_version="1.0.0",
            input_types={
                "action": "str - info (default), contains, split, summarize, overlaps, free, or range_to_cidr.",
                "cidr": "str - The network: '10.0.0.0/16', '10.0.0.0 255.255.0.0', '10.1.2.3/8' (host bits are "
                        "allowed) or '2001:db8::/48'. For free: the parent block. For overlaps: optional candidate.",
                "ip": "str - For contains: an address or network, or several separated by commas.",
                "networks": "list[str] - For summarize/overlaps/free: CIDRs or ranges, optionally labelled "
                            "('vpc-a=10.0.0.0/16'); a list, dict {label: cidr} or comma/newline-separated string.",
                "new_prefix": "int - For split (subnet size, e.g. 24) or free (size of blocks to suggest).",
                "count": "int - For split: number of equal subnets wanted (rounded up to a power of two).",
                "hosts": "int - For split: usable hosts each subnet must hold.",
                "first": "str - For range_to_cidr: first address (or give cidr='10.0.0.5-10.0.0.20').",
                "last": "str - For range_to_cidr: last address.",
                "limit": "int - Maximum subnets/blocks listed (default 256, at most 256).",
            },
            output_type="dict - Depends on action, e.g. info: {'network','netmask','wildcard_mask','broadcast_"
                        "address','first_usable','last_usable','usable_hosts','address_type','reverse_dns',...}; "
                        "split: {'subnets': [...]}; overlaps: {'overlaps': [...]}; {'error': ...} on bad input.",
            demo_commands=[
                {"command": 'execution = tool.execute(cidr="192.168.10.77/26")',
                 "description": "Network, broadcast, usable range and type of the /26 holding 192.168.10.77."},
                {"command": 'execution = tool.execute(action="split", cidr="10.0.0.0/16", hosts=500)',
                 "description": "Split a /16 into the smallest subnets that hold 500 hosts each."},
                {"command": 'execution = tool.execute(action="overlaps", networks="prod=10.0.0.0/16, '
                            'staging=10.0.128.0/20, dev=172.16.0.0/16")',
                 "description": "Find overlapping VPC ranges."},
                {"command": 'execution = tool.execute(action="free", cidr="10.0.0.0/16", '
                            'networks=["10.0.0.0/24", "10.0.1.0/24"], new_prefix=24)',
                 "description": "List unused space and the next free /24s in a VPC."},
                {"command": 'execution = tool.execute(action="range_to_cidr", first="10.0.0.5", last="10.0.0.20")',
                 "description": "Minimal CIDRs covering an address range."},
            ],
            user_metadata={
                "limitation": "Pure address math: it does not know which addresses are actually in use, routed or "
                              "owned by whom. Cloud providers reserve extra addresses per subnet (AWS/Azure 5, "
                              "GCP 4); usable_hosts uses the classic network+broadcast rule.",
                "best_practice": "Use info for one block, overlaps/free for planning several. For DNS records of a "
                                 "host use a DNS lookup tool instead.",
            },
        )

    def execute(self, action: str = "info", cidr: str = "", ip: Any = "", networks: Any = None,
                new_prefix: Any = None, count: Any = None, hosts: Any = None, first: str = "", last: str = "",
                limit: Any = 256) -> Dict[str, Any]:
        action = re.sub(r"[\s-]+", "_", str(action or "info").strip().lower())
        action = {"contain": "contains", "in": "contains", "subnet": "split", "subnets": "split",
                  "summarise": "summarize", "merge": "summarize", "aggregate": "summarize", "collapse": "summarize",
                  "overlap": "overlaps", "conflicts": "overlaps", "range": "range_to_cidr", "gaps": "free",
                  "unused": "free", "available": "free", "calc": "info", "details": "info"}.get(action, action)
        try:
            cap = max(1, min(_as_int(limit, "limit") or MAX_LIST, MAX_LIST))
            if action == "info":
                if cidr and _RANGE_RE.match(str(cidr)):
                    return self._range(first, last, cidr)
                return _fit(self._info(cidr))
            if action == "contains":
                return _fit(self._contains(cidr, ip))
            if action == "split":
                return _fit(self._split(cidr, new_prefix, count, hosts, cap))
            if action == "summarize":
                return _fit(self._summarize(networks or cidr, cap))
            if action == "overlaps":
                return _fit(self._overlaps(networks, cidr))
            if action == "free":
                return _fit(self._free(cidr, networks, new_prefix, cap))
            if action == "range_to_cidr":
                return self._range(first, last, cidr)
            return error_result(f"Unknown action {action!r}. Use info, contains, split, summarize, overlaps, free "
                                "or range_to_cidr.")
        except ToolError as exc:
            return error_result(str(exc))
        except (ValueError, TypeError) as exc:
            return error_result(f"Could not compute that: {exc}")

    # ------------------------------------------------------------------ #
    @staticmethod
    def _info(cidr: Any) -> Dict[str, Any]:
        net, notes, host = _parse_network(cidr)
        first, last, usable = _usable(net)
        out: Dict[str, Any] = {"input": str(cidr).strip(), "network": str(net), "version": net.version,
                               "prefix_length": net.prefixlen}
        if net.version == 4:
            out.update(network_address=str(net.network_address),
                       broadcast_address=str(net.broadcast_address) if net.prefixlen < 31 else None,
                       netmask=str(net.netmask), wildcard_mask=str(net.hostmask),
                       netmask_binary=".".join(f"{int(o):08b}" for o in str(net.netmask).split(".")))
            if net.prefixlen == 31:
                notes.append("/31: point-to-point link, both addresses usable, no broadcast (RFC 3021).")
        else:
            out.update(network_address=str(net.network_address), network_exploded=net.network_address.exploded,
                       last_address=str(net.broadcast_address), netmask=str(net.netmask),
                       hostmask=str(net.hostmask), total_addresses_power=f"2^{128 - net.prefixlen}")
            if net.prefixlen < 127:
                notes.append("IPv6 has no broadcast; the first address is the Subnet-Router anycast address "
                             "(RFC 4291 §2.6.1), so it is not counted as usable.")
        out.update(first_usable=str(first), last_usable=str(last), total_addresses=_num(net.num_addresses),
                   usable_hosts=_num(usable), address_type=_classify(net))
        if net.version == 4:
            octet = int(net.network_address) >> 24
            out["legacy_class"] = ("A" if octet < 128 else "B" if octet < 192 else "C" if octet < 224
                                   else "D (multicast)" if octet < 240 else "E (reserved)")
            if 16 <= net.prefixlen <= 28:
                out["cloud_usable_hosts"] = {"aws_azure": net.num_addresses - 5, "gcp": net.num_addresses - 4}
        out["reverse_dns"] = _reverse_dns(net)
        if host is not None and net.num_addresses > 1:
            out["host_address"] = str(host)
            out["host_offset"] = int(host) - int(net.network_address)
            out["host_ptr"] = host.reverse_pointer
            if net.version == 4 and net.prefixlen < 31 and host in (net.network_address, net.broadcast_address):
                notes.append(f"{host} is the {'network' if host == net.network_address else 'broadcast'} address, "
                             "not usable for a host.")
        if net.version == 6 and host is not None:
            for attr in ("ipv4_mapped", "sixtofour"):
                embedded = getattr(host, attr, None)
                if embedded:
                    out[f"embedded_{attr}"] = str(embedded)
        out["notes"] = notes
        return out

    @staticmethod
    def _contains(cidr: Any, ip: Any) -> Dict[str, Any]:
        net, notes, _ = _parse_network(cidr)
        items = _as_items(ip)
        if not items:
            raise ToolError("Give ip='10.0.5.9' (or several, comma-separated) to test against cidr.")
        rows = []
        for item in items[:200]:
            row: Dict[str, Any] = {"ip": str(item).strip()}
            try:
                cand, _, _ = _parse_network(item)
            except ToolError as exc:
                row["error"] = str(exc)
                rows.append(row)
                continue
            if cand.version != net.version:
                row.update(contains=False, note=f"IPv{cand.version} cannot be inside an IPv{net.version} network.")
            elif cand.num_addresses == 1:
                addr = cand.network_address
                row["contains"] = addr in net
                if row["contains"]:
                    row["offset"] = int(addr) - int(net.network_address)
                    if net.version == 4 and net.prefixlen < 31 and addr in (net.network_address,
                                                                            net.broadcast_address):
                        row["note"] = "network address" if addr == net.network_address else "broadcast address"
                        row["note"] += " (not usable for a host)"
            else:
                row["contains"] = cand.subnet_of(net)
                if not row["contains"] and cand.overlaps(net):
                    row["note"] = f"{cand} is larger than {net} and contains it."
            rows.append(row)
        first, last, _ = _usable(net)
        out = {"cidr": str(net), "usable_range": f"{first} - {last}", "results": rows,
               "all_contained": all(r.get("contains") for r in rows), "notes": notes}
        if len(rows) == 1:
            out["contains"] = rows[0].get("contains", False)
        return out

    @staticmethod
    def _split(cidr: Any, new_prefix: Any, count: Any, hosts: Any, cap: int) -> Dict[str, Any]:
        net, notes, _ = _parse_network(cidr)
        bits = net.max_prefixlen
        target, n_count, n_hosts = (_as_int(new_prefix, "new_prefix"), _as_int(count, "count"),
                                    _as_int(hosts, "hosts"))
        if target is None and n_count:
            if n_count < 1:
                raise ToolError("count must be at least 1.")
            extra = (n_count - 1).bit_length()
            target = net.prefixlen + extra
            if 2 ** extra != n_count:
                notes.append(f"{n_count} is not a power of two: split into {2 ** extra} subnets of /{target}.")
        if target is None and n_hosts:
            if n_hosts < 1:
                raise ToolError("hosts must be at least 1.")
            if net.version == 4 and n_hosts <= 2:
                target = 32 if n_hosts == 1 else 31
            else:
                target = bits - (n_hosts + (1 if net.version == 6 else 2) - 1).bit_length()
            notes.append(f"/{target} is the smallest subnet with at least {n_hosts} usable hosts.")
        if target is None:
            raise ToolError("Give new_prefix (e.g. 24), count (e.g. 4) or hosts (e.g. 500) to split.")
        if target < net.prefixlen:
            raise ToolError(f"/{target} is bigger than {net}; new_prefix must be between /{net.prefixlen} and "
                            f"/{bits} (the /{target} supernet is {net.supernet(new_prefix=max(target, 0))}).")
        if target > bits:
            raise ToolError(f"new_prefix must be at most /{bits} for IPv{net.version}.")
        total = 2 ** (target - net.prefixlen)
        subnets = list(islice(net.subnets(new_prefix=target), cap))
        _, _, usable = _usable(subnets[0])
        listed: List[Any] = [_row(s) for s in subnets] if len(subnets) <= 32 else [str(s) for s in subnets]
        if total > len(subnets):
            notes.append(f"Listed the first {len(subnets)} of {total} subnets.")
        return {"network": str(net), "new_prefix": target, "subnet_count": _num(total),
                "addresses_per_subnet": _num(2 ** (bits - target)), "usable_hosts_per_subnet": _num(usable),
                "subnets": listed, "notes": notes}

    @staticmethod
    def _summarize(networks: Any, cap: int) -> Dict[str, Any]:
        entries, skipped = _parse_many(networks)
        if not entries:
            raise ToolError("Give networks=['10.0.0.0/24', '10.0.1.0/24', ...] to summarize.")
        out: Dict[str, Any] = {"input_count": len(entries), "summarized": [], "covering_network": {}}
        for version in (4, 6):
            nets = [n for _, n in entries if n.version == version]
            if not nets:
                continue
            merged = list(ipaddress.collapse_addresses(nets))
            out["summarized"].extend(str(n) for n in merged[:cap])
            lo, hi = int(merged[0].network_address), int(merged[-1].broadcast_address)
            bits = merged[0].max_prefixlen
            cover = ipaddress.ip_network((merged[0].network_address, bits - (lo ^ hi).bit_length()), strict=False)
            used = sum(n.num_addresses for n in merged)
            out["covering_network"][f"ipv{version}"] = {"network": str(cover),
                                                        "extra_addresses": _num(cover.num_addresses - used)}
        out["result_count"] = len(out["summarized"])
        if skipped:
            out["skipped"] = skipped[:20]
        return out

    @staticmethod
    def _overlaps(networks: Any, cidr: Any) -> Dict[str, Any]:
        entries, skipped = _parse_many(networks)
        pairs: List[Dict[str, Any]] = []
        found = 0

        def add(a: Tuple[Optional[str], Any], b: Tuple[Optional[str], Any]) -> None:
            nonlocal found
            found += 1
            if len(pairs) < 40:
                big, small = (a, b) if a[1].prefixlen <= b[1].prefixlen else (b, a)
                relation = "identical" if a[1] == b[1] else f"{big[1]} contains {small[1]}"
                pairs.append({"a": _name(*a), "b": _name(*b), "relation": relation, "overlap": str(small[1]),
                              "overlap_addresses": _num(small[1].num_addresses)})

        if str(cidr or "").strip():
            candidate = (None, _parse_network(cidr)[0])
            if not entries:
                raise ToolError("Give networks=[...] to compare the candidate cidr with.")
            for entry in entries:
                if entry[1].version == candidate[1].version and entry[1].overlaps(candidate[1]):
                    add(candidate, entry)
        else:
            if len(entries) < 2:
                raise ToolError("Give at least two networks, e.g. networks='10.0.0.0/16, 10.0.128.0/20'.")
            ordered = sorted(entries, key=lambda e: (e[1].version, int(e[1].network_address), -e[1].num_addresses))
            for i, a in enumerate(ordered):
                end = int(a[1].broadcast_address)
                for b in ordered[i + 1:]:
                    if b[1].version != a[1].version or int(b[1].network_address) > end:
                        break
                    add(a, b)
        out: Dict[str, Any] = {"checked": len(entries), "overlap_count": found, "conflict_free": found == 0,
                               "overlaps": pairs}
        if found > len(pairs):
            out["notes"] = [f"Listed the first {len(pairs)} of {found} overlapping pairs."]
        if skipped:
            out["skipped"] = skipped[:20]
        return out

    @staticmethod
    def _free(cidr: Any, networks: Any, new_prefix: Any, cap: int) -> Dict[str, Any]:
        parent, notes, _ = _parse_network(cidr)
        entries, skipped = _parse_many(networks)
        used = []
        outside = 0
        for _, n in entries:
            if n.version == parent.version and n.overlaps(parent):
                used.append(parent if parent.subnet_of(n) else n)
            else:
                outside += 1
        if outside:
            notes.append(f"{outside} network(s) lie outside {parent} and were ignored.")
        used = list(ipaddress.collapse_addresses(used))
        cursor, end = int(parent.network_address), int(parent.broadcast_address)
        gaps = []
        for u in used:
            if int(u.network_address) > cursor:
                gaps.append((cursor, int(u.network_address) - 1))
            cursor = max(cursor, int(u.broadcast_address) + 1)
        if cursor <= end:
            gaps.append((cursor, end))
        make = ipaddress.IPv4Address if parent.version == 4 else ipaddress.IPv6Address
        free: List[Any] = []
        largest = None
        for lo, hi in gaps:
            for block in ipaddress.summarize_address_range(make(lo), make(hi)):
                if len(free) < 4096:
                    free.append(block)
                if largest is None or block.num_addresses > largest.num_addresses:
                    largest = block
        free_total = sum(hi - lo + 1 for lo, hi in gaps)
        out: Dict[str, Any] = {
            "cidr": str(parent), "used_blocks": [str(u) for u in used][:cap],
            "used_addresses": _num(parent.num_addresses - free_total), "free_addresses": _num(free_total),
            "free_percent": round(100.0 * free_total / parent.num_addresses, 2),
            "free_blocks": [str(b) for b in free[:cap]], "free_block_count": len(free),
            "largest_free_block": str(largest) if largest else None}
        target = _as_int(new_prefix, "new_prefix")
        if target is not None:
            if not parent.prefixlen <= target <= parent.max_prefixlen:
                raise ToolError(f"new_prefix must be between /{parent.prefixlen} and /{parent.max_prefixlen}.")
            available: List[str] = []
            available_count = 0
            for block in free:
                if block.prefixlen <= target:
                    available_count += 2 ** (target - block.prefixlen)
                    available.extend(str(s) for s in islice(block.subnets(new_prefix=target), cap - len(available)))
            out["available_subnets"] = available
            out["available_count"] = _num(available_count)
        if skipped:
            out["skipped"] = skipped[:20]
        out["notes"] = notes
        return out

    @staticmethod
    def _range(first: Any, last: Any, cidr: Any) -> Dict[str, Any]:
        first, last = str(first or "").strip(), str(last or "").strip()
        if not first and cidr:
            match = _RANGE_RE.match(str(cidr))
            if not match:
                raise ToolError("Give first and last addresses, or cidr='10.0.0.5-10.0.0.20'.")
            first, last = match.group(1), match.group(2)
        if not first or not last:
            raise ToolError("Give first='10.0.0.5' and last='10.0.0.20'.")
        try:
            a = ipaddress.ip_network(first, strict=False).network_address
            b = ipaddress.ip_network(last, strict=False).broadcast_address
        except ValueError as exc:
            raise ToolError(f"Not a valid address: {exc}.") from None
        if a.version != b.version:
            raise ToolError("first and last must both be IPv4 or both IPv6.")
        notes = []
        if a > b:
            a, b = b, a
            notes.append("first was after last; swapped them.")
        cidrs = [str(n) for n in ipaddress.summarize_address_range(a, b)]
        return {"first": str(a), "last": str(b), "cidrs": cidrs, "count": len(cidrs),
                "total_addresses": _num(int(b) - int(a) + 1), "single_block": len(cidrs) == 1, "notes": notes}


# --------------------------------------------------------------------------- #
# HTTP status and header reference
# --------------------------------------------------------------------------- #
_FAULT = {
    "info": "neither: informational interim response",
    "success": "neither: success",
    "redirect": "neither: redirection (follow Location)",
    "client": "client: the request must change before it can succeed",
    "closed": "client side: the client closed the connection before the answer (often because the server was slow)",
    "server": "server",
    "gateway": "server side: a proxy/gateway/CDN got no valid answer from the upstream (origin) server",
    "network": "network: access to the network itself is blocked (captive portal)",
}
# code: (name, meaning, typical causes, what to check, fault, retryable, reference)
_S = "RFC 9110 §15."
_STATUS: Dict[int, Tuple[str, str, str, str, str, str, str]] = {
    100: ("Continue", "Interim: headers received, send the body.", "Client sent 'Expect: 100-continue' before a "
          "large upload.", "Usually handled by the HTTP library; proxies without support can stall uploads.",
          "info", "n/a", _S + "2.1"),
    101: ("Switching Protocols", "Switching to the protocol in Upgrade (e.g. WebSocket).", "WebSocket handshake; "
          "h2c upgrade.", "Proxies must forward Upgrade and Connection headers.", "info", "n/a", _S + "2.2"),
    102: ("Processing", "WebDAV: still working (deprecated).", "Long WebDAV COPY/MOVE.", "Most clients ignore it.",
          "info", "n/a", "RFC 2518 §10.1 (deprecated)"),
    103: ("Early Hints", "Preliminary Link preload/preconnect headers before the final response.", "Server/CDN "
          "Early Hints.", "Browsers only use Link from 103.", "info", "n/a", "RFC 8297 §2"),
    104: ("Upload Resumption Supported", "Interim: server supports resumable uploads.", "IETF resumable upload "
          "servers.", "Temporary IANA registration; limited support.", "info", "n/a",
          "draft-ietf-httpbis-resumable-upload (temporary)"),
    200: ("OK", "Request succeeded.", "Normal success.", "Some APIs put errors in a 200 body (e.g. GraphQL "
          "'errors'); a cached copy shows Age/X-Cache.", "success", "n/a", _S + "3.1"),
    201: ("Created", "A resource was created; Location points to it.", "Successful POST/PUT create.",
          "Read Location or the body for the new ID.", "success", "n/a", _S + "3.2"),
    202: ("Accepted", "Accepted for asynchronous processing, not finished.", "Background jobs, batch imports.",
          "Poll the status URL; the job can still fail.", "success", "n/a", _S + "3.3"),
    203: ("Non-Authoritative Information", "Success, but a transforming proxy changed the payload.",
          "Rewriting proxy or filter.", "Compare with a direct request to the origin.", "success", "n/a", _S + "3.4"),
    204: ("No Content", "Success with no body.", "DELETE/PUT with nothing to return; CORS preflight answers.",
          "Do not parse a body; a 204 with a body is a server bug.", "success", "n/a", _S + "3.5"),
    205: ("Reset Content", "Success; reset the form/document view.", "Data-entry forms.", "Rare; no body.",
          "success", "n/a", _S + "3.6"),
    206: ("Partial Content", "Body holds only the requested byte range(s).", "Resumed downloads, media seeking.",
          "Content-Range says which bytes; Accept-Ranges advertises support.", "success", "n/a", _S + "3.7"),
    207: ("Multi-Status", "WebDAV: XML body with a status per resource.", "PROPFIND, batch WebDAV operations.",
          "Check each response in the body; some may be errors.", "success", "n/a", "RFC 4918 §11.1"),
    208: ("Already Reported", "WebDAV: binding members already listed in this 207.", "DAV bindings with Depth: "
          "infinity.", "Only inside 207 bodies.", "success", "n/a", "RFC 5842 §7.1"),
    226: ("IM Used", "Instance manipulations (delta encoding) applied.", "A-IM delta encoding (rare).",
          "Check the IM header.", "success", "n/a", "RFC 3229 §10.4.1"),
    300: ("Multiple Choices", "Several representations; choose one.", "Content negotiation (rare).",
          "See the body/Link headers for choices.", "redirect", "n/a", _S + "4.1"),
    301: ("Moved Permanently", "New permanent URL in Location; POST may become GET; cached by browsers.",
          "Domain/path moves, http->https, www or trailing-slash rules.", "Check Location and redirect loops; use "
          "308 to keep the method; test in a private window (cached).", "redirect", "n/a (follow Location)",
          _S + "4.2"),
    302: ("Found", "Temporarily at Location; browsers turn POST into GET.", "Login redirects, temporary moves.",
          "An API redirected to a login page usually lacks a session/token; use 303/307 to be explicit.",
          "redirect", "n/a (follow Location)", _S + "4.3"),
    303: ("See Other", "Fetch the result at Location with GET (Post/Redirect/Get).", "After form POSTs; async "
          "status resources.", "The follow-up is always GET.", "redirect", "n/a", _S + "4.4"),
    304: ("Not Modified", "Conditional GET: cached copy still valid; no body.", "Browser/CDN revalidation with "
          "If-None-Match/If-Modified-Since.", "For stale content check ETag/Last-Modified generation (ETags must "
          "match across servers).", "redirect", "n/a", _S + "4.5"),
    305: ("Use Proxy", "Deprecated: use the proxy in Location.", "Legacy servers.", "Clients ignore it.",
          "redirect", "no", _S + "4.6 (deprecated)"),
    306: ("(Unused)", "Reserved (formerly Switch Proxy).", "Should never be sent.", "Treat as 300.", "redirect",
          "no", _S + "4.7 (reserved)"),
    307: ("Temporary Redirect", "Temporarily at Location; keep method and body.", "Temporary API moves; browsers "
          "show '307 Internal Redirect' for local HSTS upgrades.", "A 307 to https:// with no server response is "
          "the browser's HSTS.", "redirect", "n/a (follow Location)", _S + "4.8"),
    308: ("Permanent Redirect", "Permanently at Location; keep method and body.", "Permanent moves of POST/PUT "
          "endpoints.", "Very old clients do not know 308.", "redirect", "n/a (follow Location)", _S + "4.9"),
    400: ("Bad Request", "Malformed or invalid request.", "Invalid JSON/schema, bad parameters or URL encoding; "
          "oversized/invalid cookies or headers; plain HTTP sent to an HTTPS port.", "Read the error body; check "
          "Content-Type matches the body; validate JSON; clear site cookies.", "client", "no: fix the request",
          _S + "5.1"),
    401: ("Unauthorized", "Not authenticated: credentials missing, wrong or expired (see WWW-Authenticate).",
          "Missing Authorization header or wrong scheme; expired/revoked token or key; JWT clock skew, audience or "
          "issuer; header dropped on a cross-host redirect.", "Read WWW-Authenticate (error=\"invalid_token\"); "
          "refresh the token and retry once.", "client", "after refreshing credentials", _S + "5.2"),
    402: ("Payment Required", "Reserved; used by some services for billing problems.", "Unpaid plan, exhausted "
          "credits, declined card (Stripe).", "Check account billing and the error body.", "client",
          "no: fix billing", _S + "5.3 (reserved)"),
    403: ("Forbidden", "Understood but refused; re-authenticating will not help.", "Missing permissions/scopes; "
          "IP allowlist, WAF or bot rule; CSRF failure; file permissions; S3 missing key without s3:ListBucket.",
          "Check roles/scopes and resource policies; look for a WAF block page or ray ID; check file permissions.",
          "client", "no: change permissions", _S + "5.4"),
    404: ("Not Found", "No resource at this URL (or its existence is hidden).", "Typo, wrong base URL or API "
          "version; deleted resource or wrong ID; trailing slash/case/rewrite rules (SPA routes).", "Compare the URL "
          "with the docs; check routes and SPA fallbacks; check the deploy contains it.", "client", "no",
          _S + "5.5"),
    405: ("Method Not Allowed", "URL exists but not for this method; Allow lists valid ones.", "POST to a static "
          "file; route lacks the method; OPTIONS preflight unhandled.", "Read Allow; check the router and CORS "
          "OPTIONS handling.", "client", "no: use an allowed method", _S + "5.6"),
    406: ("Not Acceptable", "Cannot satisfy Accept/Accept-Language/Accept-Encoding.", "Asking XML from a JSON API; "
          "some WAFs (ModSecurity) answer 406.", "Send Accept: */* or a supported type.", "client",
          "no: change Accept", _S + "5.7"),
    407: ("Proxy Authentication Required", "A proxy needs credentials (Proxy-Authenticate).", "Corporate proxy; "
          "wrong HTTP(S)_PROXY credentials.", "Check proxy URL/credentials and NO_PROXY.", "client",
          "after configuring the proxy", _S + "5.8"),
    408: ("Request Timeout", "Server closed the connection: the request did not arrive in time.", "Slow upload, "
          "idle keep-alive closed, preconnect never used.", "Check the client network; server read timeouts.",
          "client", "yes, on a new connection", _S + "5.9"),
    409: ("Conflict", "Conflicts with the resource's current state.", "Duplicate create; concurrent edit or version "
          "mismatch (Kubernetes resourceVersion); invalid state transition.", "Read the body; re-fetch, merge, "
          "retry.", "client", "after resolving the conflict", _S + "5.10"),
    410: ("Gone", "Removed on purpose, permanently.", "Deleted content, retired API versions.", "Remove links; "
          "search engines drop 410s fast.", "client", "no", _S + "5.11"),
    411: ("Length Required", "Content-Length is required.", "POST/PUT without length (chunked rejected).",
          "Send Content-Length (0 for empty bodies).", "client", "after adding Content-Length", _S + "5.12"),
    412: ("Precondition Failed", "If-Match/If-Unmodified-Since was false: it changed since you read it.",
          "Optimistic concurrency (ETag mismatch); If-None-Match: * on an existing resource.", "GET again for the "
          "current ETag, re-apply, retry.", "client", "after re-fetching", _S + "5.13"),
    413: ("Content Too Large", "Body larger than allowed (formerly Payload Too Large).", "nginx "
          "client_max_body_size (1 MB default); gateway/serverless limits (API Gateway 10 MB, Lambda 6 MB).",
          "Check limits on every hop; use chunked/multipart or pre-signed direct uploads.", "client",
          "no: send less", _S + "5.14"),
    414: ("URI Too Long", "URL longer than the server accepts.", "Huge query strings; redirect loops adding "
          "parameters.", "Move data to a POST body; look for loops.", "client", "no: shorten the URL", _S + "5.15"),
    415: ("Unsupported Media Type", "Body Content-Type/encoding not accepted.", "Form or text sent to a JSON API; "
          "missing Content-Type; unsupported gzip body.", "Set the Content-Type the API expects.", "client",
          "no: change Content-Type", _S + "5.16"),
    416: ("Range Not Satisfiable", "Range outside the resource.", "Resuming a changed/shrunk file; off-by-one "
          "ranges.", "Content-Range: bytes */size gives the size; restart or use If-Range.", "client",
          "after fixing the range", _S + "5.17"),
    417: ("Expectation Failed", "Cannot meet the Expect header (100-continue).", "curl/.NET add Expect to large "
          "POSTs.", "Send without Expect (curl -H 'Expect:').", "client", "after removing Expect", _S + "5.18"),
    418: ("(Unused) / I'm a teapot", "Reserved by RFC 9110 because RFC 2324 (April Fools' HTCPCP) defined "
          "'I'm a teapot'; some sites use it to refuse bots.", "Easter eggs; bot blocking.", "If unexpected, you "
          "were likely flagged as a bot: check rate and User-Agent.", "client", "no",
          _S + "5.19; RFC 2324 §2.3.2"),
    421: ("Misdirected Request", "This server cannot answer for the requested host.", "HTTP/2 connection reuse "
          "across hosts sharing a certificate/IP; SNI-Host mismatch.", "Check TLS certificates and virtual hosts.",
          "client", "yes, on a new connection", _S + "5.20"),
    422: ("Unprocessable Content", "Well-formed but semantically invalid (validation errors).", "Field validation "
          "(FastAPI/Pydantic, Rails, GitHub API); business rules.", "Read the field errors in the body.", "client",
          "no: fix the data", _S + "5.21"),
    423: ("Locked", "WebDAV: resource is locked.", "Another client holds a LOCK.", "Wait or send the lock token.",
          "client", "later", "RFC 4918 §11.3"),
    424: ("Failed Dependency", "WebDAV: a step it depended on failed.", "Earlier part of a batch failed.",
          "Find the original failure in the 207 body.", "client", "after fixing it", "RFC 4918 §11.4"),
    425: ("Too Early", "Will not process a possibly replayed TLS 1.3 early-data (0-RTT) request.", "Non-idempotent "
          "request sent as 0-RTT via CDN/proxy.", "Clients retry after the handshake; disable 0-RTT for writes.",
          "client", "yes, after the handshake", "RFC 8470 §5.2"),
    426: ("Upgrade Required", "Must switch protocol (named in Upgrade).", "TLS, HTTP/2 or newer WebSocket required.",
          "Read Upgrade; use HTTPS or the required version.", "client", "after upgrading", _S + "5.22"),
    428: ("Precondition Required", "Server requires a conditional request.", "APIs enforcing If-Match on writes.",
          "GET the ETag and send If-Match.", "client", "after adding If-Match", "RFC 6585 §3"),
    429: ("Too Many Requests", "Rate limited.", "API quota or per-IP/token limit; bursts and retry storms; shared "
          "CI/NAT IPs.", "Honour Retry-After; read RateLimit-*/X-RateLimit-*; exponential backoff with jitter; "
          "lower concurrency; authenticate for higher limits.", "client",
          "yes, after Retry-After or with backoff", "RFC 6585 §4"),
    431: ("Request Header Fields Too Large", "Headers too large.", "Too many/large cookies; huge JWTs or Referer; "
          "proxy header buffers (Node.js 16 KB).", "Clear cookies; shrink tokens; raise limits on each hop.",
          "client", "after shrinking headers", "RFC 6585 §5"),
    451: ("Unavailable For Legal Reasons", "Blocked by a legal demand.", "Court orders, censorship, sanctions "
          "geo-blocks.", "Link rel=\"blocked-by\" may name the blocker.", "client", "no", "RFC 7725 §3"),
    500: ("Internal Server Error", "Generic server failure.", "Unhandled exception; misconfiguration (missing env "
          "var, bad .htaccess, DB connection).", "Server logs and stack trace (use the request ID); recent deploys "
          "and config changes.", "server", "maybe: a few backoff retries for idempotent requests; a persistent "
          "500 for the same input is a bug", _S + "6.1"),
    501: ("Not Implemented", "Functionality (usually the method) not supported.", "Unknown method; unimplemented "
          "feature.", "Use a supported method.", "server", "no", _S + "6.2"),
    502: ("Bad Gateway", "A proxy/load balancer got an invalid or no response from upstream.", "Upstream crashed "
          "or restarted (OOM, deploy); wrong upstream host/port; HTTP vs HTTPS mismatch; oversized upstream "
          "headers; app keep-alive shorter than the LB idle timeout.", "Proxy error log ('upstream prematurely "
          "closed connection', 'connection refused'); upstream health and memory; keep-alive timeouts.",
          "gateway", "yes, with backoff (idempotent requests)", _S + "6.3"),
    503: ("Service Unavailable", "Temporarily overloaded or in maintenance.", "Overload or maintenance; no healthy "
          "LB targets or ready Kubernetes endpoints; scaling/cold starts; circuit breaker; some APIs rate limit "
          "with 503.", "Honour Retry-After; check health checks, readiness probes and instance counts.", "server",
          "yes, after Retry-After or with backoff", _S + "6.4"),
    504: ("Gateway Timeout", "Upstream did not answer the proxy in time.", "Slow queries/deadlocks/external calls; "
          "proxy timeout shorter than the work (nginx 60 s, ALB 60 s, API Gateway 29 s); firewall dropping "
          "packets.", "Upstream latency and slow-query logs; timeouts on every hop; move long work to a job (202).",
          "gateway", "yes for idempotent requests (a write may already have run)", _S + "6.5"),
    505: ("HTTP Version Not Supported", "HTTP version not supported.", "Malformed request line; HTTP/2 prior "
          "knowledge to an HTTP/1.1 server.", "Check client protocol settings.", "server", "after changing version",
          _S + "6.6"),
    506: ("Variant Also Negotiates", "Content negotiation misconfigured into a loop.", "Apache mod_negotiation.",
          "Fix negotiation config.", "server", "no", "RFC 2295 §8.1"),
    507: ("Insufficient Storage", "WebDAV: cannot store the representation.", "Disk full or quota exceeded.",
          "Free space or raise the quota.", "server", "after freeing space", "RFC 4918 §11.5"),
    508: ("Loop Detected", "WebDAV: infinite loop with Depth: infinity.", "Cyclic bindings; shared hosting "
          "(cPanel/CloudLinux) uses it for 'Resource Limit Reached'.", "Check bindings or hosting resource limits.",
          "server", "no (hosting limits: later)", "RFC 5842 §7.2"),
    510: ("Not Extended", "Further extensions required (obsoleted).", "Historic HTTP Extension Framework.",
          "Rare; IANA marks it obsoleted.", "server", "no", "RFC 2774 §7 (obsoleted)"),
    511: ("Network Authentication Required", "Must log in to the network (captive portal).", "Hotel/airport Wi-Fi "
          "portals.", "Log in via a browser; API clients get the portal page instead.", "network",
          "after logging in", "RFC 6585 §6"),
}
# Non-standard: code -> (name, meaning, causes, check, fault, retryable, source)
_VENDOR: Dict[int, Tuple[str, str, str, str, str, str, str]] = {
    419: ("Page Expired", "CSRF token missing or expired.", "Session timed out; missing @csrf or X-CSRF-TOKEN.",
          "Reload for a fresh token; check session cookie settings.", "client", "after refreshing", "Laravel"),
    420: ("Enhance Your Calm / Method Failure", "Twitter API v1 rate limiting (now 429); old Spring 'Method "
          "Failure'.", "Too many requests to legacy APIs.", "Treat like 429.", "client", "yes, after backing off",
          "Twitter API v1 / Spring"),
    440: ("Login Time-out", "Session expired; log in again.", "IIS/Outlook Web Access session timeout.",
          "Log in again.", "client", "after logging in", "Microsoft IIS"),
    444: ("No Response", "Connection closed without any response (only in logs).", "nginx 'return 444' for bots or "
          "unknown Host headers.", "Clients see 'Empty reply from server'; check nginx rules for the Host sent.",
          "client", "no", "nginx"),
    449: ("Retry With", "Retry after performing the indicated action.", "Exchange ActiveSync and other Microsoft "
          "services.", "Read the response for the required action.", "client", "after that action",
          "Microsoft IIS"),
    460: ("Client Closed Connection", "Client closed before the load balancer idle timeout.", "Client timeout "
          "shorter than backend time.", "Like nginx 499: compare timeouts with backend latency.", "closed", "maybe",
          "AWS ELB"),
    463: ("Too Many Forwarded Addresses", "X-Forwarded-For had more than 30 addresses.", "Proxy loops.",
          "Look for a forwarding loop.", "client", "no", "AWS ELB"),
    494: ("Request Header Too Large", "Headers exceed large_client_header_buffers.", "Big cookies or tokens.",
          "Shrink cookies or raise the buffer.", "client", "after shrinking headers", "nginx"),
    495: ("SSL Certificate Error", "Client certificate failed verification (mTLS).", "Expired/untrusted client "
          "certificate.", "Check the client chain against ssl_client_certificate.", "client", "after fixing it",
          "nginx"),
    496: ("SSL Certificate Required", "Client certificate required but not sent.", "mTLS client not configured.",
          "Configure the client certificate.", "client", "after adding it", "nginx"),
    497: ("HTTP Request Sent to HTTPS Port", "Plain HTTP on a TLS port.", "http:// URL for an HTTPS port.",
          "Use https:// or redirect with error_page 497.", "client", "after switching to https", "nginx"),
    499: ("Client Closed Request", "Client closed the connection before the response (only in logs).",
          "Client/LB timeout shorter than processing; user cancelled.", "Usually a slow backend: compare timeouts "
          "and latency.", "closed", "maybe: depends on why the client gave up", "nginx"),
    509: ("Bandwidth Limit Exceeded", "Hosting bandwidth quota exceeded.", "Traffic spikes, hotlinking.",
          "Check the hosting panel; wait for the reset or upgrade.", "server", "later", "Apache / cPanel"),
    520: ("Web Server Returned an Unknown Error", "Origin sent an empty, unknown or unexpected response.",
          "Origin crash/connection reset; oversized or malformed headers.", "Origin logs; compare a direct request "
          "to the origin.", "gateway", "maybe: once", "Cloudflare"),
    521: ("Web Server Is Down", "Origin refused the connection.", "Origin stopped; firewall blocks Cloudflare IPs.",
          "Check the origin listens; allow Cloudflare IP ranges.", "gateway", "after the origin is back",
          "Cloudflare"),
    522: ("Connection Timed Out", "TCP connection to the origin timed out.", "Overloaded origin; firewall dropping "
          "packets; wrong DNS IP.", "Origin load, firewall, DNS records.", "gateway", "yes, with backoff",
          "Cloudflare"),
    523: ("Origin Is Unreachable", "Cloudflare cannot reach the origin.", "Wrong origin IP, routing problems.",
          "Verify DNS records and origin reachability.", "gateway", "after fixing DNS/routing", "Cloudflare"),
    524: ("A Timeout Occurred", "Origin connected but sent no response within 100 s.", "Long reports/exports, slow "
          "queries.", "Make it asynchronous (202 + polling) or faster.", "gateway", "maybe: idempotent only",
          "Cloudflare"),
    525: ("SSL Handshake Failed", "TLS handshake with the origin failed.", "No origin certificate or port 443; "
          "cipher/TLS/SNI mismatch.", "openssl s_client -servername against the origin.", "gateway",
          "after fixing origin TLS", "Cloudflare"),
    526: ("Invalid SSL Certificate", "Full (strict) mode and the origin certificate is invalid.", "Expired, "
          "self-signed or mismatched origin certificate.", "Install a valid or Cloudflare Origin CA certificate.",
          "gateway", "after fixing the certificate", "Cloudflare"),
    527: ("Railgun Error", "Railgun connection to the origin failed (Railgun is retired).", "Legacy Railgun "
          "setups.", "Remove Railgun.", "gateway", "no", "Cloudflare"),
    530: ("Origin DNS Error (1xxx)", "Sent with a Cloudflare 1xxx error (e.g. 1016, 1033).", "Origin hostname does "
          "not resolve; tunnel down.", "Look up the 1xxx number in Cloudflare's docs.", "gateway",
          "after fixing the cause", "Cloudflare"),
    598: ("Network Read Timeout Error", "Read timeout behind a proxy (informal).", "Slow upstream.",
          "Upstream latency and proxy read timeouts.", "gateway", "yes, with backoff", "informal (proxies)"),
    599: ("Network Connect Timeout Error", "Connect timeout behind a proxy (informal).", "Unreachable upstream.",
          "Upstream reachability and connect timeouts.", "gateway", "yes, with backoff", "informal (proxies)"),
}
_CLASSES = {1: "1xx Informational (RFC 9110 §15.2)", 2: "2xx Successful (RFC 9110 §15.3)",
            3: "3xx Redirection (RFC 9110 §15.4)", 4: "4xx Client Error (RFC 9110 §15.5)",
            5: "5xx Server Error (RFC 9110 §15.6)"}
_SEE_ALSO = {301: [308], 302: [303, 307], 307: [308], 308: [301], 401: [403], 403: [401, 404], 404: [410],
             400: [422], 409: [412], 412: [428], 429: [503], 499: [504], 502: [503, 504, 520], 503: [429],
             504: [502, 524], 524: [504], 413: [431], 431: [413]}

# name: (direction, category, purpose, note)
_HEADERS: Dict[str, Tuple[str, str, str, str]] = {
    "Accept": ("request", "negotiation", "Media types the client accepts, with q-values.", ""),
    "Accept-Encoding": ("request", "negotiation", "Compressions accepted (gzip, br, zstd).",
                        "Compressed responses need Vary: Accept-Encoding."),
    "Accept-Language": ("request", "negotiation", "Preferred languages.", ""),
    "Authorization": ("request", "auth", "Credentials for the server (Basic, Bearer, SigV4...).",
                      "Secret: never log it; Basic is only base64; dropped on cross-origin redirects."),
    "Cookie": ("request", "cookies", "Cookies stored for the site.", "Often holds session IDs; large cookies "
               "cause 400/431."),
    "Host": ("request", "routing", "Target host[:port]; selects the virtual host (':authority' in HTTP/2/3).",
             "Do not build absolute URLs from it unvalidated (host header injection)."),
    "Origin": ("request", "cors", "Origin of the page making the request (CORS, POST).",
               "'null' comes from sandboxed iframes, file: pages and some redirects."),
    "Referer": ("request", "privacy", "URL of the referring page.", "Leaks URL tokens; control with Referrer-Policy."),
    "User-Agent": ("request", "client info", "Client software.", "Spoofable; not a security control."),
    "If-None-Match": ("request", "conditional", "Conditional GET on ETag; 304 if unchanged.", "'*' on PUT = create "
                      "only if absent."),
    "If-Match": ("request", "conditional", "Write only if the ETag still matches (optimistic locking); else 412.", ""),
    "If-Modified-Since": ("request", "conditional", "Conditional GET by date; 304 if unchanged.", ""),
    "If-Unmodified-Since": ("request", "conditional", "Write only if unmodified since the date; else 412.", ""),
    "If-Range": ("request", "range", "Apply Range only if the validator still matches.", ""),
    "Range": ("request", "range", "Request part of a resource (bytes=0-1023); 206 or 416.", ""),
    "Expect": ("request", "connection", "'100-continue' before sending a body.", "Some servers answer 417."),
    "Forwarded": ("request", "proxy", "Standard client address/proto/host as seen by proxies (RFC 7239).",
                  "Client-controlled unless your proxy overwrites it."),
    "X-Forwarded-For": ("request", "proxy", "Client and proxy IP chain.", "Spoofable: trust only entries your own "
                        "proxies appended (count from the right)."),
    "X-Forwarded-Proto": ("request", "proxy", "Original scheme before a TLS-terminating proxy.",
                          "Apps need it to avoid https redirect loops."),
    "X-Forwarded-Host": ("request", "proxy", "Original Host before the proxy.", "Same injection risk as Host."),
    "X-Real-IP": ("request", "proxy", "Client IP set by nginx.", "Trust only if your proxy sets it."),
    "Proxy-Authorization": ("request", "auth", "Credentials for a proxy (answer to 407).", "Secret."),
    "Access-Control-Request-Method": ("request", "cors", "Preflight: method of the real request.", ""),
    "Access-Control-Request-Headers": ("request", "cors", "Preflight: headers of the real request.", ""),
    "Sec-Fetch-Site": ("request", "fetch metadata", "same-origin, same-site, cross-site or none (set by browser).",
                       "Lets servers reject cross-site requests (CSRF, XS-Leaks)."),
    "Sec-Fetch-Mode": ("request", "fetch metadata", "navigate, cors, no-cors, same-origin, websocket.", ""),
    "Sec-Fetch-Dest": ("request", "fetch metadata", "What the response is for: document, script, image, empty...",
                       ""),
    "Upgrade-Insecure-Requests": ("request", "security", "Browser prefers HTTPS.", ""),
    "Prefer": ("request", "negotiation", "Optional behaviours: return=minimal, respond-async (RFC 7240).", ""),
    "Idempotency-Key": ("request", "reliability", "Lets the server de-duplicate retried POSTs.",
                        "Use a new random key per operation."),
    "X-Request-ID": ("both", "observability", "Correlation ID across logs and services.", "Quote it in bug reports."),
    "traceparent": ("request", "observability", "W3C Trace Context IDs for distributed tracing.", ""),
    "X-CSRF-Token": ("request", "security", "Anti-CSRF token sent by scripts (also X-XSRF-TOKEN).",
                     "Missing token: Laravel 419, Django 403."),
    "X-API-Key": ("request", "auth", "API key in a custom header.", "Secret: keep out of logs and client code."),
    "Cache-Control": ("both", "caching", "Caching directives (max-age, no-store, private, immutable...).",
                      "'no-cache' = revalidate, not 'do not store'; use 'no-store' for sensitive data."),
    "Pragma": ("both", "caching", "HTTP/1.0 'no-cache'.", "Deprecated; Cache-Control overrides it."),
    "Expires": ("response", "caching", "Date after which the response is stale.", "Ignored when max-age is set."),
    "Age": ("response", "caching", "Seconds spent in a shared cache.", "Non-zero means a cache served it."),
    "ETag": ("response", "conditional", "Version tag for revalidation and If-Match.", "W/ = weak validator."),
    "Last-Modified": ("response", "conditional", "When the resource last changed.", ""),
    "Vary": ("response", "caching", "Request headers that select the cached variant.",
             "'*' disables caching; reflected CORS origins need 'Vary: Origin'."),
    "Cache-Status": ("response", "caching", "How caches handled the response (RFC 9211).", ""),
    "CDN-Cache-Control": ("response", "caching", "Cache-Control for CDNs only (RFC 9213).", ""),
    "X-Cache": ("response", "caching", "CDN/proxy HIT or MISS (CloudFront, Varnish, Fastly).", ""),
    "CF-Cache-Status": ("response", "caching", "Cloudflare cache result (HIT, MISS, DYNAMIC, BYPASS...).",
                        "DYNAMIC = not cacheable by Cloudflare's rules."),
    "Content-Type": ("both", "content", "Media type of the body.", "Wrong types cause 415 or MIME sniffing."),
    "Content-Length": ("both", "content", "Body size in bytes.", "Conflicting lengths or Length + "
                       "Transfer-Encoding enable request smuggling."),
    "Content-Encoding": ("both", "content", "Compression of the body (gzip, br, zstd).", ""),
    "Transfer-Encoding": ("both", "connection", "HTTP/1.1 'chunked' transfer.", "Not allowed in HTTP/2/3."),
    "Content-Disposition": ("response", "content", "Inline display or attachment download with filename.",
                            "Sanitize filenames; use filename* for non-ASCII."),
    "Content-Range": ("response", "range", "Which bytes a 206 holds, or the size on 416.", ""),
    "Accept-Ranges": ("response", "range", "Whether range requests are supported.", ""),
    "Date": ("both", "misc", "When the message was generated.", "Reveals clock skew breaking JWT/signature checks."),
    "Connection": ("both", "connection", "Hop-by-hop options (keep-alive, close).", "Forbidden in HTTP/2/3."),
    "Keep-Alive": ("both", "connection", "Persistent connection hints (timeout, max).",
                   "App keep-alive should exceed the LB idle timeout to avoid 502s."),
    "Upgrade": ("both", "connection", "Switch protocols, e.g. websocket (101).", "Proxies must forward it."),
    "Via": ("both", "proxy", "Proxies the message passed through.", "Reveals infrastructure."),
    "Location": ("response", "redirect", "Redirect target or created resource URL.",
                 "Built from user input without checks = open redirect."),
    "Retry-After": ("response", "rate limiting", "Seconds or date to wait before retrying (429, 503).", ""),
    "RateLimit": ("response", "rate limiting", "IETF draft rate limit state (also RateLimit-Limit/-Remaining/-Reset).",
                  ""),
    "X-RateLimit-Remaining": ("response", "rate limiting", "Requests left in the window (GitHub, many APIs).",
                              "Pair with X-RateLimit-Reset (often a Unix time)."),
    "Server": ("response", "misc", "Server software.", "Omit version numbers."),
    "X-Powered-By": ("response", "misc", "Framework behind the app.", "Remove it (fingerprinting)."),
    "Set-Cookie": ("response", "cookies", "Stores a cookie (Max-Age, Domain, Path, Secure, HttpOnly, SameSite).",
                   "Session cookies: Secure; HttpOnly; SameSite=Lax/Strict."),
    "WWW-Authenticate": ("response", "auth", "Auth scheme to use (with 401).", "Bearer error= says why."),
    "Proxy-Authenticate": ("response", "auth", "Auth scheme a proxy needs (with 407).", ""),
    "Allow": ("response", "misc", "Methods the resource supports (with 405).", ""),
    "Link": ("response", "misc", "Typed links: pagination (rel=next), preload, canonical.", ""),
    "Alt-Svc": ("response", "connection", "Advertises alternative protocols such as HTTP/3.", ""),
    "Access-Control-Allow-Origin": ("response", "cors", "Origin allowed to read the response, or '*'.",
                                    "'*' cannot be used with credentials; reflected origins need Vary: Origin."),
    "Access-Control-Allow-Credentials": ("response", "cors", "Allow credentialed cross-origin reads.",
                                         "Only 'true' is valid."),
    "Access-Control-Allow-Methods": ("response", "cors", "Methods allowed (preflight).", ""),
    "Access-Control-Allow-Headers": ("response", "cors", "Request headers allowed (preflight).",
                                     "'*' never covers Authorization."),
    "Access-Control-Expose-Headers": ("response", "cors", "Response headers scripts may read.", ""),
    "Access-Control-Max-Age": ("response", "cors", "Seconds to cache a preflight.", "Chromium caps at 2 h."),
    "Strict-Transport-Security": ("response", "security", "HSTS: HTTPS only for max-age seconds.",
                                  "Preload needs max-age>=31536000; includeSubDomains; preload."),
    "Content-Security-Policy": ("response", "security", "Allowlists script/style/frame sources; main XSS defence.",
                                "Avoid 'unsafe-inline'/'unsafe-eval'; prefer nonces with 'strict-dynamic'."),
    "Content-Security-Policy-Report-Only": ("response", "security", "CSP that only reports violations.",
                                            "Protects nothing; for testing."),
    "X-Content-Type-Options": ("response", "security", "'nosniff' stops MIME sniffing.", "Only value: nosniff."),
    "X-Frame-Options": ("response", "security", "Clickjacking defence: DENY or SAMEORIGIN.",
                        "Superseded by CSP frame-ancestors; ALLOW-FROM is ignored."),
    "Referrer-Policy": ("response", "security", "How much URL goes into Referer.",
                        "'strict-origin-when-cross-origin' is a good default."),
    "Permissions-Policy": ("response", "security", "Enable/disable browser features (camera, geolocation...).",
                           "Replaces Feature-Policy."),
    "Cross-Origin-Opener-Policy": ("response", "security", "Isolates from cross-origin openers/popups.", ""),
    "Cross-Origin-Embedder-Policy": ("response", "security", "Embedded resources must opt in (require-corp).", ""),
    "Cross-Origin-Resource-Policy": ("response", "security", "Who may embed this resource.", ""),
    "X-XSS-Protection": ("response", "security", "Legacy XSS auditor switch.", "Deprecated; use '0' and CSP."),
    "Clear-Site-Data": ("response", "security", "Clear cookies/storage/cache (e.g. on logout).", ""),
    "Server-Timing": ("response", "observability", "Server timing metrics for devtools.", "May reveal internals."),
    "Reporting-Endpoints": ("response", "observability", "Where browsers send CSP/COOP reports.",
                            "Replaces Report-To."),
    "Public-Key-Pins": ("response", "security", "HPKP key pinning.", "Obsolete; remove it."),
    "Expect-CT": ("response", "security", "Certificate Transparency enforcement.", "Deprecated; remove it."),
    "CF-Ray": ("response", "observability", "Cloudflare request ID and data center.", "Quote it to support."),
}
_HEADER_ALIASES = {"ratelimit-limit": "RateLimit", "ratelimit-remaining": "RateLimit", "ratelimit-reset": "RateLimit",
                   "x-ratelimit-limit": "X-RateLimit-Remaining", "x-ratelimit-reset": "X-RateLimit-Remaining",
                   "x-xsrf-token": "X-CSRF-Token", "x-csrftoken": "X-CSRF-Token", "report-to": "Reporting-Endpoints",
                   "x-correlation-id": "X-Request-ID", "tracestate": "traceparent", ":authority": "Host",
                   "feature-policy": "Permissions-Policy", "referrer": "Referer"}
_HEADER_INDEX = {name.lower(): name for name in _HEADERS}
_SENSITIVE = {"authorization", "proxy-authorization", "x-api-key", "api-key", "x-auth-token", "x-csrf-token",
              "x-xsrf-token", "x-amz-security-token"}


def _status_entry(code: int, full: bool = True) -> Dict[str, Any]:
    if code in _STATUS:
        name, meaning, causes, check, fault, retry, ref = _STATUS[code]
        registry = "IANA"
    else:
        name, meaning, causes, check, fault, retry, source = _VENDOR[code]
        ref, registry = f"{source} (non-standard)", f"non-standard ({source})"
    if not full:
        return {"code": code, "name": name, "meaning": meaning}
    out = {"code": code, "name": name, "class": _CLASSES[code // 100], "registry": registry, "meaning": meaning,
           "typical_causes": causes, "fault": _FAULT[fault], "retryable": retry, "what_to_check": check,
           "reference": ref}
    if code in _SEE_ALSO:
        out["see_also"] = [f"{c} {(_STATUS.get(c) or _VENDOR[c])[0]}" for c in _SEE_ALSO[code]]
    return out


def _header_entry(name: str) -> Dict[str, Any]:
    direction, category, purpose, note = _HEADERS[name]
    out = {"name": name, "direction": direction, "category": category, "purpose": purpose}
    if note:
        out["notes"] = note
    return out


def _find_header(name: str) -> Optional[str]:
    key = name.strip().rstrip(":").strip().lower()
    return _HEADER_INDEX.get(key) or _HEADER_ALIASES.get(key)


def _analyze_header(lname: str, value: str, present: Dict[str, List[str]]) -> List[Tuple[str, str]]:
    """[(level, note)] for one header value; level is 'warning' or 'info'."""
    notes: List[Tuple[str, str]] = []
    v = value.strip()
    lv = v.lower()
    if lname == "cache-control":
        directives = {d.strip().split("=")[0] for d in lv.split(",")}
        age = re.search(r"(?:^|,)\s*max-age=(\d+)", lv)
        if age:
            notes.append(("info", f"Fresh for {int(age.group(1))} s."))
        if "no-cache" in directives and "no-store" not in directives:
            notes.append(("info", "'no-cache' still stores but revalidates each time; 'no-store' forbids storing."))
        if "public" in directives and "set-cookie" in present:
            notes.append(("warning", "'public' together with Set-Cookie: a shared cache may serve one user's cookie "
                                     "to others."))
    elif lname == "strict-transport-security":
        age = re.search(r"max-age\s*=\s*\"?(\d+)", lv)
        if not age:
            notes.append(("warning", "No max-age: the header is invalid."))
        elif int(age.group(1)) == 0:
            notes.append(("warning", "max-age=0 turns HSTS off."))
        elif int(age.group(1)) < 15552000:
            notes.append(("warning", f"max-age={age.group(1)} is short; use at least 31536000 (1 year)."))
        if "preload" in lv and not (age and int(age.group(1)) >= 31536000 and "includesubdomains" in lv):
            notes.append(("warning", "preload needs max-age>=31536000 and includeSubDomains."))
    elif lname == "set-cookie":
        attrs = {a.strip().split("=")[0].lower(): a.strip() for a in v.split(";")[1:] if a.strip()}
        cname = v.split("=", 1)[0].strip()
        missing = [a for a in ("secure", "httponly", "samesite") if a not in attrs]
        if missing:
            notes.append(("warning", f"Cookie {cname!r} lacks {', '.join(missing)} (fine only for non-sensitive "
                                     "cookies; HttpOnly keeps it from JavaScript, Secure from plain HTTP)."))
        if attrs.get("samesite", "").lower().endswith("none") and "secure" not in attrs:
            notes.append(("warning", "SameSite=None without Secure is rejected by browsers."))
        if cname.startswith("__Host-") and ("domain" in attrs or "secure" not in attrs):
            notes.append(("warning", "__Host- cookies need Secure, Path=/ and no Domain."))
        if "domain" in attrs:
            notes.append(("info", f"{attrs['domain']}: shared with subdomains."))
    elif lname == "access-control-allow-origin":
        creds = any(x.strip().lower() == "true" for x in present.get("access-control-allow-credentials", []))
        if v == "*" and creds:
            notes.append(("warning", "'*' with Allow-Credentials: true is rejected by browsers."))
        elif lv == "null":
            notes.append(("warning", "Allowing origin 'null' lets sandboxed iframes and file: pages read it."))
        elif "," in v or " " in v:
            notes.append(("warning", "Only one origin is allowed; echo the matching origin and add Vary: Origin."))
        elif v != "*" and not any("origin" in x.lower() for x in present.get("vary", [])):
            notes.append(("info", "Specific origin without 'Vary: Origin': caches may serve it to other origins."))
    elif lname == "content-security-policy":
        directives = {d.strip().split(" ")[0].lower(): d for d in lv.split(";") if d.strip()}
        scripts = directives.get("script-src") or directives.get("default-src") or ""
        for token in ("'unsafe-inline'", "'unsafe-eval'"):
            if token in scripts and not (token == "'unsafe-inline'" and ("nonce-" in scripts or
                                                                         "'strict-dynamic'" in scripts)):
                notes.append(("warning", f"{token} in script sources weakens XSS protection."))
        if re.search(r"(?:^|\s)(\*|https?:|data:)(?:\s|$)", scripts):
            notes.append(("warning", "Wildcard or scheme-only script sources (*, https:, data:) allow most scripts."))
        if "object-src" not in directives and "'none'" not in directives.get("default-src", ""):
            notes.append(("info", "Consider object-src 'none' and base-uri 'self'."))
        if "frame-ancestors" not in directives:
            notes.append(("info", "No frame-ancestors (clickjacking protection relies on X-Frame-Options)."))
    elif lname == "x-frame-options" and lv.startswith("allow-from"):
        notes.append(("warning", "ALLOW-FROM is ignored by modern browsers; use CSP frame-ancestors."))
    elif lname == "x-content-type-options" and lv != "nosniff":
        notes.append(("warning", "The only valid value is 'nosniff'."))
    elif lname == "x-xss-protection" and lv != "0":
        notes.append(("info", "Deprecated; '0' is recommended (rely on CSP)."))
    elif lname == "referrer-policy" and lv in ("unsafe-url", "no-referrer-when-downgrade"):
        notes.append(("warning", f"'{lv}' sends full URLs (with query tokens) to other sites."))
    elif lname in ("server", "x-powered-by", "x-aspnet-version", "x-aspnetmvc-version") and re.search(r"\d", v):
        notes.append(("warning", "Discloses a software version (easy CVE matching); remove the version."))
    elif lname == "content-length" and "transfer-encoding" in present:
        notes.append(("warning", "Content-Length together with Transfer-Encoding: request smuggling risk."))
    elif lname == "retry-after":
        notes.append(("info", f"Wait {v} s before retrying." if v.isdigit() else f"Retry after {v}."))
    elif lname == "www-authenticate":
        if lv.startswith("basic"):
            notes.append(("info", "Basic auth: credentials are only base64-encoded; HTTPS only."))
        err = re.search(r'error="?([\w-]+)', lv)
        if err:
            notes.append(("info", f"Bearer error {err.group(1)} (RFC 6750): invalid_token = expired/bad token, "
                                  "insufficient_scope = missing scope."))
    elif lname == "vary" and "*" in v:
        notes.append(("warning", "'Vary: *' makes the response uncacheable."))
    elif lname in ("x-ratelimit-remaining", "ratelimit-remaining") and v.strip() == "0":
        notes.append(("warning", "Rate limit exhausted; wait for the reset."))
    elif lname in ("public-key-pins", "expect-ct", "feature-policy"):
        notes.append(("info", "Deprecated header; remove or replace it."))
    elif lname in ("authorization", "proxy-authorization"):
        scheme = v.split(" ", 1)[0]
        notes.append(("info", f"{scheme} credentials (masked)."))
        if scheme.lower() == "bearer" and v.count(".") == 2:
            notes.append(("info", "Looks like a JWT: decode its payload to check exp/aud/iss."))
    return notes


def _mask_value(lname: str, value: str) -> str:
    if lname in _SENSITIVE:
        scheme = value.split(" ", 1)
        return f"{scheme[0]} ***" if len(scheme) == 2 else "***"
    if lname == "cookie":
        return "; ".join(f"{c.split('=', 1)[0].strip()}=***" for c in value.split(";") if c.strip())
    if lname == "set-cookie":
        head, _, rest = value.partition(";")
        return f"{head.split('=', 1)[0].strip()}=***" + (f";{rest}" if rest else "")
    return clip(value, 120)


class HTTP_Status_Reference_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="HTTP_Status_Reference_Tool",
            tool_description="Offline HTTP reference: every IANA status code plus common vendor codes (nginx 444/"
                             "499, Laravel 419, IIS, AWS ELB, Cloudflare 520-530, 598/599) with meaning, typical "
                             "causes, client vs server fault, retryability, what to check and the RFC section; about "
                             "90 common headers (CORS, caching, auth, cookies, security); and an explainer/auditor "
                             "for a pasted header block (curl -i/-v, devtools). Does not fetch anything: to see a "
                             "live site's headers, fetch them with a web tool first and paste them here.",
            tool_version="1.0.0",
            input_types={
                "code": "str - A status code ('404'), several ('502, 504') or a class ('5xx').",
                "query": "str - Keywords to search codes and headers, e.g. 'rate limit', 'cloudflare timeout'.",
                "header": "str - A header name ('Retry-After') or a category ('cors', 'caching', 'security').",
                "raw_headers": "str - A pasted header block (optionally with the status or request line) to explain "
                               "and audit; secrets and cookie values are masked in the output.",
                "limit": "int - Maximum search matches (default 8, at most 20).",
            },
            output_type="dict - {'status': {...}} / {'statuses': [...]} for codes, {'header': {...}} for headers, "
                        "{'matches': {...}} for queries, {'headers': [...], 'warnings': [...], "
                        "'missing_security_headers': [...]} for raw_headers; {'error': ...} on bad input.",
            demo_commands=[
                {"command": 'execution = tool.execute(code="502")', "description": "Explain 502 Bad Gateway."},
                {"command": 'execution = tool.execute(code="4xx")', "description": "List the 4xx codes."},
                {"command": 'execution = tool.execute(query="cloudflare timeout")',
                 "description": "Find codes and headers about Cloudflare timeouts."},
                {"command": 'execution = tool.execute(header="Strict-Transport-Security")',
                 "description": "What HSTS does and how to set it."},
                {"command": 'execution = tool.execute(raw_headers="HTTP/2 200\\ncontent-type: text/html\\n'
                            'access-control-allow-origin: *\\nset-cookie: sid=abc; Path=/")',
                 "description": "Explain and audit a response's headers."},
            ],
            user_metadata={
                "limitation": "Static reference text; vendor-specific codes vary by product and version, and the "
                              "audit only sees the headers pasted, not the page or its TLS setup.",
                "best_practice": "Pass the exact code from logs; for a live site, fetch headers with a web/HTTP tool "
                                 "and paste them into raw_headers.",
            },
        )

    def execute(self, code: Any = "", query: str = "", header: str = "", raw_headers: str = "",
                limit: Any = 8) -> Dict[str, Any]:
        try:
            cap = max(1, min(_as_int(limit, "limit") or 8, 20))
        except ToolError as exc:
            return error_result(str(exc))
        code_s, query, header, raw = str(code or "").strip(), str(query or "").strip(), str(header or "").strip(), \
            str(raw_headers or "")
        if query and "\n" in query and ":" in query and not raw:
            raw, query = query, ""
        if code_s and not re.search(r"\d|[1-5]xx", code_s, re.I):
            query, code_s = (query + " " + code_s).strip(), ""
        if query and re.fullmatch(r"\s*[1-5](\d\d|xx)\s*", query, re.I) and not code_s:
            code_s, query = query, ""
        if not (code_s or query or header or raw.strip()):
            return error_result("Give code='404', query='rate limit', header='Cache-Control' or raw_headers='...'.")
        out: Dict[str, Any] = {}
        try:
            if code_s:
                out.update(self._codes(code_s))
            if header:
                out.update(self._header(header))
            if query:
                out["matches"] = self._search(query, cap)
            if raw.strip():
                out.update(self._raw(raw))
        except ToolError as exc:
            return error_result(str(exc))
        out["source"] = "Embedded reference (RFC 9110, IANA HTTP status code registry, vendor docs)"
        return _fit(out)

    @staticmethod
    def _codes(text: str) -> Dict[str, Any]:
        tokens = re.findall(r"\b([1-5])(\d\d|xx)\b", text, re.I)
        if not tokens:
            raise ToolError(f"{text!r} is not a status code between 100 and 599 (or a class like '4xx').")
        results: List[Dict[str, Any]] = []
        for first, rest in tokens[:10]:
            if rest.lower() == "xx":
                cls = int(first)
                codes = sorted(c for c in list(_STATUS) + list(_VENDOR) if c // 100 == cls)
                return {"class": _CLASSES[cls], "codes": [
                    {**_status_entry(c, full=False), **({} if c in _STATUS else {"non_standard": True})}
                    for c in codes]}
            num = int(first + rest)
            if num in _STATUS or num in _VENDOR:
                results.append(_status_entry(num))
            else:
                results.append({"code": num, "name": "(unregistered)", "class": _CLASSES[num // 100],
                                "meaning": f"Not a registered or common code. Clients treat an unknown code as "
                                           f"{num // 100}00 of its class (RFC 9110 §15).", "registry": "none"})
        return {"status": results[0]} if len(results) == 1 else {"statuses": results}

    @staticmethod
    def _header(text: str) -> Dict[str, Any]:
        found = _find_header(text)
        if found:
            entry = _header_entry(found)
            entry["same_category"] = [n for n, h in _HEADERS.items() if h[1] == entry["category"] and n != found][:12]
            return {"header": entry}
        category = text.strip().lower()
        members = [n for n, h in _HEADERS.items() if h[1] == category or (category == "security" and
                                                                           h[1] == "fetch metadata")]
        if members:
            return {"category": category, "headers": [_header_entry(n) for n in members]}
        close = difflib.get_close_matches(text.strip().lower(), list(_HEADER_INDEX), n=3, cutoff=0.6)
        if close:
            return {"header": _header_entry(_HEADER_INDEX[close[0]]),
                    "note": f"No header {text!r}; showing the closest match."}
        hint = " Headers starting with X- are vendor-specific." if text.lower().startswith("x-") else ""
        raise ToolError(f"{text!r} is not in the header reference.{hint} Categories: "
                        f"{', '.join(sorted({h[1] for h in _HEADERS.values()}))}.")

    @staticmethod
    def _search(text: str, cap: int) -> Dict[str, Any]:
        words = [w for w in re.findall(r"[a-z0-9-]+", text.lower()) if len(w) > 1][:8]
        if not words:
            raise ToolError("Give a keyword to search for, e.g. query='timeout'.")

        def score(name: str, body: str) -> int:
            name, body = name.lower(), body.lower()
            hits = [w for w in words if w in name or w in body]
            return 0 if not hits else len(hits) * 10 + sum(5 for w in words if w in name)

        codes = []
        for c in list(_STATUS) + list(_VENDOR):
            row = _STATUS.get(c) or _VENDOR[c]
            s = score(row[0], " ".join(row[1:4]) + " " + row[-1])
            if s:
                codes.append((s, c))
        heads = [(score(n, " ".join(h)), n) for n, h in _HEADERS.items()]
        codes.sort(key=lambda t: (-t[0], t[1]))
        heads = sorted((t for t in heads if t[0]), key=lambda t: (-t[0], t[1]))
        return {"status_codes": [_status_entry(c, full=False) for _, c in codes[:cap]],
                "headers": [{"name": n, "purpose": _HEADERS[n][2]} for _, n in heads[:cap]]}

    @staticmethod
    def _raw(text: str) -> Dict[str, Any]:
        if len(text) > 30000:
            raise ToolError("The header block is too long (over 30,000 characters); paste only the headers.")
        lines = [re.sub(r"^[<>]\s?", "", line.rstrip("\r")) for line in text.splitlines()]
        parsed: List[Tuple[str, str]] = []
        out: Dict[str, Any] = {"message_type": "unknown"}
        unparsed = []
        for line in lines:
            if not line.strip() or line.startswith("*"):
                continue
            status = re.match(r"^\s*HTTP/[\d.]+\s+(\d{3})", line)
            request = re.match(r"^\s*(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS|CONNECT|TRACE)\s+(\S+)", line)
            if status:
                out["message_type"] = "response"
                code = int(status.group(1))
                out["status"] = (_status_entry(code, full=False) if code in _STATUS or code in _VENDOR
                                 else {"code": code})
                continue
            if request and not parsed:
                out["message_type"] = "request"
                out["request_line"] = {"method": request.group(1), "target": clip(request.group(2), 200)}
                continue
            if line[:1] in " \t" and parsed:
                parsed[-1] = (parsed[-1][0], parsed[-1][1] + " " + line.strip())
                continue
            match = re.match(r"^\s*(:?[A-Za-z0-9!#$%&'*+.^_`|~-]+)\s*:\s?(.*)$", line)
            if match:
                parsed.append((match.group(1), match.group(2).strip()))
            else:
                unparsed.append(clip(line, 80))
        if not parsed:
            raise ToolError("No 'Name: value' header lines found in raw_headers.")
        present: Dict[str, List[str]] = {}
        for name, value in parsed:
            present.setdefault(name.lower(), []).append(value)
        if out["message_type"] == "unknown":
            if ":status" in present:
                out["message_type"] = "response"
            elif ":method" in present:
                out["message_type"] = "request"
            else:
                kinds = [(_HEADERS.get(_find_header(n) or "") or ("",))[0] for n, _ in parsed]
                out["message_type"] = ("response" if kinds.count("response") > kinds.count("request")
                                       else "request" if kinds.count("request") else "unknown")
        rows, warnings, unknown = [], [], []
        for name, value in parsed[:80]:
            lname = name.lower()
            known = _find_header(name)
            row: Dict[str, Any] = {"name": name, "value": _mask_value(lname, value)}
            if known:
                row["purpose"] = _HEADERS[known][2]
            elif not name.startswith(":"):
                unknown.append(name)
            notes = _analyze_header(lname, value, present)
            info = [n for level, n in notes if level == "info"]
            if info:
                row["notes"] = info
            warnings.extend(f"{name}: {n}" for level, n in notes if level == "warning")
            rows.append(row)
        for lname in ("content-length", "content-type", "host"):
            if len(set(present.get(lname, []))) > 1:
                warnings.append(f"Several different {lname} values: proxies may disagree (smuggling/confusion).")
        out.update(header_count=len(parsed), headers=rows[:40])
        if out["message_type"] == "response":
            ctype = ",".join(present.get("content-type", [])).lower()
            wanted = ["strict-transport-security", "x-content-type-options"]
            if not ctype or "html" in ctype:
                wanted += ["content-security-policy", "referrer-policy", "permissions-policy"]
                csp = ",".join(present.get("content-security-policy", [])).lower()
                if "x-frame-options" not in present and "frame-ancestors" not in csp:
                    wanted.append("x-frame-options (or CSP frame-ancestors)")
            out["missing_security_headers"] = [_HEADER_INDEX.get(w, w) for w in wanted
                                               if w.split(" ")[0] not in present]
        if warnings:
            out["warnings"] = warnings[:25]
        if unknown:
            out["not_in_reference"] = unknown[:20]
        if unparsed:
            out["unparsed_lines"] = unparsed[:5]
        return out


# --------------------------------------------------------------------------- #
# URL parser
# --------------------------------------------------------------------------- #
MAX_URL = 65536
_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*):(.*)$", re.S)
_ESCAPE_RE = re.compile(r"%([0-9A-Fa-f]{2})")
_UNRESERVED = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_PATH_SAFE = "/:@!$&'()*+,;=-._~"
_QUERY_SAFE = "/?:@!$&'()*+,;=-._~"
_OPAQUE = {"mailto", "tel", "sms", "data", "javascript", "vbscript", "urn", "about", "magnet", "geo", "news", "blob"}
_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443, "ftp": 21, "ftps": 990, "sftp": 22, "ssh": 22,
                  "git": 9418, "telnet": 23, "ldap": 389, "ldaps": 636, "imap": 143, "imaps": 993, "pop3": 110,
                  "smtp": 25, "redis": 6379, "postgres": 5432, "postgresql": 5432, "mysql": 3306,
                  "mongodb": 27017, "amqp": 5672, "amqps": 5671, "mqtt": 1883, "rtsp": 554}
_TRACKING = {"fbclid", "gclid", "gclsrc", "dclid", "gbraid", "wbraid", "msclkid", "yclid", "twclid", "ttclid",
             "li_fat_id", "igshid", "igsh", "mc_cid", "mc_eid", "mkt_tok", "_ga", "_gl", "_hsenc", "_hsmi",
             "__hstc", "__hssc", "__hsfp", "vero_id", "oly_anon_id", "oly_enc_id", "rb_clickid", "s_cid", "ef_id",
             "srsltid", "ref_src", "trk", "irclickid", "spm", "_branch_match_id"}
_TRACKING_PREFIXES = ("utm_", "pk_", "mtm_", "hsa_", "matomo_", "piwik_")
_REDIRECT_KEYS = {"next", "url", "uri", "u", "r", "redirect", "redirect_uri", "redirect_url", "redirecturl",
                  "redirect_to", "redir", "return", "returnto", "return_to", "returnurl", "return_url", "continue",
                  "dest", "destination", "goto", "go", "target", "to", "out", "forward", "fwd", "callback",
                  "callback_url", "success_url", "cancel_url", "checkout_url", "service", "back", "rurl"}
_SECRET_KEYS = {"password", "passwd", "pwd", "pass", "token", "access_token", "refresh_token", "id_token", "auth",
                "api_key", "apikey", "api-key", "key", "secret", "client_secret", "session", "sessionid", "sid",
                "jsessionid", "phpsessid", "signature", "sig", "x-amz-signature", "x-amz-security-token"}
_SHORTENERS = {"bit.ly", "t.co", "tinyurl.com", "goo.gl", "ow.ly", "is.gd", "buff.ly", "rebrand.ly", "cutt.ly",
               "t.ly", "shorturl.at", "rb.gy", "tiny.cc", "lnkd.in", "s.id", "v.gd"}
_TLD_WORDS = {"com", "net", "org", "gov", "edu", "io", "co"}
# Lookalikes of ASCII letters from other scripts (a small, high-value subset of Unicode confusables).
_CONFUSABLES = dict(zip("аеорсуххіјѕԁһӏԛԝοαιкνρτυχսօհոզіı",
                        "aeopcyxxijsdhlqwoaikvptuxuohnqii", strict=True))


def _quote_keep(text: str, safe: str) -> str:
    """Percent-encode ``text`` except ``safe`` characters, keeping valid %XX escapes (uppercased)."""
    out = []
    for piece in re.split(r"(%[0-9A-Fa-f]{2})", text):
        out.append(piece.upper() if _ESCAPE_RE.fullmatch(piece) else quote(piece, safe=safe))
    return "".join(out)


def _normalize_escapes(text: str, safe: str) -> str:
    def fix(match: "re.Match[str]") -> str:
        char = chr(int(match.group(1), 16))
        return char if char in _UNRESERVED else "%" + match.group(1).upper()

    return _quote_keep(_ESCAPE_RE.sub(fix, text), safe)


def _remove_dot_segments(path: str) -> str:
    """RFC 3986 §5.2.4 for absolute paths, keeping empty segments."""
    segments = path.split("/")[1:]
    out: List[str] = []
    for i, seg in enumerate(segments):
        last = i == len(segments) - 1
        if seg in (".", ".."):
            if seg == ".." and out:
                out.pop()
            if last:
                out.append("")
            continue
        out.append(seg)
    return "/" + "/".join(out)


def _whatwg_ipv4(host: str) -> Any:
    """IPv4Address if a browser would read ``host`` as IPv4 (incl. hex/octal/short forms), 'invalid', or None."""
    parts = host.split(".")
    if parts and parts[-1] == "" and len(parts) > 1:
        parts.pop()
    last = parts[-1] if parts else ""
    if not (last.isdigit() or re.fullmatch(r"0[xX][0-9A-Fa-f]*", last)):
        return None
    if len(parts) > 4:
        return "invalid"
    nums = []
    for part in parts:
        if re.fullmatch(r"0[xX][0-9A-Fa-f]*", part):
            nums.append(int(part[2:] or "0", 16))
        elif re.fullmatch(r"0[0-7]+", part):
            nums.append(int(part, 8))
        elif part.isdigit() and part.isascii() and len(part) < 20:
            nums.append(int(part))
        else:
            return "invalid"
    if any(n > 255 for n in nums[:-1]) or nums[-1] >= 256 ** (5 - len(nums)):
        return "invalid"
    value = nums[-1] + sum(n * 256 ** (3 - i) for i, n in enumerate(nums[:-1]))
    return ipaddress.IPv4Address(value)


def _script(char: str) -> str:
    if char.isascii():
        return "Latin" if char.isalpha() else "Common"
    category = unicodedata.category(char)
    if category.startswith("M"):
        return "Inherited"
    if category == "Cf":
        return "Invisible"
    try:
        word = unicodedata.name(char).split(" ")[0]
    except ValueError:
        return "Unknown"
    if word in ("CJK", "HIRAGANA", "KATAKANA", "HANGUL"):
        return "CJK"
    if word in ("FULLWIDTH", "HALFWIDTH", "MATHEMATICAL", "CIRCLED", "SUPERSCRIPT", "SUBSCRIPT"):
        return "Compatibility"
    return word.title() if category.startswith("L") else "Common"


def _host_report(host: str) -> Dict[str, Any]:
    """Scripts per label, mixed-script labels and an ASCII lookalike for a Unicode host."""
    labels, mixed = [], []
    for label in host.split("."):
        scripts = sorted({_script(c) for c in label} - {"Common", "Inherited"})
        labels.append({"label": label, "scripts": scripts})
        if len([s for s in scripts if s not in ("Invisible",)]) > 1:
            mixed.append(label)
    skeleton = "".join(_CONFUSABLES.get(c, c) for c in unicodedata.normalize("NFKC", host))
    out: Dict[str, Any] = {"labels": labels}
    if mixed:
        out["mixed_script_labels"] = mixed
    if skeleton != host and skeleton.isascii():
        out["looks_like"] = skeleton
    if any(_script(c) == "Invisible" for c in host):
        out["invisible_characters"] = True
    return out


def _to_unicode(host: str) -> str:
    labels = []
    for label in host.split("."):
        if label.lower().startswith("xn--"):
            try:
                label = label.lower().encode("ascii").decode("idna")
            except UnicodeError:
                pass
        labels.append(label)
    return ".".join(labels)


def _prepare(url: Any) -> Tuple[str, List[str]]:
    text = str(url if url is not None else "")
    if len(text) > MAX_URL:
        raise ToolError(f"The URL is longer than {MAX_URL} characters.")
    notes = []
    cleaned = re.sub(r"^[\x00-\x20]+|[\x00-\x20]+$", "", text)
    if not cleaned:
        raise ToolError("Give a URL, e.g. url='https://example.com/path?q=1'.")
    if re.search(r"[\t\r\n]", cleaned):
        cleaned = re.sub(r"[\t\r\n]", "", cleaned)
        notes.append("Removed tabs/newlines inside the URL (browsers ignore them).")
    match = _SCHEME_RE.match(cleaned)
    if cleaned.startswith("//"):
        cleaned = "https:" + cleaned
        notes.append("Scheme-relative URL: read as https.")
    elif not match or (not match.group(2).startswith("/") and match.group(2)[:1].isdigit()
                       and match.group(1).lower() not in _OPAQUE):
        cleaned = "https://" + cleaned
        notes.append("No scheme given: read as https://.")
    return cleaned, notes


def _parse(url: Any) -> Dict[str, Any]:
    """Internal analysis of a URL; the public 'parse' result is built from it."""
    cleaned, notes = _prepare(url)
    try:
        parts = urlsplit(cleaned)
    except ValueError as exc:
        if "NFKC" in str(exc):
            raise ToolError("The host contains characters that turn into '/', '?', '#', '@' or ':' under Unicode "
                            "normalization: a spoofing trick. Treat this URL as malicious.") from None
        raise ToolError(f"Could not parse the URL: {exc}.") from None
    raw_scheme = cleaned.split(":", 1)[0]
    info: Dict[str, Any] = {"cleaned": cleaned, "parts": parts, "notes": notes, "scheme": parts.scheme,
                            "raw_scheme": raw_scheme, "opaque": not parts.netloc and parts.scheme in _OPAQUE}
    userinfo, _, hostport = parts.netloc.rpartition("@")
    info["userinfo"] = userinfo
    info["hostport"] = hostport
    host = parts.hostname or ""
    info["host"] = host
    try:
        info["port"] = parts.port
    except ValueError:
        info["port"] = None
        notes.append(f"Invalid port in {hostport!r}.")
    info["default_port"] = _DEFAULT_PORTS.get(parts.scheme)
    host_type, ip = ("none", None)
    if host:
        if ":" in host:
            try:
                ip = ipaddress.IPv6Address(host.split("%")[0])
                host_type = "ipv6"
            except ValueError:
                host_type = "invalid"
        else:
            v4 = _whatwg_ipv4(host)
            if v4 == "invalid":
                host_type = "invalid-ipv4"
            elif v4 is not None:
                ip, host_type = v4, "ipv4"
            else:
                host_type = "domain"
    info.update(host_type=host_type, ip=ip)
    if host_type == "domain":
        unicode_host = _to_unicode(host)
        info["host_unicode"] = unicode_host
        if not host.isascii():
            try:
                info["host_ascii"] = host.encode("idna").decode("ascii")
            except UnicodeError as exc:
                notes.append(f"Host is not valid IDNA: {clip(exc, 120)}.")
    pairs = parse_qsl(parts.query, keep_blank_values=True, errors="replace", max_num_fields=None)
    info["pairs"] = pairs
    return info


def _hint(hints: List[Dict[str, str]], level: str, text: str) -> None:
    hints.append({"level": level, "hint": text})


def _safety(info: Dict[str, Any], original: str) -> Dict[str, Any]:
    hints: List[Dict[str, str]] = []
    scheme, host, cleaned = info["scheme"], info["host"], info["cleaned"]
    if scheme in ("javascript", "vbscript"):
        _hint(hints, "high", f"{scheme}: URL runs script when opened (XSS/phishing vector).")
    elif scheme == "data":
        _hint(hints, "high", "data: URL embeds its own content (HTML/script); used for phishing and XSS.")
    elif scheme == "file":
        _hint(hints, "medium", "file: URL reads local files.")
    elif scheme == "http":
        _hint(hints, "low", "Plain http: traffic can be read or changed in transit.")
    elif scheme and scheme not in ("https", "ws", "wss", "ftp", "mailto", "tel") and not info["opaque"]:
        _hint(hints, "low", f"Unusual scheme {scheme!r}: may open an external application.")
    if info["userinfo"]:
        user = unquote(info["userinfo"].split(":", 1)[0])
        level = "high" if "." in user else "medium"
        _hint(hints, level, f"'@' in the authority: {user!r} is a username, the real host is {host!r}.")
        if ":" in info["userinfo"]:
            _hint(hints, "medium", "Password in the URL: it ends up in logs and history.")
    ip = info["ip"]
    if ip is not None:
        _hint(hints, "medium", f"IP-address host {ip} instead of a domain name.")
        if info["host_type"] == "ipv4" and str(ip) != host.rstrip("."):
            _hint(hints, "high", f"Obfuscated IP notation {host!r}: browsers read it as {ip}.")
        if str(ip) == "169.254.169.254":
            _hint(hints, "high", "Cloud metadata endpoint (classic SSRF target).")
        elif not ip.is_global:
            _hint(hints, "high", "Private/loopback/link-local address: internal service, SSRF risk if a server "
                                 "fetches it.")
    elif host in ("localhost",) or host.endswith((".localhost", ".local", ".internal")):
        _hint(hints, "medium", "Local/internal host name: SSRF risk if a server fetches it.")
    if len(original) > 8192:
        _hint(hints, "medium", f"Very long URL ({len(original)} chars); many servers and CDNs reject over 8 KB.")
    elif len(original) > 2048:
        _hint(hints, "low", f"Long URL ({len(original)} chars); some clients and servers limit URLs to ~2 KB.")
    unicode_host = info.get("host_unicode", host)
    if info["host_type"] == "domain":
        report = _host_report(unicode_host)
        if report.get("mixed_script_labels"):
            _hint(hints, "high", f"Mixed scripts in {', '.join(report['mixed_script_labels'])}: possible "
                                 "homograph (lookalike) domain.")
        if report.get("looks_like"):
            _hint(hints, "high", f"Host {unicode_host!r} uses lookalike characters; it imitates "
                                 f"{report['looks_like']!r}.")
        if report.get("invisible_characters"):
            _hint(hints, "high", "Invisible characters in the host.")
        if unicode_host != host or not host.isascii():
            _hint(hints, "low", f"Internationalized host: shown as {unicode_host!r}, sent as "
                                f"{info.get('host_ascii', host)!r}.")
        labels = host.rstrip(".").split(".")
        embedded = [lb for lb in labels[:-2] if lb in _TLD_WORDS]
        if embedded:
            _hint(hints, "medium", f"A domain-like part ('{labels[0]}.{embedded[0]}...') sits in the subdomain; the "
                                   f"registered domain is at the end: {'.'.join(labels[-2:])}.")
        if len(labels) >= 6:
            _hint(hints, "low", f"Many subdomain levels ({len(labels)} labels).")
        if host in _SHORTENERS:
            _hint(hints, "low", "URL shortener: the real destination is hidden until it is followed.")
    if re.search(r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]", original):
        _hint(hints, "high", "Invisible or bidirectional-override characters in the URL.")
    authority = cleaned.split("://", 1)[1] if "://" in cleaned else ""
    if "\\" in authority.split("/", 1)[0] or "\\" in info["parts"].path:
        browser_host = re.split(r"[/\\?#]", authority, maxsplit=1)[0].rpartition("@")[2].split(":")[0].lower()
        text = "Backslash in the URL: browsers treat it as '/'"
        if browser_host and browser_host != host:
            text += f", so a browser goes to {browser_host!r} while many server parsers see {host!r}"
        _hint(hints, "medium", text + ".")
    if "%" in info["hostport"]:
        _hint(hints, "medium", "Percent-encoded characters in the host.")
    path_q = info["parts"].path + "?" + info["parts"].query
    if re.search(r"%25[0-9A-Fa-f]{2}", path_q):
        _hint(hints, "low", "Double percent-encoding (%25xx): can slip past filters that decode once.")
    if re.search(r"(?:^|/)(?:\.|%2e){2}(?:/|%2f|$)", info["parts"].path, re.I):
        _hint(hints, "medium", "Dot-dot segments in the path ('../'): path traversal pattern.")
    if "%00" in path_q:
        _hint(hints, "medium", "Encoded null byte (%00).")
    port = info["port"]
    if port and port != info["default_port"] and port not in (80, 443, 8080, 8443):
        _hint(hints, "low", f"Unusual port {port}.")
    for key, value in info["pairs"][:200]:
        lkey = key.lower()
        decoded = unquote(value)
        looks_url = re.match(r"^\s*(?:(?:https?|javascript|data|vbscript):|//|/\\|\\\\)", decoded, re.I)
        if lkey in _REDIRECT_KEYS and looks_url:
            level = "high" if re.match(r"^\s*(javascript|data|vbscript):", decoded, re.I) else "medium"
            _hint(hints, level, f"Parameter {key!r} carries a URL ({clip(decoded, 80)}): open-redirect pattern.")
        elif looks_url and urlsplit(decoded.strip()).hostname not in (None, host):
            _hint(hints, "low", f"Parameter {key!r} carries a full URL to another host.")
        if lkey in _SECRET_KEYS and value:
            _hint(hints, "medium", f"Secret-looking parameter {key!r} in the query string (logged, sent in "
                                   "Referer); value masked.")
    order = {"high": 3, "medium": 2, "low": 1}
    risk = max((order[h["level"]] for h in hints), default=0)
    return {"risk": {3: "high", 2: "medium", 1: "low", 0: "none"}[risk], "hints": hints[:20]}


_USERINFO_PW = re.compile(r"^(\s*(?:[A-Za-z][A-Za-z0-9+.\-]*:)?//[^/?#@:\\]*:)[^/?#\\]*@")


def _echo(url: Any, limit: int) -> str:
    """The input as given, with a password in the authority masked."""
    return clip(_USERINFO_PW.sub(r"\1***@", str(url)), limit)


def _netloc(info: Dict[str, Any], host: str, port: Optional[int], mask: bool = True) -> str:
    userinfo = info["userinfo"]
    if userinfo and mask and ":" in userinfo:
        userinfo = userinfo.split(":", 1)[0] + ":***"
    host_part = f"[{host}]" if ":" in host else host
    port_part = f":{port}" if port is not None else ""
    return (f"{userinfo}@" if userinfo else "") + host_part + port_part


class URL_Parser_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="URL_Parser_Tool",
            tool_description="Offline URL toolkit: parses a URL into scheme, userinfo (password masked), host, port, "
                             "path segments, decoded query parameters (repeats kept) and fragment; normalizes it "
                             "(case, default port, dot-segments, sorted params, tracking params like utm_*/fbclid "
                             "stripped); builds URLs from parts; percent-encodes/decodes; converts IDN hosts between "
                             "Unicode and punycode; and flags phishing/SSRF/open-redirect patterns. Never fetches "
                             "the URL; to download a page use a web fetch tool.",
            tool_version="1.0.0",
            input_types={
                "url": "str - The URL ('example.com/x' without a scheme is read as https).",
                "action": "str - parse (default), normalize, build, encode, decode, idn, or safety.",
                "text": "str - For encode/decode: the text; for idn: a domain (Unicode or xn--) or URL.",
                "component": "str - For encode/decode: component (default, like encodeURIComponent), path, "
                             "segment, form (space as '+'), or full (like encodeURI).",
                "parts": "dict - For build: {'scheme','host','port','path' (str or list),'query' (dict, list of "
                         "pairs or str),'fragment','username','password'}.",
                "strip_tracking": "bool - normalize: drop utm_*, fbclid, gclid and similar (default true).",
                "sort_params": "bool - normalize: sort query parameters by name (default true).",
                "remove_fragment": "bool - normalize: drop the #fragment (default false).",
                "remove_params": "list[str] - normalize: more parameter names to drop ('ref', 'sess*' = prefix).",
            },
            output_type="dict - parse: {'scheme','host','port','path_segments','query_params','fragment','safety',"
                        "...}; normalize: {'normalized','changes','removed_params'}; build/encode/decode/idn: the "
                        "result string with notes; {'error': ...} on bad input.",
            demo_commands=[
                {"command": 'execution = tool.execute(url="https://user:pw@Example.com:443/a/../b?utm_source=x&id=7'
                            '&id=8#top")', "description": "Parse a URL (password masked, repeated id kept)."},
                {"command": 'execution = tool.execute(url="HTTP://Example.COM:80/a/./b/../c?b=2&a=1&utm_medium=mail",'
                            ' action="normalize")', "description": "Normalize and strip tracking parameters."},
                {"command": 'execution = tool.execute(action="build", parts={"host": "api.example.com", "path": '
                            '["v1", "search items"], "query": {"q": "café & bar", "tag": ["a", "b"]}})',
                 "description": "Build a correctly encoded URL."},
                {"command": 'execution = tool.execute(action="idn", text="xn--80ak6aa92e.com")',
                 "description": "Decode punycode and check for lookalike characters."},
                {"command": 'execution = tool.execute(url="http://paypal.com@198.51.100.7/login?next=http://evil.io",'
                            ' action="safety")', "description": "Check a suspicious link."},
            ],
            user_metadata={
                "limitation": "Offline and syntactic: it cannot tell whether a site is malicious, expand shorteners "
                              "or check reputation. IDN uses Python's IDNA 2003 codec, which differs from browsers "
                              "for a few characters (e.g. ß). The confusable check covers common Cyrillic/Greek/"
                              "Armenian lookalikes, not the full Unicode list.",
                "best_practice": "Use safety for links from emails or users, normalize before comparing or "
                                 "de-duplicating URLs, and build instead of string concatenation.",
            },
        )

    def execute(self, url: str = "", action: str = "parse", text: str = "", component: str = "component",
                parts: Any = None, strip_tracking: Any = True, sort_params: Any = True, remove_fragment: Any = False,
                remove_params: Any = None) -> Dict[str, Any]:
        action = str(action or "parse").strip().lower()
        action = {"analyze": "parse", "inspect": "parse", "split": "parse", "normalise": "normalize",
                  "canonicalize": "normalize", "clean": "normalize", "compose": "build", "construct": "build",
                  "escape": "encode", "quote": "encode", "urlencode": "encode", "unescape": "decode",
                  "unquote": "decode", "urldecode": "decode", "punycode": "idn", "check": "safety",
                  "security": "safety", "phishing": "safety"}.get(action, action)
        try:
            if action == "parse":
                return _fit(self._parse(url or text))
            if action == "normalize":
                return _fit(self._normalize(url or text, _as_bool(strip_tracking, True), _as_bool(sort_params, True),
                                            _as_bool(remove_fragment, False), _as_items(remove_params)))
            if action == "safety":
                info = _parse(url or text)
                return {"url": _echo(url or text, 300), "host": info.get("host_unicode", info["host"]),
                        **_safety(info, str(url or text))}
            if action == "build":
                return self._build(parts)
            if action in ("encode", "decode"):
                return _fit(self._code(action, text if text != "" else url, component))
            if action == "idn":
                return self._idn(text or url)
            return error_result(f"Unknown action {action!r}. Use parse, normalize, build, encode, decode, idn or "
                                "safety.")
        except ToolError as exc:
            return error_result(str(exc))
        except (ValueError, TypeError, UnicodeError) as exc:
            return error_result(f"Could not process that URL: {clip(exc, 200)}")

    @staticmethod
    def _parse(url: Any) -> Dict[str, Any]:
        info = _parse(url)
        parts = info["parts"]
        out: Dict[str, Any] = {"url": _echo(url, 500), "scheme": info["scheme"]}
        if info["opaque"]:
            body = parts.path
            out["opaque_body"] = clip(body, 300)
            if info["scheme"] == "mailto":
                out["recipients"] = [unquote(r) for r in body.split(",") if r][:20]
            elif info["scheme"] == "data":
                meta = body.split(",", 1)[0]
                out.update(media_type=meta.split(";")[0] or "text/plain", base64=meta.endswith(";base64"),
                           data_length=len(body.split(",", 1)[1]) if "," in body else 0)
        if info["userinfo"]:
            user, _, password = info["userinfo"].partition(":")
            out["userinfo"] = {"username": unquote(user), "password": "***" if password else None}
        port = info["port"]
        out.update(host=info["host"], host_type=info["host_type"], port=port, default_port=info["default_port"],
                   effective_port=port or info["default_port"])
        if info.get("host_unicode") and info["host_unicode"] != info["host"]:
            out["host_unicode"] = info["host_unicode"]
        if info.get("host_ascii"):
            out["host_ascii"] = info["host_ascii"]
        if not info["opaque"]:
            path = parts.path
            segments = path.split("/")[1:] if path.startswith("/") else ([path] if path else [])
            out["path"] = clip(path, 500)
            out["trailing_slash"] = path.endswith("/")
            if segments and segments[-1] == "":
                segments = segments[:-1]
            out["path_segments"] = [clip(unquote(s), 200) for s in segments[:50]]
            if any("%2f" in s.lower() for s in segments):
                info["notes"].append("A path segment contains an encoded slash (%2F).")
        pairs = info["pairs"]
        out["query"] = clip(parts.query, 1000)
        out["query_params"] = [[clip(k, 100), "***" if k.lower() in _SECRET_KEYS and v else clip(v, 300)]
                               for k, v in pairs[:100]]
        keys = [k for k, _ in pairs]
        repeated = sorted({k for k in keys if keys.count(k) > 1})
        if repeated:
            out["repeated_keys"] = repeated
        if "+" in parts.query:
            info["notes"].append("'+' in the query was read as a space (form encoding).")
        out["fragment"] = clip(unquote(parts.fragment), 300)
        if info["scheme"] in ("http", "https", "ws", "wss", "ftp") and info["host"]:
            shown_port = port if port and port != info["default_port"] else None
            out["origin"] = f"{info['scheme']}://{_netloc({'userinfo': ''}, info['host'], shown_port)}"
        out["safety"] = _safety(info, str(url))
        out["notes"] = info["notes"]
        return out

    @staticmethod
    def _normalize(url: Any, strip_tracking: bool, sort_params: bool, remove_fragment: bool,
                   remove_params: List[Any]) -> Dict[str, Any]:
        info = _parse(url)
        parts = info["parts"]
        changes: List[str] = []
        scheme = info["scheme"]
        if info["raw_scheme"] != scheme:
            changes.append("lowercased the scheme")
        if info["opaque"] or not parts.netloc:
            normalized = f"{scheme}:{parts.path}" + (f"?{parts.query}" if parts.query else "") + \
                         (f"#{parts.fragment}" if parts.fragment and not remove_fragment else "")
            return {"input": _echo(url, 500), "normalized": normalized, "changes": changes,
                    "notes": info["notes"] + ["No authority: only the scheme was normalized."]}
        host = info["host"]
        raw_host = info["hostport"].rsplit(":", 1)[0] if info["hostport"].count(":") == 1 else info["hostport"]
        if raw_host != raw_host.lower():
            changes.append("lowercased the host")
        if info["host_type"] == "domain":
            if not host.isascii():
                host = host.encode("idna").decode("ascii")
                changes.append("converted the Unicode host to punycode")
            if host.endswith("."):
                host = host.rstrip(".")
                changes.append("removed the trailing dot from the host")
        elif info["ip"] is not None:
            canonical = str(info["ip"])
            if canonical != host:
                changes.append(f"rewrote the IP host {host!r} as {canonical}")
                host = canonical
        port = info["port"]
        if port is not None and port == info["default_port"]:
            changes.append(f"removed the default port {port}")
            port = None
        path = _normalize_escapes(parts.path, _PATH_SAFE)
        if path != parts.path:
            changes.append("normalized percent-encoding in the path")
        if not path:
            path = "/"
            changes.append("added '/' as the empty path")
        resolved = _remove_dot_segments(path) if path.startswith("/") else path
        if resolved != path:
            changes.append("resolved dot segments")
        custom = {str(p).strip().lower() for p in remove_params if str(p).strip()}
        kept, removed = [], []
        pieces = parts.query.split("&") if parts.query else []
        for piece in pieces:
            if not piece:
                continue
            key = unquote_plus(piece.split("=", 1)[0]).lower()
            tracking = strip_tracking and (key in _TRACKING or key.startswith(_TRACKING_PREFIXES))
            dropped = key in custom or any(c.endswith("*") and key.startswith(c[:-1]) for c in custom)
            if tracking or dropped:
                removed.append(piece.split("=", 1)[0])
                continue
            kept.append(_normalize_escapes(piece, _QUERY_SAFE))
        if len([p for p in pieces if p]) != len(pieces):
            changes.append("removed empty query parameters")
        if removed:
            changes.append(f"removed {len(removed)} parameter(s)")
        if sort_params and len(kept) > 1:
            ordered = sorted(kept, key=lambda p: unquote_plus(p.split("=", 1)[0]))
            if ordered != kept:
                changes.append("sorted query parameters (turn off with sort_params=false if order matters)")
            kept = ordered
        fragment = "" if remove_fragment else _normalize_escapes(parts.fragment, _QUERY_SAFE)
        if remove_fragment and parts.fragment:
            changes.append("removed the fragment")
        notes = list(info["notes"])
        if ":" in info["userinfo"]:
            notes.append("The password is shown as *** in the output.")
        normalized = f"{scheme}://{_netloc(info, host, port)}{resolved}" + (f"?{'&'.join(kept)}" if kept else "") + \
                     (f"#{fragment}" if fragment else "")
        return {"input": _echo(url, 500), "normalized": normalized, "changed": normalized != info["cleaned"],
                "changes": changes, "removed_params": removed, "notes": notes}

    @staticmethod
    def _build(parts: Any) -> Dict[str, Any]:
        if isinstance(parts, str):
            try:
                parts = json.loads(parts)
            except ValueError:
                raise ToolError("parts must be a dict, e.g. {'host': 'example.com', 'path': '/x'}.") from None
        if not isinstance(parts, dict) or not parts:
            raise ToolError("Give parts={'scheme': 'https', 'host': 'example.com', 'path': '/x', 'query': {...}}.")
        scheme = str(parts.get("scheme") or "https").strip().lower().rstrip(":/")
        if not re.fullmatch(r"[a-z][a-z0-9+.-]*", scheme):
            raise ToolError(f"Invalid scheme {scheme!r}.")
        host = str(parts.get("host") or parts.get("hostname") or parts.get("domain") or "").strip().strip("[]")
        if "/" in host or "@" in host:
            raise ToolError("host must be only the host name, without scheme, path or user.")
        notes: List[str] = []
        if host and not host.isascii():
            host = host.encode("idna").decode("ascii")
            notes.append(f"Converted the host to punycode: {host}.")
        port = _as_int(parts.get("port"), "port")
        if port is not None and not 0 <= port <= 65535:
            raise ToolError("port must be between 0 and 65535.")
        if port is not None and port == _DEFAULT_PORTS.get(scheme):
            port = None
        path = parts.get("path") or ""
        if isinstance(path, (list, tuple)):
            path = "/" + "/".join(quote(str(seg), safe="!$&'()*+,;=:@-._~") for seg in path)
        else:
            path = _quote_keep(str(path), _PATH_SAFE)
        if host and path and not path.startswith("/"):
            path = "/" + path
        query = parts.get("query", parts.get("params"))
        value_safe = "-._~!$'()*,;:@/?"
        if isinstance(query, dict):
            query = [(k, x) for k, v in query.items() for x in (v if isinstance(v, (list, tuple)) else [v])]
        if isinstance(query, (list, tuple)):
            pieces = []
            for pair in query:
                k, v = (pair[0], pair[1]) if isinstance(pair, (list, tuple)) and len(pair) == 2 else (pair, None)
                v = "true" if v is True else "false" if v is False else v
                pieces.append(quote(str(k), safe=value_safe) + ("" if v is None else "=" + quote(str(v),
                                                                                                safe=value_safe)))
            query = "&".join(pieces)
        else:
            query = _quote_keep(str(query or "").lstrip("?"), _QUERY_SAFE)
        fragment = _quote_keep(str(parts.get("fragment") or parts.get("hash") or "").lstrip("#"), _QUERY_SAFE)
        user, password = parts.get("username") or parts.get("user"), parts.get("password")
        userinfo = ""
        if user:
            userinfo = quote(str(user), safe="!$&'()*+,;=-._~") + \
                       (":" + quote(str(password), safe="!$&'()*+,;=-._~") if password else "") + "@"
            if password:
                notes.append("The URL contains a password: it will appear in logs and history.")
        if host:
            url = f"{scheme}://{userinfo}{'[' + host + ']' if ':' in host else host}" + \
                  (f":{port}" if port is not None else "") + (path or "/")
        elif scheme in _OPAQUE or scheme == "file":
            url = f"{scheme}:{'//' if scheme == 'file' else ''}{path}"
        else:
            raise ToolError("parts needs a host for this scheme.")
        url += (f"?{query}" if query else "") + (f"#{fragment}" if fragment else "")
        return {"url": url, "notes": notes}

    @staticmethod
    def _code(action: str, text: Any, component: str) -> Dict[str, Any]:
        text = "" if text is None else str(text)
        if not text:
            raise ToolError(f"Give text='...' to {action}.")
        if len(text) > MAX_URL:
            raise ToolError(f"text is longer than {MAX_URL} characters.")
        comp = str(component or "component").strip().lower()
        comp = {"query": "form", "x-www-form-urlencoded": "form", "uri": "full", "url": "full", "value": "component",
                "param": "component"}.get(comp, comp)
        safe = {"component": "-._~", "path": _PATH_SAFE, "segment": "!$&'()*+,;=:@-._~",
                "full": ":/?#[]@!$&'()*+,;=-._~%"}
        if comp not in safe and comp != "form":
            raise ToolError("component must be component, path, segment, form or full.")
        notes: List[str] = []
        if action == "encode":
            result = quote_plus(text, safe="-._~") if comp == "form" else quote(text, safe=safe[comp])
            return {"action": "encode", "component": comp, "result": clip(result, 6000), "notes": notes}
        invalid = len(re.findall(r"%(?![0-9A-Fa-f]{2})", text))
        if invalid:
            notes.append(f"{invalid} '%' not followed by two hex digits were left as is.")
        decode = unquote_plus if comp == "form" else unquote
        try:
            result = decode(text, errors="strict")
        except UnicodeDecodeError:
            result = decode(text, errors="replace")
            notes.append("The bytes are not valid UTF-8; undecodable bytes became U+FFFD.")
        out: Dict[str, Any] = {"action": "decode", "component": comp, "result": clip(result, 6000), "notes": notes}
        if comp != "form" and "+" in text:
            notes.append("'+' was kept; use component='form' to read it as a space.")
        if _ESCAPE_RE.search(result):
            out["decoded_twice"] = clip(decode(result, errors="replace"), 3000)
            notes.append("The result still has %XX escapes: the input looks double-encoded.")
        return out

    @staticmethod
    def _idn(text: Any) -> Dict[str, Any]:
        text = str(text or "").strip()
        if not text:
            raise ToolError("Give text='bücher.example' or text='xn--bcher-kva.example'.")
        host = text
        if "://" in text or "/" in text or "@" in text:
            info = _parse(text)
            host = info["host"]
        host = host.lower()
        if not host or len(host) > 253 * 4:
            raise ToolError("No host name found.")
        ascii_labels, errors = [], []
        unicode_host = _to_unicode(host)
        for label in unicode_host.split("."):
            if label.isascii():
                ascii_labels.append(label)
                continue
            try:
                ascii_labels.append(label.encode("idna").decode("ascii"))
            except UnicodeError as exc:
                ascii_labels.append(label)
                errors.append(f"{label!r}: {clip(exc, 100)}")
        ascii_host = ".".join(ascii_labels)
        direction = ("to_ascii" if not host.isascii() else "to_unicode" if unicode_host != host else "unchanged")
        out: Dict[str, Any] = {"input": clip(text, 300), "unicode": unicode_host, "ascii": ascii_host,
                               "direction": direction, **_host_report(unicode_host)}
        hints = []
        if out.get("mixed_script_labels"):
            hints.append("Mixed scripts in one label: possible homograph attack.")
        if out.get("looks_like"):
            hints.append(f"Lookalike characters: imitates {out['looks_like']!r}.")
        if out.get("invisible_characters"):
            hints.append("Invisible characters in the host.")
        out["hints"] = hints
        if errors:
            out["errors"] = errors
        out["note"] = "Uses Python's IDNA 2003 codec; browsers use UTS 46/IDNA 2008, which differ for a few "\
                      "characters (e.g. 'ß', final sigma, joiners)."
        return out
