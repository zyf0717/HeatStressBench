"""Stable user-facing application diagnostics."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Literal

from heatstressbench.errors import HeatStressBenchError

Severity = Literal["error", "warning", "info"]


@dataclass(frozen=True, slots=True)
class Diagnostic:
    code: str
    severity: Severity
    summary: str
    detail: str | None = None
    path: str | None = None
    line: int | None = None
    column: int | None = None
    field: str | None = None
    target: str | None = None
    row_id: str | None = None
    hint: str | None = None
    cause_type: str | None = None
    log_path: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {key: value for key, value in asdict(self).items() if value is not None}


class DiagnosticError(HeatStressBenchError):
    """One or more known configuration or operational diagnostics."""

    def __init__(self, diagnostics: list[Diagnostic]) -> None:
        if not diagnostics:
            raise ValueError("DiagnosticError requires at least one diagnostic")
        self.diagnostics = tuple(diagnostics)
        super().__init__(diagnostics[0].summary)


def render_diagnostic(diagnostic: Diagnostic) -> str:
    location = diagnostic.path or "configuration"
    if diagnostic.line is not None:
        location += f" at line {diagnostic.line}"
        if diagnostic.column is not None:
            location += f", column {diagnostic.column}"
    lines = [f"{diagnostic.summary} [{diagnostic.code}]", f"Location: {location}"]
    if diagnostic.detail:
        lines.append(diagnostic.detail)
    if diagnostic.hint:
        lines.extend(("", diagnostic.hint))
    return "\n".join(lines)


def render_diagnostics(diagnostics: tuple[Diagnostic, ...] | list[Diagnostic]) -> str:
    return "\n\n".join(render_diagnostic(item) for item in diagnostics)
