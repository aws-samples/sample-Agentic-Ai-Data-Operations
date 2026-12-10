"""Package the repo's `shared.*` modules that generated Glue scripts import, for `--extra-py-files`.

Generated scripts do `from shared.utils.structured_logger import StructuredLogger`, but a Glue worker has no `shared`
package, so every job died with ModuleNotFoundError. This computes the static import closure (including parent package
`__init__.py` files, which run on import) and zips exactly that, so the deploy step can ship it.
"""
from __future__ import annotations

import ast
import io
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent


def _module_file(mod: str, root: Path) -> Path | None:
    p = root.joinpath(*mod.split("."))
    if p.with_suffix(".py").is_file():
        return p.with_suffix(".py")
    return p / "__init__.py" if (p / "__init__.py").is_file() else None


def _imports(path: Path) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            out.add(node.module)
            out |= {f"{node.module}.{a.name}" for a in node.names}  # `from pkg import submodule`
    return {m for m in out if m == "shared" or m.startswith("shared.")}


def closure(scripts: list[Path], root: Path = ROOT) -> list[Path]:
    """Files under `root/shared` reachable from the scripts' imports, parents' __init__.py included."""
    seen: dict[str, Path] = {}
    todo = [m for s in scripts for m in _imports(s)]
    while todo:
        mod = todo.pop()
        parts = mod.split(".")
        for i in range(1, len(parts) + 1):  # every parent package executes its __init__
            name = ".".join(parts[:i])
            f = _module_file(name, root)
            if f and name not in seen:
                seen[name] = f
                todo += list(_imports(f))
    return sorted(seen.values())


def build_zip(scripts: list[Path], root: Path = ROOT) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in closure(scripts, root):
            z.writestr(str(f.relative_to(root)), f.read_bytes())  # fixed order; timestamps differ but content is stable
    return buf.getvalue()


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Zip the shared.* modules a workload's scripts import (Glue --extra-py-files).")
    ap.add_argument("workload_dir", type=Path)
    ap.add_argument("-o", "--out", type=Path, default=Path("shared.zip"))
    a = ap.parse_args()
    files = sorted((a.workload_dir / "scripts").rglob("*.py"))
    a.out.write_bytes(build_zip(files))
    print(f"{a.out}: {len(closure(files))} modules")
