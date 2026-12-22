import json
import os
import tempfile
import unittest
from unittest import mock

from provisionguard.report import FAIL
from provisionguard.scanners import SecurityFinding
from provisionguard.security import security_review
from provisionguard.security_rules import RULES, level_of, rank


def finding(check_id, name, resource, tool="Checkov", severity=""):
    return SecurityFinding(check_id, name, resource, "infra/main.tf", (1, 9), tool=tool, severity=severity)


# The Azure demo's 11 findings, as Checkov 3.4 and Trivy 0.76 report them.
AZURE_DEMO = [
    finding("CKV2_AZURE_32", "Ensure private endpoint is configured to key vault", "azurerm_key_vault.this"),
    finding("CKV2_AZURE_35", "Ensure Azure recovery services vault is configured with managed identity",
            "azurerm_recovery_services_vault.this"),
    finding("CKV_AZURE_109", "Ensure that key vault allows firewall rules settings", "azurerm_key_vault.this"),
    finding("CKV_AZURE_110", "Ensure that key vault enables purge protection", "azurerm_key_vault.this"),
    finding("CKV_AZURE_189", "Ensure that Azure Key Vault disables public network access", "azurerm_key_vault.this"),
    finding("CKV_AZURE_42", "Ensure the key vault is recoverable", "azurerm_key_vault.this"),
    finding("CKV_AZURE_9", "Ensure that RDP access is restricted from the internet",
            "azurerm_network_security_group.servers"),
    finding("AZU-0013", "Key vault should have the network acl block specified", "azurerm_key_vault.this",
            "Trivy", "critical"),
    finding("AZU-0016", "Key vault should have purge protection enabled", "azurerm_key_vault.this", "Trivy", "medium"),
    finding("AZU-0047", "A security group rule should not allow unrestricted ingress from any IP address.",
            "azurerm_network_security_group.servers", "Trivy", "critical"),
    finding("AZU-0048", "A security group should not allow unrestricted ingress to the RDP port from any IP address.",
            "azurerm_network_security_group.servers", "Trivy", "critical"),
]


class LevelTest(unittest.TestCase):
    def test_high_means_exposed_now(self):
        for name in ("Ensure no security groups allow ingress from 0.0.0.0:0 to port 22",
                     "Ensure that RDP access is restricted from the internet",
                     "Ensure Amazon EKS public endpoint not accessible to 0.0.0.0/0",
                     "Ensure all data stored in RDS is not publicly accessible",
                     "S3 Bucket has an ACL defined which allows public READ access.",
                     "Ensure no hard-coded secrets exist in EC2 user data",
                     'Ensure IAM policies that allow full "*-*" administrative privileges are not created',
                     "Ensure IAM root user does not have Access keys"):
            self.assertEqual(level_of(name), "high", name)

    def test_medium_means_data_could_be_exposed_or_lost(self):
        for name in ("Ensure all data stored in the RDS is securely encrypted at rest",
                     "Ensure that AWS database instances have deletion protection enabled",
                     "Ensure that key vault enables purge protection",
                     "Ensure that Azure Key Vault disables public network access",
                     "Ensure Storage Account is using the latest version of TLS encryption",
                     "Ensure that Virtual machine does not enable password authentication",
                     "Ensure Instance Metadata Service Version 1 is not enabled",
                     "Ensure Amazon EKS public endpoint disabled",
                     "Ensure AKS has an API Server Authorized IP Ranges enabled",
                     "Ensure S3 bucket has block public ACLS enabled",  # a guardrail, not data that is public
                     "Ensure no security groups allow ingress from 0.0.0.0:0 to port 80"):  # normal for websites
            self.assertEqual(level_of(name), "medium", name)

    def test_low_means_good_practice(self):
        for name in ("Ensure that detailed monitoring is enabled for EC2 instances",
                     "Ensure RDS is encrypted by KMS using a customer managed Key (CMK)",
                     "Ensure no security groups allow egress from 0.0.0.0:0 to port -1",
                     "Ensure CloudTrail is enabled in all Regions",
                     "Ensure Network firewall has logging configuration defined",
                     "Ensure HTTP HTTPS Target group defines Healthcheck",
                     "Ensure RDS database has IAM authentication enabled",
                     "RDS IAM Database Authentication Disabled",  # Trivy's wording of the same check
                     "Ensure aws_availability_zones data source pins zone identity so its result set does not change",
                     "Ensure that EC2 is EBS optimized"):  # no rule: low
            self.assertEqual(level_of(name), "low", name)

    def test_scanner_severity_only_matters_without_a_rule(self):
        self.assertEqual(level_of("Use of some odd setting", "critical"), "medium")
        self.assertEqual(level_of("A security group rule should not allow unrestricted egress to any IP address.",
                                  "critical"), "low")  # Trivy calls this critical; it is the usual default

    def test_every_rule_is_complete(self):
        for rule in RULES:
            self.assertIn(rule.level, ("high", "medium", "low"))
            self.assertTrue(rule.topic and rule.why and rule.fix, rule.topic)


