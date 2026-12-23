"""Azure subscription quotas and VM size availability, for what the plan adds.

The pipeline signs in with the service connection and saves, per region of the plan (AZURE_DATA_DIR):
  usage-compute-<region>.json   az vm list-usage          vCPUs per family and in total, VM count
  usage-network-<region>.json   az network list-usages    networks, public IPs, NSGs and so on
  skus-<region>.json            az vm list-skus           each VM size: family, vCPUs, memory, restrictions
Without AZURE_DATA_DIR (e.g. on GitHub) the section is left out.

python -m provisionguard.azure_quotas locations plan.json   prints the plan's regions, for the pipeline.
"""
from __future__ import annotations

import json
import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .aws_quotas import WARN_RATIO, _num, _status
from .plan_parser import ResourceChange, azure_locations, load_plan, resource_changes
from .report import FAIL, INFO, OK, WARN, Section, count

VM_TYPES = ("azurerm_linux_virtual_machine", "azurerm_windows_virtual_machine")
NETWORK_QUOTAS = {  # resource type -> name of the quota in az network list-usages
    "azurerm_virtual_network": "VirtualNetworks",
    "azurerm_public_ip": "PublicIPAddresses",
    "azurerm_network_security_group": "NetworkSecurityGroups",
    "azurerm_network_interface": "NetworkInterfaces",
    "azurerm_route_table": "RouteTables",
    "azurerm_lb": "LoadBalancers",
    "azurerm_application_gateway": "ApplicationGateways",
}


def data_dir() -> Optional[Path]:
    folder = os.environ.get("AZURE_DATA_DIR", "").strip()
    return Path(folder) if folder else None


def _load(kind: str, region: str) -> Optional[List[Dict[str, Any]]]:
    folder = data_dir()
    path = folder / f"{kind}-{region}.json" if folder else None
    if not path or not path.exists() or not path.stat().st_size:
        return None
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, list) else None


def skus(region: str) -> Optional[Dict[str, Dict[str, Any]]]:
    """VM sizes offered in the region, by lower-case name; None when the list wasn't saved."""
    data = _load("skus", region)
    if data is None:
        return None
    return {str(s.get("name", "")).lower(): s for s in data if s.get("resourceType", "virtualMachines") ==
            "virtualMachines"}


def capability(sku: Dict[str, Any], name: str) -> Optional[float]:
    for item in sku.get("capabilities") or []:
        if item.get("name") == name:
            try:
                return float(item.get("value"))
            except (TypeError, ValueError):
                return None
    return None


def restriction(sku: Dict[str, Any], region: str, zone: Optional[str]) -> str:
    """Why this subscription can't use the size here, or "" if it can."""
    for item in sku.get("restrictions") or []:
        info = item.get("restrictionInfo") or {}
        locations = [str(x).lower() for x in (info.get("locations") or item.get("values") or [])]
        if region not in locations:
            continue
        if item.get("type") == "Location":
            return "not available to this subscription here" + (
                f" ({item['reasonCode']})" if item.get("reasonCode") else "")
        if item.get("type") == "Zone" and zone and zone in [str(z) for z in info.get("zones") or []]:
            return f"not available in zone {zone}"
    return ""


def _usage(rows: Optional[List[Dict[str, Any]]]) -> Dict[str, Tuple[float, float, str]]:
    """Quota name -> (in use, limit, readable name)."""
    found = {}
    for row in rows or []:
        name = row.get("name") or {}
        try:
            found[str(name.get("value"))] = (float(row.get("currentValue") or 0), float(row.get("limit") or 0),
                                             str(name.get("localizedValue") or name.get("value")))
        except (TypeError, ValueError):
            continue
    return found


def _sign(change: ResourceChange) -> int:
    return {"create": 1, "delete": -1}.get(change.action, 0)


def _region(change: ResourceChange) -> str:
    return str(change.values.get("location") or "").replace(" ", "").lower()


