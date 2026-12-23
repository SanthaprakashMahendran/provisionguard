import json
import os
import tempfile
import unittest
import urllib.parse
from unittest import mock

from provisionguard import azure_cost, azure_quotas
from provisionguard.azure_pricing import AzurePrices
from provisionguard.plan_parser import ResourceChange
from provisionguard.report import FAIL, OK, WARN

UK = "uksouth"


def vm(name, size, kind="windows", action="create", before=None, **values):
    rtype = f"azurerm_{kind}_virtual_machine"
    after = dict({"name": name, "location": UK, "size": size}, **values)
    actions = {"create": ["create"], "update": ["update"], "delete": ["delete"]}[action]
    return ResourceChange(f"{rtype}.{name}", rtype, name, actions, before,
                          None if action == "delete" else after, {})


def resource(rtype, name, action="create", **values):
    return ResourceChange(f"{rtype}.{name}", rtype, name, [action], None, dict({"location": UK}, **values), {})


PRICES = [  # a few real-looking items from the Retail Prices API
    {"serviceName": "Virtual Machines", "armSkuName": "Standard_D4s_v5", "productName": "Virtual Machines Dsv5 Series",
     "skuName": "Standard_D4s_v5", "unitOfMeasure": "1 Hour", "retailPrice": 0.17},
    {"serviceName": "Virtual Machines", "armSkuName": "Standard_D4s_v5",
     "productName": "Virtual Machines Dsv5 Series Windows", "skuName": "Standard_D4s_v5", "unitOfMeasure": "1 Hour",
     "retailPrice": 0.31},
    {"serviceName": "Virtual Machines", "armSkuName": "Standard_D4s_v5",
     "productName": "Virtual Machines Dsv5 Series Windows", "skuName": "Standard_D4s_v5 Spot",
     "unitOfMeasure": "1 Hour", "retailPrice": 0.05},
    {"serviceName": "Storage", "skuName": "P10 LRS", "meterName": "P10 LRS Disk", "unitOfMeasure": "1/Month",
     "retailPrice": 18.0},
    {"serviceName": "Storage", "skuName": "P10 LRS", "meterName": "P10 LRS Disk Mount", "unitOfMeasure": "1/Month",
     "retailPrice": 0.8},
    {"serviceName": "Azure Firewall", "meterName": "Standard Deployment", "unitOfMeasure": "1 Hour",
     "retailPrice": 1.0},
    {"serviceName": "Azure Firewall", "meterName": "Standard Data Processed", "unitOfMeasure": "1 GB",
     "retailPrice": 0.01},
]


def fake_api(urls):
    def get(url):
        urls.append(url)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["$filter"][0]
        items = [i for i in PRICES if f"serviceName eq '{i['serviceName']}'" in query
                 and (i["serviceName"] != "Virtual Machines" or f"armSkuName eq '{i['armSkuName']}'" in query)
                 and (i["serviceName"] != "Storage" or f"skuName eq '{i['skuName']}'" in query)]
        return {"Items": items, "NextPageLink": None}
    return get


class CostTest(unittest.TestCase):
    def review(self, changes, config=None):
        urls = []
        with mock.patch.object(azure_cost, "load_config", return_value=config or {}):
            section = azure_cost.azure_cost_review({}, changes, AzurePrices("GBP", fake_api(urls)))
        return section, urls

    def test_prices(self):
        changes = [vm("app01", "Standard_D4s_v5", os_disk=[{"storage_account_type": "Premium_LRS"}]),
                   vm("app02", "Standard_D4s_v5", license_type="Windows_Server",
                      os_disk=[{"storage_account_type": "Premium_LRS", "disk_size_gb": 100}]),
                   resource("azurerm_firewall", "hub", sku_tier="Standard"),
                   resource("azurerm_key_vault", "kv"), resource("azurerm_virtual_network", "hub"),
                   resource("azurerm_nat_gateway", "nat")]
        section, urls = self.review(changes, {"cost": {"currency": "gbp"}})
        body = section.body
        self.assertIn("| `azurerm_firewall.hub` | Standard tier | £730.00 | plus a fee per GB processed |", body)
        # Windows price (not Spot) plus a P10 disk, the image's 127 GB assumed
        self.assertIn("Standard_D4s_v5 · Windows · OS disk 127 GB Premium_LRS (P10) | £244.30 | OS disk size", body)
        self.assertIn("£142.10 | Azure Hybrid Benefit", body)  # Linux price with your own licence
        self.assertIn("**Estimated monthly cost: £1,116.40** for 3 priced resources in uksouth", body)
        self.assertIn("`azurerm_key_vault` (per 10,000 operations)", body)
        self.assertIn("⏳ Not priced yet: `azurerm_nat_gateway`", body)
        self.assertNotIn("virtual_network", body.split("⏳")[0].split("📈")[0])  # free, not listed
        self.assertTrue(all("currencyCode=GBP" in u for u in urls))
        self.assertEqual(len([u for u in urls if "Virtual+Machines" in u]), 1)  # cached

    def test_disk_tiers(self):
        self.assertEqual(azure_cost.disk_tier("Premium_LRS", 100), ("P10", "LRS"))
        self.assertEqual(azure_cost.disk_tier("StandardSSD_ZRS", 1024), ("E30", "ZRS"))
        self.assertEqual(azure_cost.disk_tier("Standard_LRS", 8), ("S4", "LRS"))
        self.assertIsNone(azure_cost.disk_tier("PremiumV2_LRS", 100))

    def test_unsafe_names_are_not_sent(self):
        prices = AzurePrices("USD", lambda url: self.fail("no request expected"))
        self.assertIsNone(prices.vm_hourly(UK, "x' or 1 eq 1", False))


