#!/usr/bin/env python3
"""Repeatable release & privacy audit for WhyIsItSlow v0.1.0-rc1.

Read-only by default. Pass --package to build/refresh release zip archives
before auditing.
"""
import argparse
import hashlib
from pathlib import Path
import re
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parent.parent
RC_ZIP = ROOT / "WhyIsItSlow-v0.1.0-rc1.zip"
PHASE3_ZIP = ROOT.parent / "WhyIsItSlow-Phase3.zip"

SKIP_DIRS = {"bin", "__pycache__", ".pytest_cache", ".venv", ".tmp", ".git", "dist", "build"}
SKIP_SUFFIXES = {".pyc", ".pyo", ".pyd", ".zip"}
SKIP_FILES = {".DS_Store"}

REQUIRED_FILES = (
    "pyproject.toml",
    "LICENSE",
    ".gitignore",
    "README.md",
    "why.py",
    "src/whyisitslow/__init__.py",
    "src/whyisitslow/__main__.py",
    "src/whyisitslow/cli.py",
    "src/whyisitslow/process.py",
    "src/whyisitslow/engine.py",
    "src/whyisitslow/redactor.py",
    "src/whyisitslow/scanner.py",
    "src/whyisitslow/formatters.py",
    "src/whyisitslow/mcp_server.py",
    "upstream/GITHUB_ISSUE_DRAFT.md",
    "upstream/BONUS_PLUGINS_ORPHAN_NOTE.md",
    "upstream/codex_app_server_regression_test.rs",
    "scripts/release_audit.py",
)

BINARY_MAGICS = (
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\x7fELF",
)


def _should_skip(rel: Path) -> bool:
    if any(part in SKIP_DIRS or part.endswith(".egg-info") for part in rel.parts):
        return True
    if rel.name in SKIP_FILES:
        return True
    if rel.suffix.lower() in SKIP_SUFFIXES:
        return True
    return False


def _collect_release_files() -> list[Path]:
    files = []
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(ROOT)
        if _should_skip(rel):
            continue
        files.append(path)
    return files


def build_archives() -> tuple[int, int]:
    files = _collect_release_files()
    for dst in (RC_ZIP, PHASE3_ZIP):
        with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for path in files:
                rel = path.relative_to(ROOT)
                zf.write(path, Path("WhyIsItSlow") / rel)
    return len(files), RC_ZIP.stat().st_size


def _build_audit_regexes():
    personal_path = re.compile(
        "|".join(
            [
                "/" + "Users/",
                "/" + "home/[a-zA-Z0-9_]+",
                "/" + "var/" + "folders",
                "/" + "private/" + "var/" + "folders",
            ]
        )
    )
    private_name = re.compile(
        "|".join(
            [
                "token" + "-optimizer",
                "cb" + "_server",
            ]
        ),
        re.IGNORECASE,
    )
    secret_prefix = re.compile(
        "|".join(
            [
                "sk" + "-ant-",
                "sk" + "-[A-Za-z0-9_-]{8,}",
                "gh" + "p_[A-Za-z0-9_]*",
                "gh" + "o_[A-Za-z0-9_]*",
                "github" + "_pat_[A-Za-z0-9_]*",
            ]
        )
    )
    pid_rx = re.compile(r'"pid"\s*:\s*\d+|\bPID\s+\d+|\bPPID=(?!1\b)\d+')
    return personal_path, private_name, secret_prefix, pid_rx


def _is_binary_bytes(head: bytes) -> bool:
    return any(head.startswith(magic) for magic in BINARY_MAGICS)


def _scan_text_content(
    label: str,
    text: str,
    *,
    is_pid_sensitive: bool,
    host_user: str,
    regexes,
    errors: list[str],
) -> None:
    personal_path, private_name, secret_prefix, pid_rx = regexes
    for idx, line in enumerate(text.splitlines(), 1):
        if personal_path.search(line):
            errors.append(f"personal_path: {label}:{idx}")
        if private_name.search(line):
            errors.append(f"private_local_name: {label}:{idx}")
        if secret_prefix.search(line):
            errors.append(f"secret_prefix: {label}:{idx}")
        if is_pid_sensitive and pid_rx.search(line):
            errors.append(f"raw_pid: {label}:{idx}")
        if host_user and len(host_user) >= 3 and host_user in line.lower():
            errors.append(f"host_username: {label}:{idx}")


