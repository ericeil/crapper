"""Run each language's coverage tool, then leave the reports for the loader.

Failures are reported and do not stop analysis. A language with no coverage
tool scores its functions at 0%. A failed Gradle or Maven build does too
when it leaves no JaCoCo XML; a report that is present is used.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

from crapper.discover import is_test_file, language_of


def _coverage_module():
    """The coverage loader.

    Imported on use: coverage imports nearest_marker from this module.
    """

    from crapper import coverage

    return coverage

# JaCoCo 0.8.7 is the first release that accepts the Kotlin 1.5+ `*S KotlinDebug`
# SMAP. 0.8.12 matches the CLI used to merge Gradle exec data, and it understands
# the debug info emitted by Kotlin 1.8.
JACOCO_VERSION = "0.8.12"
_JACOCO_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+){1,3}(?:-[0-9A-Za-z.]+)?$")

_MAVEN = [
    "mvn",
    "-q",
    f"org.jacoco:jacoco-maven-plugin:{JACOCO_VERSION}:prepare-agent",
    "test",
    f"org.jacoco:jacoco-maven-plugin:{JACOCO_VERSION}:report",
]

_JVM_SUFFIXES = (".java", ".kt")
_GRADLE_BUILD_FILES = ("build.gradle", "build.gradle.kts")
_GRADLE_SETTINGS_FILES = ("settings.gradle", "settings.gradle.kts")
_GRADLE_REPORT = Path("build/reports/jacoco/test/jacocoTestReport.xml")
# Applied from outside the build, like the Maven goals, so the project's
# build file needs no change. `allprojects` here runs before the build script,
# so a project that assigns `jacoco.toolVersion` keeps that assignment.
# Gradle's bundled JaCoCo is replaced only when it is older than the version
# crapper selected. An explicit version is written even when the bundled one
# is newer; the build script can still replace it afterwards.
_GRADLE_INIT = """\
def crapperJacocoVersion = '{version}'
def crapperJacocoForce = {force}

def crapperJacocoOlder = {{ left, right ->
    def parts = {{ text ->
        def found = []
        def matcher = (text.toString() =~ /(\\d+)/)
        while (matcher.find()) {{
            found << (matcher.group(1) as int)
        }}
        found
    }}
    def a = parts(left)
    def b = parts(right)
    def n = Math.max(a.size(), b.size())
    for (def i = 0; i < n; i++) {{
        def av = i < a.size() ? a[i] : 0
        def bv = i < b.size() ? b[i] : 0
        if (av != bv) {{
            return av < bv
        }}
    }}
    false
}}

