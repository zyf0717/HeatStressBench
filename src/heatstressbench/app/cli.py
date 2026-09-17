"""HeatStressBench command-line parser and error boundary."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable

from heatstressbench import __version__
from heatstressbench.app.commands import configuration, data, runs, targets
from heatstressbench.app.commands.common import emit, positive_integer
from heatstressbench.app.config import INIT_DATASETS, INIT_PURPOSES
from heatstressbench.app.diagnostics import DiagnosticError, render_diagnostics
from heatstressbench.errors import HeatStressBenchError

Handler = Callable[[argparse.Namespace], int]


def _command(parser: argparse.ArgumentParser, handler: Handler) -> argparse.ArgumentParser:
    parser.set_defaults(handler=handler)
    return parser


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="hsb")
    root.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    root.add_argument("--work-root", default=".hsb/work", metavar="PATH")
    root.add_argument("--debug", action="store_true")
    commands = root.add_subparsers(dest="command", required=True)

    init_parser = commands.add_parser(
        "init",
        description=(
            "Create a provider- and purpose-aware run configuration. Missing choices are "
            "prompted in an interactive terminal; non-interactive use must supply them as flags. "
            "Relative path inputs use the invocation directory and are stored relative to CONFIG."
        ),
        epilog=(
            "examples:\n"
            "  hsb init\n"
            "  hsb init .hsb/configs/run.yaml --dataset generator-n --purpose comparison\n"
            "  hsb init .hsb/configs/csv.yaml --dataset csv --purpose comparison "
            "--dataset-path input.csv\n"
            "  hsb init .hsb/configs/era5.yaml --dataset era5-global --purpose comparison "
            "--from 2025-01-01 --to 2025-01-31"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    init_command = _command(init_parser, configuration.initialize)
    init_command.add_argument(
        "output",
        nargs="?",
        metavar="CONFIG",
        help="configuration path (default: .hsb/configs/run.yaml)",
    )
    init_command.add_argument(
        "--dataset",
        choices=INIT_DATASETS,
        help="dataset to configure; decomposition purpose implies decomposition-sweep",
    )
    init_command.add_argument("--purpose", choices=INIT_PURPOSES, help="run purpose")
    init_command.add_argument(
        "--dataset-path",
        metavar="PATH",
        help="CSV source or existing NASA POWER/ERA5 acquisition",
    )
    init_command.add_argument(
        "--mapping", metavar="PATH", help="optional JSON column/unit mapping for CSV"
    )
    init_command.add_argument(
        "--from", dest="date_from", metavar="YYYY-MM-DD", help="first remote execution date"
    )
    init_command.add_argument(
        "--to", dest="date_to", metavar="YYYY-MM-DD", help="last remote execution date"
    )
    init_command.add_argument(
        "--output-root",
        metavar="PATH",
        help="run output directory (default: .hsb/runs)",
    )
    init_command.add_argument(
        "--overwrite",
        action="store_true",
        help="replace an existing configuration without prompting",
    )
    init_command.add_argument("--json", action="store_true", dest="json_output")

    validate_command = _command(commands.add_parser("validate"), configuration.validate)
    validate_command.add_argument("config")
    validate_command.add_argument("--json", action="store_true", dest="json_output")

    run_command = _command(commands.add_parser("run"), runs.run)
    run_command.add_argument("config")
    run_command.add_argument("--dataset-source")
    run_command.add_argument("--json", action="store_true", dest="json_output")

    resume_command = _command(commands.add_parser("resume"), runs.resume)
    resume_command.add_argument("run")
    resume_command.add_argument("--dataset-source")
    resume_command.add_argument("--json", action="store_true", dest="json_output")

    verify_command = _command(commands.add_parser("verify"), runs.verify)
    verify_command.add_argument("run")
    verify_command.add_argument("--dataset-source")
    verify_command.add_argument(
        "--workers",
        type=positive_integer,
        metavar="N",
        help="maximum shards to verify concurrently (default: automatic)",
    )
    verify_command.add_argument("--json", action="store_true", dest="json_output")

    status_command = _command(commands.add_parser("status"), runs.run_status)
    status_command.add_argument("run")
    status_command.add_argument("--json", action="store_true", dest="json_output")

    analyze_command = _command(commands.add_parser("analyze"), runs.analyze_run)
    analyze_command.add_argument("run")
    analyze_command.add_argument("--overwrite", action="store_true")
    analyze_command.add_argument("--json", action="store_true", dest="json_output")

    _command(commands.add_parser("info"), configuration.info)
    doctor_command = _command(commands.add_parser("doctor"), configuration.diagnose)
    doctor_command.add_argument("config", nargs="?")
    doctor_command.add_argument("--json", action="store_true", dest="json_output")

    for name in ("datasets", "targets", "metrics"):
        public_catalog = _command(commands.add_parser(name), data.public_catalog)
        public_catalog.add_argument("--json", action="store_true", dest="json_output")

    catalog = commands.add_parser("catalog").add_subparsers(dest="action", required=True)
    catalog_list = _command(catalog.add_parser("list"), data.catalog)
    catalog_list.add_argument("kind", choices=("metrics", "presets", "targets"))
    catalog_show = _command(catalog.add_parser("show"), data.catalog)
    catalog_show.add_argument("kind", choices=("metrics", "presets", "targets"))
    catalog_show.add_argument("reference")

    data_commands = commands.add_parser("data").add_subparsers(dest="action", required=True)
    acquire = _command(data_commands.add_parser("acquire"), data.data)
    acquire.add_argument("preset")
    acquire.add_argument("output")
    acquire.add_argument("--from", dest="from_month", required=True, metavar="YYYY-MM")
    acquire.add_argument("--to", dest="to_month", required=True, metavar="YYYY-MM")
    build = _command(data_commands.add_parser("build"), data.data)
    build.add_argument("preset")
    build.add_argument("output")
    build.add_argument("--source")
    build.add_argument("--mapping")
    build.add_argument("--source-notes")
    build.add_argument("--rows", type=int, help="Generator N row count (default: 4096)")
    verify = _command(data_commands.add_parser("verify"), data.data)
    verify.add_argument("preset")
    verify.add_argument("bundle")
    verify.add_argument("--source")

    target_commands = commands.add_parser("target").add_subparsers(dest="action", required=True)
    inspect = _command(target_commands.add_parser("inspect"), targets.target)
    inspect.add_argument("target")
    inspect.add_argument("--version")
    build_target = _command(target_commands.add_parser("build"), targets.target)
    build_target.add_argument("target")
    build_target.add_argument("image")
    build_target.add_argument("--version")
    build_target.add_argument("--source")
    build_target.add_argument("--build-arg", action="append", default=[])
    run_target = _command(target_commands.add_parser("run"), targets.target)
    run_target.add_argument("target")
    run_target.add_argument("image")
    run_target.add_argument("workload")
    run_target.add_argument("--version")
    run_target.add_argument(
        "--variant",
        choices=("decomposition", "generated", "nasa-power", "era5"),
        default="generated",
    )
    run_target.add_argument("--cycles", type=int, default=1)
    run_target.add_argument("--timeout", type=int, default=300)

    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.handler(args)
    except DiagnosticError as error:
        if getattr(args, "json_output", False):
            emit(
                {
                    "valid": False,
                    "diagnostics": [diagnostic.as_dict() for diagnostic in error.diagnostics],
                }
            )
        else:
            print(render_diagnostics(error.diagnostics), file=sys.stderr)
        return 2
    except (HeatStressBenchError, OSError, ValueError) as error:
        if args.debug:
            raise
        if getattr(args, "json_output", False):
            emit({"error": str(error), "type": type(error).__name__})
        else:
            print(
                f"{type(error).__name__}: {error}\nRerun with --debug for a traceback.",
                file=sys.stderr,
            )
        return 2
