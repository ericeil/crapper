"""Command line for the multi-language CRAP tool."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from crapper.analyze import analyze_files
from crapper.config import ConfigError, build_tool_args
from crapper.coverage import CoverageBundle, load_bundle
from crapper.discover import (
    CLOJURE_TEST_SUFFIXES,
    GO_TEST_SUFFIX,
    JS_TEST_SUFFIXES,
    SKIP_DIRS,
    TEST_DIRS,
    is_test_file,
    iter_source_files,
    language_of,
)
from crapper.metrics import write_metrics
from crapper.report import format_report
from crapper.runners import run_coverage, validate_jacoco_version

_SKIPPED_DIRS = ", ".join(sorted(SKIP_DIRS | TEST_DIRS))
_TEST_PATTERNS = ", ".join(
    [
        f"*{GO_TEST_SUFFIX}",
        *[f"*{suffix}" for suffix in CLOJURE_TEST_SUFFIXES],
        *[f"*{suffix}" for suffix in JS_TEST_SUFFIXES],
        "test_*.py",
        "*_test.py",
        "conftest.py",
        "*Tests.swift",
    ]
)

HELP = f"""\
Usage: crapper [options] [path-or-filter ...]

Detect the language of each source file and score it with the CRAP metric
CRAP = CC² × (1 − coverage)³ + CC. Writes .metrics/crap.edn for uml-viewer
and prints a report sorted worst first.

Languages: Clojure (.clj .cljc .cljs .bb), Java (.java), Kotlin (.kt),
Go (.go), TypeScript and JavaScript (.ts .tsx .mts .cts .js .jsx .mjs .cjs),
Rust (.rs), Python (.py), Swift (.swift).

Options:
  -h, --help                    Print this help and exit.
  --root <path>                 Project root. Metrics are written here.
                                Default: the current directory.
  -s, --source-root <path>      Walk this tree instead of the project root.
                                May be repeated.
  --changed                     Analyze added and modified source files from
                                git status.
  --no-coverage                 Score complexity only. Coverage and CRAP are N/A.
  --use-existing-coverage       Read coverage already on disk. Do not rerun tests.
  --coverage-command <cmd>      Run this command instead of the per-language
                                coverage tools, then read the reports it wrote.
  --gradle-arg <arg>            Extra argument for the Gradle JaCoCo run.
                                Repeat for more than one. A value may start
                                with '-', as in --gradle-arg=-DJacoco.
  --maven-arg <arg>             Extra argument for the Maven JaCoCo run.
                                Repeat for more than one.
  --jacoco-version <version>    JaCoCo toolVersion for the Gradle init script
                                when the build has not set one. Default: 0.8.12,
                                used only when Gradle's bundled JaCoCo is older.
                                A version given here is written even if Gradle's
                                bundled JaCoCo is newer. crapper.toml may set
                                jacoco-version; this flag replaces it.
  --threshold <number>          Exit 2 when the worst CRAP score is above this.

Arguments:
  path              File or directory to analyze. Test paths are included when
                    you name them explicitly.
  filter            When the argument is not a path, only source files whose
                    path contains this text are analyzed.

With no paths, source files under the project root are analyzed. Directories
named {_SKIPPED_DIRS} are skipped, as are {_TEST_PATTERNS}.

Coverage, when it is produced:
  Clojure      clj -M:cov --lcov, then Cloverage form counts or LCOV
  Java/Kotlin  Maven or Gradle JaCoCo instruction coverage, for each pom.xml
               or build.gradle module. The Gradle init script pins JaCoCo
               0.8.12 when the build still uses Gradle's older bundled version.
               Extra arguments come from crapper.toml (gradle-args, maven-args,
               jacoco-version) and then from --gradle-arg, --maven-arg, and
               --jacoco-version. They are not added to --coverage-command.
  Go           go test ./... -coverprofile=...
  TypeScript   npm run coverage, Vitest's own LCOV, or c8 around npm test
  Rust         cargo llvm-cov, or cargo tarpaulin, in the nearest Cargo.toml
  Python       coverage.py LCOV, via pytest or unittest, per project
  Swift        swift test --enable-code-coverage, then llvm-cov JSON;
               or xcodebuild test and xcrun xccov view --report --json

uml-viewer joins .metrics/crap.edn on :namespace and :name.
  Clojure      the ns, and the defn name
  Java         package.Class, and the method name
  Kotlin       package.Class, or package.FileKt for top-level functions
  Go           import path, or import.path.Receiver for methods
  TypeScript   dotted module path, or module.Class for methods
  Rust         crate::module, or crate::module::Type for methods
  Python       dotted module path, or module.Class for methods
  Swift        the module, or Module.Type for methods and properties