allprojects {{
    apply plugin: 'jacoco'
    if (crapperJacocoForce || crapperJacocoOlder(jacoco.toolVersion, crapperJacocoVersion)) {{
        jacoco.toolVersion = crapperJacocoVersion
    }}
    tasks.withType(JacocoReport) {{
        reports {{
            xml.required = true
        }}
    }}
}}
"""


def validate_jacoco_version(version: str) -> str:
    """Reject a version that cannot be embedded in the Gradle init script."""

    if not isinstance(version, str) or not _JACOCO_VERSION_RE.fullmatch(version):
        raise ValueError(f"JaCoCo version must look like {JACOCO_VERSION}, not {version!r}")
    return version


def gradle_init_script(version: str = JACOCO_VERSION, *, explicit: bool = False) -> str:
    """Groovy init script that applies JaCoCo and selects `version`.

    `explicit` writes `version` even when Gradle already bundles a newer
    JaCoCo. Either way the build script runs afterwards and can assign
    `jacoco.toolVersion` itself.
    """

    validate_jacoco_version(version)
    return _GRADLE_INIT.format(version=version, force="true" if explicit else "false")


def _warn(message: str) -> None:
    print(message, file=sys.stderr)


def _show(command: str | list[str]) -> str:
    if isinstance(command, str):
        return command
    return " ".join(shlex.quote(part) for part in command)


def run_shell(command: str | list[str], cwd: Path) -> int:
    """Run a coverage command.

    A list is an argument vector and does not go through a shell, so a path
    with spaces or metacharacters stays one argument. A string is a command
    the user typed in `--coverage-command` and runs in a shell.
    """

    _warn(f"+ ({cwd}) {_show(command)}")
    try:
        if isinstance(command, str):
            completed = subprocess.run(command, cwd=cwd, shell=True)
        else:
            completed = subprocess.run(list(command), cwd=cwd)
    except OSError as exc:
        _warn(f"Coverage command failed to start: {exc}")
        return 127
    return completed.returncode


def nearest_marker(start: Path, marker: str, stop: Path) -> Path | None:
    current = start if start.is_dir() else start.parent
    stop = stop.resolve()
    while True:
        if (current / marker).is_file():
            return current
        if current == stop or current.parent == current:
            return None
        current = current.parent


def _clean_dir(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)


def _remove_file(path: Path) -> None:
    if path.is_file():
        path.unlink()


_COVERAGE_DIRS = {"typescript", "rust", "go", "python"}


def _outside_language_dirs(coverage: Path, path: Path) -> bool:
    relative = path.relative_to(coverage)
    if path.name in _COVERAGE_DIRS:
        return False
    return not _COVERAGE_DIRS.intersection(relative.parts)


def _remove_cloverage_html(coverage: Path) -> None:
    for path in coverage.rglob("*.html"):
        if not _outside_language_dirs(coverage, path):
            continue
        path.unlink()


def _remove_empty_dirs(coverage: Path) -> None:
    directories = [path for path in coverage.rglob("*") if path.is_dir()]
    for path in sorted(directories, reverse=True):
        if not _outside_language_dirs(coverage, path):
            continue
        try:
            path.rmdir()
        except OSError:
            continue


def _clean_clojure(root: Path) -> None:
    """Remove Cloverage's HTML and top-level lcov without touching other reports.

    Other languages keep their directories. Files that are not Cloverage HTML
    stay, including anything a project keeps under target/coverage itself.
    """

    coverage = root / "target" / "coverage"
    if not coverage.is_dir():
        return
    lcov = coverage / "lcov.info"
    if lcov.is_file():
        lcov.unlink()
    _remove_cloverage_html(coverage)
    _remove_empty_dirs(coverage)


_VITEST_CONFIGS = (
    "vitest.config.ts",
    "vitest.config.mts",
    "vitest.config.cts",
    "vitest.config.js",
    "vitest.config.mjs",
    "vitest.config.cjs",
)


class PackageJsonError(Exception):
    """package.json is present and cannot be read as an object."""


def _package_json(package: Path) -> dict | None:
    path = package / "package.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PackageJsonError(f"{path}: {exc.msg}") from exc
    if not isinstance(data, dict):
        raise PackageJsonError(f"{path}: expected a JSON object")
    return data


def _uses_vitest(package: Path, scripts: dict) -> bool:
    if "vitest" in str(scripts.get("test", "")):
        return True
    return any((package / name).is_file() for name in _VITEST_CONFIGS)


def _vitest_version(package: Path) -> str | None:
    installed = package / "node_modules" / "vitest" / "package.json"
    if installed.is_file():
        try:
            data = json.loads(installed.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            _warn(f"{installed}: {exc.msg}")
            data = None
        if isinstance(data, dict) and isinstance(data.get("version"), str):
            return data["version"]
    return None


def _manifest_snapshot(package: Path) -> dict[Path, bytes | None]:
    snapshot: dict[Path, bytes | None] = {}
    for name in ("package.json", "package-lock.json", "npm-shrinkwrap.json"):
        path = package / name
        snapshot[path] = path.read_bytes() if path.is_file() else None
    return snapshot


def _restore_manifests(snapshot: dict[Path, bytes | None]) -> None:
    for path, content in snapshot.items():
        if content is None:
            if path.is_file():
                path.unlink()
        elif not path.is_file() or path.read_bytes() != content:
            path.write_bytes(content)


def _ensure_vitest_coverage(package: Path) -> bool:
    """Vitest collects coverage itself. c8 never sees its worker processes."""

    if (package / "node_modules" / "@vitest" / "coverage-v8").is_dir():
        return True
    version = _vitest_version(package)
    spec = f"@vitest/coverage-v8@{version}" if version else "@vitest/coverage-v8"
    _warn(
        f"Installing {spec} so Vitest can write LCOV. "
        "package.json and the lockfile are restored afterward."
    )
    snapshot = _manifest_snapshot(package)
    try:
        code = run_shell(
            ["npm", "install", "--no-save", "--no-package-lock", spec],
            package,
        )
    finally:
        _restore_manifests(snapshot)
    ready = code == 0 and (package / "node_modules" / "@vitest" / "coverage-v8").is_dir()
    if not ready:
        _warn("Vitest's coverage provider is missing. TypeScript coverage will score 0%.")
    return ready


def typescript_packages(root: Path, files: list[Path]) -> list[Path]:
    packages: set[Path] = set()
    root = root.resolve()
    for file in files:
        if language_of(file) != "typescript":
            continue
        package = nearest_marker(file, "package.json", root)
        if package is not None:
            packages.add(package.resolve())
    return sorted(packages)


def typescript_command(
    package: Path, files: list[Path], report_dir: Path
) -> list[str] | None:
    """Argument vector that writes LCOV into `report_dir`, or None when there is no test script."""

    data = _package_json(package)
    if data is None:
        return None
    scripts = data.get("scripts") or {}
    if not isinstance(scripts, dict):
        scripts = {}
    if "coverage" in scripts:
        return ["npm", "run", "coverage"]
    if _uses_vitest(package, scripts):
        return _vitest_coverage_command(package, files, report_dir)
    if "test" not in scripts:
        return None
    return [
        "npx",
        "--yes",
        "c8",
        "--reporter=lcov",
        "--reports-dir",
        str(report_dir),
        "npm",
        "test",
    ]


def _vitest_includes(package: Path, files: list[Path]) -> list[str]:
    includes: list[str] = []
    package = package.resolve()
    for file in files:
        if language_of(file) != "typescript" or is_test_file(file):
            continue
        try:
            relative = Path(file).resolve().relative_to(package)
        except ValueError:
            continue
        includes.append(relative.as_posix())
    return includes


def _vitest_coverage_command(package: Path, files: list[Path], report_dir: Path) -> list[str]:
    binary = package / "node_modules" / ".bin" / "vitest"
    if binary.is_file():
        command = [str(binary)]
    else:
        command = ["npx", "vitest"]
    command.extend(
        [
            "run",
            "--coverage",
            "--coverage.reporter=lcov",
            f"--coverage.reportsDirectory={report_dir}",
            "--coverage.reportOnFailure=true",
        ]
    )
    for include in _vitest_includes(package, files):
        command.append(f"--coverage.include={include}")
    return command


def _coverage_report(root: Path, module: Path, language: str) -> Path:
    root = root.resolve()
    module = module.resolve()
    if module == root:
        return root / "target" / "coverage" / language / "lcov.info"
    slug = module.relative_to(root).as_posix().replace("/", "__")
    return root / "target" / "coverage" / language / slug / "lcov.info"


def rust_modules(root: Path, files: list[Path]) -> list[Path]:
    root = root.resolve()
    return [
        module.resolve()
        for module in _modules_with(files, (".rs",), "Cargo.toml", root)
    ]


def _rust_kind() -> str | None:
    if shutil.which("cargo-llvm-cov"):
        return "llvm-cov"
    if shutil.which("cargo-tarpaulin"):
        return "tarpaulin"
    _warn("Neither cargo-llvm-cov nor cargo-tarpaulin is installed. Installing cargo-llvm-cov.")
    if shutil.which("rustup"):
        code = run_shell(["rustup", "component", "add", "llvm-tools-preview"], Path.home())
        if code != 0:
            _warn("rustup component add llvm-tools-preview failed.")
    code = run_shell(["cargo", "install", "cargo-llvm-cov", "--locked"], Path.home())
    if code == 0 and shutil.which("cargo-llvm-cov"):
        return "llvm-cov"
    _warn("Rust coverage will score 0%.")
    return None


_PYTHON_MARKERS = ("pyproject.toml", "setup.cfg", "setup.py", "pytest.ini", "tox.ini")


def python_roots(root: Path, files: list[Path]) -> list[Path]:
    found: set[Path] = set()
    root = root.resolve()
    for file in files:
        if Path(file).suffix != ".py":
            continue
        module = None
        for marker in _PYTHON_MARKERS:
            module = nearest_marker(Path(file), marker, root)
            if module is not None:
                break
        found.add((module or root).resolve())
    return sorted(found)


def _python_executable(package: Path) -> str:
    for relative in (".venv/bin/python", "venv/bin/python"):
        candidate = package / relative
        if candidate.is_file():
            return str(candidate)
    return "python3"


def uses_pytest(package: Path) -> bool:
    if (package / "pytest.ini").is_file() or (package / "conftest.py").is_file():
        return True
    for name in ("pyproject.toml", "setup.cfg", "tox.ini"):
        path = package / name
        if path.is_file() and "pytest" in path.read_text(encoding="utf-8", errors="replace"):
            return True
    return False


def python_sources(package: Path, files: list[Path]) -> str:
    """Directories coverage.py should report even when a file was never imported."""

    tops: set[str] = set()
    package = package.resolve()
    for file in files:
        path = Path(file)
        if path.suffix != ".py" or is_test_file(path):
            continue
        try:
            relative = path.resolve().relative_to(package)
        except ValueError:
            continue
        tops.add(_source_name(relative))
    return ",".join(sorted(tops))


def _source_name(relative: Path) -> str:
    """A top-level module is named without .py, which coverage.py --source requires."""

    if len(relative.parts) == 1:
        return relative.stem
    return relative.parts[0]


def python_coverage_commands(
    py: str, kind: str, data_file: Path, report: Path, source: str
) -> tuple[list[str], list[str]]:
    run = [py, "-m", "coverage", "run", f"--data-file={data_file}"]
    if source:
        run.append(f"--source={source}")
    if kind == "pytest":
        run.extend(["-m", "pytest"])
    else:
        run.extend(["-m", "unittest", "discover", "-s", "."])
    lcov = [py, "-m", "coverage", "lcov", f"--data-file={data_file}", "-o", str(report)]
    return run, lcov


def _ensure_python_module(py: str, package: Path, module: str) -> bool:
    if run_shell([py, "-c", f"import {module}"], package) == 0:
        return True
    _warn(
        f"Installing {module} for Python coverage. "
        "The project requirements are left unchanged."
    )
    code = run_shell(
        [py, "-m", "pip", "install", "--disable-pip-version-check", module],
        package,
    )
    return code == 0


def rust_coverage_command(kind: str, report: Path) -> list[str]:
    if kind == "llvm-cov":
        return ["cargo", "llvm-cov", "--lcov", "--output-path", str(report)]
    return ["cargo", "tarpaulin", "--out", "Lcov", "--output-dir", str(report.parent)]


def _languages_in(files: list[Path]) -> set[str]:
    found = set()
    for file in files:
        language = language_of(file)
        if language:
            found.add(language)
    return found


def _modules_with(
    files: list[Path], suffixes: tuple[str, ...], marker: str, root: Path
) -> list[Path]:
    modules: set[Path] = set()
    for file in files:
        if Path(file).suffix not in suffixes:
            continue
        module = nearest_marker(file, marker, root)
        if module is not None:
            modules.add(module)
    return sorted(modules)


def _nearest_gradle(file: Path, root: Path) -> Path | None:
    found = [nearest_marker(file, marker, root) for marker in _GRADLE_BUILD_FILES]
    modules = [module for module in found if module is not None]
    return max(modules, key=lambda module: len(module.parts), default=None)


def gradle_modules(root: Path, files: list[Path]) -> list[Path]:
    """Modules for Java and Kotlin files whose nearest build file is Gradle's.

    A directory with both pom.xml and a Gradle build file is a Maven module.
    """

    modules: set[Path] = set()
    for file in files:
        if Path(file).suffix not in _JVM_SUFFIXES:
            continue
        module = _nearest_gradle(file, root)
        if module is None:
            continue
        maven = nearest_marker(file, "pom.xml", root)
        if maven is None or len(module.parts) > len(maven.parts):
            modules.add(module)
    return [module for module in sorted(modules) if not _runs_inside(module, modules)]


def _gradle_build(module: Path) -> Path | None:
    """The directory whose settings file puts this module in a multi-project build."""

    for directory in (module, *module.parents):
        if any((directory / name).is_file() for name in _GRADLE_SETTINGS_FILES):
            return directory
    return None


def _runs_inside(module: Path, modules: set[Path]) -> bool:
    """True when a selected module above this one, in the same build, runs its tests.

    Gradle runs a task in the current project and every project below it. A
    settings file starts a separate build, which an outer run does not enter,
    and without one a module is a build of its own.
    """

    build = _gradle_build(module)
    if build is None:
        return False
    return any(
        outer != module and module.is_relative_to(outer) and outer.is_relative_to(build)
        for outer in modules
    )


def gradle_command(
    module: Path,
    root: Path,
    init_script: Path,
    extra: list[str] | tuple[str, ...] = (),
) -> list[str]:
    """The nearest Gradle wrapper, so a subproject uses its build's wrapper.

    `extra` sits between `test` and `jacocoTestReport`. Gradle gives a task
    option to the task named before it, and `jacocoTestReport` rejects
    `--tests`. `-D` and `-P` are build options and apply from either spot.
    """

    wrapper = nearest_marker(module, "gradlew", root)
    gradle = str(wrapper / "gradlew") if wrapper is not None else "gradle"
    # --continue so a failing test task in one module does not skip the rest.
    return [gradle, "--init-script", str(init_script), "--continue", "test", *extra, "jacocoTestReport"]


def maven_command(extra: list[str] | tuple[str, ...] = ()) -> list[str]:
    """JaCoCo's Maven goals, plus any extra arguments from the user."""

    return [*_MAVEN, *extra]


