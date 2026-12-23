"""Entry point: run every check on plan.json, assemble one review, and post it to the PR."""
from __future__ import annotations

import argparse
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

from . import azure_devops
from .aws_cost import cost_review
from .aws_quotas import quota_review
from .aws_rightsizing import rightsizing_review
from .azure_cost import azure_cost_review
from .azure_quotas import azure_quota_review
from .design import design_review
from .diagram import diagram_review
from .existing import existing_review
from .github_comment import upsert_comment
from .plan_parser import ResourceChange, azure_locations, azure_only, load_plan, plan_region, resource_changes
from .report import WARN, Section, assemble, overall
from .security import security_review
from .tagging import tagging_review

ACTION_ICONS = {"create": "🟢", "update": "🟡", "replace": "🟠", "delete": "🔴"}


def plan_details_review(plan: Dict, changes: List[ResourceChange]) -> Section:
    actionable = [c for c in changes if c.action != "no-op"]
    counts = Counter(c.action for c in actionable)
    summary = ", ".join(f"{n} to {a}" for a, n in sorted(counts.items())) or "no changes"
    by_type = Counter((c.type, c.action) for c in actionable)
    rows = "\n".join(
        f"| `{rtype}` | {ACTION_ICONS.get(action, '⚪')} {action} | {n} |" for (rtype, action), n in sorted(by_type.items())
    )
    azure = azure_only(plan, changes)
    region = ", ".join(azure_locations(changes)) or "Azure" if azure else plan_region(plan)
    body = (
        f"<details><summary>{summary} · {region} · Terraform {plan.get('terraform_version', '?')}"
        "</summary>\n\n"
        f"| Resource type | Action | Count |\n|---|---|---:|\n{rows}\n\n</details>"
    )
    if azure:
        body += "\n\nℹ️ Right-sizing isn't checked for Azure yet."
    return Section("📋 Plan details", body)


# Blockers first, then policy, then cost, then the picture and the raw plan.
REVIEWS: List[Tuple[str, Callable[[Dict, List[ResourceChange]], Optional[Section]]]] = [
    ("🔒 Security", security_review),
    ("💥 Existing infrastructure", existing_review),
    ("📊 Service quotas", quota_review),
    ("📏 Right-sizing", rightsizing_review),
    ("🏷️ Tagging", tagging_review),
    ("📐 Design", design_review),
    ("💰 Cost", cost_review),
    ("🗺️ Architecture", diagram_review),
    ("📋 Plan details", plan_details_review),
]


# These only know AWS. On an Azure plan they are replaced by their Azure version, or left out (None) rather than
# finding nothing and looking like a pass.
AZURE_VERSIONS: Dict[Callable, Optional[Callable]] = {
    quota_review: azure_quota_review, cost_review: azure_cost_review, rightsizing_review: None,
}


def build_report(plan: Dict) -> str:
    return build_review(plan)[0]


def build_review(plan: Dict) -> Tuple[str, str]:
    """The comment text and the overall verdict ("caution", "warning" or "ok")."""
    changes = resource_changes(plan)
    azure = azure_only(plan, changes)
    sections = []
    for title, chosen in REVIEWS:
        review = AZURE_VERSIONS.get(chosen, chosen) if azure else chosen
        if review is None:
            continue
        try:
            section = review(plan, changes)
            if section is not None:  # a check with nothing to check against leaves no section
                sections.append(section)
        except Exception as exc:  # One broken check shouldn't hide the rest of the review.
            print(f"::warning::{review.__name__} failed: {exc!r}", file=sys.stderr)
            sections.append(Section(title, f"⚠️ This check failed: {exc}", WARN, score="⚠️ check failed",
                                    reasons=[f"the {title.split(' ', 1)[1].lower()} check failed"]))
    updated = datetime.now(timezone.utc).strftime("%d %b %Y, %H:%M UTC")
    return assemble(sections, os.environ.get("HEAD_SHA"), updated), overall(sections)


def main() -> int:
    parser = argparse.ArgumentParser(description="Review a Terraform plan and comment on the PR.")
    parser.add_argument("--plan", required=True, help="Path to `terraform show -json` output")
    parser.add_argument("--dry-run", action="store_true", help="Print the report instead of posting it")
    args = parser.parse_args()

    report, verdict = build_review(load_plan(args.plan))
    if os.environ.get("GITHUB_OUTPUT"):  # lets the action expose the verdict and optionally fail on it
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"verdict={verdict}\n")
    if azure_devops.running():
        azure_devops.set_verdict(verdict)

    if args.dry_run:
        print(report)
        return 0

    pr_number = int(os.environ["PR_NUMBER"])
    if azure_devops.running():
        url = azure_devops.upsert_comment(pr_number, report, os.environ["SYSTEM_ACCESSTOKEN"])
    else:
        url = upsert_comment(os.environ["GITHUB_REPOSITORY"], pr_number, report, os.environ["GITHUB_TOKEN"])
    print(f"Posted review: {url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
