"""Compatibility wrapper for hierarchical WBGT decomposition analysis."""

from __future__ import annotations

import argparse
from pathlib import Path

from heatstressbench.app.wbgt.decomposition import (
    analyze_decomposition,
    write_decomposition_analysis,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("campaign", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--docker", type=Path)
    arguments = parser.parse_args()
    analysis = analyze_decomposition(
        arguments.campaign,
        docker=arguments.docker,
    )
    write_decomposition_analysis(
        analysis,
        arguments.output,
        overwrite=arguments.overwrite,
    )


if __name__ == "__main__":
    main()