def _cover_clojure(root: Path) -> None:
    if not (root / "deps.edn").is_file() and not (root / "bb.edn").is_file():
        _warn("No deps.edn or bb.edn; skipping Clojure coverage.")
        return
    _clean_clojure(root)
    code = run_shell(["clj", "-M:cov", "--lcov"], root)
    if code != 0:
        _warn("clj -M:cov --lcov failed; retrying without --lcov.")
        code = run_shell(["clj", "-M:cov"], root)
    if code != 0:
        _warn(f"Clojure coverage exited {code}. Clojure coverage will score 0%.")


def _cover_jvm(
    root: Path,
    files: list[Path],
    gradle_args: list[str] | tuple[str, ...],
    maven_args: list[str] | tuple[str, ...],
    jacoco_version: str | None = None,
) -> None:
    """Java and Kotlin share one JaCoCo run per module."""

    modules = _modules_with(files, _JVM_SUFFIXES, "pom.xml", root)
    gradle = gradle_modules(root, files)
    if not modules and not gradle:
        _warn("No pom.xml or build.gradle; skipping Java and Kotlin coverage.")
        return
    failures = _cover_maven(modules, maven_args)
    failures.extend(_cover_gradle(root, gradle, gradle_args, jacoco_version))
    found = _coverage_module().jacoco_reports_found(root)
    for code, module in failures:
        _warn(_jvm_failure(code, module, found=found))