"""


@dataclass
class Options:
    action: str
    message: str = ""
    exit_code: int = 0
    project_root: Path = field(default_factory=lambda: Path("."))
    source_roots: list[str] = field(default_factory=list)
    positionals: list[str] = field(default_factory=list)
    no_coverage: bool = False
    use_existing_coverage: bool = False
    coverage_command: str | None = None
    gradle_args: list[str] = field(default_factory=list)
    maven_args: list[str] = field(default_factory=list)
    jacoco_version: str | None = None
    threshold: float | None = None
    changed: bool = False


def _take(args: list[str], index: int, option: str) -> str:
    if index + 1 >= len(args) or not args[index + 1] or args[index + 1].startswith("-"):
        raise ValueError(f"{option} requires a value")
    return args[index + 1]


def _option_value(args: list[str], index: int, option: str) -> tuple[str, int]:
    """The value of `option`, either `--option=value` or the next argument.

    The next argument may itself start with `-`, so `--gradle-arg -DJacoco`
    and `--gradle-arg=--tests` both work.
    """

    prefix = option + "="
    if args[index].startswith(prefix):
        value = args[index][len(prefix) :]
        if not value:
            raise ValueError(f"{option} requires a value")
        return value, index + 1
    if index + 1 >= len(args) or args[index + 1] == "":
        raise ValueError(f"{option} requires a value")
    return args[index + 1], index + 2


def _append_source(options: Options, value: str) -> None:
    options.source_roots.append(value)


def _set_root(options: Options, value: str) -> None:
    options.project_root = Path(value)


def _set_coverage_command(options: Options, value: str) -> None:
    options.coverage_command = value


def _set_threshold(options: Options, value: str) -> None:
    try:
        options.threshold = float(value)
    except ValueError as exc:
        raise ValueError("--threshold requires a number") from exc


def _append_gradle(options: Options, args: list[str], index: int) -> int:
    value, index = _option_value(args, index, "--gradle-arg")
    options.gradle_args.append(value)
    return index


def _append_maven(options: Options, args: list[str], index: int) -> int:
    value, index = _option_value(args, index, "--maven-arg")
    options.maven_args.append(value)
    return index


def _set_jacoco_version(options: Options, args: list[str], index: int) -> int:
    value, index = _option_value(args, index, "--jacoco-version")
    options.jacoco_version = validate_jacoco_version(value)
    return index


_VALUED = {
    "-s": _append_source,
    "--source-root": _append_source,
    "--root": _set_root,
    "--coverage-command": _set_coverage_command,
    "--threshold": _set_threshold,
}
_FLAGS = {
    "--no-coverage": "no_coverage",
    "--use-existing-coverage": "use_existing_coverage",
    "--changed": "changed",
}
_TOOL_OPTIONS = {
    "--gradle-arg": _append_gradle,
    "--maven-arg": _append_maven,
    "--jacoco-version": _set_jacoco_version,
}


def _apply_arg(options: Options, args: list[str], index: int) -> int:
    arg = args[index]
    tool = _TOOL_OPTIONS.get(arg.split("=", 1)[0])
    if tool is not None:
        return tool(options, args, index)
    if arg in _VALUED:
        _VALUED[arg](options, _take(args, index, arg))
        return index + 2
    if arg in _FLAGS:
        setattr(options, _FLAGS[arg], True)
        return index + 1
    if arg.startswith("-"):
        raise ValueError(f"Unknown option: {arg}")
    options.positionals.append(arg)
    return index + 1


def _parse_options(args: list[str]) -> Options:
    options = Options(action="analyze")
    index = 0
    while index < len(args):
        index = _apply_arg(options, args, index)
    return options


def _coverage_conflict(options: Options) -> Options | None:
    if options.no_coverage and options.coverage_command:
        return Options(
            action="help",
            message=f"--no-coverage cannot be combined with --coverage-command\n\n{HELP}",
            exit_code=1,
        )
    return None


def parse_args(argv: list[str] | None = None) -> Options:
    args = list(sys.argv[1:] if argv is None else argv)
    if any(arg in {"-h", "--help"} for arg in args):
        return Options(action="help", message=HELP, exit_code=0)
    try:
        options = _parse_options(args)
    except ValueError as exc:
        return Options(action="help", message=f"{exc}\n\n{HELP}", exit_code=1)
    conflict = _coverage_conflict(options)
    if conflict is not None:
        return conflict
    return options


class GitError(Exception):
    """git could not describe the working tree. `code` is git's status."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _git(root: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _changed_files(root: Path) -> list[Path]:
    """Added and modified files from git, including files in new directories.

    Paths come from `git status -z`, which does not quote non-ASCII names.
    They are resolved from the repository root, then limited to `root`, so
    `--root` can be a subdirectory. Deleted files are left out.
    """

    top_result = _git(root, ["rev-parse", "--show-toplevel"])
    if top_result.returncode != 0:
        raise GitError(top_result.returncode, top_result.stderr.strip() or "git status failed")
    status = _git(
        root,
        [
            "status",
            "--porcelain",
            "-z",
            "--no-renames",
            "--untracked-files=all",
            "--",
            ".",
        ],
    )
    if status.returncode != 0:
        raise GitError(status.returncode, status.stderr.strip() or "git status failed")
    top = Path(top_result.stdout.strip())
    limit = root.resolve()
    found: list[Path] = []
    for entry in status.stdout.split("\0"):
        if len(entry) < 4:
            continue
        path = (top / entry[3:]).resolve()
        if path.is_file() and path.is_relative_to(limit):
            found.append(path)
    return found


