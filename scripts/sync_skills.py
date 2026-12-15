#!/usr/bin/env python3
"""Vendor the allowlisted skills from tool-registry/skills.yaml into skills/aws/<id>/SKILL.md (no clone, SKILL.md only).

  python3 scripts/sync_skills.py          fetch pinned commits via `gh api`, write files + skills/aws/SOURCE.lock
  python3 scripts/sync_skills.py --check  offline: registry limits hold, every enabled skill is vendored and matches the lock
"""
from __future__ import annotations

import base64, hashlib, json, subprocess, sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
REG, OUT, LOCK = ROOT / "tool-registry/skills.yaml", ROOT / "skills/aws", ROOT / "skills/aws/SOURCE.lock"
FORBIDDEN = (".mcp.json", "plugin.json", "marketplace", "/scripts/", "aws-starter-rules")


def load() -> dict:
    return yaml.safe_load(REG.read_text())


def problems(reg: dict) -> list[str]:
    lim, out, ids = reg["limits"], [], set()
    if len(reg["skills"]) > lim["max_skills"]:
        out.append(f"{len(reg['skills'])} skills > cap {lim['max_skills']}")
    for s in reg["skills"]:
        if s["id"] in ids:
            out.append(f"duplicate id {s['id']}")
        ids.add(s["id"])
        if s["source"] not in reg["sources"]:
            out.append(f"{s['id']}: unknown source")
        if not s["path"].endswith("/SKILL.md") or any(f in s["path"] for f in FORBIDDEN):
            out.append(f"{s['id']}: path not allowed: {s['path']}")
    return out


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def fetch(repo: str, commit: str, path: str) -> bytes:
    r = subprocess.run(["gh", "api", f"repos/{repo}/contents/{path}?ref={commit}", "--jq", ".content"],
                       capture_output=True, text=True, check=True)
    return base64.b64decode(r.stdout)


def main() -> int:
    reg, check = load(), "--check" in sys.argv
    bad = problems(reg)
    lock = json.loads(LOCK.read_text()) if LOCK.exists() else {}
    new, skipped = {}, []
    for s in reg["skills"]:
        if not s.get("enabled", True):
            continue
        dest = OUT / s["id"] / "SKILL.md"
        if check:
            if not dest.exists():
                bad.append(f"{s['id']}: not vendored")
            elif lock.get(s["id"], {}).get("sha256") != sha(dest.read_bytes()):
                bad.append(f"{s['id']}: differs from SOURCE.lock")
            continue
        src = reg["sources"][s["source"]]
        body = fetch(src["repo"], src["commit"], s["path"])
        if len(body) > reg["limits"]["max_file_bytes"]:
            skipped.append(f"{s['id']} ({len(body)} B > cap)")
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(body)
        new[s["id"]] = {"repo": src["repo"], "commit": src["commit"], "path": s["path"], "license": src["license"],
                        "bytes": len(body), "sha256": sha(body)}
    if not check:
        LOCK.write_text(json.dumps(new, indent=1, sort_keys=True) + "\n")
        print(f"vendored {len(new)}; skipped (too large): {skipped or 'none'}")
    for b in bad:
        print("FAIL", b)
    if check and not bad:
        print("skills OK")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