def _jvm_failure(code: int, module: Path, *, found: bool) -> str:
    """What to print after a non-zero Gradle or Maven exit.

    `found` means a JaCoCo XML report is on disk and will be read. A failing
    test suite often still writes that report; only an empty result scores 0%.
    """

    if found:
        return (
            f"JaCoCo build exited {code} in {module} "
            "(for example, failing tests), but coverage data was found and used."
        )
    return (
        f"JaCoCo coverage exited {code} in {module}. "
        "Java and Kotlin coverage will score 0%."
    )


def _cover_maven(
    modules: list[Path], extra: list[str] | tuple[str, ...]
) -> list[tuple[int, Path]]:
    failures: list[tuple[int, Path]] = []
    for module in modules:
        _clean_dir(module / "target" / "site" / "jacoco")
        exec_file = module / "target" / "jacoco.exec"
        if exec_file.exists():
            exec_file.unlink()
        code = run_shell(maven_command(extra), module)
        if code != 0:
            failures.append((code, module))
    return failures


def _cover_gradle(
    root: Path,
    modules: list[Path],
    extra: list[str] | tuple[str, ...],
    jacoco_version: str | None = None,
) -> list[tuple[int, Path]]:
    if not modules:
        return []
    failures: list[tuple[int, Path]] = []
    with tempfile.TemporaryDirectory() as scratch:
        init_script = Path(scratch) / "jacoco.gradle"
        script = gradle_init_script(
            jacoco_version or JACOCO_VERSION,
            explicit=jacoco_version is not None,
        )
        init_script.write_text(script, encoding="utf-8")
        for module in modules:
            (module / _GRADLE_REPORT).unlink(missing_ok=True)
            code = run_shell(gradle_command(module, root, init_script, extra), module)
            if code != 0:
                failures.append((code, module))
    _write_merged_jacoco(root)
    return failures


