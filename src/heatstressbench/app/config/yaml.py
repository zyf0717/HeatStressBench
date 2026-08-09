"""Safe YAML loading with source locations and duplicate-key rejection."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from heatstressbench.app.diagnostics import Diagnostic, DiagnosticError


@dataclass(frozen=True, slots=True)
class LoadedYaml:
    path: Path
    raw: bytes
    value: Any
    marks: dict[str, tuple[int, int]]


def _mark(node: Node) -> tuple[int, int]:
    return node.start_mark.line + 1, node.start_mark.column + 1


def _inspect_node(
    node: Node,
    marks: dict[str, tuple[int, int]],
    duplicates: list[tuple[str, int, int]],
    prefix: str = "",
) -> None:
    if isinstance(node, MappingNode):
        seen: set[str] = set()
        for key_node, value_node in node.value:
            if not isinstance(key_node, ScalarNode):
                continue
            key = key_node.value
            path = f"{prefix}.{key}" if prefix else key
            marks[path] = _mark(key_node)
            if key in seen:
                line, column = _mark(key_node)
                duplicates.append((path, line, column))
            seen.add(key)
            _inspect_node(value_node, marks, duplicates, path)
    elif isinstance(node, SequenceNode):
        for index, item in enumerate(node.value):
            _inspect_node(item, marks, duplicates, f"{prefix}[{index}]")


def load_yaml(path: Path) -> LoadedYaml:
    path = path.expanduser().resolve()
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise DiagnosticError(
            [
                Diagnostic(
                    "CONFIG_SCHEMA",
                    "error",
                    f"Configuration file is unavailable: {path}",
                    detail=str(error),
                    path=str(path),
                    hint="Check the path and rerun `hsb validate CONFIG`.",
                    cause_type=type(error).__name__,
                )
            ]
        ) from error
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise DiagnosticError(
            [
                Diagnostic(
                    "CONFIG_YAML_SYNTAX",
                    "error",
                    f"Configuration is not valid UTF-8: {path}",
                    path=str(path),
                    hint="Save the file as UTF-8 and rerun `hsb validate CONFIG`.",
                    cause_type=type(error).__name__,
                )
            ]
        ) from error
    try:
        value = yaml.safe_load(text)
        node = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.MarkedYAMLError as error:
        mark = error.problem_mark
        detail = error.problem or error.context or str(error)
        raise DiagnosticError(
            [
                Diagnostic(
                    "CONFIG_YAML_SYNTAX",
                    "error",
                    f"Invalid YAML in {path.name}",
                    detail=detail,
                    path=str(path),
                    line=mark.line + 1 if mark else None,
                    column=mark.column + 1 if mark else None,
                    hint=f"Fix the YAML and rerun:\n  hsb validate {path}",
                    cause_type=type(error).__name__,
                )
            ]
        ) from error
    marks: dict[str, tuple[int, int]] = {}
    duplicates: list[tuple[str, int, int]] = []
    if node is not None:
        _inspect_node(node, marks, duplicates)
    if duplicates:
        field, line, column = duplicates[0]
        raise DiagnosticError(
            [
                Diagnostic(
                    "CONFIG_SCHEMA",
                    "error",
                    f"Duplicate YAML field: {field}",
                    path=str(path),
                    line=line,
                    column=column,
                    field=field,
                    hint="Remove the duplicate field; YAML fields must be unique.",
                )
            ]
        )
    return LoadedYaml(path, raw, value, marks)
