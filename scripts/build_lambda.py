"""Build build/location_resolver.zip for Lambda (Python 3.12, Linux ARM64).

No container and no compiler. pip downloads prebuilt Linux wheels, and this
script checks them, unpacks them, and writes a ZIP whose bytes depend only on
its inputs.
"""

import hashlib
import json
import shutil
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE_DIR = ROOT / "src"
BUILD_DIR = ROOT / "build"
REQUIREMENTS = SOURCE_DIR / "requirements.txt"
WHEEL_HASHES = SOURCE_DIR / "wheels-linux-arm64.sha256"

# Lambda's Python 3.12 runs on Amazon Linux 2023 (glibc 2.34). It accepts
# wheels built for that glibc or older, so the older tags are listed too.
PLATFORMS = ("manylinux_2_28_aarch64", "manylinux_2_17_aarch64", "manylinux2014_aarch64")
TARGET_FLAGS = [
    "--implementation=cp",
    "--python-version=3.12",
    "--abi=cp312",
    "--only-binary=:all:",
    *(f"--platform={platform}" for platform in PLATFORMS),
]

UNZIPPED_LIMIT = 250 * 1024 * 1024  # Lambda's documented limit
ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)  # the earliest timestamp a ZIP can store
ELF_MACHINE_AARCH64 = 183


def main() -> None:
    wheel_dir = BUILD_DIR / "wheels"
    package_dir = BUILD_DIR / "package"
    for directory in (wheel_dir, package_dir):
        shutil.rmtree(directory, ignore_errors=True)
        directory.mkdir(parents=True)

    run_pip(
        "download", "--no-deps", f"--dest={wheel_dir}", *TARGET_FLAGS,
        f"--requirement={REQUIREMENTS}",
    )  # fmt: skip
    wheels = verify_wheels(wheel_dir)
    # --no-deps means the pinned list is the whole truth; test_package.py checks
    # that the list is complete.
    run_pip(
        "install", "--no-deps", "--no-index", "--no-compile",
        f"--target={package_dir}", *TARGET_FLAGS,
        *(str(wheel_dir / name) for name in wheels),
    )  # fmt: skip

    for module in sorted(SOURCE_DIR.glob("*.py")):
        shutil.copyfile(module, package_dir / module.name)

    files = package_files(package_dir)
    native = verify_native_libraries(package_dir, files)
    archive = BUILD_DIR / "location_resolver.zip"
    write_zip(archive, package_dir, files)

    unzipped = sum((package_dir / name).stat().st_size for name in files)
    if unzipped > UNZIPPED_LIMIT:
        raise SystemExit(f"package is {unzipped} bytes unzipped; Lambda allows 250 MB")
    manifest = {
        "zip_sha256": sha256(archive),
        "zip_bytes": archive.stat().st_size,
        "unzipped_bytes": unzipped,
        "file_count": len(files),
        "git_commit": git("rev-parse", "HEAD"),
        "git_dirty": bool(git("status", "--porcelain")),
        "native_libraries": native,
        "wheels": wheels,
        "source_sha256": {
            module.name: sha256(module) for module in sorted(SOURCE_DIR.glob("*.py"))
        },
    }
    (BUILD_DIR / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps(manifest, indent=2))


def run_pip(*arguments: str) -> None:
    command = [
        sys.executable, "-m", "pip", "--disable-pip-version-check", "--quiet", *arguments
    ]  # fmt: skip
    subprocess.run(command, check=True)


def git(*arguments: str) -> str | None:
    result = subprocess.run(
        ["git", *arguments], cwd=ROOT, capture_output=True, text=True, check=False
    )
    return result.stdout.strip() if result.returncode == 0 else None


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_wheels(wheel_dir: Path) -> dict[str, str]:
    """Compare every wheel with the committed hash list."""
    actual = {wheel.name: sha256(wheel) for wheel in sorted(wheel_dir.glob("*.whl"))}
    if "--update-hashes" in sys.argv:
        lines = [f"{digest}  {name}\n" for name, digest in actual.items()]
        WHEEL_HASHES.write_text("".join(lines), newline="\n")
    expected = {
        name: digest
        for digest, name in map(str.split, WHEEL_HASHES.read_text().splitlines())
    }
    if actual != expected:
        changed = sorted(dict(actual.items() ^ expected.items()))
        raise SystemExit(f"wheels differ from {WHEEL_HASHES.name}: {changed}")
    return actual


def package_files(package_dir: Path) -> list[str]:
    """Relative paths to ship: all but command-line launchers and caches.

    Package data, metadata and licenses stay. usaddress needs its model file,
    and the licenses must travel with the code.
    """
    names = (
        path.relative_to(package_dir).as_posix()
        for path in package_dir.rglob("*")
        if path.is_file()
    )
    return sorted(
        name
        for name in names
        if not name.startswith("bin/") and "__pycache__" not in name
    )


def verify_native_libraries(package_dir: Path, files: list[str]) -> list[str]:
    """Check that each compiled module really is an ARM64 Linux binary."""
    native = [name for name in files if name.endswith((".so", ".pyd", ".dll"))]
    for name in native:
        with (package_dir / name).open("rb") as stream:
            header = stream.read(20)
        is_elf = header[:4] == b"\x7fELF"
        if not is_elf or struct.unpack_from("<H", header, 18)[0] != ELF_MACHINE_AARCH64:
            raise SystemExit(f"{name} is not an ARM64 Linux library")
    if not native:
        raise SystemExit("expected compiled libraries, found none")
    return native


def write_zip(archive: Path, package_dir: Path, files: list[str]) -> None:
    """Write entries in a fixed order with fixed metadata."""
    with zipfile.ZipFile(archive, "w") as bundle:
        for name in files:
            entry = zipfile.ZipInfo(name, date_time=ZIP_EPOCH)
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.create_system = 3  # Unix, so the permission bits below count
            entry.external_attr = 0o644 << 16
            bundle.writestr(entry, (package_dir / name).read_bytes(), compresslevel=9)


if __name__ == "__main__":
    main()
