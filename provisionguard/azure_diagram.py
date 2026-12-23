"""Draw an Azure change from the plan alone, without AI.

Drawn the way Azure architecture diagrams are: a frame for the region, a dashed box per resource group, each
virtual network as a box with its subnets inside, and an icon per resource. Lines come from what refers to what:
an NSG association becomes a line from the NSG to its subnet, a peering a line between two networks.

Values known at plan time are used first (a subnet's virtual_network_name), and the plan's configuration section
(the references in the code) fills in IDs that only exist after apply.

The result has the same shape as the AI's diagram, so diagram.py validates and renders both the same way.
"""
from __future__ import annotations

import re
from collections import Counter, OrderedDict
from typing import Any, Dict, List, Optional, Tuple

from .plan_parser import ResourceChange

MAX_NODES = 20

FRIENDLY = {
    "azurerm_virtual_network": "VNet", "azurerm_subnet": "Subnet", "azurerm_network_security_group": "NSG",
    "azurerm_key_vault": "Key Vault", "azurerm_log_analytics_workspace": "Log Analytics",
    "azurerm_recovery_services_vault": "Backup vault", "azurerm_firewall": "Firewall",
    "azurerm_firewall_policy": "Firewall policy", "azurerm_virtual_network_gateway": "VPN gateway",
    "azurerm_local_network_gateway": "On-premises network", "azurerm_virtual_network_gateway_connection": "VPN link",
    "azurerm_express_route_circuit": "ExpressRoute", "azurerm_public_ip": "Public IP",
    "azurerm_route_table": "Route table", "azurerm_private_endpoint": "Private endpoint",
    "azurerm_private_dns_zone": "Private DNS", "azurerm_storage_account": "Storage",
    "azurerm_linux_virtual_machine": "VM", "azurerm_windows_virtual_machine": "VM",
    "azurerm_network_interface": "NIC", "azurerm_kubernetes_cluster": "AKS", "azurerm_bastion_host": "Bastion",
    "azurerm_nat_gateway": "NAT gateway", "azurerm_application_gateway": "App gateway",
    "azurerm_mssql_server": "SQL server", "azurerm_user_assigned_identity": "Identity",
}

# Icons from the Azure set in the diagrams package (MIT), relative to its resources/azure folder.
# The review pipeline downloads them; without them the boxes are drawn without icons.
ICONS = {
    "azurerm_resource_group": "general/resource-groups.png",
    "azurerm_virtual_network": "networking/virtual-networks.png", "azurerm_subnet": "networking/subnet.png",
    "azurerm_network_security_group": "networking/network-security-groups.png",
    "azurerm_key_vault": "security/key-vaults.png",
    "azurerm_log_analytics_workspace": "managementgovernance/log-analytics-workspaces.png",
    "azurerm_recovery_services_vault": "managementgovernance/recovery-services-vaults.png",
    "azurerm_firewall": "networking/firewalls.png", "azurerm_firewall_policy": "networking/azure-firewall-policy.png",
    "azurerm_virtual_network_gateway": "networking/virtual-network-gateways.png",
    "azurerm_local_network_gateway": "networking/local-network-gateways.png",
    "azurerm_express_route_circuit": "networking/expressroute-circuits.png",
    "azurerm_public_ip": "networking/public-ip-addresses.png", "azurerm_route_table": "networking/route-tables.png",
    "azurerm_private_endpoint": "other/private-endpoints.png",
    "azurerm_private_dns_zone": "network/dns-private-zones.png",
    "azurerm_storage_account": "storage/storage-accounts.png", "azurerm_linux_virtual_machine": "compute/vm.png",
    "azurerm_windows_virtual_machine": "compute/vm.png",
    "azurerm_network_interface": "networking/network-interfaces.png",
    "azurerm_kubernetes_cluster": "containers/kubernetes-services.png",
    "azurerm_bastion_host": "networking/bastions.png", "azurerm_nat_gateway": "networking/nat.png",
    "azurerm_application_gateway": "networking/application-gateways.png",
    "azurerm_mssql_server": "databases/sql-server.png",
    "azurerm_user_assigned_identity": "identity/managed-identities.png",
}

# Resources that only connect two others: drawn as a line between them, with a label.
CONNECTORS: Dict[str, Tuple[str, str, str, bool]] = {  # type -> (from attribute, to attribute, label, both ways)
    "azurerm_virtual_network_peering": ("virtual_network_name", "remote_virtual_network_id", "peering", True),
    "azurerm_subnet_network_security_group_association": ("network_security_group_id", "subnet_id", "protects",
                                                           False),
    "azurerm_subnet_route_table_association": ("route_table_id", "subnet_id", "routes", False),
    "azurerm_subnet_nat_gateway_association": ("nat_gateway_id", "subnet_id", "outbound", False),
    "azurerm_network_interface_security_group_association": ("network_security_group_id", "network_interface_id",
                                                             "protects", False),
    "azurerm_private_dns_zone_virtual_network_link": ("private_dns_zone_name", "virtual_network_id", "DNS link", False),
    "azurerm_virtual_network_gateway_connection": ("virtual_network_gateway_id", "local_network_gateway_id",
                                                   "VPN", True),
}

