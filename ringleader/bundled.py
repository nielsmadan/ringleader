"""Find the helper binaries shipped in the wheel and check them against their pinned checksums.

`just vendor` stages each one under `_vendor/<platform>/` beside a `checksums.txt` manifest.
"""

from __future__ import annotations

import hashlib
import os
import platform
import stat
from pathlib import Path
from typing import Final

VENDOR_COMMAND = "just install"
CHECKSUM_MANIFEST = "checksums.txt"

_ARTIFACTS = {
    ("Darwin", "arm64"): "macos-universal",
    ("Darwin", "x86_64"): "macos-universal",
    ("Linux", "aarch64"): "linux-aarch64",
    ("Linux", "x86_64"): "linux-x86_64",
}
VENDOR_PLATFORMS: Final[tuple[str, ...]] = tuple(dict.fromkeys(_ARTIFACTS.values()))


class ArtifactUnavailable(RuntimeError):
    """A bundled binary cannot be used: unreadable, unlisted, or not what was pinned."""


class ArtifactNotStaged(ArtifactUnavailable):
    """No binary is staged for this platform."""


def artifact_dir(system: str | None = None, machine: str | None = None) -> str:
    key = (system or platform.system(), machine or platform.machine())
    artifact = _ARTIFACTS.get(key)
    if artifact is None:
        supported = ", ".join(f"{s}/{m}" for s, m in _ARTIFACTS)
        raise ArtifactNotStaged(
            f"no bundled binaries for {key[0]}/{key[1]} — supported: {supported}"
        )
    return artifact


def vendor_root() -> Path:
    override = os.environ.get("RINGLEADER_VENDOR_DIR")
    if override:
        return Path(override)
    return Path(__file__).resolve().parent / "_vendor"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_manifest(root: Path) -> dict[str, str]:
    manifest = root / CHECKSUM_MANIFEST
    try:
        text = manifest.read_text()
    except (OSError, UnicodeDecodeError) as e:
        raise ArtifactUnavailable(f"cannot read {manifest}: {e}") from e
    entries = {}
    for line in text.splitlines():
        digest, _, name = line.strip().partition(" ")
        relative = name.strip().lstrip("*")
        if digest and relative:
            entries[relative] = digest
    return entries


def verified_artifact(root: Path, artifact: str, tool: str) -> Path:
    relative = f"{artifact}/{tool}"
    path = root / relative
    try:
        mode = os.stat(path).st_mode
    except FileNotFoundError:
        raise ArtifactNotStaged(
            f"no {tool} artifact staged at {path} — run `{VENDOR_COMMAND}`"
        ) from None
    except OSError as e:
        raise ArtifactUnavailable(f"cannot read {path}: {e}") from e
    if not stat.S_ISREG(mode):
        raise ArtifactUnavailable(f"{path} is not a file — run `{VENDOR_COMMAND}`")
    expected = read_manifest(root).get(relative)
    if expected is None:
        raise ArtifactUnavailable(
            f"{root / CHECKSUM_MANIFEST} has no entry for {relative} — run `{VENDOR_COMMAND}`"
        )
    try:
        actual = sha256_file(path)
    except OSError as e:
        raise ArtifactUnavailable(f"cannot read {path}: {e}") from e
    if actual != expected:
        raise ArtifactUnavailable(
            f"checksum mismatch for {relative}: manifest says {expected}, staged file is {actual}"
        )
    return path