def sku(name, family, vcpus, memory, restrictions=None):
    return {"name": name, "family": family, "resourceType": "virtualMachines", "restrictions": restrictions or [],
            "capabilities": [{"name": "vCPUs", "value": str(vcpus)}, {"name": "MemoryGB", "value": str(memory)}]}


SKUS = [sku("Standard_D4s_v5", "standardDSv5Family", 4, 16),
        sku("Standard_D2s_v5", "standardDSv5Family", 2, 8),
        sku("Standard_E8s_v5", "standardESv5Family", 8, 64,
            [{"type": "Location", "values": ["UKSouth"], "reasonCode": "NotAvailableForSubscription",
              "restrictionInfo": {"locations": ["UKSouth"]}}]),
        sku("Standard_D8s_v5", "standardDSv5Family", 8, 32,
            [{"type": "Zone", "values": ["UKSouth"], "restrictionInfo": {"locations": ["UKSouth"], "zones": ["2"]}}])]


def usage(value, used, limit, name=None):
    return {"name": {"value": value, "localizedValue": name or value}, "currentValue": used, "limit": limit}


class AzureData:
    """A folder like the one the pipeline fills."""

    def __init__(self, compute, network=None, skus=None):
        self.folder = tempfile.TemporaryDirectory()
        for kind, data in (("usage-compute", compute), ("usage-network", network or []), ("skus", skus or SKUS)):
            with open(os.path.join(self.folder.name, f"{kind}-{UK}.json"), "w") as f:
                json.dump(data, f)

    def __enter__(self):
        self.patch = mock.patch.dict(os.environ, {"AZURE_DATA_DIR": self.folder.name})
        self.patch.start()
        return self

    def __exit__(self, *exc):
        self.patch.stop()
        self.folder.cleanup()


class QuotaTest(unittest.TestCase):
    COMPUTE = [usage("cores", 6, 10, "Total Regional vCPUs"), usage("standardDSv5Family", 2, 10, "DSv5 vCPUs"),
               usage("virtualMachines", 1, 25000, "Virtual Machines")]

    def test_left_out_without_saved_data(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(azure_quotas.azure_quota_review({}, [vm("a", "Standard_D4s_v5")]))

    def test_over_the_regional_vcpus(self):
        with AzureData(self.COMPUTE, [usage("VirtualNetworks", 1, 1000, "Virtual Networks")]):
            section = azure_quotas.azure_quota_review({}, [vm("a", "Standard_D4s_v5"), vm("b", "Standard_D2s_v5"),
                                                           resource("azurerm_virtual_network", "hub")])
        self.assertEqual(section.status, FAIL)
        self.assertIn("| Total Regional vCPUs | uksouth | 6 | +6 | **12** | 10 | 🔴 will fail on apply |", section.body)
        self.assertIn("| DSv5 vCPUs | uksouth | 2 | +6 | **8** | 10 | ⚠️ 80% of limit |", section.body)
        self.assertIn("| Virtual Networks | uksouth | 1 | +1 | **2** | 1,000 | ✅ 0% |", section.body)
        self.assertIn("1 quota will be exceeded", section.body)

    def test_sizes_the_subscription_cannot_use(self):
        with AzureData(self.COMPUTE):
            section = azure_quotas.azure_quota_review({}, [vm("a", "Standard_E8s_v5"), vm("b", "Standard_Q1"),
                                                           vm("c", "Standard_D8s_v5", zone="2")])
        self.assertEqual(section.status, FAIL)
        self.assertIn("🔴 not available to this subscription here (NotAvailableForSubscription)", section.body)
        self.assertIn("| Standard_Q1 | uksouth | 🔴 not offered in uksouth |", section.body)
        self.assertIn("🔴 not available in zone 2", section.body)
        self.assertIn("3 VM sizes can't be used", section.body)

    def test_resize_counts_the_difference(self):
        before = {"name": "a", "location": UK, "size": "Standard_D2s_v5"}
        with AzureData(self.COMPUTE):
            section = azure_quotas.azure_quota_review({}, [vm("a", "Standard_D4s_v5", action="update", before=before)])
        self.assertIn("| Total Regional vCPUs | uksouth | 6 | +2 | **8** |", section.body)
        self.assertNotIn("Virtual Machines", section.body)  # no VM added
        self.assertEqual(section.status, WARN)  # 80% of 10

    def test_missing_files(self):
        with mock.patch.dict(os.environ, {"AZURE_DATA_DIR": "/nonexistent"}):
            section = azure_quotas.azure_quota_review({}, [vm("a", "Standard_D4s_v5")])
        self.assertEqual(section.status, WARN)
        self.assertIn("Couldn't read the usage or VM sizes for uksouth", section.body)


if __name__ == "__main__":
    unittest.main()
