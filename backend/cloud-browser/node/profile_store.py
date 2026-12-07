"""Store authenticated Chromium profile snapshots for one browser node."""

import base64
import binascii
import io
import os
import tarfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PROFILE_DIRNAME = "chromium-profile"
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 12_000
BROWSER_UID = BROWSER_GID = 10001
NONCE_BYTES = 12
STAGED_FILE_PREFIX = ".stage-"


class ProfileStoreError(RuntimeError):
    """A profile could not be restored, saved, or deleted."""


@dataclass(frozen=True)
class ProfileIdentity:
    tenant_id: UUID
    user_id: UUID
    profile_id: UUID

    @property
    def path(self) -> Path:
        return Path(str(self.tenant_id), str(self.user_id), str(self.profile_id))

    @property
    def associated_data(self) -> bytes:
        return self.path.as_posix().encode("ascii")


def _safe_archive(data: bytes) -> bytes:
    if len(data) > MAX_ARCHIVE_BYTES:
        raise ProfileStoreError("cloud_browser_profile_archive_too_large")
    clean = io.BytesIO()
    entries: dict[PurePosixPath, bool] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as source, tarfile.open(
            fileobj=clean, mode="w:", format=tarfile.PAX_FORMAT,
        ) as target:
            for entry in source:
                path = PurePosixPath(entry.name)
                if (
                    path.is_absolute()
                    or not path.parts
                    or path.parts[0] != PROFILE_DIRNAME
                    or ".." in path.parts
                    or path in entries
                    or len(entries) >= MAX_ARCHIVE_ENTRIES
                    or not (entry.isdir() or entry.isfile())
                    or entry.issparse()
                    or entry.size < 0
                    or entry.size > MAX_ARCHIVE_BYTES
                ):
                    raise ProfileStoreError("cloud_browser_profile_invalid_archive")
                entries[path] = entry.isdir()
                safe_entry = tarfile.TarInfo(path.as_posix())
                safe_entry.type = tarfile.DIRTYPE if entry.isdir() else tarfile.REGTYPE
                safe_entry.size = entry.size if entry.isfile() else 0
                safe_entry.mtime = max(0, int(entry.mtime))
                safe_entry.uid = BROWSER_UID
                safe_entry.gid = BROWSER_GID
                safe_entry.mode = 0o700 if entry.isdir() else 0o600
                if entry.isfile():
                    content = source.extractfile(entry)
                    if content is None:
                        raise ProfileStoreError("cloud_browser_profile_invalid_archive")
                    with content:
                        target.addfile(safe_entry, content)
                else:
                    target.addfile(safe_entry)
                if clean.tell() > MAX_ARCHIVE_BYTES:
                    raise ProfileStoreError("cloud_browser_profile_archive_too_large")
    except (tarfile.TarError, OSError, ValueError, OverflowError) as exc:
        raise ProfileStoreError("cloud_browser_profile_invalid_archive") from exc
    root = PurePosixPath(PROFILE_DIRNAME)
    if not entries.get(root) or any(
        not entries.get(path.parent) for path in entries if path != root
    ):
        raise ProfileStoreError("cloud_browser_profile_invalid_archive")
    if clean.tell() > MAX_ARCHIVE_BYTES:
        raise ProfileStoreError("cloud_browser_profile_archive_too_large")
    return clean.getvalue()


def _seal(key: bytes, content: bytes, aad: bytes) -> bytes:
    nonce = os.urandom(NONCE_BYTES)
    return nonce + AESGCM(key).encrypt(nonce, content, aad)


def _open(key: bytes, content: bytes, aad: bytes) -> bytes:
    return AESGCM(key).decrypt(content[:NONCE_BYTES], content[NONCE_BYTES:], aad)


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdir(path: Path, parent: Path) -> None:
    if path == parent:
        return
    _mkdir(path.parent, parent)
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        if not path.is_dir():
            raise
    else:
        _sync_directory(path.parent)


def _atomic_write(path: Path, content: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, prefix=STAGED_FILE_PREFIX, delete=False) as output:
        staged = Path(output.name)
        try:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
            os.replace(staged, path)
            _sync_directory(path.parent)
        finally:
            staged.unlink(missing_ok=True)


