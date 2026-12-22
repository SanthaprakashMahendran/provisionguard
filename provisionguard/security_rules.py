"""Rank security findings without AI: built-in rules that group findings by topic and set the level by impact.

Scanners describe the same problem in their own words and with their own IDs, and their severities don't follow
the review's levels (Trivy rates allowing outbound traffic "critical"). The rules read the check's title instead:
the first rule whose pattern matches decides the topic and the level. Findings with the same topic on the same
resource type become one risk, so a check failing on every for_each instance, or Checkov and Trivy reporting the
same problem, is shown once.

Levels mean what they mean in the AI assessment: high = exposed or exploitable now, fix before merging;
medium = data could be exposed or lost, fix before production; low = good practice, doesn't block.
"""
from __future__ import annotations

import re
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Pattern

from .scanners import SecurityFinding

LEVELS = ("high", "medium", "low")


@dataclass(frozen=True)
class Rule:
    topic: str
    level: str
    pattern: Pattern[str]
    why: str
    fix: str
    group: str = ""  # rules sharing a group merge on one resource type; the highest level's wording is shown


def _rule(topic: str, level: str, pattern: str, why: str, fix: str, group: str = "") -> Rule:
    return Rule(topic, level, re.compile(pattern, re.IGNORECASE), why, fix, group or topic)


INTERNET_WHY = ("Anyone on the internet can reach this, so it can be attacked as soon as it is created: "
                "password guessing, exploits and scanning start within minutes.")
INTERNET_FIX = ("Allow only known address ranges (office, VPN) instead of `0.0.0.0/0` or `*`, "
                "or use a bastion or session service instead of opening the port.")

