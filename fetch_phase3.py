"""Download and integrity-check a pinned macOS arm64 Codex CLI into ./bin."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import shutil
import tarfile
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parent
PINS_PATH = ROOT / "versions_phase3.json"


def fetch(version: str) -> Path:
    pins = json.loads(PINS_PATH.read_text(encoding="utf-8"))
    if version not in pins:
        raise SystemExit(f"Unknown version: {version}")
    meta = pins[version]
    if not meta.get("url") or not meta.get("integrity"):
        raise SystemExit(f"Version {version} is pinned as local-only; no npm download URL configured")

    dest = ROOT / "bin" / f"{version}-{meta['platform']}" / "codex"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        digest = hashlib.sha256(dest.read_bytes()).hexdigest()
        if meta.get("binary_sha256") and digest != meta["binary_sha256"]:
            raise SystemExit(f"Existing binary SHA-256 mismatch: {digest}")
        print(dest)
        return dest

    expected_url = f"https://registry.npmjs.org/@openai/codex/-/codex-{version}-darwin-arm64.tgz"
    if meta["url"] != expected_url:
        raise SystemExit(f"Unexpected URL: {meta['url']}")

    with tempfile.TemporaryFile() as fh:
        with urllib.request.urlopen(meta["url"], timeout=120) as source:
            shutil.copyfileobj(source, fh)
        fh.seek(0)
        sha512 = base64.b64encode(hashlib.file_digest(fh, "sha512").digest()).decode("ascii")
        if f"sha512-{sha512}" != meta["integrity"]:
            raise SystemExit("Package integrity mismatch")
        fh.seek(0)
        with tarfile.open(fileobj=fh, mode="r:gz") as tar:
            candidates = [
                m for m in tar
                if m.isfile() and m.name in (
                    "package/vendor/aarch64-apple-darwin/codex/codex",
                    "package/vendor/aarch64-apple-darwin/bin/codex",
                )
            ]
            if not candidates:
                names = [m.name for m in tar if m.isfile() and m.name.endswith("/codex")]
                raise SystemExit(f"Could not find codex Mach-O binary in tarball; saw: {names}")
            member = candidates[0]
            data = tar.extractfile(member).read()
            actual_sha256 = hashlib.sha256(data).hexdigest()
            if meta.get("binary_sha256") and actual_sha256 != meta["binary_sha256"]:
                raise SystemExit(f"Binary SHA-256 mismatch: {actual_sha256}")
            with dest.open("xb") as out:
                out.write(data)
            dest.chmod(0o700)
            if not meta.get("binary_sha256"):
                meta["binary_sha256"] = actual_sha256
                PINS_PATH.write_text(json.dumps(pins, indent=2) + "\n", encoding="utf-8")
            print(f"{dest} (member={member.name}, sha256={actual_sha256})")
    return dest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", choices=sorted(json.loads(PINS_PATH.read_text(encoding="utf-8"))))
    fetch(parser.parse_args().version)
