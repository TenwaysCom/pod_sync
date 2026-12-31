"""Architecture guard: internal layers must not depend on the FastAPI webapp.

The webapp package is only an HTTP delivery layer.  console, clients, phase1a,
odoo, core and ops must stay importable without FastAPI and must never import
``webapp`` (previously console/clients imported webapp.actions, webapp.odoo_push
and other modules, inverting the dependency direction).
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
NO_WEBAPP_LAYERS = ("console", "clients", "phase1a", "odoo", "core", "ops")
NO_PHASE1A_LAYERS = ("console", "clients", "odoo", "core", "webapp", "ops")
CORE_FORBIDDEN_ROOTS = {"webapp", "odoo", "console", "clients", "phase1a", "domain"}
ODOO_FORBIDDEN_ROOTS = {"webapp", "console", "phase1a"}


def _imported_modules(path: Path) -> list[tuple[str, str]]:
    """Return ``(module, top_level_root)`` for every import in ``path``."""

    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imports: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                module = alias.name
                imports.append((module, module.split(".")[0]))
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                rel = path.relative_to(PROJECT_ROOT)
                package_parts = list(rel.parts[:-1])
                if node.level > 1:
                    package_parts = package_parts[: -(node.level - 1)]
                base = ".".join(package_parts)
                module = f"{base}.{node.module}" if node.module else base
                root = package_parts[0] if package_parts else ""
                imports.append((module, root))
            else:
                module = node.module or ""
                imports.append((module, module.split(".")[0]))
    return imports


def _layer_files(layer: str) -> list[Path]:
    base = PROJECT_ROOT / layer
    return sorted(base.rglob("*.py")) if base.exists() else []


class ImportBoundaryTests(unittest.TestCase):
    def test_internal_layers_do_not_import_webapp(self):
        offenders = []
        for layer in NO_WEBAPP_LAYERS:
            for path in _layer_files(layer):
                for module, root in _imported_modules(path):
                    if root == "webapp":
                        offenders.append(
                            f"{path.relative_to(PROJECT_ROOT)} imports {module}"
                        )
        self.assertEqual(offenders, [])

    def test_core_only_depends_on_core(self):
        offenders = []
        for path in _layer_files("core"):
            for module, root in _imported_modules(path):
                if root in CORE_FORBIDDEN_ROOTS:
                    offenders.append(
                        f"{path.relative_to(PROJECT_ROOT)} imports {module}"
                    )
        self.assertEqual(offenders, [])

    def test_odoo_layer_does_not_import_webapp_or_console(self):
        offenders = []
        for path in _layer_files("odoo"):
            for module, root in _imported_modules(path):
                if root in ODOO_FORBIDDEN_ROOTS:
                    offenders.append(
                        f"{path.relative_to(PROJECT_ROOT)} imports {module}"
                    )
        self.assertEqual(offenders, [])

    def test_active_layers_do_not_import_legacy_phase1a(self):
        offenders = []
        for layer in NO_PHASE1A_LAYERS:
            for path in _layer_files(layer):
                for module, root in _imported_modules(path):
                    if root == "phase1a":
                        offenders.append(
                            f"{path.relative_to(PROJECT_ROOT)} imports {module}"
                        )
        self.assertEqual(offenders, [])

    def test_odoo_push_split_modules_do_not_import_facade(self):
        offenders = []
        for name in ("client.py", "push_rules.py"):
            path = PROJECT_ROOT / "odoo" / name
            self.assertTrue(path.is_file(), f"missing odoo/{name}")
            for module, _root in _imported_modules(path):
                if module == "odoo.push":
                    offenders.append(f"odoo/{name} imports {module}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