RULES: List[Rule] = [
    # --- high: exposed or exploitable now -------------------------------------------------------------------------
    _rule("Web port open to the internet", "medium",
          r"port 80\b|http \(port 80\)",
          "Port 80 is open to everyone. That is normal for a public website, and a risk for anything else.",
          "Keep it only if this serves a public website, ideally redirecting to HTTPS; otherwise restrict the "
          "source."),
    _rule("Open to the internet", "high",
          r"ingress from 0\.0\.0\.0|unrestricted ingress|restricted from the internet|public ingress"
          r"|ingress.*(any|all) (ip|source)|from any ip address|inbound.*(internet|any source)"
          r"|access from 0\.0\.0\.0|open to the world|exposed to entire network",
          INTERNET_WHY, INTERNET_FIX),
    _rule("Management endpoint open to the whole internet", "high",
          r"public endpoint (is )?not accessible to 0\.0\.0\.0|open cidr range for public access"
          r"|public access cidr|accessible (to|from) 0\.0\.0\.0",
          "The control plane accepts connections from every address on the internet; only a password or token "
          "stands between an attacker and full control.",
          "Disable the public endpoint, or list only your own address ranges as allowed sources.",
          group="management endpoint"),
    _rule("Management endpoint reachable from the internet", "medium",
          r"(eks|aks|kubernetes|api server).*(public endpoint|public access|private cluster|authorized ip)"
          r"|(eks|aks|kubernetes).*enables private cluster",
          "The cluster's control plane has a public address; only its sign-in protects it.",
          "Make the endpoint private, or allow only your own address ranges.",
          group="management endpoint"),
    _rule("Secrets in the code", "high",
          r"hard-?coded|plain ?text (password|secret|credential)|secrets? .*(user data|environment variables)"
          r"|sensitive (aws )?keys|sensitive (credentials|environment)|expose secrets|exfiltrat"
          r"|secrets to untrusted",
          "Anyone who can read the repository, the plan or the resource settings can read this secret.",
          "Move the value to a secret store (Key Vault, Secrets Manager, SSM Parameter Store) and reference it."),
    _rule("Full administrator rights", "high",
          r"administrative privileges|\*:\*|administratoraccess|full iam privileges|iamfullaccess"
          r"|\"\*\" as a statement.s actions|privilege escalation"
          r"|assume ?role .*(any|all|\*)|root\"? (user|account).*access key|access keys?.*root",
          "Anyone who gets hold of this identity can do anything in the account, including deleting everything.",
          "Grant only the actions and resources this workload needs."),
    _rule("Guardrail against public data", "medium",
          r"block public|public access block|public_access_block|ignore public acl|restrict.?public"
          r"|nested items .*public|blob public access is disabled|access control lists? .*disabled",
          "Nothing stops a later change from making the data public by mistake.",
          "Turn on the provider's public-access block for this resource."),
    _rule("Data open to the public", "high",
          r"publicly accessible|public (read|write|acl)|(read|write) access .*(public|everyone|all users)"
          r"|anonymous|allows? public access|accessible to public|\bnot (be |set to )?public\b|set to public"
          r"|global view acl|all authenticated users|should be private|publicly exposed|publicly available",
          "The data can be read, or changed, by anyone who finds the address.",
          "Make the resource private and give access only to the identities that need it."),

    # --- medium: data could be exposed or lost --------------------------------------------------------------------
    _rule("Encryption with your own key", "low",
          r"customer[- ]managed|\bcmk\b|\bkms\b|own key|key vault key|cmek|double encryption"
          r"|infrastructure encryption",
          "The data is encrypted with the provider's key; your own key adds control over rotation and revocation.",
          "Point the resource at a key you manage, if your security policy asks for it."),
    _rule("Unsupported software version", "medium",
          r"unsupported|supported (kubernetes )?version|version is current|vulnerable version",
          "Versions out of support get no security fixes.",
          "Move to a supported version."),
    _rule("Health checks", "low",
          r"health ?check",
          "Without a health check, traffic keeps going to instances that have stopped working.",
          "Define a health check on the target group or load balancer."),
    _rule("Traffic not encrypted", "medium",
          r"in transit|\btls\b|\bssl\b|https|secure transfer|encrypted connection|ftps|cipher|plain http"
          r"|http protocol|http endpoint|over http|secure protocols|(modern|latest) security policy"
          r"|strict transport|secure data transport",
          "Data travels unencrypted, or with an outdated protocol, and can be read or changed on the way.",
          "Require HTTPS/TLS 1.2 or later on this resource."),
    _rule("Data not encrypted at rest", "medium",
          r"encrypt",
          "If the disk, a backup or a snapshot leaks, the data can be read directly.",
          "Turn on the resource's encryption setting (the check link below names the argument)."),
    _rule("Data could be lost", "medium",
          r"deletion protection|purge protection|soft[- ]?delete|recoverable|final snapshot|backup|versioning"
          r"|point[- ]in[- ]time|termination protection|geo[- ]?redundant|immutab|delete protection|resource lock"
          r"|be versioned|transfer lock",
          "One mistaken change or delete, by a person or by Terraform, could lose the data for good.",
          "Turn on the protection the check names (deletion or purge protection, backups, versioning)."),
    _rule("Reachable from any network", "medium",
          r"public network access|network acl|firewall(?!.*logging)|private endpoint|private link|public ip"
          r"|public endpoint|public access|publicly|private cluster|authorized ip|default (network )?action"
          r"|trusted (microsoft )?services|service endpoint|internet[- ]facing|public subnet|vnet integration"
          r"|virtual network"
          r"|exposed to the internet|direct internet access|overly permissive network|public networking"
          r"|access to azure services|have restricted access|accessible from all regions",
          "The resource accepts connections from any network; only its login protects it.",
          "Restrict access to your virtual networks or private endpoints, and turn off public network access."),
    _rule("Instance metadata v1 allowed", "medium",
          r"metadata service version 1|session tokens for instance metadata|imdsv?1",
          "The old metadata service lets a flaw in the application hand out the server's cloud credentials.",
          "Require IMDSv2: `metadata_options { http_tokens = \"required\" }`."),
    _rule("Permissions too broad", "medium",
          r"\"\*\" as a statement.s resource|without constraints|credentials exposure|any aws principal"
          r"|cross-account|overly permissive|pass ?role|custom role creation|required actions|source ?arn"
          r"|lockout|launch permissions|open cors|cors disallows every|open access|unauthori[sz]ed access"
          r"|all \(\*\) actions|wildcard action|management plane",
          "The permission is wider than the workload needs, so a mistake or a stolen credential reaches further.",
          "Narrow the actions, resources or principals to what is needed."),
    _rule("Identity and access hygiene", "low",
          r"iam (database )?authentication",
          "Fine-grained identities make access easier to audit and revoke.",
          "Give the resource its own managed identity or role."),
    _rule("Weak sign-in", "medium",
          r"\bmfa\b|multi-?factor|password policy|local (admin|auth|account)|shared key|basic auth"
          r"|authentication (is )?(disabled|not)|anonymous auth|password authentication|ssh with keys"
          r"|admin account is disabled|authorization or api key|authentication is activated|\bsso\b"
          r"|access to the console|root\"? (user|account)",
          "A stolen password or key is enough to get in.",
          "Use the provider's identity sign-in (Entra ID or IAM) instead of local accounts or shared keys."),

    # --- low: good practice, doesn't block -----------------------------------------------------------------------
    _rule("Credential rotation", "low",
          r"rotat|expiration|no longer used|unnecessary credentials|more than one active access key",
          "Long-lived credentials stay useful to an attacker for longer if they leak.",
          "Set an expiry or automatic rotation."),
    _rule("Logging and monitoring", "low",
          r"\blog|audit|monitor|diagnostic|insight|trac(e|ing)|alarm|alert|flow log|metric|defender|guardduty"
          r"|security center|notification|retention|threat detection|cloudtrail|captured|security contact"
          r"|email service|watcher flow",
          "Without these records an incident is harder to notice and to investigate.",
          "Turn on the logs or monitoring the check names, if this environment needs them."),
    _rule("Outbound traffic unrestricted", "low",
          r"egress|outbound",
          "Allowing all outbound traffic is the default and common; restricting it limits what malware could reach.",
          "List the destinations the workload needs, if your network policy requires it."),
    _rule("Identity and access hygiene", "low",
          r"managed identit(y|ies)|iam role|\brbac\b|least privilege|service account|instance profile"
          r"|identity provider",
          "Fine-grained identities make access easier to audit and revoke.",
          "Give the resource its own managed identity or role."),
]

