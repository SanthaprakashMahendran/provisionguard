import os
import tempfile
import unittest
from unittest import mock

from provisionguard import main
from provisionguard.design import check_design, design_review
from provisionguard.plan_parser import ResourceChange
from provisionguard.report import FAIL, OK, WARN

POLICY = {
    "regions": {"allowed": ["uksouth", "UK West"]},
    "naming": {
        "azurerm_resource_group": "rg-[a-z]+-(uksouth|ukwest)",
        "azurerm_network_security_group": {"pattern": "nsg-[a-z]+-(uksouth|ukwest)", "example": "nsg-web-uksouth"},
    },
    "settings": {
        "azurerm_recovery_services_vault": {"storage_mode_type": "GeoRedundant"},
        "azurerm_key_vault": {"purge_protection_enabled": True, "sku_name": ["standard", "premium"]},
    },
}


def azure(address, values, actions=("create",), unknown=None):
    type_, name = address.split(".")[:2]
    return ResourceChange(address, type_, name, list(actions), None, values, unknown or {})


def good():
    return [
        azure("azurerm_resource_group.hub", {"name": "rg-hub-uksouth", "location": "uksouth"}),
        azure("azurerm_network_security_group.web", {"name": "nsg-web-ukwest", "location": "UK West"}),
        azure("azurerm_recovery_services_vault.this", {"name": "rsv", "location": "uksouth",
                                                       "storage_mode_type": "GeoRedundant"}),
        azure("azurerm_key_vault.this", {"name": "kv", "location": "uksouth", "purge_protection_enabled": True,
                                         "sku_name": "premium"}),
    ]


class CheckTest(unittest.TestCase):
    def test_a_design_that_is_followed(self):
        self.assertEqual(check_design({}, good(), POLICY), [])

    def test_region_outside_the_design_blocks(self):
        changes = [azure("azurerm_resource_group.dr", {"name": "rg-dr-uksouth", "location": "West Europe"})]
        [problem] = check_design({}, changes, POLICY)
        self.assertEqual((problem.rule, problem.found, problem.blocking), ("Region", "`West Europe`", True))
        self.assertEqual(problem.expected, "`uksouth`, `ukwest`")

    def test_aws_region_is_checked_once(self):
        changes = [ResourceChange("aws_vpc.main", "aws_vpc", "main", ["create"], None, {"cidr_block": "x"}, {})]
        plan = {"variables": {"aws_region": {"value": "us-east-1"}}}
        [problem] = check_design(plan, changes, {"regions": {"allowed": ["eu-west-2"]}})
        self.assertEqual((problem.address, problem.found), ("provider `aws`", "`us-east-1`"))

    def test_resources_without_a_region_are_not_aws(self):
        """random_password, null_resource and the like have no region: an Azure plan using them isn't an AWS one."""
        changes = good() + [ResourceChange("random_password.vm", "random_password", "vm", ["create"], None, {}, {})]
        self.assertEqual(check_design({}, changes, POLICY), [])

    def test_naming_shows_the_example_when_there_is_one(self):
        changes = [azure("azurerm_network_security_group.servers", {"name": "nsg-servers", "location": "uksouth"}),
                   azure("azurerm_resource_group.x", {"name": "RG-Hub-uksouth", "location": "uksouth"})]
        nsg, group = check_design({}, changes, POLICY)
        self.assertEqual((nsg.rule, nsg.found, nsg.expected), ("Naming", "`nsg-servers`", "like `nsg-web-uksouth`"))
        self.assertEqual(group.expected, "pattern `rg-[a-z]+-(uksouth|ukwest)`")  # whole name, case-sensitive

    def test_settings_single_value_list_and_true_false(self):
        changes = [
            azure("azurerm_recovery_services_vault.this", {"storage_mode_type": "LocallyRedundant"}),
            azure("azurerm_key_vault.this", {"purge_protection_enabled": False, "sku_name": "basic"}),
        ]
        found = [(p.found, p.expected) for p in check_design({}, changes, POLICY)]
        self.assertEqual(found, [
            ("`storage_mode_type` = `LocallyRedundant`", "`GeoRedundant`"),
            ("`purge_protection_enabled` = `false`", "`true`"),
            ("`sku_name` = `basic`", "`standard` or `premium`"),
        ])

    def test_unknown_values_and_deletes_are_not_judged(self):
        changes = [
            azure("azurerm_resource_group.later", {"name": None, "location": None}, unknown={"name": True}),
            azure("azurerm_resource_group.old", {"name": "legacy", "location": "eastus"}, actions=("delete",)),
            azure("azurerm_resource_group.same", {"name": "legacy", "location": "eastus"}, actions=("no-op",)),
        ]
        self.assertEqual(check_design({}, changes, POLICY), [])


class SectionTest(unittest.TestCase):
    def test_statuses(self):
        self.assertEqual(design_review({}, good(), POLICY).status, OK)
        warn = design_review({}, [azure("azurerm_resource_group.x", {"name": "x", "location": "uksouth"})], POLICY)
        self.assertEqual((warn.status, warn.score), (WARN, "⚠️ 1 difference from the design"))
        fail = design_review({}, [azure("azurerm_resource_group.x", {"name": "x", "location": "eastus"})], POLICY)
        self.assertEqual((fail.status, fail.reasons), (FAIL, ["1 resource outside the allowed regions"]))
        self.assertIn("| `azurerm_resource_group.x` | Naming | `x` |", fail.body)

    def test_no_design_policy_means_no_section(self):
        with tempfile.TemporaryDirectory() as folder:
            cwd = os.getcwd()
            os.chdir(folder)
            try:
                with mock.patch.dict(os.environ, {"PROVISIONGUARD_CONFIG": "none.yaml"}):
                    self.assertIsNone(design_review({}, good()))
                    with mock.patch.object(main, "REVIEWS", [("📐 Design", main.design_review)]):
                        text = main.build_report({"resource_changes": []})
            finally:
                os.chdir(cwd)
        self.assertNotIn("Design", text)


if __name__ == "__main__":
    unittest.main()