_WALK_SKIP = {".git", ".gradle", "node_modules", "target"}
# `main` is the production output. `jmh` is the benchmark source set; those
# classes are not under `main`, so a report that only reads `main` cannot
# join them. Test outputs stay out of the report.
_MAIN_CLASS_DIRS = (
    ("classes", "java", "main"),
    ("classes", "kotlin", "main"),
    ("classes", "kotlin", "jvm", "main"),
    ("classes", "scala", "main"),
    ("classes", "java", "jmh"),
    ("classes", "kotlin", "jmh"),
    ("classes", "kotlin", "jvm", "jmh"),
    ("classes", "scala", "jmh"),
    ("jmh-classes",),
)
_JACOCO_CLI_JAR = f"org.jacoco.cli-{JACOCO_VERSION}-nodeps.jar"
_JACOCO_CLI_URL = (
    "https://repo1.maven.org/maven2/org/jacoco/org.jacoco.cli/"
    f"{JACOCO_VERSION}/org.jacoco.cli-{JACOCO_VERSION}-nodeps.jar"
)


def jacoco_class_dirs(root: Path) -> list[Path]:
    """Class directories JaCoCo should read for every Gradle module under `root`.

    Production classes, plus the JMH benchmark output when that source set
    was compiled. Test class directories are not included.
    """

    found: list[Path] = []
    for dirpath, dirnames, _filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in _WALK_SKIP and not name.startswith(".")]
        if Path(dirpath).name != "build":
            continue
        build = Path(dirpath)
        for parts in _MAIN_CLASS_DIRS:
            candidate = build.joinpath(*parts)
            if candidate.is_dir():
                found.append(candidate)
        dirnames[:] = [name for name in dirnames if name in {"classes", "jacoco"}]
    return sorted(found)


def jacoco_exec_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in _WALK_SKIP and not name.startswith(".")]
        if Path(dirpath).name != "jacoco":
            continue
        for name in filenames:
            if name.endswith(".exec"):
                found.append(Path(dirpath) / name)
        dirnames.clear()
    return sorted(found)


def jacoco_report_command(
    java: str, cli: Path, execs: list[Path], classes: list[Path], xml: Path
) -> list[str]:
    command = [java, "-Xmx2g", "-jar", str(cli), "report"]
    command.extend(str(path) for path in execs)
    for classes_dir in classes:
        command.extend(["--classfiles", str(classes_dir)])
    command.extend(["--xml", str(xml), "--name", "crapper"])
    return command


def _jacoco_cli_jar() -> Path | None:
    cache = Path.home() / ".cache" / "crapper"
    jar = cache / _JACOCO_CLI_JAR
    if jar.is_file() and jar.stat().st_size > 1_000_000:
        return jar
    cache.mkdir(parents=True, exist_ok=True)
    partial = jar.with_suffix(".part")
    try:
        with urllib.request.urlopen(_JACOCO_CLI_URL, timeout=60) as response:
            partial.write_bytes(response.read())
    except OSError as exc:
        _warn(f"Could not download JaCoCo CLI: {exc}")
        if partial.exists():
            partial.unlink()
        return None
    partial.replace(jar)
    return jar


def _merged_report_path(root: Path, classes: Path) -> Path:
    relative = classes.relative_to(root).as_posix().replace("/", "_")
    return root / _coverage_module().MERGED_JACOCO_DIR / f"{relative}.xml"


def _write_merged_jacoco(root: Path) -> None:
    """XML reports for every module's main classes, using every exec file.

    Gradle's jacocoTestReport task only analyzes the classes of its own
    project. A root test that calls into a subproject then shows 0% for that
    code even though the exec file recorded it. JaCoCo also refuses one
    report that contains two classes of the same name, so each class
    directory is reported on its own.
    """

    classes = jacoco_class_dirs(root)
    execs = jacoco_exec_files(root)
    if not classes or not execs:
        return
    if shutil.which("java") is None:
        _warn("java is not on PATH. Per-module JaCoCo reports will be used.")
        return
    cli = _jacoco_cli_jar()
    if cli is None:
        return
    out = root / _coverage_module().MERGED_JACOCO_DIR
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    wrote = False
    for classes_dir in classes:
        xml = _merged_report_path(root, classes_dir)
        code = run_shell(jacoco_report_command("java", cli, execs, [classes_dir], xml), root)
        if code != 0 or not xml.is_file():
            xml.unlink(missing_ok=True)
            continue
        wrote = True
    if not wrote:
        _warn("JaCoCo could not merge module reports. Per-module reports will be used.")