class ProfileStore:
    def __init__(self, root: Path, master_key: bytes) -> None:
        if len(master_key) != 32 or not root.is_absolute() or not root.is_dir():
            raise ProfileStoreError("cloud_browser_profile_storage_unavailable")
        self.root = root
        self.master_key = master_key

    def available(self) -> bool:
        try:
            return self.root.is_dir() and os.access(self.root, os.R_OK | os.W_OK | os.X_OK)
        except OSError:
            return False

    @classmethod
    def from_env(cls) -> "ProfileStore | None":
        root = os.getenv("CLOUD_BROWSER_PROFILE_STORE_DIR")
        master_key = os.getenv("CLOUD_BROWSER_PROFILE_STORE_KEY")
        node_token = os.getenv("CLOUD_BROWSER_NODE_TOKEN", "").encode()
        if not root or not master_key or master_key.encode() == node_token:
            return None
        try:
            decoded_key = base64.b64decode(master_key, validate=True)
            directory = Path(root)
            if len(decoded_key) != 32 or decoded_key == node_token or not directory.is_absolute():
                return None
            directory.mkdir(mode=0o700, exist_ok=True)
            store = cls(directory, decoded_key)
            return store if store.available() else None
        except (binascii.Error, OSError, ProfileStoreError):
            return None

    def _key(self, identity: ProfileIdentity, directory: Path) -> bytes:
        return _open(
            self.master_key,
            (directory / "key").read_bytes(),
            b"cloud-browser:profile-key:v1:" + identity.associated_data,
        )

    def restore(self, identity: ProfileIdentity) -> bytes | None:
        if not self.available():
            raise ProfileStoreError("cloud_browser_profile_storage_unavailable")
        directory = self.root / identity.path
        snapshot = directory / "snapshot"
        if not snapshot.exists():
            return None
        try:
            with snapshot.open("rb") as data:
                encrypted = data.read(MAX_ARCHIVE_BYTES + NONCE_BYTES + 17)
            if len(encrypted) > MAX_ARCHIVE_BYTES + NONCE_BYTES + 16:
                raise ProfileStoreError("cloud_browser_profile_archive_too_large")
            return _open(
                self._key(identity, directory),
                encrypted,
                b"cloud-browser:profile-snapshot:v1:" + identity.associated_data,
            )
        except (InvalidTag, OSError, ValueError) as exc:
            raise ProfileStoreError("cloud_browser_profile_restore_failed") from exc

    def save(self, identity: ProfileIdentity, archive: bytes) -> None:
        directory = self.root / identity.path
        clean = _safe_archive(archive)
        try:
            _mkdir(directory, self.root)
            key_path = directory / "key"
            if not key_path.exists() and not (directory / "snapshot").exists():
                key = AESGCM.generate_key(bit_length=256)
                wrapped_key = _seal(
                    self.master_key, key,
                    b"cloud-browser:profile-key:v1:" + identity.associated_data,
                )
                _atomic_write(key_path, wrapped_key)
            else:
                key = self._key(identity, directory)
            encrypted = _seal(key, clean, b"cloud-browser:profile-snapshot:v1:" + identity.associated_data)
            _atomic_write(directory / "snapshot", encrypted)
        except (InvalidTag, OSError, ValueError) as exc:
            raise ProfileStoreError("cloud_browser_profile_save_failed") from exc

    def delete(self, identity: ProfileIdentity) -> None:
        directory = self.root / identity.path
        if not directory.exists():
            return
        try:
            # Remove the wrapped data key first so a partially completed delete
            # cannot restore the old website identity.
            (directory / "key").unlink(missing_ok=True)
            _sync_directory(directory)
            (directory / "snapshot").unlink(missing_ok=True)
            for staged in directory.glob(f"{STAGED_FILE_PREFIX}*"):
                staged.unlink(missing_ok=True)
            directory.rmdir()
            _sync_directory(directory.parent)
        except OSError as exc:
            raise ProfileStoreError("cloud_browser_profile_delete_failed") from exc