class GroupingTest(unittest.TestCase):
    def test_azure_demo(self):
        risks = rank(AZURE_DEMO)["risks"]
        summary = sorted((r["level"], r["title"], len(r["check_ids"])) for r in risks)
        self.assertEqual(summary, [
            ("high", "Open to the internet", 3),  # Checkov's RDP check and both Trivy rules: one risk
            ("low", "Identity and access hygiene", 1),
            ("medium", "Data could be lost", 3),
            ("medium", "Reachable from any network", 4),
        ])
        self.assertEqual(sum(len(r["check_ids"]) for r in risks), 11)  # nothing dropped

    def test_for_each_instances_are_one_risk(self):
        risks = rank([finding("CKV_AWS_126", "Ensure that detailed monitoring is enabled for EC2 instances",
                              f'aws_instance.this["app-{i}"]') for i in range(3)])["risks"]
        self.assertEqual(len(risks), 1)
        self.assertEqual(len(risks[0]["resources"]), 3)

    def test_different_resource_types_stay_apart(self):
        risks = rank([finding("CKV_AWS_16", "Ensure all data stored in the RDS is securely encrypted at rest",
                              "aws_db_instance.main"),
                       finding("CKV_AWS_58", "Ensure EKS Cluster has Secrets Encryption Enabled",
                               "aws_eks_cluster.main")])["risks"]
        self.assertEqual(len(risks), 2)  # each gets its own fix

    def test_a_group_takes_its_highest_level(self):
        risks = rank([finding("CKV_AWS_39", "Ensure Amazon EKS public endpoint disabled", "aws_eks_cluster.main"),
                      finding("CKV_AWS_38", "Ensure Amazon EKS public endpoint not accessible to 0.0.0.0/0",
                              "aws_eks_cluster.main")])["risks"]
        self.assertEqual([(r["level"], r["title"]) for r in risks],  # one problem, shown once, at its worst
                         [("high", "Management endpoint open to the whole internet")])
        self.assertEqual(risks[0]["check_ids"], ["CKV_AWS_39", "CKV_AWS_38"])


class FallbackTest(unittest.TestCase):
    def test_failed_ai_falls_back_to_rules(self):
        """An AI that errors out (ask_json returns None) still gives a ranked review, marked as rule-based."""
        report = {"Trivy": {"Version": "0.76.1"}, "Results": [{"Target": "main.tf", "Misconfigurations": [
            {"ID": "AZU-0048", "Title": AZURE_DEMO[-1].check_name, "Severity": "CRITICAL", "Status": "FAIL",
             "CauseMetadata": {"Resource": "azurerm_network_security_group.servers", "StartLine": 3,
                               "EndLine": 9}}]}]}
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "trivy.json")
            with open(path, "w") as f:
                json.dump(report, f)
            with mock.patch.dict(os.environ, {"TRIVY_RESULTS": path}, clear=True):
                section = security_review({}, [], assess=lambda *a: None, scanners=["trivy"])
        self.assertEqual((section.status, section.score), (FAIL, "🔴 1 high"))
        self.assertIn("ranked by ProvisionGuard's built-in rules", section.body)
        self.assertNotIn("assessment by Claude", section.body)


if __name__ == "__main__":
    unittest.main()
