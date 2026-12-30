"""Checks on the real build output. Skipped, visibly, if nothing was built.

These inspect the ARM64 package from Windows. They cannot run it: a real import
inside Lambda remains unverified until a separately approved deployment.
"""

import hashlib
import json
import struct
import zipfile
from importlib.metadata import distribution, version
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

import build_lambda

ROOT = Path(__file__).resolve().parents[1]
ZIP = ROOT / "build" / "location_resolver.zip"
MANIFEST = ROOT / "build" / "manifest.json"

needs_build = pytest.mark.skipif(not ZIP.exists(), reason="run scripts/build.ps1 first")


def pinned() -> dict[str, str]:
    lines = (ROOT / "src" / "requirements.txt").read_text().splitlines()
    requirements = [
        Requirement(line.split("#")[0]) for line in lines if line.split("#")[0].strip()
    ]
    return {
        canonicalize_name(item.name): str(item.specifier).removeprefix("==")
        for item in requirements
    }


@pytest.fixture(scope="module")
def bundle():
    with zipfile.ZipFile(ZIP) as opened:
        yield opened


def test_local_tests_run_the_pinned_versions():
    assert {name: version(name) for name in pinned()} == pinned()


def test_pinned_list_is_complete():
    environment = {"extra": ""}
    needed = {
        canonicalize_name(requirement.name)
        for name in pinned()
        for requirement in map(Requirement, distribution(name).requires or [])
        if requirement.marker is None or requirement.marker.evaluate(environment)
    }
    assert needed <= pinned().keys()


@needs_build
def test_zip_holds_the_current_source_at_its_root(bundle):
    for module in (ROOT / "src").glob("*.py"):
        assert bundle.read(module.name) == module.read_bytes(), "stale build"


@needs_build
def test_zip_matches_its_manifest():
    manifest = json.loads(MANIFEST.read_text())
    assert hashlib.sha256(ZIP.read_bytes()).hexdigest() == manifest["zip_sha256"]
    assert manifest["unzipped_bytes"] < build_lambda.UNZIPPED_LIMIT


@needs_build
def test_native_libraries_are_arm64_linux(bundle):
    names = bundle.namelist()
    native = [name for name in names if name.endswith(".so")]
    assert {name.split("/")[0] for name in native} == {"pycrfsuite", "rapidfuzz", "yaml"}
    for name in native:
        header = bundle.read(name)[:20]
        assert header[:4] == b"\x7fELF"
        assert struct.unpack_from("<H", header, 18)[0] == 183  # AArch64
    assert not [name for name in names if name.endswith((".pyd", ".dll", ".exe"))]


@needs_build
def test_zip_keeps_data_metadata_and_licenses(bundle):
    names = bundle.namelist()
    assert "usaddress/usaddr.crfsuite" in names  # the parser's trained model
    dist_infos = {name.split("/")[0] for name in names if ".dist-info/" in name}
    assert len(dist_infos) == len(pinned())
    without_license = {
        info
        for info in dist_infos
        if not any(name.startswith(info) and "LICEN" in name.upper() for name in names)
    }
    # Known exception: this wheel was published without a license file. Its
    # metadata, which we do ship, declares the MIT license.
    assert without_license == {"probableparsing-0.0.1.dist-info"}
    metadata = bundle.read("probableparsing-0.0.1.dist-info/METADATA").decode()
    assert "MIT License" in metadata


@needs_build
def test_zip_contains_no_config_that_could_change_normalization(bundle):
    # scourgify reads address_constants.yaml from the working directory.
    assert not [name for name in bundle.namelist() if "address_constants.y" in name]


def test_zip_writer_is_deterministic(tmp_path):
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "b.txt").write_text("b")
    digests = set()
    for name in ("one.zip", "two.zip"):
        build_lambda.write_zip(tmp_path / name, tmp_path, ["a.txt", "b.txt"])
        digests.add(build_lambda.sha256(tmp_path / name))
    assert len(digests) == 1
