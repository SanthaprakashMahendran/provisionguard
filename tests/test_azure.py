"""How the checks behave on a plan for Azure instead of AWS."""
import os
import unittest
from unittest import mock

from provisionguard import main
from provisionguard.existing import existing_review
from provisionguard.plan_parser import ResourceChange, azure_locations, azure_only
from provisionguard.report import FAIL, OK, Section
from provisionguard.tagging import check_tags

POLICY = {"required_tags": ["owner", "cost-center"], "allowed_values": {"environment": ["dev", "prod"]}}


def resource(address, after=None, actions=("create",), before=None):
    rtype, name = address.split(".")
    return ResourceChange(address, rtype, name, list(actions), before, after or {}, {})


class PlanTest(unittest.TestCase):
    def test_azure_only(self):
        vnet, vpc = resource("azurerm_virtual_network.hub"), resource("aws_vpc.main")
        self.assertTrue(azure_only({}, [vnet, resource("random_id.x")]))
        self.assertFalse(azure_only({}, [vnet, vpc]))
        self.assertFalse(azure_only({}, [vpc]))
        self.assertFalse(azure_only({}, []))
        # A plan without resources is recognised by its provider.
        self.assertTrue(azure_only({"configuration": {"provider_config": {"azurerm": {"name": "azurerm"}}}}, []))

    def test_locations(self):
        changes = [resource("azurerm_virtual_network.a", {"location": "UK South"}),
                   resource("azurerm_virtual_network.b", {"location": "uksouth"}),
                   resource("azurerm_recovery_services_vault.c", {"location": "ukwest"}), resource("azurerm_subnet.d")]
        self.assertEqual(azure_locations(changes), ["uksouth", "ukwest"])


class TaggingTest(unittest.TestCase):
    def problems(self, after):
        return [p.problems for p in check_tags({}, [resource("azurerm_key_vault.a", after)], POLICY)]

    def test_missing_tags(self):
        self.assertEqual(self.problems({"tags": {"owner": "x"}}), [["missing `cost-center`"]])
        self.assertEqual(self.problems({"tags": None}), [["missing `owner`", "missing `cost-center`"]])

    def test_resources_without_tags_are_skipped(self):
        self.assertEqual(self.problems({"name": "snet-servers"}), [])

    def test_tag_names_ignore_case_but_values_are_checked(self):
        self.assertEqual(self.problems({"tags": {"Owner": "x", "Cost-Center": "y"}}), [])
        self.assertEqual(self.problems({"tags": {"owner": "x", "cost-center": "y", "Environment": "test"}}),
                         [["`environment = \"test\"` is not one of dev, prod"]])


class ReviewTest(unittest.TestCase):
    def test_replacing_a_vpn_gateway_blocks_the_merge(self):
        change = resource("azurerm_virtual_network_gateway.vpn", {"type": "Vpn"}, ("delete", "create"), {"type": "Vpn"})
        section = existing_review({}, [change])
        self.assertEqual(section.status, FAIL)
        self.assertIn("every VPN connection through it goes down", section.body)

    def test_unchecked_names_are_not_reported_as_a_pass(self):
        body = existing_review({}, [resource("azurerm_key_vault.a")]).body
        self.assertNotIn("No name clashes", body)
        self.assertNotIn("AWS", body)

    def test_azure_versions_replace_the_aws_checks(self):
        fine = Section("🔒 Security", "fine", OK, "✅ fine")
        reviews = [("🔒 Security", lambda plan, changes: fine)]
        reviews += [r for r in main.REVIEWS if r[0] not in ("🔒 Security", "🏷️ Tagging")]  # these two read files
        plan = {"resource_changes": [{"mode": "managed", "address": "azurerm_key_vault.a", "type": "azurerm_key_vault",
                                      "name": "a", "change": {"actions": ["create"], "after": {"location": "uksouth"}}}]}
        with mock.patch.object(main, "REVIEWS", reviews), mock.patch.dict(os.environ, {}, clear=True):
            text = main.build_report(plan)
        self.assertNotIn("### 📏 Right-sizing", text)  # no Azure version yet
        self.assertNotIn("### 📊 Service quotas", text)  # the Azure version needs the pipeline's saved usage
        self.assertIn("Azure pay-as-you-go list prices", text)  # the Azure cost check, not the AWS one
        self.assertIn("`azurerm_key_vault` (per 10,000 operations)", text)
        self.assertIn("1 to create · uksouth", text)
        self.assertIn("Right-sizing isn't checked for Azure yet", text)
        self.assertNotIn("check failed", text)


if __name__ == "__main__":
    unittest.main()