FALLBACK_WHY = "No built-in rule covers this check yet; read the scanner's description."


@dataclass
class Ranked:
    level: str
    topic: str
    why: str
    fix: str
    group: str = ""


def rank_finding(finding: SecurityFinding) -> Ranked:
    """The first matching rule; otherwise low, or medium when the scanner itself rates it critical."""
    for rule in RULES:
        if rule.pattern.search(finding.check_name):
            return Ranked(rule.level, rule.topic, rule.why, rule.fix, rule.group)
    level = "medium" if finding.severity == "critical" else "low"
    topic = _readable(finding.check_name) or finding.check_id
    return Ranked(level, topic, FALLBACK_WHY, "See the check's description, linked in the list of findings below.",
                  topic)


def _readable(check_name: str) -> str:
    name = re.sub(r"^Ensure (that )?", "", check_name.strip()).rstrip(".")
    return name[:1].upper() + name[1:]


def _resource_type(resource: str) -> str:
    return resource.split(".")[0]


def rank(findings: List[SecurityFinding]) -> Dict[str, Any]:
    """An assessment in the same shape the AI returns, so the security section renders both the same way."""
    groups: "OrderedDict[tuple, Dict[str, Any]]" = OrderedDict()
    for finding in findings:
        ranked = rank_finding(finding)
        key = (ranked.group, _resource_type(finding.resource))
        group = groups.setdefault(key, {"level": ranked.level, "title": ranked.topic, "check_ids": [],
                                        "resources": [], "why": ranked.why, "fix": ranked.fix})
        if LEVELS.index(ranked.level) < LEVELS.index(group["level"]):
            group.update(level=ranked.level, title=ranked.topic, why=ranked.why, fix=ranked.fix)
        if finding.check_id not in group["check_ids"]:
            group["check_ids"].append(finding.check_id)
        if finding.resource not in group["resources"]:
            group["resources"].append(finding.resource)
    return {"summary": "", "risks": list(groups.values()), "not_applicable": []}


def level_of(check_name: str, severity: str = "") -> Optional[str]:
    """For tests and tuning: the level a check with this title would get."""
    return rank_finding(SecurityFinding("?", check_name, "?", "", (0, 0), severity=severity)).level