def _cover_go(root: Path, files: list[Path]) -> None:
    modules = _modules_with(files, (".go",), "go.mod", root)
    if not modules:
        _warn("No go.mod; skipping Go coverage.")
        return
    for module in modules:
        profile = module / "target" / "coverage" / "go" / "coverage.out"
        profile.parent.mkdir(parents=True, exist_ok=True)
        if profile.exists():
            profile.unlink()
        code = run_shell(["go", "test", "./...", f"-coverprofile={profile}"], module)
        if code != 0:
            _warn(f"Go coverage exited {code} in {module}. Go coverage will score 0%.")


def _prepare_report(report: Path) -> None:
    if report.parent.exists():
        shutil.rmtree(report.parent)
    report.parent.mkdir(parents=True, exist_ok=True)


def _cover_typescript(root: Path, files: list[Path]) -> None:
    packages = typescript_packages(root, files)
    if not packages:
        _warn("No package.json; skipping TypeScript coverage.")
        return
    for package in packages:
        report = _coverage_report(root, package, "typescript")
        try:
            command = typescript_command(package, files, report.parent)
        except PackageJsonError as exc:
            _warn(str(exc))
            continue
        if command is None:
            _warn(f"No package.json test script in {package}; skipping TypeScript coverage.")
            continue
        if _needs_vitest_provider(command) and not _ensure_vitest_coverage(package):
            continue
        _prepare_report(report)
        code = run_shell(command, package)
        if code != 0:
            _warn(f"TypeScript coverage exited {code} in {package}. TypeScript coverage will score 0%.")


def _needs_vitest_provider(command: list[str]) -> bool:
    if command[:3] == ["npm", "run", "coverage"]:
        return False
    return any(Path(part).name == "vitest" for part in command)


def _python_kind(py: str, package: Path) -> str:
    if not uses_pytest(package):
        return "unittest"
    if _ensure_python_module(py, package, "pytest"):
        return "pytest"
    _warn(f"pytest is missing in {package}. Falling back to unittest.")
    return "unittest"


def _record_python_lcov(
    package: Path, code: int, data_file: Path, lcov_cmd: str | list[str]
) -> None:
    if not data_file.exists():
        if code != 0:
            _warn(f"Python coverage exited {code} in {package}. Python coverage will score 0%.")
        return
    lcov_code = run_shell(lcov_cmd, package)
    if lcov_code != 0:
        _warn(f"coverage lcov exited {lcov_code} in {package}. Python coverage will score 0%.")
    elif code != 0:
        _warn(f"Python tests exited {code} in {package}. Coverage was still recorded.")


def _cover_python(root: Path, files: list[Path]) -> None:
    for package in python_roots(root, files):
        report = _coverage_report(root, package, "python")
        py = _python_executable(package)
        if not _ensure_python_module(py, package, "coverage"):
            _warn(f"coverage is missing in {package}. Python coverage will score 0%.")
            continue
        report.parent.mkdir(parents=True, exist_ok=True)
        data_file = report.parent / ".coverage"
        report.unlink(missing_ok=True)
        data_file.unlink(missing_ok=True)
        run_cmd, lcov_cmd = python_coverage_commands(
            py, _python_kind(py, package), data_file, report, python_sources(package, files)
        )
        _record_python_lcov(package, run_shell(run_cmd, package), data_file, lcov_cmd)


def swift_test_command() -> list[str]:
    return ["swift", "test", "--enable-code-coverage"]


def swift_export_command(tool: str, binary: Path, profdata: Path) -> list[str]:
    """argv for llvm-cov's default export, which is JSON.

    Apple LLVM 21 rejects `-format=json` (`Cannot find option named 'json'`).
    Its default export already writes `llvm.coverage.json.export`.
    """

    return [tool, "export", f"-instr-profile={profdata}", str(binary)]


def xcode_export_command(result: Path) -> list[str]:
    return ["xcrun", "xccov", "view", "--report", "--json", str(result)]


def swift_packages(root: Path, files: list[Path]) -> list[Path]:
    root = root.resolve()
    return [module.resolve() for module in _modules_with(files, (".swift",), "Package.swift", root)]


def _first_file(package: Path, pattern: str) -> Path | None:
    matches = [path for path in package.glob(pattern) if path.is_file()]
    if not matches:
        return None
    return sorted(matches)[0]


def swift_profdata(package: Path) -> Path | None:
    debug = _first_file(package, ".build/**/debug/**/codecov/default.profdata")
    if debug is not None:
        return debug
    return _first_file(package, ".build/**/codecov/default.profdata")


def _part_ends_with(path: Path, suffix: str) -> bool:
    return any(part.endswith(suffix) for part in path.parts)


def _in_dsym(path: Path) -> bool:
    return _part_ends_with(path, ".dSYM")


def _in_xctest(path: Path) -> bool:
    return _part_ends_with(path, ".xctest")


