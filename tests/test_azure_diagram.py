import unittest

from provisionguard import azure_diagram
from provisionguard.diagram import render, to_dot
from tests.test_azure import resource


def ref(*addresses):
    return {"references": list(addresses)}


def landing_zone():
    """A hub and spoke: two networks peered, a subnet with an NSG, a Key Vault, and a role assignment."""
    changes = [
        resource("azurerm_resource_group.hub", {"name": "rg-hub"}),
        resource("azurerm_virtual_network.hub", {"name": "vnet-hub", "resource_group_name": "rg-hub",
                                                 "address_space": ["10.0.0.0/16"]}),
        resource("azurerm_virtual_network.spoke", {"name": "vnet-spoke", "resource_group_name": "rg-app",
                                                   "address_space": ["10.1.0.0/16"]}),
        resource("azurerm_subnet.app", {"name": "snet-app", "resource_group_name": "rg-app",
                                        "virtual_network_name": "vnet-spoke", "address_prefixes": ["10.1.1.0/24"]}),
        resource("azurerm_network_security_group.app", {"name": "nsg-app", "resource_group_name": "rg-app"}),
        resource("azurerm_subnet_network_security_group_association.app", {}),
        resource("azurerm_virtual_network_peering.hub_to_spoke", {"name": "hub-to-spoke",
                                                                   "resource_group_name": "rg-hub",
                                                                   "virtual_network_name": "vnet-hub"}),
        resource("azurerm_key_vault.main", {"name": "kv-main", "resource_group_name": "rg-hub"}),
        resource("azurerm_role_assignment.reader", {}),
    ]
    plan = {"configuration": {"root_module": {"resources": [
        {"address": "azurerm_subnet_network_security_group_association.app", "expressions": {
            "subnet_id": ref("azurerm_subnet.app.id", "azurerm_subnet.app"),
            "network_security_group_id": ref("azurerm_network_security_group.app.id",
                                             "azurerm_network_security_group.app")}},
        {"address": "azurerm_virtual_network_peering.hub_to_spoke", "expressions": {
            "virtual_network_name": ref("azurerm_virtual_network.hub.name", "azurerm_virtual_network.hub"),
            "remote_virtual_network_id": ref("azurerm_virtual_network.spoke.id", "azurerm_virtual_network.spoke"),
            "resource_group_name": ref("azurerm_resource_group.hub.name", "azurerm_resource_group.hub")}},
    ]}}}
    return plan, changes


class BuildTest(unittest.TestCase):
    def setUp(self):
        plan, self.changes = landing_zone()
        self.diagram = azure_diagram.build(plan, self.changes)
        self.labels = {n["id"]: n["label"] for n in self.diagram["nodes"]}

    def edge(self, a, b):
        """The edge between the boxes whose labels start with a and b, either way round."""
        ids = {next(i for i, label in self.labels.items() if label.startswith(text)): text for text in (a, b)}
        return next((e for e in self.diagram["edges"] if {e["from"], e["to"]} == set(ids)), None)

    def test_boxes_and_groups(self):
        self.assertEqual(sorted(self.labels.values()), [
            "Key Vault · kv-main", "NSG · nsg-app", "Subnet · snet-app · 10.1.1.0/24",
            "VNet · vnet-hub · 10.0.0.0/16", "VNet · vnet-spoke · 10.1.0.0/16"])
        self.assertEqual([g["label"] for g in self.diagram["groups"]],
                         ["Resource group · rg-app", "Resource group · rg-hub"])
        groups = {n["label"].split(" · ")[1]: n["group"] for n in self.diagram["nodes"]}
        self.assertEqual(groups["vnet-hub"], "rg-hub")
        self.assertEqual(groups["snet-app"], "rg-app")

    def test_lines(self):
        self.assertEqual(self.edge("VNet · vnet-spoke", "Subnet")["label"], "")  # from the known name
        nsg = self.edge("NSG", "Subnet")  # association, from the code's references
        self.assertEqual((nsg["label"], nsg["both"], self.labels[nsg["from"]]), ("NSG", False, "NSG · nsg-app"))
        peering = self.edge("VNet · vnet-hub", "VNet · vnet-spoke")
        self.assertEqual((peering["label"], peering["both"]), ("peering", True))
        self.assertIsNone(self.edge("Key Vault", "VNet · vnet-hub"))

    def test_renders_both_ways(self):
        mermaid, dot = render(self.diagram, self.changes), to_dot(self.diagram, self.changes)
        self.assertIn("<-->|peering|", mermaid)
        self.assertIn('subgraph cluster_g1 {', dot)
        self.assertIn('label="Resource group · rg-app";', dot)
        self.assertRegex(dot, r'n\d+ -> n\d+ \[label="peering", dir=both\];')
        self.assertIn('fillcolor="#dafbe1"', dot)  # created: green

    def test_without_configuration(self):
        """A plan without the configuration section still draws what the known names give."""
        diagram = azure_diagram.build({}, self.changes)
        self.assertEqual(len(diagram["edges"]), 1)  # only spoke -> subnet, from virtual_network_name

    def test_many_resources_collapse(self):
        subnets = [resource(f'azurerm_subnet.spoke["s{i}"]', {"name": f"snet-{i}", "resource_group_name": "rg"})
                   for i in range(25)]
        diagram = azure_diagram.build({}, subnets + [resource("azurerm_key_vault.kv", {"name": "kv"})])
        self.assertEqual(sorted(n["label"] for n in diagram["nodes"]), ["Key Vault · kv", "Subnet · spoke ×25"])
        self.assertEqual(len(diagram["nodes"][0]["resources"]), 25)
        self.assertEqual(diagram["omitted"], 0)

    def test_nothing_azure(self):
        self.assertIsNone(azure_diagram.build({}, [resource("aws_vpc.main")]))

    def test_text_that_would_break_dot(self):
        change = resource("azurerm_key_vault.kv", {"name": 'kv"x\\y'})
        dot = to_dot(azure_diagram.build({}, [change]), [change])
        self.assertIn('label="Key Vault · kvxy"', dot)


if __name__ == "__main__":
    unittest.main()
