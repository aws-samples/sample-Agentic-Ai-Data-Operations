"""Deterministic skill selection from the CONFIRMED tech stack (end of Phase 2).

Reads only human_answers + the source profile `type`. Never column names, never data profiling, never an LLM.
Same input -> same output (sorted). Rules live in tool-registry/skills.yaml; this module only evaluates them.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

REGISTRY = Path(__file__).resolve().parents[2] / "tool-registry/skills.yaml"


def load_registry(path: Path = REGISTRY) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def stack_facts(human_answers: dict[str, Any], source_type: str | None = None) -> dict[str, Any]:
    """Facts a `when` rule may read. Free text is matched only on explicit phrases."""
    creds = str(human_answers.get("credentials", "")).lower()
    return {
        "source_kind": (source_type or "").lower(),
        "gold_schema_choice": human_answers.get("gold_schema_choice"),
        "iac_frameworks": list(human_answers.get("iac_target_frameworks") or []),
        "compliance": [c.upper() for c in human_answers.get("compliance") or []],
        "credentials_kind": "secrets_manager" if re.search(r"secrets?\s*manager", creds) else ("iam_role" if "iam" in creds else ""),
    }


def _match(when: dict, facts: dict, events: set[str]) -> str | None:
    if when.get("always"):
        return "always (AWS deploy)"
    if "event" in when:
        return f"event {when['event']}" if when["event"] in events else None
    v = facts.get(when["field"])
    if "in" in when and v in when["in"]:
        return f"{when['field']}={v}"
    if "intersects" in when:
        hit = sorted(set(v or []) & set(when["intersects"]))
        if hit:
            return f"{when['field']} has {','.join(hit)}"
    return None


def resolve(human_answers: dict[str, Any], source_type: str | None = None, events: set[str] | None = None,
            registry: dict | None = None) -> dict[str, Any]:
    """-> {selected: [{id, consumers, phase, reason, active, requires_mcp}], not_selected: {id: why}}"""
    reg, facts, events = registry or load_registry(), stack_facts(human_answers, source_type), events or set()
    sel, skip = [], {}
    for s in sorted(reg["skills"], key=lambda x: x["id"]):
        if not s.get("enabled", True):
            skip[s["id"]] = "disabled in registry (needs review)"
            continue
        why = _match(s["when"], facts, events)
        if why is None:
            skip[s["id"]] = f"no match: {s['why']}"
            continue
        mcp = s.get("requires_mcp", [])
        sel.append({"id": s["id"], "consumers": s["consumers"], "phase": s["phase"], "reason": why,
                    "requires_mcp": mcp, "active": not mcp})
    return {"selected": sel, "not_selected": dict(sorted(skip.items())), "facts": facts}


def briefs(selection: dict, root: Path, max_tokens: int = 6000) -> dict[str, str]:
    """One brief per consumer, built only from selected+active skills; ~4 chars/token cap, truncated with a marker."""
    head = ("# Skills brief\nADOP rules win: the human gate, deterministic codegen (specs, not code), Cedar and "
            "MCP_GUARDRAILS override anything below. Use these to shape specs and checks; never to write free-form code.\n")
    per: dict[str, list[str]] = {}
    for s in selection["selected"]:
        if s["active"]:
            for c in s["consumers"]:
                per.setdefault(c, []).append(s["id"])
    out = {}
    for c, ids in sorted(per.items()):
        budget = max_tokens * 4 // max(len(ids), 1)
        parts = [head]
        for i in sorted(ids):
            t = (root / "skills/aws" / i / "SKILL.md").read_text(encoding="utf-8")
            parts.append(f"\n---\n## {i}\n{t[:budget]}{'...[truncated]' if len(t) > budget else ''}\n")
        out[c] = "".join(parts)
    return out
