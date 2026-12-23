"""Estimate the monthly cost of the Azure resources in the plan, from Azure's public list prices.

The currency is USD unless provisionguard.yaml sets cost.currency (e.g. GBP).
"""
from __future__ import annotations

from collections import Counter
from typing import Callable, Dict, List, Optional, Tuple

from .aws_cost import CostLine
from .aws_pricing import HOURS_PER_MONTH
from .azure_pricing import AzurePrices
from .config import load_config
from .plan_parser import ResourceChange, azure_locations
from .report import INFO, Section, count

# Free on their own (some charge for data passing through, which no plan can know).
FREE_TYPES = {
    "azurerm_resource_group", "azurerm_virtual_network", "azurerm_subnet", "azurerm_network_security_group",
    "azurerm_network_security_rule", "azurerm_subnet_network_security_group_association", "azurerm_route_table",
    "azurerm_route", "azurerm_subnet_route_table_association", "azurerm_network_interface",
    "azurerm_network_interface_security_group_association", "azurerm_role_assignment", "azurerm_role_definition",
    "azurerm_user_assigned_identity", "azurerm_management_lock", "azurerm_local_network_gateway",
    "azurerm_firewall_policy", "azurerm_firewall_policy_rule_collection_group", "azurerm_backup_policy_vm",
    "azurerm_monitor_diagnostic_setting", "azurerm_key_vault_access_policy", "azurerm_resource_provider_registration",
    "azurerm_subnet_nat_gateway_association", "azurerm_virtual_machine_data_disk_attachment",
    "azurerm_policy_assignment", "azurerm_management_group", "azurerm_subscription_policy_assignment",
}

# Charged only by use, so the plan can't tell the cost: listed, not priced.
USAGE_BASED = {
    "azurerm_log_analytics_workspace": "per GB of logs ingested and kept",
    "azurerm_key_vault": "per 10,000 operations",
    "azurerm_recovery_services_vault": "per protected VM plus backup storage",
    "azurerm_storage_account": "per GB stored and per operation",
    "azurerm_virtual_network_peering": "per GB crossing the peering",
    "azurerm_private_dns_zone": "per zone and per million queries",
}

SYMBOLS = {"USD": "$", "GBP": "£", "EUR": "€"}
# Managed disk tiers: the smallest tier at least as big as the disk is what Azure bills.
TIER_SIZES = [(4, 1), (8, 2), (16, 3), (32, 4), (64, 6), (128, 10), (256, 15), (512, 20), (1024, 30), (2048, 40),
              (4096, 50), (8192, 60), (16384, 70), (32767, 80)]
DISK_PREFIX = {"Premium": "P", "StandardSSD": "E", "Standard": "S"}  # storage_account_type before the _LRS/_ZRS
DEFAULT_OS_DISK_GB = {"windows": 127, "linux": 30}  # sizes of the usual marketplace images


def currency() -> str:
    return str((load_config().get("cost") or {}).get("currency") or "USD").upper()


def money(amount: float, code: Optional[str] = None) -> str:
    code = code or currency()
    symbol = SYMBOLS.get(code)
    return f"{symbol}{amount:,.2f}" if symbol else f"{amount:,.2f} {code}"


def disk_tier(storage_type: str, size_gb: float) -> Optional[Tuple[str, str]]:
    """("P10", "LRS") for a 100 GB Premium_LRS disk; None for types not priced here (Premium v2, Ultra)."""
    kind, _, redundancy = storage_type.partition("_")
    prefix = DISK_PREFIX.get(kind)
    if not prefix or redundancy not in ("LRS", "ZRS"):
        return None
    number = next((n for gb, n in TIER_SIZES if size_gb <= gb), None)
    if number is None:
        return None
    if prefix == "S" and number < 4:
        number = 4  # Standard HDD starts at S4
    return f"{prefix}{number}", redundancy


def _disk_cost(region: str, storage_type: str, size_gb: float, prices: AzurePrices) -> Tuple[str, Optional[float]]:
    tier = disk_tier(storage_type, size_gb)
    if not tier:
        return f"{size_gb:g} GB {storage_type}", None
    return f"{size_gb:g} GB {storage_type} ({tier[0]})", prices.disk_monthly(region, *tier)


def vm_cost(change: ResourceChange, region: str, prices: AzurePrices) -> CostLine:
    values = change.values
    size = values.get("size") or "?"
    os_name = "windows" if "windows" in change.type else "linux"
    hybrid = values.get("license_type") in ("Windows_Server", "Windows_Client")
    os_disk = (values.get("os_disk") or [{}])[0]
    disk_gb = os_disk.get("disk_size_gb")
    notes = []
    if not disk_gb:
        disk_gb = DEFAULT_OS_DISK_GB[os_name]
        notes.append(f"OS disk size comes from the image, assumed {disk_gb} GB")
    if hybrid:
        notes.append("Azure Hybrid Benefit: your own Windows licence, so the Linux price")
    hourly = prices.vm_hourly(region, size, os_name == "windows" and not hybrid)
    disk_text, disk_monthly = _disk_cost(region, os_disk.get("storage_account_type") or "Premium_LRS", disk_gb, prices)
    details = f"{size} · {'Windows' if os_name == 'windows' else 'Linux'} · OS disk {disk_text}"
    if hourly is None or disk_monthly is None:
        return CostLine(change.address, details, None, "price not found")
    return CostLine(change.address, details, hourly * HOURS_PER_MONTH + disk_monthly, "; ".join(notes))


