"""Bounded immutable public GitHub archives, stored as inert content-addressed blobs."""

from collections import Counter
from dataclasses import dataclass
import gzip
import hashlib
import io
from pathlib import Path, PurePosixPath
import tarfile
import time
from urllib.request import HTTPRedirectHandler, Request, build_opener

from poros_api.knowledge.atlas_sources import digest, now
from poros_api.research.deep_sources import DeepSourceError, MAX_FILE_BYTES, _kind, _name, _path, _repo_id, _sha
from poros_api.infra.document_files import blob_path, read_blob, write_blob

VERSION = "code-snapshot.1"
IGNORED = frozenset({"node_modules", "vendor", "dist", "build", "coverage", ".next", ".venv",
                     "venv", "__pycache__", ".git", ".cache", "target", "site-packages"})


@dataclass(frozen=True)
class SnapshotLimits:
    download_bytes: int = 64 * 1024 * 1024
    expanded_bytes: int = 256 * 1024 * 1024
    source_bytes: int = 16 * 1024 * 1024
    files: int = 2000
    entries: int = 20000
    seconds: int = 120


def check_cancel(cancel):
    if cancel and cancel.is_set():
        raise DeepSourceError("code_reading_cancelled")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise DeepSourceError("archive_redirect_rejected")


def download_archive(revision, limits, cancel):
    # Public fixed-origin download: never send the user's GitHub token to codeload.
    url = f"https://codeload.github.com/{_name(revision['name'])}/tar.gz/{_sha(revision['commit'])}"
    started = time.monotonic()
    try:
        request = Request(url, headers={"User-Agent": "POROS-code-reader", "Accept-Encoding": "identity"})
        with build_opener(NoRedirect()).open(request, timeout=limits.seconds) as response:
            body = bytearray()
            while True:
                check_cancel(cancel)
                if time.monotonic() - started > limits.seconds:
                    raise DeepSourceError("archive_download_timeout")
                chunk = response.read(65536)
                if not chunk:
                    return bytes(body)
                body.extend(chunk)
                if len(body) > limits.download_bytes:
                    raise DeepSourceError("archive_download_limit")
    except DeepSourceError:
        raise
    except Exception:
        raise DeepSourceError("archive_download_failed") from None


class LimitedStream:
    def __init__(self, raw, limit, cancel, seconds):
        self.raw, self.limit, self.cancel = raw, limit, cancel
        self.total, self.deadline = 0, time.monotonic() + seconds

    def read(self, size):
        check_cancel(self.cancel)
        if time.monotonic() > self.deadline:
            raise DeepSourceError("archive_processing_timeout")
        data = self.raw.read(min(size, self.limit - self.total + 1))
        self.total += len(data)
        if self.total > self.limit:
            raise DeepSourceError("archive_expansion_limit")
        return data


