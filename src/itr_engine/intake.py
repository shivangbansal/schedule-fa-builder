"""Read-only evidence discovery and accessibility classification."""

import hashlib
import json
import re
import subprocess
import zipfile
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional, Tuple

from .canonical import canonical_sha256
from .ids import evidence_id


class Accessibility(str, Enum):
    READABLE = "readable"
    ENCRYPTED = "encrypted"
    SCANNED = "scanned"
    ENCODED = "encoded"
    UNREADABLE = "unreadable"


@dataclass(frozen=True)
class EvidenceFile:
    evidence_id: str
    relative_path: str
    content_sha256: str
    source_type: str
    size_bytes: int
    accessibility: Accessibility
    blocker_code: Optional[str] = None


@dataclass(frozen=True)
class EvidenceManifest:
    files: Tuple[EvidenceFile, ...]
    content_sha256: str


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source_type(path: Path, data: bytes) -> str:
    suffix = path.suffix.lower().lstrip(".") or "binary"
    if data.startswith(b"%PDF"):
        return "pdf"
    if data.startswith(bytes.fromhex("D0CF11E0A1B11AE1")):
        return "ole"
    if data.startswith(b"PK\x03\x04"):
        return "zip-container"
    return suffix


def _pdf_accessibility(path: Path, data: bytes) -> Tuple[Accessibility, Optional[str]]:
    if b"/Encrypt" in data:
        return Accessibility.ENCRYPTED, "encrypted-pdf"
    try:
        result = subprocess.run(
            ["pdftotext", str(path), "-"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return Accessibility.UNREADABLE, "pdf-text-check-unavailable"
    if result.returncode != 0:
        return Accessibility.UNREADABLE, "unreadable-pdf"
    if len(result.stdout.strip()) < 20:
        return Accessibility.SCANNED, "image-only-pdf"
    return Accessibility.READABLE, None


def _json_accessibility(data: bytes) -> Tuple[Accessibility, Optional[str]]:
    stripped = data.strip()
    if re.fullmatch(br"[0-9a-fA-F]+", stripped or b"x") and len(stripped) % 2 == 0:
        return Accessibility.ENCODED, "encoded-json"
    try:
        json.loads(stripped.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return Accessibility.UNREADABLE, "invalid-json"
    return Accessibility.READABLE, None


def _zip_accessibility(path: Path) -> Tuple[Accessibility, Optional[str]]:
    try:
        with zipfile.ZipFile(path) as archive:
            if any(info.flag_bits & 0x1 for info in archive.infolist()):
                return Accessibility.ENCRYPTED, "encrypted-zip"
            archive.testzip()
    except (OSError, zipfile.BadZipFile, RuntimeError):
        return Accessibility.UNREADABLE, "invalid-zip"
    return Accessibility.READABLE, None


def _classify(path: Path, data: bytes) -> Tuple[Accessibility, Optional[str]]:
    suffix = path.suffix.lower()
    ole_magic = bytes.fromhex("D0CF11E0A1B11AE1")
    if suffix == ".pdf" or data.startswith(b"%PDF"):
        return _pdf_accessibility(path, data)
    if suffix == ".json":
        return _json_accessibility(data)
    if data.startswith(ole_magic):
        if b"EncryptionInfo" in data and b"EncryptedPackage" in data:
            return Accessibility.ENCRYPTED, "encrypted-ooxml"
        return Accessibility.READABLE, None
    if suffix in (".zip", ".xlsx", ".xlsm") or data.startswith(b"PK\x03\x04"):
        return _zip_accessibility(path)
    return Accessibility.READABLE, None


def scan_evidence(root: Path) -> EvidenceManifest:
    """Discover evidence below root without modifying source files."""
    root = root.resolve()
    if not root.is_dir():
        raise ValueError("Evidence root must be an existing directory")

    files = []
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        if path.name == ".DS_Store":
            continue
        data = path.read_bytes()
        digest = _sha256(path)
        source_type = _source_type(path, data)
        accessibility, blocker_code = _classify(path, data)
        files.append(
            EvidenceFile(
                evidence_id=evidence_id(source_type, digest),
                relative_path=path.relative_to(root).as_posix(),
                content_sha256=digest,
                source_type=source_type,
                size_bytes=len(data),
                accessibility=accessibility,
                blocker_code=blocker_code,
            )
        )

    files_tuple = tuple(sorted(files, key=lambda item: item.relative_path))
    unique_content = {
        item.evidence_id: {
            "content_sha256": item.content_sha256,
            "size_bytes": item.size_bytes,
            "source_type": item.source_type,
        }
        for item in files_tuple
    }
    return EvidenceManifest(
        files=files_tuple,
        content_sha256=canonical_sha256(unique_content),
    )
