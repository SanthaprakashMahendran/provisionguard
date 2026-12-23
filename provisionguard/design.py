"""Check the change against the approved design (the design policy): allowed regions, naming, required settings.

The section only appears when the repository has a design policy, because every organisation's design differs:

    regions:
      allowed: [uksouth, ukwest]
    naming:                                   # the whole name must match the pattern
      azurerm_resource_group: "rg-[a-z0-9-]+-(uksouth|ukwest)"
      azurerm_key_vault:
        pattern: "kv-[a-z0-9]+-(uks|ukw)-[0-9]{3}"
        example: kv-payments-uks-001          # shown to the reader instead of the pattern
    settings:                                 # attribute values a resource type must have
      azurerm_recovery_services_vault:
        storage_mode_type: GeoRedundant       # or a list of allowed values
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .config import load_policy, policy_label, policy_path
from .plan_parser import ResourceChange, plan_region
from .report import FAIL, OK, WARN, Section, count

TITLE = "📐 Design"


@dataclass
class DesignProblem:
    address: str
    rule: str  # "Region", "Naming" or "Setting"
    found: str
    expected: str
    blocking: bool = False  # a resource outside the allowed regions blocks merging


def _region(text: Any) -> str:
    """Azure writes regions both ways: "UK South" and "uksouth"."""
    return str(text).replace(" ", "").lower()


def _known(change: ResourceChange, attribute: str) -> bool:
    return attribute in change.values and not change.after_unknown.get(attribute)


def _matches(value: Any, expected: Any) -> bool:
    allowed = expected if isinstance(expected, list) else [expected]
    if isinstance(value, str):
        return value.lower() in {str(a).lower() for a in allowed}
    return value in allowed


def _shown(value: Any) -> str:
    return f"`{str(value).lower() if isinstance(value, bool) else value}`"


def check_design(plan: Dict, changes: List[ResourceChange], policy: Dict[str, Any]) -> List[DesignProblem]:
    allowed = [_region(r) for r in (policy.get("regions") or {}).get("allowed") or []]
    naming: Dict[str, Any] = policy.get("naming") or {}
    settings: Dict[str, Dict[str, Any]] = policy.get("settings") or {}
    problems: List[DesignProblem] = []
    changed = [c for c in changes if c.action in ("create", "update", "replace")]
    expected_regions = ", ".join(f"`{r}`" for r in allowed)

    aws = [c for c in changed if c.type.startswith("aws_")]  # not just "not Azure": random_, null_ etc. have no region
    region = plan_region(plan) if aws else ""
    if allowed and aws and region and _region(region) not in allowed:  # AWS: one region for the whole plan
        problems.append(DesignProblem("provider `aws`", "Region", f"`{region}`", expected_regions, True))

    for change in changed:
        if allowed and change.is_azure and _known(change, "location") and change.values.get("location"):
            if _region(change.values["location"]) not in allowed:
                problems.append(DesignProblem(change.address, "Region", f"`{change.values['location']}`",
                                              expected_regions, True))

        rule = naming.get(change.type)
        if rule and _known(change, "name") and isinstance(change.values.get("name"), str):
            pattern = rule.get("pattern", "") if isinstance(rule, dict) else str(rule)
            example = rule.get("example") if isinstance(rule, dict) else None
            if pattern and not re.fullmatch(pattern, change.values["name"]):
                expected = f"like `{example}`" if example else f"pattern `{pattern}`"
                problems.append(DesignProblem(change.address, "Naming", f"`{change.values['name']}`", expected))

        for attribute, expected in (settings.get(change.type) or {}).items():
            if _known(change, attribute) and not _matches(change.values.get(attribute), expected):
                wanted = " or ".join(_shown(e) for e in expected) if isinstance(expected, list) else _shown(expected)
                problems.append(DesignProblem(change.address, "Setting",
                                              f"`{attribute}` = {_shown(change.values.get(attribute))}", wanted))
    return problems


def _summary(policy: Dict[str, Any]) -> List[str]:
    """What the policy covers, for the line that says everything else passed."""
    parts = []
    allowed = (policy.get("regions") or {}).get("allowed")
    if allowed:
        parts.append("regions " + ", ".join(f"`{_region(r)}`" for r in allowed))
    if policy.get("naming"):
        parts.append(f"naming for {count(len(policy['naming']), 'resource type')}")
    if policy.get("settings"):
        parts.append(f"required settings for {count(len(policy['settings']), 'resource type')}")
    return parts


def design_review(plan: Dict, changes: List[ResourceChange],
                  policy: Optional[Dict[str, Any]] = None) -> Optional[Section]:
    if policy is None:
        if not policy_path("design").exists():  # no design policy: nothing to check against
            return None
        policy = load_policy("design")
    problems = check_design(plan, changes, policy)
    checked = count(len([c for c in changes if c.action in ("create", "update", "replace")]), "resource")
    covers = " · ".join(_summary(policy))
    footer = f"<sub>Design rules from {policy_label('design')}: {covers}.</sub>"

    if not problems:
        body = f"✅ All {checked} follow the design.\n\n{footer}"
        return Section(TITLE, body, OK, score="✅ follows the design")

    blocking = [p for p in problems if p.blocking]
    rows = "\n".join(f"| `{p.address}` | {p.rule} | {p.found} | {p.expected} |" if not p.address.startswith("provider")
                     else f"| {p.address} | {p.rule} | {p.found} | {p.expected} |" for p in problems)
    lead = f"{'🔴' if blocking else '⚠️'} **{count(len(problems), 'difference')}** from the approved design"
    body = f"{lead}\n\n| Resource | Rule | Found | Expected |\n|---|---|---|---|\n{rows}\n\n{footer}"
    if blocking:
        return Section(TITLE, body, FAIL, score=f"🔴 {count(len(blocking), 'resource')} outside the allowed regions",
                       reasons=[f"{count(len(blocking), 'resource')} outside the allowed regions"])
    return Section(TITLE, body, WARN, score=f"⚠️ {count(len(problems), 'difference')} from the design",
                   reasons=[f"{count(len(problems), 'difference')} from the approved design"])
