"""Azure list prices, from the public Azure Retail Prices API (no sign-in, no Azure account needed).

https://learn.microsoft.com/rest/api/cost-management/retail-prices/azure-retail-prices
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional

API = "https://prices.azure.com/api/retail/prices"
SAFE = re.compile(r"^[A-Za-z0-9_ .-]+$")  # values from the plan go into the API's filter, so only plain names


def _get(url: str) -> Dict[str, Any]:
    """One page, waiting and retrying when the API says too many requests (it limits callers)."""
    for attempt in range(5):
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == 4:
                raise
            time.sleep(2 ** (attempt + 1))
    raise RuntimeError("unreachable")


class AzurePrices:
    def __init__(self, currency: str = "USD", get: Optional[Callable[[str], Dict[str, Any]]] = None):
        self.currency = currency.upper()
        self._get = get or _get
        self._cache: Dict[str, List[Dict[str, Any]]] = {}

    def items(self, filter_text: str) -> List[Dict[str, Any]]:
        """Every price matching an OData filter, all pages, cached for the run."""
        if filter_text not in self._cache:
            url: Optional[str] = API + "?" + urllib.parse.urlencode(
                {"currencyCode": self.currency, "$filter": f"priceType eq 'Consumption' and {filter_text}"})
            found: List[Dict[str, Any]] = []
            while url:
                page = self._get(url)
                found += page.get("Items", [])
                url = page.get("NextPageLink")
            self._cache[filter_text] = found
        return self._cache[filter_text]

    def vm_hourly(self, region: str, size: str, windows: bool) -> Optional[float]:
        """Pay-as-you-go price of a VM size; Windows prices include the licence."""
        if not (SAFE.match(region) and SAFE.match(size)):
            return None
        prices = [i["retailPrice"] for i in self.items(
                  f"serviceName eq 'Virtual Machines' and armRegionName eq '{region}' and armSkuName eq '{size}'")
                  if i.get("unitOfMeasure") == "1 Hour" and not re.search(r"Spot|Low Priority", i.get("skuName", ""))
                  and i.get("productName", "").endswith("Windows") == windows]
        return min(prices) if prices else None

    def disk_monthly(self, region: str, tier: str, redundancy: str) -> Optional[float]:
        """A managed disk's monthly price by tier, e.g. P10 LRS."""
        sku = f"{tier} {redundancy}"
        if not (SAFE.match(region) and SAFE.match(sku)):
            return None
        prices = [i["retailPrice"] for i in self.items(
                  f"serviceName eq 'Storage' and armRegionName eq '{region}' and skuName eq '{sku}'")
                  if i.get("meterName") == f"{sku} Disk" and i.get("unitOfMeasure") == "1/Month"]
        return min(prices) if prices else None

    def hourly(self, region: str, service: str, meter: str) -> Optional[float]:
        """The hourly price of one meter of a service, e.g. Azure Firewall's "Standard Deployment"."""
        if not (SAFE.match(region) and SAFE.match(service) and SAFE.match(meter)):
            return None
        prices = [i["retailPrice"] for i in self.items(f"serviceName eq '{service}' and armRegionName eq '{region}'")
                  if i.get("meterName") == meter and i.get("unitOfMeasure") == "1 Hour"]
        return min(prices) if prices else None