# Not drawn at all: settings of other resources rather than parts of the architecture.
HIDDEN_PREFIXES = ("azurerm_role_", "azurerm_monitor_", "azurerm_management_lock", "azurerm_key_vault_access_policy",
                   "azurerm_resource_provider", "azurerm_backup_policy", "azurerm_key_vault_secret",
                   "azurerm_key_vault_key")
SKIP_ATTRIBUTES = {"resource_group_name", "location", "tenant_id", "name"}


def _config_address(address: str) -> str:
    """azurerm_subnet.hub["GatewaySubnet"] -> azurerm_subnet.hub"""
    return re.sub(r"\[[^\]]*\]$", "", address)


def _references(plan: Dict[str, Any]) -> Dict[str, Dict[str, List[str]]]:
    """For each root-module resource, the resources each attribute refers to, from the plan's configuration."""
    found: Dict[str, Dict[str, List[str]]] = {}

    def collect(value: Any, into: List[str]) -> None:
        if isinstance(value, dict):
            into.extend(value.get("references") or [])
            for inner in value.values():
                if isinstance(inner, (dict, list)):
                    collect(inner, into)
        elif isinstance(value, list):
            for item in value:
                collect(item, into)

    for resource in plan.get("configuration", {}).get("root_module", {}).get("resources", []):
        per_attribute: Dict[str, List[str]] = {}
        for attribute, expression in (resource.get("expressions") or {}).items():
            refs: List[str] = []
            collect(expression, refs)
            if refs:
                per_attribute[attribute] = refs
        found[resource.get("address", "")] = per_attribute
    return found


def _label(change: ResourceChange) -> str:
    kind = FRIENDLY.get(change.type, change.type.replace("azurerm_", "").replace("_", " "))
    name = change.values.get("name") if isinstance(change.values.get("name"), str) else change.name
    detail = change.values.get("address_space") or change.values.get("address_prefixes") or []
    detail = ", ".join(detail) if isinstance(detail, list) else ""
    return f"{kind} · {name}" + (f" · {detail}" if detail else "")


class _Resolver:
    """Finds the drawn resources an attribute points at."""

    def __init__(self, drawn: List[ResourceChange], plan: Dict[str, Any]):
        self.by_address = {c.address: c for c in drawn}
        self.by_config: Dict[str, List[ResourceChange]] = {}
        for c in drawn:
            self.by_config.setdefault(_config_address(c.address), []).append(c)
        self.by_name: Dict[str, List[ResourceChange]] = {}
        for c in drawn:
            if isinstance(c.values.get("name"), str):
                self.by_name.setdefault(c.values["name"], []).append(c)
        self.references = _references(plan)

    def _from_reference(self, reference: str, owner: ResourceChange) -> List[ResourceChange]:
        candidate = reference
        while candidate:
            if candidate in self.by_address:
                return [self.by_address[candidate]]
            if candidate in self.by_config:
                matches = self.by_config[candidate]
                if len(matches) == 1:
                    return matches
                same_key = owner.address[len(_config_address(owner.address)):]  # e.g. ["app"] for for_each
                keyed = [m for m in matches if same_key and m.address.endswith(same_key)]
                return keyed or matches
            if "." not in candidate:
                return []
            candidate = candidate.rsplit(".", 1)[0]
        return []

    def targets(self, owner: ResourceChange, attribute: str) -> List[ResourceChange]:
        value = owner.values.get(attribute)
        if isinstance(value, str) and value and attribute.endswith("_name") and value in self.by_name:
            return [c for c in self.by_name[value] if c is not owner]
        for reference in self.references.get(_config_address(owner.address), {}).get(attribute, []):
            found = [c for c in self._from_reference(reference, owner) if c is not owner]
            if found:
                return found
        return []

    def attributes(self, owner: ResourceChange) -> List[str]:
        """Attributes that may point at other resources: from the code, or known *_name values."""
        from_code = list(self.references.get(_config_address(owner.address), {}))
        known = [k for k, v in owner.values.items() if k.endswith("_name") and isinstance(v, str)]
        return [a for a in dict.fromkeys(from_code + known) if a not in SKIP_ATTRIBUTES]