def _is_pid_sensitive(rel_posix: str) -> bool:
    return (
        rel_posix == "README.md"
        or rel_posix.startswith("upstream/")
        or (rel_posix.startswith("evidence/") and rel_posix.endswith(".json"))
        or (rel_posix.startswith("evidence_phase3/") and rel_posix.endswith(".json"))
    )


def run_audit() -> int:
    errors: list[str] = []
    regexes = _build_audit_regexes()
    host_user = Path.home().name.lower()

    # 1. Required release files.
    for req in REQUIRED_FILES:
        if not (ROOT / req).is_file():
            errors.append(f"missing_required_file: {req}")

    # 2. Tracked working-tree files.
    files = _collect_release_files()
    for path in files:
        rel = path.relative_to(ROOT).as_posix()
        raw = path.read_bytes()
        if _is_binary_bytes(raw[:8]):
            errors.append(f"binary_file: {rel}")
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            errors.append(f"non_utf8_file: {rel}")
            continue
        _scan_text_content(
            rel,
            text,
            is_pid_sensitive=_is_pid_sensitive(rel),
            host_user=host_user,
            regexes=regexes,
            errors=errors,
        )

    # 3. Release candidate zip audit.
    if not RC_ZIP.is_file():
        errors.append(f"missing_release_zip: {RC_ZIP.name}")
        zip_count = 0
        zip_bytes = 0
        zip_sha = ""
    else:
        zip_bytes = RC_ZIP.stat().st_size
        zip_sha = hashlib.sha256(RC_ZIP.read_bytes()).hexdigest()
        with zipfile.ZipFile(RC_ZIP, "r") as zf:
            names = zf.namelist()
            zip_count = len(names)
            for name in names:
                parts = Path(name).parts
                if any(part in SKIP_DIRS or part.endswith(".egg-info") for part in parts):
                    errors.append(f"zip_forbidden_dir: {name}")
                if Path(name).name in SKIP_FILES or Path(name).suffix.lower() in SKIP_SUFFIXES:
                    errors.append(f"zip_forbidden_file: {name}")
                raw = zf.read(name)
                if _is_binary_bytes(raw[:8]):
                    errors.append(f"zip_binary_file: {name}")
                    continue
                rel_in_repo = Path(*parts[1:]).as_posix() if len(parts) > 1 else name
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    errors.append(f"zip_non_utf8_file: {name}")
                    continue
                _scan_text_content(
                    f"{RC_ZIP.name}:{rel_in_repo}",
                    text,
                    is_pid_sensitive=_is_pid_sensitive(rel_in_repo),
                    host_user=host_user,
                    regexes=regexes,
                    errors=errors,
                )

    # 4. Cross-check Phase 2 evidence & Phase 3 evidence + GITHUB_ISSUE_DRAFT.md.
    v2 = subprocess.run(
        [sys.executable, str(ROOT / "verify.py")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if v2.returncode != 0:
        errors.append(f"verify_py_failed: rc={v2.returncode}")

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    import verify_phase3  # noqa: E402

    try:
        pkg = verify_phase3.verify_upstream_package()
    except Exception as exc:
        errors.append(f"upstream_crosscheck_failed: {exc}")
        pkg = None

    if errors:
        print(f"Release audit FAILED ({len(errors)} issue(s)):")
        for err in errors:
            print(f"  - {err}")
        return 1

    print(f"Tracked files audited: {len(files)}")
    print(f"Release archive: {RC_ZIP.name} ({zip_count} files, {zip_bytes} bytes, sha256={zip_sha})")
    print(
        "Cross-checks: verify.py=OK, "
        f"GITHUB_ISSUE_DRAFT.md={pkg['rows_verified']} rows / "
        f"{pkg['observations_verified']} observations / "
        f"{pkg['summary_sentences']} summary sentences / 0 privacy hits"
    )
    print("Privacy & artifact audit: 0 hits (binaries=0, caches=0, personal_paths=0, private_names=0, tokens=0, raw_pids=0)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--package",
        action="store_true",
        help="Build/refresh WhyIsItSlow-v0.1.0-rc1.zip and WhyIsItSlow-Phase3.zip before auditing",
    )
    args = parser.parse_args()
    if args.package:
        count, size = build_archives()
        print(f"Packaged {RC_ZIP.name} and {PHASE3_ZIP.name} ({count} files, {size} bytes)")
    return run_audit()


if __name__ == "__main__":
    raise SystemExit(main())