def _positionals(root: Path, args: list[str]) -> tuple[list[Path], list[str]]:
    existing: list[Path] = []
    filters: list[str] = []
    for arg in args:
        candidate = Path(arg)
        if not candidate.is_absolute():
            candidate = root / arg
        if candidate.exists():
            existing.append(candidate.resolve())
        else:
            filters.append(arg)
    return existing, filters


def _changed_source(root: Path) -> list[Path]:
    return [
        path
        for path in _changed_files(root)
        if language_of(path) is not None and not is_test_file(path)
    ]


def _explicit_files(existing: list[Path]) -> list[Path]:
    files: list[Path] = []
    for path in existing:
        if path.is_dir():
            files.extend(iter_source_files([path]))
        elif language_of(path) is not None:
            files.append(path)
    return files


def _selected(options: Options, root: Path, existing: list[Path]) -> list[Path]:
    if options.changed:
        return _changed_source(root)
    if options.source_roots:
        return iter_source_files([(root / path).resolve() for path in options.source_roots])
    if existing:
        return _explicit_files(existing)
    return iter_source_files([root])


def _apply_filters(files: list[Path], filters: list[str]) -> list[Path]:
    if not filters:
        return files
    return [path for path in files if any(item in path.as_posix() for item in filters)]


def select_files(options: Options) -> list[Path]:
    root = options.project_root.resolve()
    existing, filters = _positionals(root, options.positionals)
    files = _apply_filters(_selected(options, root, existing), filters)
    return sorted({path.resolve() for path in files}, key=lambda path: path.as_posix())


def _show_help(options: Options) -> int:
    stream = sys.stdout if options.exit_code == 0 else sys.stderr
    print(options.message, file=stream, end="" if options.message.endswith("\n") else "\n")
    return options.exit_code


def _coverage_bundle(
    options: Options,
    root: Path,
    files: list[Path],
    gradle_args: list[str],
    maven_args: list[str],
    jacoco_version: str | None,
):
    if options.no_coverage:
        return None
    if options.use_existing_coverage:
        return load_bundle(root)
    if options.coverage_command and (gradle_args or maven_args or jacoco_version):
        print(
            "--gradle-arg, --maven-arg, and --jacoco-version are not added to --coverage-command.",
            file=sys.stderr,
        )
    status = run_coverage(
        root,
        files,
        options.coverage_command,
        gradle_args=gradle_args,
        maven_args=maven_args,
        jacoco_version=jacoco_version,
    )
    if options.coverage_command and status not in (0, None):
        return CoverageBundle()
    return load_bundle(root)


def _threshold_status(options: Options, entries) -> int:
    if options.threshold is None:
        return 0
    scored = [entry.crap for entry in entries if entry.crap is not None]
    if scored and max(scored) > options.threshold:
        print(
            f"CRAP threshold exceeded: {max(scored):.1f} > {options.threshold:.1f}",
            file=sys.stderr,
        )
        return 2
    return 0


def run(argv: list[str] | None = None) -> int:
    options = parse_args(argv)
    if options.action == "help":
        return _show_help(options)

    root = options.project_root.resolve()
    try:
        configured_gradle, configured_maven, configured_jacoco = build_tool_args(root)
        files = select_files(options)
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except GitError as exc:
        print(str(exc), file=sys.stderr)
        return exc.code
    if not files:
        print("No source files to analyze.")
        return 0

    entries = analyze_files(
        files,
        root,
        _coverage_bundle(
            options,
            root,
            files,
            [*configured_gradle, *options.gradle_args],
            [*configured_maven, *options.maven_args],
            options.jacoco_version or configured_jacoco,
        ),
    )
    metrics = write_metrics(entries, root)
    print(format_report(entries), end="", flush=True)
    print(f"Wrote {metrics}", file=sys.stderr)
    return _threshold_status(options, entries)


def main(argv: list[str] | None = None) -> None:
    sys.exit(run(argv))