def build(plan: Dict[str, Any], changes: List[ResourceChange]) -> Optional[Dict[str, Any]]:
    """A diagram in the AI's shape (groups, nodes, edges), or None when there is nothing Azure to draw."""
    azure = [c for c in changes if c.is_azure]
    if not azure:
        return None
    drawn = [c for c in azure if c.type != "azurerm_resource_group" and c.type not in CONNECTORS
             and not c.type.startswith(HIDDEN_PREFIXES)]
    resolver = _Resolver(drawn, plan)

    # Too many boxes: show each for_each/count block as one box ("Subnet ×5") before cutting anything.
    blocks = Counter(_config_address(c.address) for c in drawn)
    collapse = len(drawn) > MAX_NODES
    node_of: Dict[str, str] = {}  # resource address -> node id
    nodes: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
    for change in drawn:
        block = _config_address(change.address)
        key = block if collapse and blocks[block] > 1 else change.address
        if key not in nodes:
            group = change.values.get("resource_group_name")
            label = _label(change)
            if key == block and blocks[block] > 1:
                label = f"{FRIENDLY.get(change.type, change.type)} · {block.rsplit('.', 1)[-1]} ×{blocks[block]}"
            nodes[key] = {"id": f"r{len(nodes) + 1}", "label": label, "group": group if isinstance(group, str) else "",
                          "external": False, "resources": [], "icon": ICONS.get(change.type, "")}
        nodes[key]["resources"].append(change.address)
        node_of[change.address] = nodes[key]["id"]

    # A virtual network with subnets is drawn as a box around them, rather than as a box of its own.
    by_id = {n["id"]: n for n in nodes.values()}
    vnet_groups: Dict[str, Dict[str, Any]] = {}  # node id of the network -> its group
    for change in (c for c in drawn if c.type == "azurerm_subnet"):
        networks = [t for t in resolver.targets(change, "virtual_network_name") if t.type == "azurerm_virtual_network"]
        vnet_id, subnet_id = node_of.get(networks[0].address) if networks else None, node_of[change.address]
        if not vnet_id or vnet_id == subnet_id:
            continue
        vnet = by_id[vnet_id]
        group = vnet_groups.setdefault(vnet_id, {"id": f"vnet-{vnet_id}", "label": vnet["label"], "kind": "network",
                                                 "parent": vnet["group"], "icon": vnet["icon"],
                                                 "resources": vnet["resources"]})
        by_id[subnet_id]["group"] = group["id"]
    nodes = OrderedDict((k, n) for k, n in nodes.items() if n["id"] not in vnet_groups)

    def endpoint(address: str) -> Optional[str]:
        nid = node_of.get(address)
        return vnet_groups[nid]["id"] if nid in vnet_groups else nid

    edges: "OrderedDict[Tuple[str, str], Dict[str, Any]]" = OrderedDict()

    def add_edge(a: Optional[str], b: Optional[str], label: str = "", both: bool = False) -> None:
        if not a or not b or a == b or (b, a) in edges or (a, b) in edges:
            return
        if a.startswith("vnet-") and by_id.get(b, {}).get("group") == a:
            return  # a subnet inside its own network needs no line
        edges[(a, b)] = {"from": a, "to": b, "label": label, "both": both}

    for change in drawn:  # a resource that refers to another hangs off it: subnet -> NIC -> VM
        for attribute in resolver.attributes(change):
            for target in resolver.targets(change, attribute):
                add_edge(endpoint(target.address), endpoint(change.address))
    for change in (c for c in azure if c.type in CONNECTORS):
        source, target, label, both = CONNECTORS[change.type]
        for a in resolver.targets(change, source):
            for b in resolver.targets(change, target):
                add_edge(endpoint(a.address), endpoint(b.address), label, both)

    locations = sorted({c.values["location"] for c in azure if isinstance(c.values.get("location"), str)})
    region = {"id": "azure", "label": " · ".join(["Azure", *locations]), "parent": "", "kind": "region"}
    used_groups = {n["group"] for n in nodes.values() if n["group"] and not n["group"].startswith("vnet-")}
    used_groups |= {g["parent"] for g in vnet_groups.values() if g["parent"]}
    groups = [region] + [{"id": name, "label": f"Resource group · {name}", "parent": "azure", "kind": "resource_group",
                          "icon": ICONS["azurerm_resource_group"]} for name in sorted(used_groups)]
    groups += [dict(g, parent=g["parent"] or "azure") for g in vnet_groups.values()]
    for node in nodes.values():
        node["group"] = node["group"] or "azure"
    omitted = max(0, len(nodes) - MAX_NODES)
    return {
        "summary": "",
        "groups": groups,
        "nodes": list(nodes.values())[:MAX_NODES],
        "edges": list(edges.values()),
        "omitted": omitted,
    }