def azure_quota_review(plan: Dict, changes: List[ResourceChange]) -> Optional[Section]:
    if data_dir() is None:
        return None
    title = "📊 Service quotas"
    adds: Dict[Tuple[str, str], float] = defaultdict(float)  # (region, quota name) -> added by this PR
    size_rows, size_problems, missing = [], 0, set()
    for change in (c for c in changes if c.is_azure):
        region = _region(change)
        if change.type in NETWORK_QUOTAS and _sign(change):
            adds[(region, f"network:{NETWORK_QUOTAS[change.type]}")] += _sign(change)
        if change.type not in VM_TYPES or change.action == "no-op":
            continue
        offered = skus(region)
        if offered is None:
            missing.add(region)
            continue
        size = str(change.values.get("size") or "")
        sku = offered.get(size.lower())
        if sku is None:
            size_rows.append(f"| `{change.address}` | {size} | {region} | 🔴 not offered in {region} |")
            size_problems += 1
            continue
        problem = restriction(sku, region, str(change.values.get("zone") or "") or None)
        if problem:
            size_problems += 1
        size_rows.append(f"| `{change.address}` | {size} | {region} | {'🔴 ' + problem if problem else '✅ available'} |")
        vcpus = capability(sku, "vCPUs") or 0
        before = change.before or {}
        delta = _sign(change)
        if change.action == "update" and before.get("size") and before.get("size") != size:
            old = offered.get(str(before["size"]).lower())
            vcpus_delta = vcpus - ((capability(old, "vCPUs") or 0) if old else 0)
            delta = 0
        else:
            vcpus_delta = vcpus * delta
        adds[(region, "compute:cores")] += vcpus_delta
        if sku.get("family"):
            adds[(region, f"compute:{sku['family']}")] += vcpus_delta
        adds[(region, "compute:virtualMachines")] += delta

    rows, failing, warning = [], 0, 0
    for region in sorted({r for r, _ in adds}):
        usage = {f"compute:{k}": v for k, v in _usage(_load("usage-compute", region)).items()}
        usage.update({f"network:{k}": v for k, v in _usage(_load("usage-network", region)).items()})
        if not usage:
            missing.add(region)
            continue
        for (r, key), added in sorted(adds.items()):
            if r != region or not added or key not in usage:
                continue
            used, limit, name = usage[key]
            after = used + added
            status = _status(after, limit) if limit > 0 else ("🔴 will fail on apply" if after > 0 else "✅")
            failing += status.startswith("🔴")
            warning += status.startswith("⚠️")
            rows.append(f"| {name} | {region} | {_num(used)} | {added:+g} | **{_num(after)}** | {_num(limit)} "
                        f"| {status} |")

    parts = []
    if failing or size_problems:
        problems = [f"{count(failing, 'quota')} will be exceeded"] if failing else []
        problems += [f"{count(size_problems, 'VM size')} can't be used"] if size_problems else []
        parts.append(f"🔴 **{' and '.join(problems)}**: `terraform apply` will fail. Request a quota increase or "
                     "choose another size or region before merging.")
    elif warning:
        parts.append(f"⚠️ **{count(warning, 'quota')} close to the limit** after this change")
    elif rows or size_rows:
        parts.append(f"✅ Every quota this change uses stays under {WARN_RATIO:.0%} of the limit, and every VM size "
                     "is available")
    else:
        parts.append("This change doesn't add anything the checked quotas count.")
    if rows:
        parts.append("| Quota | Region | In use | This PR | After | Limit | Status |\n"
                     "|---|---|---:|---:|---:|---:|---|\n" + "\n".join(rows))
    if size_rows:
        parts.append("| VM | Size | Region | Status |\n|---|---|---|---|\n" + "\n".join(size_rows))
    if missing:
        parts.append(f"⚠️ Couldn't read the usage or VM sizes for {', '.join(sorted(missing))} (see the pipeline log)")
    parts.append("<sub>Live values from the Azure subscription. Usage is subscription-wide, so other teams count "
                 "too.</sub>")
    body = "\n\n".join(parts)
    if failing or size_problems:
        reasons = ([f"{count(failing, 'Azure quota')} will be exceeded on apply"] if failing else []) + (
            [f"{count(size_problems, 'VM size')} not available to the subscription"] if size_problems else [])
        return Section(title, body, FAIL, score="🔴 " + " · ".join(reasons), reasons=reasons)
    if warning or missing:
        reasons = [f"{count(warning, 'quota')} near the limit"] if warning else []
        reasons += ["couldn't read the Azure usage"] if missing else []
        return Section(title, body, WARN, score="⚠️ " + " · ".join(reasons), reasons=reasons)
    if rows or size_rows:
        return Section(title, body, OK, score=f"✅ {count(len(rows), 'quota')} under {WARN_RATIO:.0%}")
    return Section(title, body, INFO)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "locations":
        print("\n".join(azure_locations(resource_changes(load_plan(sys.argv[2])))))
    else:
        sys.exit("usage: python -m provisionguard.azure_quotas locations plan.json")