def managed_disk_cost(change: ResourceChange, region: str, prices: AzurePrices) -> CostLine:
    values = change.values
    text, monthly = _disk_cost(region, values.get("storage_account_type") or "?", values.get("disk_size_gb") or 0,
                               prices)
    return CostLine(change.address, text, monthly, "" if monthly is not None else "price not found")


def _fixed(service: str, meter: Callable[[Dict], Optional[str]], details: Callable[[Dict], str], note: str = ""):
    """An estimator for resources billed by the hour at a price set by their SKU."""
    def estimate(change: ResourceChange, region: str, prices: AzurePrices) -> CostLine:
        name = meter(change.values)
        hourly = prices.hourly(region, service, name) if name else None
        if name == "":
            return CostLine(change.address, details(change.values), 0.0, "free tier")
        if hourly is None:
            return CostLine(change.address, details(change.values), None, "price not found")
        return CostLine(change.address, details(change.values), hourly * HOURS_PER_MONTH, note)
    return estimate


def _bastion_meter(values: Dict) -> Optional[str]:
    sku = values.get("sku") or "Basic"
    return "" if sku == "Developer" else f"{sku} Gateway"


ESTIMATORS: Dict[str, Callable[[ResourceChange, str, AzurePrices], CostLine]] = {
    "azurerm_linux_virtual_machine": vm_cost,
    "azurerm_windows_virtual_machine": vm_cost,
    "azurerm_managed_disk": managed_disk_cost,
    "azurerm_firewall": _fixed("Azure Firewall", lambda v: f"{v.get('sku_tier') or 'Standard'} Deployment",
                               lambda v: f"{v.get('sku_tier') or 'Standard'} tier",
                               "plus a fee per GB processed"),
    "azurerm_bastion_host": _fixed("Azure Bastion", _bastion_meter, lambda v: f"{v.get('sku') or 'Basic'} SKU"),
    "azurerm_virtual_network_gateway": _fixed(
        "VPN Gateway", lambda v: v.get("sku") if (v.get("type") or "Vpn") == "Vpn" else None,
        lambda v: f"{v.get('type') or 'Vpn'} · {v.get('sku') or '?'}", "plus data transfer"),
    "azurerm_public_ip": _fixed("Virtual Network",
                                lambda v: f"{v.get('sku') or 'Standard'} IPv4 {v.get('allocation_method') or 'Static'}"
                                          " Public IP",
                                lambda v: f"{v.get('sku') or 'Standard'} · {v.get('allocation_method') or 'Static'}"),
}


def azure_cost_review(plan: Dict, changes: List[ResourceChange], prices: Optional[AzurePrices] = None) -> Section:
    code = currency()
    regions = azure_locations(changes)
    creating = [c for c in changes if c.is_azure and c.action in ("create", "update", "replace")]
    lines: List[CostLine] = []
    usage: Dict[str, str] = {}
    not_priced = set()
    for change in creating:
        estimator = ESTIMATORS.get(change.type)
        region = str(change.values.get("location") or "").replace(" ", "").lower()
        if estimator and region:
            prices = prices or AzurePrices(code)
            lines.append(estimator(change, region, prices))
        elif change.type in USAGE_BASED:
            usage[change.type] = USAGE_BASED[change.type]
        elif change.type not in FREE_TYPES:
            not_priced.add(change.type)

    total = sum(line.monthly for line in lines if line.monthly is not None)
    lines.sort(key=lambda line: line.monthly or 0, reverse=True)
    where = ", ".join(regions) or "Azure"
    parts = [f"**Estimated monthly cost: {money(total, code)}** for {count(len(lines), 'priced resource')} in {where}"]
    if lines:
        rows = "\n".join(f"| `{line.address}` | {line.details} | "
                         f"{money(line.monthly, code) if line.monthly is not None else 'n/a'} | {line.note} |"
                         for line in lines)
        parts.append(f"| Resource | Details | Monthly | Note |\n|---|---|---:|---|\n{rows}")
    if usage:
        parts.append("📈 Charged by use, so not in the total: "
                     + "; ".join(f"`{t}` ({why})" for t, why in sorted(usage.items())))
    if not_priced:
        parts.append("⏳ Not priced yet: " + ", ".join(f"`{t}`" for t in sorted(not_priced)))
    parts.append(f"<sub>Azure pay-as-you-go list prices in {code} × {HOURS_PER_MONTH} h/month, before any discounts, "
                 "reservations or savings plans.</sub>")
    counts = Counter(c.action for c in changes if c.action != "no-op")
    planned = ", ".join(f"{n} to {action}" for action, n in sorted(counts.items())) or "no changes"
    return Section("💰 Cost", "\n\n".join(parts), INFO, score=f"{money(total, code)}/month · {planned}")