def _named_test_file(path: Path) -> bool:
    name = path.name
    if name.endswith("PackageTests") or name.endswith("Tests.xctest"):
        return True
    return name.endswith("Tests") and _in_xctest(path)


def _test_executable(path: Path) -> bool:
    if not path.is_file() or _in_dsym(path):
        return False
    return _named_test_file(path)


def _first_test_binary(base: Path) -> Path | None:
    if not base.is_dir():
        return None
    found = sorted(path for path in base.rglob("*") if _test_executable(path))
    if not found:
        return None
    return found[0]


def _tool_stdout(name: str, args: list[str], cwd: Path | None = None) -> str | None:
    tool = shutil.which(name)
    if not tool:
        return None
    return _command_stdout([tool, *args], cwd)


def _shown_directory(package: Path, text: str) -> Path | None:
    stripped = text.strip()
    if stripped == "":
        return None
    path = Path(stripped)
    if not path.is_absolute():
        path = package / path
    return path


def _swift_bin_path(package: Path) -> Path | None:
    text = _tool_stdout("swift", ["build", "--show-bin-path"], package)
    if text is None:
        return None
    return _shown_directory(package, text)


def swift_test_binary(package: Path) -> Path | None:
    """The test executable.

    Prefer the directory `swift build --show-bin-path` prints. Otherwise
    search `.build`. A current toolchain puts `NameTests` inside
    `NameTests.xctest/Contents/MacOS`. On Linux the `.xctest` file is the
    executable. Older toolchains call that file `PackageTests`. A dSYM is
    debug info, not the executable.
    """

    base = _swift_bin_path(package)
    if base is not None:
        found = _first_test_binary(base)
        if found is not None:
            return found
    return _first_test_binary(package / ".build")


def _command_stdout(command: list[str], cwd: Path | None = None) -> str | None:
    """Captured stdout, or None when the command cannot start or exits non-zero."""

    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout


def _llvm_cov_beside_swift() -> str | None:
    swift = shutil.which("swift")
    if not swift:
        return None
    sibling = Path(swift).resolve().parent / "llvm-cov"
    if sibling.is_file():
        return str(sibling)
    return None


def _llvm_cov_from_xcrun() -> str | None:
    text = _tool_stdout("xcrun", ["--find", "llvm-cov"])
    if text is None:
        return None
    path = Path(text.strip())
    if path.is_file():
        return str(path)
    return None


def llvm_cov_tool() -> str | None:
    """llvm-cov on PATH, beside swift, or `xcrun --find llvm-cov` on a Mac."""

    found = shutil.which("llvm-cov")
    if found:
        return found
    sibling = _llvm_cov_beside_swift()
    if sibling is not None:
        return sibling
    return _llvm_cov_from_xcrun()


def _xcode_bundle(directory: Path) -> Path | None:
    if not directory.is_dir():
        return None
    for pattern in ("*.xcworkspace", "*.xcodeproj"):
        matches = sorted(path for path in directory.glob(pattern) if path.is_dir())
        if matches:
            return matches[0]
    return None


def _nearest_xcode(start: Path, stop: Path) -> Path | None:
    current = start if start.is_dir() else start.parent
    stop = stop.resolve()
    while True:
        bundle = _xcode_bundle(current)
        if bundle is not None:
            return bundle
        if current == stop or current.parent == current:
            return None
        current = current.parent


def xcode_projects(root: Path, files: list[Path]) -> list[Path]:
    found: set[Path] = set()
    root = root.resolve()
    for file in files:
        if Path(file).suffix != ".swift":
            continue
        bundle = _nearest_xcode(Path(file), root)
        if bundle is not None:
            found.add(bundle.resolve())
    return sorted(found)


def xcode_schemes(project: Path) -> list[str]:
    schemes = project / "xcshareddata" / "xcschemes"
    if not schemes.is_dir():
        return []
    return sorted(path.stem for path in schemes.glob("*.xcscheme"))


def xcode_test_command(project: Path, scheme: str, result: Path) -> list[str]:
    flag = "-workspace" if project.suffix == ".xcworkspace" else "-project"
    return [
        "xcodebuild",
        "test",
        flag,
        str(project),
        "-scheme",
        scheme,
        "-enableCodeCoverage",
        "YES",
        "-resultBundlePath",
        str(result),
    ]


def _redirect(command: list[str], cwd: Path, destination: Path):
    with destination.open("w", encoding="utf-8") as stdout:
        return subprocess.run(list(command), cwd=cwd, stdout=stdout)


