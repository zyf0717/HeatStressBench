from __future__ import annotations

import ast
from pathlib import Path

import heatstressbench


def _imports(path: Path) -> tuple[ast.Import | ast.ImportFrom, ...]:
    return tuple(
        node
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        if isinstance(node, (ast.Import, ast.ImportFrom))
    )


def test_run_engine_children_do_not_import_the_facade() -> None:
    engine = Path(heatstressbench.__file__).parent / "app" / "run" / "engine"
    violations = []
    for path in sorted(engine.glob("*.py")):
        if path.name == "__init__.py":
            continue
        for statement in _imports(path):
            if isinstance(statement, ast.ImportFrom) and (
                statement.module == "heatstressbench.app.run.engine"
                or (
                    statement.module == "heatstressbench.app.run"
                    and any(name.name == "engine" for name in statement.names)
                )
            ):
                violations.append(path.name)
            if isinstance(statement, ast.Import) and any(
                name.name == "heatstressbench.app.run.engine" for name in statement.names
            ):
                violations.append(path.name)
    assert not violations


def test_provider_implementations_do_not_import_package_initializers() -> None:
    data = Path(heatstressbench.__file__).parent / "app" / "data"
    violations = []
    for provider in ("era5", "nasa_power"):
        package = f"heatstressbench.app.data.{provider}"
        for path in sorted((data / provider).glob("*.py")):
            if path.name == "__init__.py":
                continue
            for statement in _imports(path):
                if isinstance(statement, ast.ImportFrom) and statement.module == package:
                    violations.append(path.name)
                if isinstance(statement, ast.Import) and any(
                    name.name == package for name in statement.names
                ):
                    violations.append(path.name)
    assert not violations
