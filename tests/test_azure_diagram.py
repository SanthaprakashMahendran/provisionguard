import os
import tempfile
import unittest
from unittest import mock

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
        self.groups = {g["id"]: g for g in self.diagram["groups"]}

    def node(self, text):
        return next(n for n in self.diagram["nodes"] if n["label"].startswith(text))

    def edge(self, a, b):
        return next((e for e in self.diagram["edges"] if {e["from"], e["to"]} == {a, b}), None)

    def test_boxes_and_groups(self):
        self.assertEqual(sorted(self.labels.values()), [
            "Key Vault · kv-main", "NSG · nsg-app", "Subnet · snet-app · 10.1.1.0/24",
            "VNet · vnet-hub · 10.0.0.0/16"])  # the spoke has a subnet, so it is drawn as a box around it
        spoke = next(g for g in self.groups.values() if g.get("kind") == "network")
        self.assertEqual((spoke["label"], spoke["parent"], spoke["resources"]),
                         ("VNet · vnet-spoke · 10.1.0.0/16", "rg-app", ["azurerm_virtual_network.spoke"]))
        self.assertEqual(self.node("Subnet")["group"], spoke["id"])
        self.assertEqual(self.groups["rg-hub"]["parent"], "azure")
        self.assertEqual(self.groups["azure"]["kind"], "region")
        self.assertEqual(self.node("Key Vault")["icon"], "security/key-vaults.png")

    def test_lines(self):
        spoke = next(g["id"] for g in self.groups.values() if g.get("kind") == "network")
        hub, subnet, nsg = (self.node(text)["id"] for text in ("VNet", "Subnet", "NSG"))
        self.assertIsNone(self.edge(spoke, subnet))  # it's inside the box instead
        self.assertEqual(self.edge(nsg, subnet), {"from": nsg, "to": subnet, "label": "protects", "both": False})
        peering = self.edge(hub, spoke)
        self.assertEqual((peering["label"], peering["both"]), ("peering", True))
        self.assertEqual(len(self.diagram["edges"]), 2)

    def test_renders_both_ways(self):
        mermaid, dot = render(self.diagram, self.changes), to_dot(self.diagram, self.changes)
        self.assertRegex(mermaid, r"n\d+ <-->\|peering\| g\d+")  # Mermaid draws a line to a group itself
        self.assertIn('subgraph cluster_g1 {', dot)
        self.assertIn("<B>Resource group</B>  rg-app", dot)
        self.assertRegex(dot, r'n\d+ -> n\d+ \[label="peering", lhead=cluster_g\d+, dir=both')
        self.assertIn('BORDER="2" COLOR="#1a7f37"', dot)  # created: green border
        self.assertNotIn("<IMG", dot)  # no icons installed

    def test_icons(self):
        with tempfile.TemporaryDirectory() as folder:
            os.makedirs(os.path.join(folder, "security"))
            open(os.path.join(folder, "security", "key-vaults.png"), "wb").close()
            with mock.patch.dict(os.environ, {"PROVISIONGUARD_ICONS": folder}):
                dot = to_dot(self.diagram, self.changes)
                self.assertIn(f'<IMG SRC="{folder}/security/key-vaults.png" SCALE="TRUE"/>', dot)
                self.assertEqual(dot.count("<IMG"), 1)  # icons that aren't there are left out
                ai_box = {k: v for k, v in self.node("Key Vault").items() if k != "icon"}  # Claude names no icons
                self.assertIn("<IMG", to_dot(dict(self.diagram, nodes=[ai_box]), self.changes))
                node = dict(self.node("NSG"), icon="../../etc/passwd")
                self.assertNotIn("<IMG", to_dot(dict(self.diagram, nodes=[node]), self.changes))

    def test_without_configuration(self):
        """A plan without the configuration section still draws what the known names give."""
        diagram = azure_diagram.build({}, self.changes)
        self.assertEqual(diagram["edges"], [])
        self.assertEqual(sum(g.get("kind") == "network" for g in diagram["groups"]), 1)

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
        change = resource("azurerm_key_vault.kv", {"name": 'kv<b>"&'})
        dot = to_dot(azure_diagram.build({}, [change]), [change])
        self.assertIn(">kvb&amp;</FONT>", dot)  # < > and quotes removed, & escaped


if __name__ == "__main__":
    unittest.main()
