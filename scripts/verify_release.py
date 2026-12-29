#!/usr/bin/env python3
"""Offline verification for a scholar-fetch release directory."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tarfile
import zipfile
from pathlib import Path, PurePosixPath

_CHECKSUM_LINE = re.compile(r"^([0-9a-fA-F]{64}) [ *](.+)$")
_READ_SIZE = 1024 * 1024


class VerificationError(Exception):
    """A release artifact failed an integrity or readability check."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(_READ_SIZE), b""):
            digest.update(block)
    return digest.hexdigest()


def _parse_checksums(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise VerificationError(f"cannot read SHA256SUMS: {exc}") from exc

    checksums: dict[str, str] = {}
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        if not raw_line.strip():
            continue
        match = _CHECKSUM_LINE.fullmatch(raw_line)
        if match is None:
            raise VerificationError(f"invalid SHA256SUMS entry on line {line_number}")
        digest, name = match.groups()
        if name in {".", ".."} or "/" in name or "\\" in name or name.startswith("\\"):
            raise VerificationError(
                f"unsafe filename in SHA256SUMS on line {line_number}"
            )
        if name in checksums:
            raise VerificationError(f"duplicate SHA256SUMS entry: {name}")
        checksums[name] = digest.lower()

    if not checksums:
        raise VerificationError("SHA256SUMS is empty")
    return checksums


def _require_file(directory: Path, name: str, label: str) -> Path:
    path = directory / name
    if path.is_symlink() or not path.is_file():
        raise VerificationError(f"{label} not found: {path}")
    return path


def _validate_sbom(path: Path) -> None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise VerificationError(f"SBOM is not readable JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise VerificationError("SBOM must be a JSON object")
    spdx_version = payload.get("spdxVersion")
    is_spdx = isinstance(spdx_version, str) and spdx_version.startswith("SPDX-")
    is_cyclonedx = payload.get("bomFormat") == "CycloneDX" and isinstance(
        payload.get("specVersion"), str
    )
    if not (is_spdx or is_cyclonedx):
        raise VerificationError("SBOM is neither SPDX nor CycloneDX JSON")


def _validate_wheel(path: Path) -> None:
    try:
        with zipfile.ZipFile(path) as archive:
            damaged = archive.testzip()
            if damaged is not None:
                raise VerificationError(f"wheel has a damaged member: {damaged}")
            names = archive.namelist()
            if not any(name.endswith(".dist-info/METADATA") for name in names):
                raise VerificationError("wheel is missing dist-info METADATA")
            if not any(name.endswith(".dist-info/WHEEL") for name in names):
                raise VerificationError("wheel is missing dist-info WHEEL")
    except VerificationError:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise VerificationError(f"wheel is not readable: {exc}") from exc


def _validate_sdist(path: Path) -> None:
    try:
        with tarfile.open(path, mode="r:gz") as archive:
            members = archive.getmembers()
            if not members:
                raise VerificationError("sdist is empty")
            file_names: list[str] = []
            for member in members:
                member_path = PurePosixPath(member.name)
                if member_path.is_absolute() or ".." in member_path.parts:
                    raise VerificationError(
                        f"sdist contains an unsafe member path: {member.name}"
                    )
                if not member.isfile():
                    continue
                extracted = archive.extractfile(member)
                if extracted is None:
                    raise VerificationError(
                        f"sdist member is not readable: {member.name}"
                    )
                with extracted:
                    while extracted.read(_READ_SIZE):
                        pass
                file_names.append(member.name)
            if not any(PurePosixPath(name).name == "PKG-INFO" for name in file_names):
                raise VerificationError("sdist is missing PKG-INFO")
            if not any(
                PurePosixPath(name).name == "pyproject.toml" for name in file_names
            ):
                raise VerificationError("sdist is missing pyproject.toml")
    except VerificationError:
        raise
    except (OSError, tarfile.TarError, EOFError) as exc:
        raise VerificationError(f"sdist is not readable: {exc}") from exc


def verify_release(directory: Path, sbom_name: str = "sbom.spdx.json") -> None:
    """Verify checksums, the SBOM, and all wheel/sdist archives offline."""

    directory = Path(directory)
    checksums_path = _require_file(directory, "SHA256SUMS", "SHA256SUMS")
    checksums = _parse_checksums(checksums_path)

    if Path(sbom_name).name != sbom_name or sbom_name in {".", ".."}:
        raise VerificationError("SBOM name must be a plain filename")
    sbom_path = _require_file(directory, sbom_name, "SBOM")
    _validate_sbom(sbom_path)
    if sbom_name not in checksums:
        raise VerificationError(f"SBOM is not covered by SHA256SUMS: {sbom_name}")

    for name, expected in checksums.items():
        path = _require_file(directory, name, "checksummed file")
        actual = _sha256(path)
        if actual != expected:
            raise VerificationError(
                f"checksum mismatch for {name}: expected {expected}, got {actual}"
            )

    wheels = sorted(path for path in directory.iterdir() if path.name.endswith(".whl"))
    sdists = sorted(
        path for path in directory.iterdir() if path.name.endswith(".tar.gz")
    )
    if not wheels:
        raise VerificationError("no wheel found in release directory")
    if not sdists:
        raise VerificationError("no sdist found in release directory")

    for path in [*wheels, *sdists]:
        if path.name not in checksums:
            raise VerificationError(
                f"distribution is not covered by SHA256SUMS: {path.name}"
            )
        if path.is_symlink() or not path.is_file():
            raise VerificationError(f"distribution is not a regular file: {path}")

    for wheel in wheels:
        _validate_wheel(wheel)
    for sdist in sdists:
        _validate_sdist(sdist)

    print(f"Verified {len(checksums)} SHA-256 entries")
    print(f"Verified {len(wheels)} wheel(s) and {len(sdists)} sdist(s)")
    print(f"Verified SBOM: {sbom_name}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify scholar-fetch release checksums, SBOM, and archives offline."
    )
    parser.add_argument(
        "directory",
        nargs="?",
        type=Path,
        default=Path("dist"),
        help="release directory (default: dist)",
    )
    parser.add_argument(
        "--sbom",
        default="sbom.spdx.json",
        help="SBOM filename inside the release directory",
    )
    args = parser.parse_args(argv)

    try:
        verify_release(args.directory, args.sbom)
    except (VerificationError, OSError) as exc:
        print(f"release verification failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
