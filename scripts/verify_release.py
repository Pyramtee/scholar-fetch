#!/usr/bin/env python3
"""Offline verification for a scholar-fetch release directory."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import tarfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import BinaryIO

_CHECKSUM_LINE = re.compile(r"^([0-9a-fA-F]{64}) [ *](.+)$")
_READ_SIZE = 1024 * 1024
_MAX_CHECKSUM_BYTES = 1024 * 1024
_MAX_SBOM_BYTES = 16 * 1024 * 1024
_MAX_ARCHIVE_MEMBERS = 10_000
_MAX_ARCHIVE_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024


class VerificationError(Exception):
    """A release artifact failed an integrity or readability check."""


def _open_regular(path: Path, label: str) -> BinaryIO:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise VerificationError(f"cannot open {label}: {exc}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise VerificationError(f"{label} is not a regular file: {path}")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _read_limited(path: Path, limit: int, label: str) -> bytes:
    with _open_regular(path, label) as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise VerificationError(f"{label} exceeds the {limit}-byte size limit")
    return data


def _validate_filename(name: str, label: str) -> None:
    if not name or name in {".", ".."} or "/" in name or "\\" in name or "\x00" in name:
        raise VerificationError(f"unsafe filename in {label}")


def _validate_member_path(name: str, label: str) -> None:
    member_path = PurePosixPath(name)
    if (
        not member_path.parts
        or member_path.is_absolute()
        or ".." in member_path.parts
        or "\\" in name
        or "\x00" in name
    ):
        raise VerificationError(f"{label} contains an unsafe member path: {name}")


def _require_directory(directory: Path) -> None:
    for candidate in reversed((directory, *directory.parents)):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            if candidate == directory:
                raise VerificationError(f"release directory not found: {directory}")
            continue
        except OSError as exc:
            raise VerificationError(f"cannot inspect release directory: {exc}") from exc
        if stat.S_ISLNK(info.st_mode):
            raise VerificationError(
                f"release directory traverses a symlink: {candidate}"
            )
    try:
        info = directory.lstat()
    except OSError as exc:
        raise VerificationError(f"cannot inspect release directory: {exc}") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise VerificationError(f"release path is not a directory: {directory}")


def _require_file(directory: Path, name: str, label: str) -> Path:
    path = directory / name
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise VerificationError(f"{label} not found: {path}") from exc
    except OSError as exc:
        raise VerificationError(f"cannot inspect {label}: {exc}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise VerificationError(f"{label} is not a regular file: {path}")
    return path


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with _open_regular(path, "checksummed file") as stream:
        for block in iter(lambda: stream.read(_READ_SIZE), b""):
            digest.update(block)
    return digest.hexdigest()


def _parse_checksums(path: Path) -> dict[str, str]:
    try:
        text = _read_limited(path, _MAX_CHECKSUM_BYTES, "SHA256SUMS").decode("utf-8")
    except UnicodeError as exc:
        raise VerificationError("SHA256SUMS is not valid UTF-8") from exc

    checksums: dict[str, str] = {}
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        if not raw_line.strip():
            continue
        match = _CHECKSUM_LINE.fullmatch(raw_line)
        if match is None:
            raise VerificationError(f"invalid SHA256SUMS entry on line {line_number}")
        digest, name = match.groups()
        _validate_filename(name, f"SHA256SUMS on line {line_number}")
        if name in checksums:
            raise VerificationError(f"duplicate SHA256SUMS entry: {name}")
        checksums[name] = digest.lower()

    if not checksums:
        raise VerificationError("SHA256SUMS is empty")
    return checksums


def _validate_sbom(path: Path) -> None:
    try:
        payload = json.loads(
            _read_limited(path, _MAX_SBOM_BYTES, "SBOM").decode("utf-8")
        )
    except (UnicodeError, ValueError, RecursionError) as exc:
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
        with (
            _open_regular(path, "wheel") as stream,
            zipfile.ZipFile(stream) as archive,
        ):
            members = archive.infolist()
            if len(members) > _MAX_ARCHIVE_MEMBERS:
                raise VerificationError("wheel exceeds the archive member limit")
            names: set[str] = set()
            total_bytes = 0
            has_metadata = False
            has_wheel = False
            for member in members:
                _validate_member_path(member.filename, "wheel")
                if member.filename in names:
                    raise VerificationError(
                        f"wheel contains a duplicate member: {member.filename}"
                    )
                names.add(member.filename)
                file_type = stat.S_IFMT(member.external_attr >> 16)
                if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise VerificationError(
                        f"wheel contains a link or special file: {member.filename}"
                    )
                total_bytes += member.file_size
                if total_bytes > _MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                    raise VerificationError("wheel exceeds the uncompressed size limit")
                has_metadata |= member.filename.endswith(".dist-info/METADATA")
                has_wheel |= member.filename.endswith(".dist-info/WHEEL")
            if not has_metadata:
                raise VerificationError("wheel is missing dist-info METADATA")
            if not has_wheel:
                raise VerificationError("wheel is missing dist-info WHEEL")
            damaged = archive.testzip()
            if damaged is not None:
                raise VerificationError(f"wheel has a damaged member: {damaged}")
    except VerificationError:
        raise
    except Exception as exc:
        raise VerificationError(f"wheel is not readable: {exc}") from exc


def _validate_sdist(path: Path) -> None:
    try:
        with (
            _open_regular(path, "sdist") as stream,
            tarfile.open(fileobj=stream, mode="r|gz") as archive,
        ):
            member_count = 0
            total_bytes = 0
            file_names: set[str] = set()
            has_pkg_info = False
            has_pyproject = False
            for member in archive:
                member_count += 1
                if member_count > _MAX_ARCHIVE_MEMBERS:
                    raise VerificationError("sdist exceeds the archive member limit")
                _validate_member_path(member.name, "sdist")
                if member.isdir():
                    continue
                if not member.isfile():
                    raise VerificationError(
                        f"sdist contains a link or special file: {member.name}"
                    )
                if member.name in file_names:
                    raise VerificationError(
                        f"sdist contains a duplicate member: {member.name}"
                    )
                file_names.add(member.name)
                if member.size < 0 or total_bytes + member.size > (
                    _MAX_ARCHIVE_UNCOMPRESSED_BYTES
                ):
                    raise VerificationError("sdist exceeds the uncompressed size limit")
                total_bytes += member.size
                extracted = archive.extractfile(member)
                if extracted is None:
                    raise VerificationError(
                        f"sdist member is not readable: {member.name}"
                    )
                with extracted:
                    remaining = member.size
                    while remaining:
                        block = extracted.read(min(_READ_SIZE, remaining))
                        if not block:
                            raise VerificationError(
                                f"sdist member is truncated: {member.name}"
                            )
                        remaining -= len(block)
                has_pkg_info |= PurePosixPath(member.name).name == "PKG-INFO"
                has_pyproject |= PurePosixPath(member.name).name == "pyproject.toml"
            if not file_names:
                raise VerificationError("sdist is empty")
            if not has_pkg_info:
                raise VerificationError("sdist is missing PKG-INFO")
            if not has_pyproject:
                raise VerificationError("sdist is missing pyproject.toml")
    except VerificationError:
        raise
    except Exception as exc:
        raise VerificationError(f"sdist is not readable: {exc}") from exc


def verify_release(directory: Path, sbom_name: str = "sbom.spdx.json") -> None:
    """Verify checksums, the SBOM, and all wheel/sdist archives offline."""

    directory = Path(directory)
    _require_directory(directory)
    checksums_path = _require_file(directory, "SHA256SUMS", "SHA256SUMS")
    checksums = _parse_checksums(checksums_path)

    _validate_filename(sbom_name, "SBOM name")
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
        _require_file(directory, path.name, "distribution")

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
