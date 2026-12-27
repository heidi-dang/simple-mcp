"""Project detection and test-output parsing helpers for local-mcp."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

ReadText = Callable[[Path], str]
Exists = Callable[[Path], bool]

COMMAND_KEYS = ("test", "build", "lint", "format", "dev", "start")


def _parse_package_json(text: str) -> dict[str, Any]:
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else {}
    except (ValueError, TypeError):
        return {}


def _node_cmd(pm: str, script: str) -> str:
    if pm == "yarn":
        return f"yarn {script}"
    if pm == "pnpm":
        return f"pnpm {script}"
    if pm == "bun":
        return f"bun run {script}"
    return f"npm test" if script == "test" else f"npm run {script}"


def _makefile_targets(text: str) -> set[str]:
    return set(re.findall(r"^([A-Za-z0-9_.-]+)\s*:(?![:=])", text, flags=re.MULTILINE))


def detect_project(
    root: Path,
    entries: list[dict[str, Any]],
    read_text: ReadText,
    exists: Exists,
) -> dict[str, Any]:
    """Detect languages, package managers, commands and entrypoints for a directory."""
    entry_map: dict[str, dict[str, Any]] = {}
    for e in entries:
        name = e.get("name")
        if isinstance(name, str):
            entry_map[name] = e
    names = set(entry_map)
    lower_names = {n.lower(): n for n in names}

    project_types: list[str] = []
    package_managers: list[str] = []
    frameworks: list[str] = []
    config_files: list[str] = []
    entrypoints: list[str] = []
    suggested: dict[str, str] = {}
    scripts: dict[str, Any] = {}

    def add_type(value: str) -> None:
        if value not in project_types:
            project_types.append(value)

    def add_pm(value: str) -> None:
        if value not in package_managers:
            package_managers.append(value)

    def add_framework(value: str) -> None:
        if value not in frameworks:
            frameworks.append(value)

    def add_config(name: str) -> None:
        if name in names and name not in config_files:
            config_files.append(name)

    def add_entry(name: str) -> None:
        if name and name not in entrypoints:
            entrypoints.append(name)

    def set_cmd(key: str, value: str) -> None:
        if key in COMMAND_KEYS and value and key not in suggested:
            suggested[key] = value

    def has_file(name: str) -> bool:
        return name in names and entry_map[name].get("type") != "dir"

    def has_dir(name: str) -> bool:
        return name in names and entry_map[name].get("type") == "dir"

    # --- Python ---
    py_lock = {
        "poetry.lock": "poetry",
        "uv.lock": "uv",
        "Pipfile.lock": "pipenv",
        "requirements.txt": "pip",
    }
    py_markers = {
        "pyproject.toml", "requirements.txt", "setup.py", "setup.cfg",
        "Pipfile", "tox.ini", "pytest.ini", "environment.yml", "conda.yml",
    }
    py_root_files = any(n.endswith(".py") for n in names if has_file(n))
    py_text = ""
    if py_markers & names or py_root_files:
        add_type("python")
        for fname in ("pyproject.toml", "requirements.txt", "setup.py", "setup.cfg", "Pipfile"):
            if has_file(fname):
                add_config(fname)
                py_text += "\n" + read_text(root / fname)
        if "pyproject.toml" in names:
            lower_py = py_text.lower()
            if "[tool.poetry]" in lower_py:
                add_pm("poetry")
            if "[tool.uv" in lower_py:
                add_pm("uv")
        for lockname, pm in py_lock.items():
            if lockname in names:
                add_pm(pm)
                add_config(lockname)
        if not package_managers:
            add_pm("pip")
        lower_py = py_text.lower() + "\n" + "\n".join(n.lower() for n in names)

        tests_dir = any(has_dir(d) for d in ("tests", "test")) or any(
            re.match(r"^(test_.*|.*_test)\.py$", n) for n in names
        )
        pytest_cfg = (
            bool({"pytest.ini", "tox.ini", "setup.cfg"} & names)
            or "[tool.pytest" in py_text.lower()
        )
        if "pytest.ini" in names:
            add_config("pytest.ini")
        if tests_dir or pytest_cfg or "pytest" in lower_py:
            venv_pytest = None
            for venv in (".venv", "venv"):
                cand = root / venv / "bin" / "pytest"
                if exists(cand):
                    venv_pytest = f"./{venv}/bin/pytest -q"
                    break
            set_cmd("test", venv_pytest or "pytest -q")
        if "ruff" in lower_py or "ruff.toml" in names or ".ruff.toml" in names:
            set_cmd("lint", "ruff check .")
            set_cmd("format", "ruff format .")
        elif "flake8" in lower_py or ".flake8" in names:
            set_cmd("lint", "flake8 .")
        elif "mypy" in lower_py:
            set_cmd("lint", "mypy .")
        if "black" in lower_py and "format" not in suggested:
            set_cmd("format", "black .")
        for framework, token in (("Django", "django"), ("Flask", "flask"), ("FastAPI", "fastapi")):
            if token in lower_py:
                add_framework(framework)
        for entry in ("main.py", "app.py", "cli.py", "server.py", "manage.py", "run.py"):
            if has_file(entry):
                add_entry(entry)

    # --- Node / JavaScript / TypeScript ---
    node_deps: set[str] = set()
    if has_file("package.json"):
        add_type("node")
        add_config("package.json")
        pkg = _parse_package_json(read_text(root / "package.json"))
        raw_scripts = pkg.get("scripts")
        if isinstance(raw_scripts, dict):
            scripts = {str(k): str(v) for k, v in raw_scripts.items() if isinstance(v, (str, int, float))}
        for field in ("dependencies", "devDependencies", "peerDependencies"):
            deps = pkg.get(field)
            if isinstance(deps, dict):
                node_deps.update(str(k).lower() for k in deps)
        add_type("typescript") if (
            "tsconfig.json" in names or "typescript" in node_deps
            or any(n.endswith((".ts", ".tsx")) for n in names if has_file(n))
        ) else None
        pm = "npm"
        for lockname, candidate in (
            ("pnpm-lock.yaml", "pnpm"),
            ("yarn.lock", "yarn"),
            ("bun.lockb", "bun"),
            ("bun.lock", "bun"),
            ("package-lock.json", "npm"),
        ):
            if lockname in names:
                pm = candidate
                add_config(lockname)
                break
        add_pm(pm)
        framework_tokens = (
            ("react", "React"), ("next", "Next.js"), ("vue", "Vue"),
            ("@angular/core", "Angular"), ("svelte", "Svelte"),
            ("express", "Express"), ("@nestjs/core", "NestJS"),
            ("vite", "Vite"), ("jest", "Jest"), ("vitest", "Vitest"),
            ("playwright", "Playwright"), ("typescript", "TypeScript"),
        )
        for token, label in framework_tokens:
            if token in node_deps:
                add_framework(label)
        for key in ("test", "build", "lint", "format", "dev", "start"):
            if key in scripts:
                set_cmd(key, _node_cmd(pm, key))
        if "test" not in suggested:
            if "vitest" in node_deps:
                set_cmd("test", "npx vitest run")
            elif "jest" in node_deps:
                set_cmd("test", "npx jest")
            elif "playwright" in node_deps:
                set_cmd("test", "npx playwright test")
        for cfg in ("tsconfig.json", "vite.config.ts", "vite.config.js", "next.config.js",
                    "next.config.mjs", "jest.config.js", "vitest.config.ts", "eslint.config.js",
                    ".eslintrc", ".eslintrc.json", ".prettierrc", "babel.config.js"):
            add_config(cfg)
        main = pkg.get("main")
        if isinstance(main, str) and exists(root / main):
            add_entry(main)
        bin_field = pkg.get("bin")
        if isinstance(bin_field, str) and exists(root / bin_field):
            add_entry(bin_field)
        elif isinstance(bin_field, dict):
            for value in bin_field.values():
                if isinstance(value, str) and exists(root / value):
                    add_entry(value)
        for entry in ("index.js", "index.ts", "server.js", "server.ts", "app.js", "app.ts", "src/index.ts", "src/index.js"):
            path = root / entry
            if ("/" in entry and exists(path)) or ("/" not in entry and has_file(entry)):
                add_entry(entry)

    # --- Go ---
    if has_file("go.mod"):
        add_type("go")
        add_pm("go modules")
        add_config("go.mod")
        set_cmd("test", "go test ./...")
        set_cmd("build", "go build ./...")
        set_cmd("lint", "go vet ./...")
        set_cmd("format", "gofmt -w .")
        if has_file("main.go"):
            add_entry("main.go")
        if has_dir("cmd"):
            add_entry("cmd/*/main.go")

    # --- Rust ---
    if has_file("Cargo.toml"):
        add_type("rust")
        add_pm("cargo")
        add_config("Cargo.toml")
        for cfg in ("Cargo.lock", "rust-toolchain.toml", "rust-toolchain"):
            add_config(cfg)
        set_cmd("test", "cargo test")
        set_cmd("build", "cargo build")
        set_cmd("lint", "cargo clippy --all-targets")
        set_cmd("format", "cargo fmt")
        if exists(root / "src" / "main.rs"):
            add_entry("src/main.rs")
        if exists(root / "src" / "lib.rs"):
            add_entry("src/lib.rs")

    # --- Java / Kotlin ---
    if has_file("pom.xml"):
        add_type("java")
        add_pm("maven")
        add_config("pom.xml")
        set_cmd("test", "mvn test")
        set_cmd("build", "mvn package")
    if has_file("build.gradle") or has_file("build.gradle.kts") or has_file("settings.gradle") or has_file("settings.gradle.kts"):
        if has_file("build.gradle.kts") or any(n.endswith(".kt") for n in names):
            add_type("kotlin")
        else:
            add_type("java")
        add_pm("gradle")
        for cfg in ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts", "gradlew"):
            add_config(cfg)
        gradle = "./gradlew" if has_file("gradlew") else "gradle"
        set_cmd("test", f"{gradle} test")
        set_cmd("build", f"{gradle} build")

    # --- Ruby ---
    if has_file("Gemfile"):
        add_type("ruby")
        add_pm("bundler")
        for cfg in ("Gemfile", "Gemfile.lock", ".rspec", "Rakefile"):
            add_config(cfg)
        if has_dir("spec") or has_file(".rspec"):
            set_cmd("test", "bundle exec rspec")
        elif has_file("Rakefile"):
            set_cmd("test", "bundle exec rake test")
        if has_file(".rubocop.yml"):
            add_config(".rubocop.yml")
            set_cmd("lint", "bundle exec rubocop")

    # --- PHP ---
    if has_file("composer.json"):
        add_type("php")
        add_pm("composer")
        add_config("composer.json")
        if has_file("composer.lock"):
            add_config("composer.lock")
        composer = _parse_package_json(read_text(root / "composer.json"))
        cscripts = composer.get("scripts")
        if isinstance(cscripts, dict) and "test" in cscripts:
            set_cmd("test", "composer test")
        elif has_file("phpunit.xml") or has_file("phpunit.xml.dist"):
            add_config("phpunit.xml" if has_file("phpunit.xml") else "phpunit.xml.dist")
            set_cmd("test", "vendor/bin/phpunit")

    # --- .NET ---
    dotnet_files = sorted(n for n in names if n.endswith((".csproj", ".fsproj", ".vbproj")) or n.endswith(".sln"))
    if dotnet_files:
        add_type("dotnet")
        add_pm("dotnet")
        config_files.extend(f for f in dotnet_files if f not in config_files)
        set_cmd("test", "dotnet test")
        set_cmd("build", "dotnet build")

    # --- C / C++ / Make ---
    if has_file("CMakeLists.txt"):
        add_type("cpp")
        add_pm("cmake")
        add_config("CMakeLists.txt")
        set_cmd("build", "cmake -S . -B build && cmake --build build")
        set_cmd("test", "ctest --test-dir build --output-on-failure")
    if has_file("Makefile"):
        add_type("make")
        add_config("Makefile")
        targets = _makefile_targets(read_text(root / "Makefile"))
        make = "make"
        set_cmd("build", make)
        if "test" in targets:
            set_cmd("test", "make test")
        if "lint" in targets:
            set_cmd("lint", "make lint")
        if "format" in targets:
            set_cmd("format", "make format")

    # --- Containers / misc ---
    for cfg in ("Dockerfile", "docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml", ".env.example"):
        add_config(cfg)

    readme = None
    for name in sorted(names):
        if name.lower().startswith("readme"):
            readme = name
            break

    git_repo = exists(root / ".git")

    return {
        "ok": True,
        "path": str(root),
        "project_types": project_types,
        "primary_type": project_types[0] if project_types else None,
        "package_managers": package_managers,
        "frameworks": frameworks,
        "config_files": config_files[:40],
        "scripts": scripts,
        "suggested_commands": {k: suggested[k] for k in COMMAND_KEYS if k in suggested},
        "entrypoints": entrypoints[:20],
        "git_repo": git_repo,
        "readme": readme,
    }


def parse_test_summary(output: str, exit_code: int, timed_out: bool) -> dict[str, Any]:
    """Extract pass/fail counts and failure lines from common test runner output."""
    text = output or ""
    summary: dict[str, Any] = {
        "status": "timeout" if timed_out else ("passed" if exit_code == 0 else "failed"),
    }
    failures: list[str] = []

    # unittest
    ran = re.findall(r"^Ran (\d+) tests? in ", text, flags=re.MULTILINE)
    if ran:
        summary["tests"] = int(ran[-1])
    unit_failed = re.findall(r"FAILED \(([^)]*)\)", text)
    if unit_failed:
        parts = unit_failed[-1]
        fm = re.search(r"failures=(\d+)", parts)
        em = re.search(r"errors=(\d+)", parts)
        if fm:
            summary["failed"] = int(fm.group(1))
        if em:
            summary["errors"] = int(em.group(1))
    if "unittest" in text or ran:
        if re.search(r"^OK(?:\s|$)", text, flags=re.MULTILINE) and exit_code == 0:
            summary["status"] = "passed"

    # pytest / cargo / node: count phrases from summary-like lines (last occurrence wins)
    for key, pattern in (
        ("passed", r"(\d+)\s+passed"),
        ("failed", r"(\d+)\s+failed"),
        ("errors", r"(\d+)\s+(?:errors?|error)"),
        ("skipped", r"(\d+)\s+(?:skipped|ignored)"),
    ):
        matches = re.findall(pattern, text, flags=re.IGNORECASE)
        if matches and key not in summary:
            summary[key] = int(matches[-1])
    node_total = re.findall(r"Tests:\s+(?:.*?,\s*)?(\d+)\s+total", text)
    if node_total:
        summary["tests"] = int(node_total[-1])
    maven = re.findall(
        r"Tests run:\s*(\d+),\s*Failures:\s*(\d+),\s*Errors:\s*(\d+),\s*Skipped:\s*(\d+)",
        text,
    )
    if maven:
        total, failures, errors, skipped = (int(x) for x in maven[-1])
        summary["tests"] = total
        summary["failed"] = failures
        summary["errors"] = errors
        summary["skipped"] = skipped
        summary["passed"] = max(0, total - failures - errors - skipped)
    cargo = re.findall(r"test result: \w+\.\s+(\d+) passed;\s+(\d+) failed;", text)
    if cargo:
        summary["passed"] = sum(int(p) for p, _ in cargo)
        summary["failed"] = sum(int(f) for _, f in cargo)
        summary["status"] = "passed" if all(f == 0 for _, f in cargo) and exit_code == 0 else "failed"
    no_tests = "no tests ran" in text.lower()
    if no_tests:
        summary["tests"] = 0

    failure_patterns = (
        r"^FAILED\s+(.+)$",
        r"^ERROR\s+(.+)$",
        r"^FAIL:\s+(.+)$",
        r"^ERROR:\s+(.+)$",
        r"^FAIL\s+(.+)$",
        r"^\s*✕\s+(.+)$",
        r"^\s*×\s+(.+)$",
        r"^not ok\s+\d+\s+(.+)$",
        r"^--- FAIL:\s+(.+)$",
    )
    seen: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        for pat in failure_patterns:
            m = re.match(pat, stripped)
            if m:
                item = m.group(0).strip()[:300]
                if item not in seen:
                    seen.add(item)
                    failures.append(item)
                break
        if len(failures) >= 20:
            break
    if failures:
        summary["failures"] = failures

    if timed_out:
        summary["status"] = "timeout"
    elif exit_code != 0:
        summary["status"] = "failed"
    elif summary.get("failed", 0) or summary.get("errors", 0):
        summary["status"] = "failed"
    return summary