class CodeSnapshots:
    """Manifests live in checkpoints; rebuildable code blobs are NOT evidence documents.

    No extractall, checkout, hooks, repo configuration, shell or executable source paths.
    Only explicitly read ranges are later admitted to the existing evidence library.
    """

    def __init__(self, store, *, download=download_archive, limits=None, cancel=None):
        self.store, self.download, self.cancel = store, download, cancel
        self.limits = limits or SnapshotLimits()
        self.root = Path(str(store.path.resolve()) + ".code-cache")

    def ensure(self, revision):
        identity = {"repo_id": _repo_id(revision["repo_id"]), "name": _name(revision["name"]),
                    "commit": _sha(revision["commit"])}
        key = VERSION + ":" + digest([identity, self.limits.__dict__])
        check_cancel(self.cancel)
        cached = self.store.checkpoint(key)
        if cached and all(blob_path(self.root, f["hash"]).is_file() for f in cached["files"]):
            return {**cached, "reused": True}
        raw = self.download(identity, self.limits, self.cancel)
        if len(raw) > self.limits.download_bytes:
            raise DeepSourceError("archive_download_limit")
        entries, skipped, total, seen = [], Counter(), 0, set()
        archive_root = None
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as uncompressed:
                stream = LimitedStream(uncompressed, self.limits.expanded_bytes, self.cancel, self.limits.seconds)
                with tarfile.open(fileobj=stream, mode="r|") as archive:
                    for index, member in enumerate(archive):
                        check_cancel(self.cancel)
                        if index >= self.limits.entries:
                            raise DeepSourceError("archive_entry_limit")
                        root, separator, path = member.name.partition("/")
                        if not root or root in {".", ".."} or member.name.startswith("/"):
                            raise DeepSourceError("unsafe_archive_path")
                        archive_root = archive_root or root
                        if root != archive_root:
                            raise DeepSourceError("archive_multiple_roots")
                        if member.isdir():
                            continue
                        if not separator or not path:
                            raise DeepSourceError("unsafe_archive_path")
                        if not member.isfile() or member.issparse():
                            skipped["links_or_special"] += 1
                            continue
                        if member.size < 0:
                            raise DeepSourceError("invalid_archive_file_size")
                        try:
                            _path(path)
                            kind = _kind(path)
                        except DeepSourceError as exc:
                            if str(exc) == "invalid_source_path":
                                raise DeepSourceError("unsafe_archive_path") from None
                            skipped[str(exc)] += 1
                            continue
                        if any(p in IGNORED for p in PurePosixPath(path).parts) or path.endswith(
                                (".lock", ".min.js", ".min.css", ".map")) or PurePosixPath(path).name in {
                                    "package-lock.json", "pnpm-lock.yaml", "yarn.lock"}:
                            skipped["generated_or_vendor"] += 1
                            continue
                        if member.size > MAX_FILE_BYTES:
                            skipped["large_file"] += 1
                            continue
                        if len(entries) >= self.limits.files or total + member.size > self.limits.source_bytes:
                            skipped["source_limit"] += 1
                            continue
                        if path in seen:
                            raise DeepSourceError("archive_duplicate_path")
                        seen.add(path)
                        body = archive.extractfile(member).read(MAX_FILE_BYTES + 1)
                        try:
                            text = body.decode("utf-8")
                        except UnicodeDecodeError:
                            skipped["binary_or_encoding"] += 1
                            continue
                        if any((ord(c) < 32 and c not in "\t\r\n") or 127 <= ord(c) < 160 for c in text):
                            skipped["binary_or_encoding"] += 1
                            continue
                        if "PRIVATE KEY-----" in text:
                            skipped["private_key_material"] += 1
                            continue
                        if len(body) != member.size:
                            raise DeepSourceError("archive_file_size_mismatch")
                        entries.append({"path": path, "hash": write_blob(self.root, text),
                                        "bytes": len(body), "kind": kind})
                        total += len(body)
        except (tarfile.TarError, OSError, EOFError):
            raise DeepSourceError("invalid_source_archive") from None
        if not entries:
            raise DeepSourceError("archive_has_no_readable_sources")
        result = {**identity, "id": key, "files": sorted(entries, key=lambda e: e["path"]),
                  "source_bytes": total, "skipped": dict(skipped), "fetched_at": now(),
                  "coverage": "limited" if skipped.get("source_limit") else "filtered",
                  "archive_sha256": hashlib.sha256(raw).hexdigest()}
        check_cancel(self.cancel)
        self.store.save_checkpoint(key, result)
        return {**result, "reused": False}

    def text(self, snapshot, path):
        _path(path)
        entry = next((f for f in snapshot["files"] if f["path"] == path), None)
        if entry is None:
            raise DeepSourceError("file_outside_code_snapshot")
        check_cancel(self.cancel)
        try:
            return read_blob(self.root, entry["hash"])
        except (OSError, ValueError):
            raise DeepSourceError("code_cache_integrity_failed") from None