def write_command_output(command: list[str], cwd: Path, destination: Path) -> int:
    """Run a command and store its stdout. llvm-cov and xccov write JSON there."""

    _warn(f"+ ({cwd}) {_show(command)} > {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        completed = _redirect(command, cwd, destination)
    except OSError as exc:
        _warn(f"Coverage command failed to start: {exc}")
        return 127
    return completed.returncode


def _swift_report(root: Path, module: Path) -> Path:
    return _coverage_report(root, module, "swift").with_name("llvm-cov.json")


def _within(path: Path, directory: Path) -> bool:
    try:
        Path(path).resolve().relative_to(directory.resolve())
    except ValueError:
        return False
    return True


def _swift_sources_outside(files: list[Path], packages: list[Path]) -> list[Path]:
    found = []
    for file in files:
        if Path(file).suffix != ".swift":
            continue
        if any(_within(file, package) for package in packages):
            continue
        found.append(Path(file))
    return found


def _export_swift_package(root: Path, package: Path) -> None:
    profdata = swift_profdata(package)
    binary = swift_test_binary(package)
    tool = llvm_cov_tool()
    report = _swift_report(root, package)
    if profdata is None or binary is None or tool is None:
        _remove_file(report)
        _warn(f"Swift coverage data is missing in {package}. Swift coverage will score 0%.")
        return
    code = write_command_output(swift_export_command(tool, binary, profdata), package, report)
    if code != 0:
        _remove_file(report)
        _warn(f"llvm-cov export exited {code} in {package}. Swift coverage will score 0%.")


def _cover_swift_package(root: Path, package: Path) -> None:
    _remove_file(_swift_report(root, package))
    if shutil.which("swift") is None:
        _warn(f"swift is not installed. Swift coverage will score 0% in {package}.")
        return
    code = run_shell(swift_test_command(), package)
    if code != 0:
        _warn(f"Swift coverage exited {code} in {package}. Swift coverage will score 0%.")
        return
    _export_swift_package(root, package)


def _cover_xcode(root: Path, project: Path) -> None:
    exported = _swift_report(root, project).parent / "xccov.json"
    _remove_file(exported)
    if shutil.which("xcodebuild") is None:
        _warn(f"xcodebuild is not installed. Swift coverage will score 0% for {project.name}.")
        return
    schemes = xcode_schemes(project)
    if not schemes:
        _warn(f"No shared Xcode scheme in {project}. Swift coverage will score 0%.")
        return
    result = exported.parent / "Test.xcresult"
    if result.exists():
        shutil.rmtree(result)
    code = run_shell(xcode_test_command(project, schemes[0], result), project.parent)
    if code != 0:
        _warn(f"Xcode coverage exited {code} in {project}. Swift coverage will score 0%.")
        return
    code = write_command_output(xcode_export_command(result), project.parent, exported)
    if code != 0:
        _remove_file(exported)
        _warn(f"xccov exited {code} in {project}. Swift coverage will score 0%.")


def _cover_swift(root: Path, files: list[Path]) -> None:
    packages = swift_packages(root, files)
    for package in packages:
        _cover_swift_package(root, package)
    for project in xcode_projects(root, _swift_sources_outside(files, packages)):
        _cover_xcode(root, project)


def _cover_clojure_files(root: Path, _files: list[Path]) -> None:
    _cover_clojure(root)


def _cover_rust(root: Path, files: list[Path]) -> None:
    modules = rust_modules(root, files)
    if not modules:
        _warn("No Cargo.toml; skipping Rust coverage.")
        return
    kind = _rust_kind()
    if kind is None:
        return
    for module in modules:
        report = _coverage_report(root, module, "rust")
        report.parent.mkdir(parents=True, exist_ok=True)
        report.unlink(missing_ok=True)
        code = run_shell(rust_coverage_command(kind, report), module)
        if code != 0:
            _warn(f"Rust coverage exited {code} in {module}. Rust coverage will score 0%.")


_COVERERS = {
    "clojure": _cover_clojure_files,
    "go": _cover_go,
    "typescript": _cover_typescript,
    "python": _cover_python,
    "rust": _cover_rust,
    "swift": _cover_swift,
}
_LANGUAGE_ORDER = ("clojure", "java", "kotlin", "go", "typescript", "python", "rust", "swift")


def _cover_present(
    root: Path,
    files: list[Path],
    gradle_args: list[str] | tuple[str, ...],
    maven_args: list[str] | tuple[str, ...],
    jacoco_version: str | None,
) -> None:
    """Run one coverage tool per language present in `files`.

    Java and Kotlin share a single JaCoCo run, so the pair is dispatched once.
    """

    languages = _languages_in(files)
    covered_jvm = False
    for language in _LANGUAGE_ORDER:
        if language not in languages:
            continue
        if language in {"java", "kotlin"}:
            if covered_jvm:
                continue
            _cover_jvm(root, files, gradle_args, maven_args, jacoco_version)
            covered_jvm = True
            continue
        _COVERERS[language](root, files)


def run_coverage(
    root: Path,
    files: list[Path],
    command: str | None,
    gradle_args: list[str] | tuple[str, ...] = (),
    maven_args: list[str] | tuple[str, ...] = (),
    jacoco_version: str | None = None,
) -> int:
    """Generate coverage reports for the languages present in `files`.

    Returns the custom command's status. A non-zero status means the caller
    must not read reports already on disk. Per-language runs return 0; a
    failed tool is reported and that language scores 0% when it wrote nothing.
    JaCoCo XML left by a failed Gradle or Maven build is still read.
    """

    root = root.resolve()
    if command:
        code = run_shell(command, root)
        if code != 0:
            _warn(
                f"Coverage command exited {code}. "
                "Reports already on disk will not be read."
            )
        return code

    _cover_present(root, files, gradle_args, maven_args, jacoco_version)
    return 0
