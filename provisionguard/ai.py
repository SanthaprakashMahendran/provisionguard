"""The single place the reviewer talks to an AI model, so the provider can change without touching the checks.

AI_PROVIDER selects the backend:
  none          AI off (the default): sections use their built-in rules instead
  azure-openai  a model deployed in your own Azure OpenAI / AI Foundry resource: AZURE_OPENAI_ENDPOINT, AI_MODEL
                (the deployment name) and AZURE_OPENAI_TOKEN, a Microsoft Entra token the pipeline gets from its
                service connection, so there is no key to store
  claude-code   Claude Code CLI, authenticated with CLAUDE_CODE_OAUTH_TOKEN (a Claude Pro/Max subscription)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

TIMEOUT_SECONDS = 300


class AIError(Exception):
    pass


def provider() -> str:
    return os.environ.get("AI_PROVIDER", "none").strip().lower() or "none"


def name() -> str:
    """Who wrote the AI parts, for the review's footers."""
    if provider() == "azure-openai":
        model = os.environ.get("AI_MODEL", "").strip()
        return f"Azure OpenAI ({model})" if model else "Azure OpenAI"
    return "Claude" if provider() == "claude-code" else "AI"


def ask_json(system: str, prompt: str, schema: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Ask the configured model for a JSON object matching `schema`. Returns None if AI is off or fails."""
    chosen = provider()
    if chosen == "none":
        return None
    try:
        if chosen == "claude-code":
            return _claude_code(system, prompt, schema)
        if chosen == "azure-openai":
            return _azure_openai(system, prompt, schema)
        raise AIError(f"unknown AI_PROVIDER {chosen!r}")
    except (AIError, OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f"::warning::AI request failed ({chosen}): {exc}", file=sys.stderr)
        return None


def _strict(schema: Any) -> Any:
    """The schema as Azure OpenAI's strict mode wants it: no extra properties, every property required."""
    if isinstance(schema, list):
        return [_strict(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out = {key: _strict(value) for key, value in schema.items()}
    if out.get("type") == "object" and "properties" in out:
        out["additionalProperties"] = False
        out["required"] = list(out["properties"])
    return out


def _azure_openai(system: str, prompt: str, schema: Dict[str, Any]) -> Dict[str, Any]:
    # The portal shows full URLs (…/openai/v1/responses); only the resource's address is needed.
    endpoint = re.sub(r"/openai(/.*)?$", "", os.environ.get("AZURE_OPENAI_ENDPOINT", "").strip().rstrip("/"))
    model, token = os.environ.get("AI_MODEL", "").strip(), os.environ.get("AZURE_OPENAI_TOKEN", "").strip()
    if token.startswith("$("):  # Azure DevOps leaves an unset variable as its own name: the sign-in failed
        token = ""
    if not endpoint.startswith("https://") or not model or not token:
        raise AIError("needs AZURE_OPENAI_ENDPOINT (https://...), AI_MODEL (the deployment name) "
                      "and AZURE_OPENAI_TOKEN")
    body = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        "response_format": {"type": "json_schema",
                            "json_schema": {"name": "review", "strict": True, "schema": _strict(schema)}},
    }
    request = urllib.request.Request(f"{endpoint}/openai/v1/chat/completions", data=json.dumps(body).encode(),
                                     method="POST")
    request.add_header("Authorization", f"Bearer {token}")
    request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            reply = json.load(response)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        hint = (" The service connection needs the 'Cognitive Services OpenAI User' role on the resource."
                if exc.code in (401, 403) else "")
        raise AIError(f"HTTP {exc.code}: {detail}{hint}") from None
    choice = (reply.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    if message.get("refusal"):
        raise AIError(f"the model refused: {str(message['refusal'])[:300]}")
    if choice.get("finish_reason") not in (None, "stop"):
        raise AIError(f"the reply was cut short ({choice.get('finish_reason')})")
    return _json_from_text(message.get("content") or "")


def _claude_code(system: str, prompt: str, schema: Dict[str, Any]) -> Dict[str, Any]:
    cmd = [
        os.environ.get("CLAUDE_BIN", "claude"),
        "--print",
        "--output-format", "json",
        "--tools", "",  # no file, shell or web access: Claude only reads what we send
        "--no-session-persistence",
        "--system-prompt", system,
        "--json-schema", json.dumps(schema),
    ]
    if os.environ.get("AI_MODEL"):
        cmd += ["--model", os.environ["AI_MODEL"]]

    # Run in an empty directory so Claude Code picks up no project files or CLAUDE.md.
    with tempfile.TemporaryDirectory() as workdir:
        proc = subprocess.run(
            cmd, input=prompt, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, cwd=workdir
        )
    if proc.returncode != 0:
        raise AIError(f"claude exited with {proc.returncode}: {(proc.stderr or proc.stdout)[-500:]}")

    envelope = json.loads(proc.stdout)
    if envelope.get("is_error"):
        raise AIError(str(envelope.get("result"))[:500])
    structured = envelope.get("structured_output")
    if isinstance(structured, dict):
        return structured
    return _json_from_text(envelope.get("result") or "")


def _json_from_text(text: str) -> Dict[str, Any]:
    """Accept a bare JSON object or one wrapped in a ```json fence."""
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    data = json.loads(fenced.group(1) if fenced else text)
    if not isinstance(data, dict):
        raise AIError("model reply was not a JSON object")
    return data
