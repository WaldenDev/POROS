"""Bounded, public, commit-pinned source acquisition; no execution or model calls."""

import base64
import binascii
import hashlib
from pathlib import PurePosixPath
import re
from urllib.parse import quote

from poros_api.knowledge.atlas_sources import digest, now
from poros_api.knowledge.atlas_store import AtlasStore
from poros_api.infra.github_client import GitHubClient

MAX_FILE_BYTES = 256 * 1024
MAX_LINES = 160
MAX_CHARS = 12000
MAX_ENTRIES = 200
SHA = re.compile(r"[0-9a-fA-F]{40}\Z")
EXTENSIONS = frozenset("""
    .md .markdown .mdx .rst .txt .adoc .py .pyi .ts .tsx .js .jsx .mjs .cjs
    .json .jsonc .toml .yaml .yml .go .rs .java .c .h .cc .cpp .cxx .hpp
    .cs .swift .kt .kts .rb .sh .bash .zsh .fish .php .scala .sc .clj .cljs
    .ex .exs .erl .hrl .hs .lhs .lua .r .jl .dart .vue .svelte .html .htm
    .css .scss .sass .less .sql .graphql .gql .proto .xml .ini .cfg .cmake
    .gradle .properties .lock .mod .sum .tf .hcl .pl .pm .ps1 .bat .cmd
""".split())
DOC_EXTENSIONS = frozenset({".md", ".markdown", ".mdx", ".rst", ".txt", ".adoc"})
FILENAMES = frozenset({"readme", "license", "licence", "notice", "changelog", "authors",
                       "copying", "dockerfile", "makefile", "gnumakefile", "gemfile",
                       "rakefile", "procfile", "justfile", "codeowners", ".gitignore",
                       ".gitattributes", ".editorconfig", ".dockerignore"})
DENIED_NAMES = frozenset({".git", ".ssh", ".aws", ".azure", ".gnupg", ".kube", ".docker",
                          ".netrc", ".npmrc", ".pypirc", "authorized_keys", "known_hosts"})
SENSITIVE = re.compile(r"(?:^|[._-])(?:secrets?|credentials?|private[._-]?keys?|id_rsa|id_dsa|id_ecdsa|id_ed25519)(?:[._-]|$)")


class DeepSourceError(ValueError):
    """Fixed, safe error codes suitable for reporting without upstream bodies."""

    def __init__(self, code, *, details=None):
        super().__init__(code)
        self.details = details or {}


def _name(value):
    if not isinstance(value, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", value):
        raise DeepSourceError("invalid_repository_name")
    if value.split("/")[1] in {".", ".."}:
        raise DeepSourceError("invalid_repository_name")
    return value


def _repo_id(value):
    if isinstance(value, bool) or not re.fullmatch(r"[1-9][0-9]*", str(value)):
        raise DeepSourceError("invalid_repository_id")
    return str(value)


def _sha(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise DeepSourceError("invalid_commit_or_object_sha")
    return value.lower()


def _path(value, *, root=False):
    if root and value == "":
        return value
    if (not isinstance(value, str) or not value or len(value) > 1024
            or any(c in value for c in "\\%?#:") or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise DeepSourceError("invalid_source_path")
    parts = value.split("/")
    if len(parts) > 16 or any(part in {"", ".", ".."} or part != part.strip() for part in parts):
        raise DeepSourceError("invalid_source_path")
    for part in parts:
        lower = part.casefold()
        if (lower.startswith(".env") or lower in DENIED_NAMES or SENSITIVE.search(lower)
                or lower.endswith((".pem", ".key", ".p12", ".pfx", ".jks", ".keystore"))):
            raise DeepSourceError("sensitive_source_path")
    return value


def _kind(path):
    name = PurePosixPath(path).name.casefold()
    suffix = PurePosixPath(name).suffix
    if name not in FILENAMES and suffix not in EXTENSIONS:
        raise DeepSourceError("unsupported_source_type")
    if name == "readme" or name.startswith("readme.") and suffix in DOC_EXTENSIONS:
        return "readme"
    if suffix in DOC_EXTENSIONS or name in {"license", "licence", "notice", "changelog", "authors", "copying"}:
        return "documentation"
    return "code"


def _size(value):
    if type(value) is not int or value < 0:
        raise DeepSourceError("invalid_source_size")
    return value


def _branch(value):
    if not isinstance(value, str) or not value or len(value) > 255 or any(ord(c) < 32 for c in value):
        raise DeepSourceError("invalid_default_branch")
    return value


class DeepSources:
    """fetch(path, params=None) may be externally cached; requests counts invocations.

    cache_hits counts local metadata/tree/document reuse. No automatic retries.
    Oversized ranges return a bounded window with an explicit continuation.
    Tree walks inspect only the requested directory and its ancestors, never recurse.
    """

    def __init__(self, store: AtlasStore, fetch=None, *, request_limit=80):
        if request_limit is not None and (type(request_limit) is not int or request_limit < 0):
            raise DeepSourceError("invalid_request_limit")
        self.store = store
        self.fetch = fetch if fetch is not None else GitHubClient().request_json
        self.request_limit = request_limit
        self.requests = 0
        self.cache_hits = 0
        self.last_reused = False
        self._metadata_cache = {}
        self._pins = {}

    def _request(self, name, suffix="", params=None):
        if self.request_limit is not None and self.requests >= self.request_limit:
            raise DeepSourceError("github_request_limit")
        self.requests += 1
        endpoint = "/repos/" + quote(_name(name), safe="/") + suffix
        try:
            return self.fetch(endpoint, params) if params is not None else self.fetch(endpoint)
        except Exception:
            raise DeepSourceError("github_request_failed") from None

    def _identity(self, repo):
        if not isinstance(repo, dict):
            raise DeepSourceError("invalid_repository")
        if repo.get("private") or repo.get("visibility", "public") != "public":
            raise DeepSourceError("public_repository_required")
        repo_id = _repo_id(repo.get("repo_id", repo.get("id")))
        if "id" in repo and _repo_id(repo["id"]) != repo_id:
            raise DeepSourceError("repository_identity_changed")
        return repo_id, _name(repo.get("name"))

    def _metadata(self, repo_id, name):
        key = (repo_id, name.casefold())
        if key in self._metadata_cache:
            self.cache_hits += 1
            return self._metadata_cache[key]
        item = self._request(name)
        if (not isinstance(item, dict) or item.get("private") is not False
                or item.get("visibility", "public") != "public"):
            raise DeepSourceError("public_repository_required")
        canonical = _name(item.get("full_name"))
        if _repo_id(item.get("id")) != repo_id or canonical.casefold() != name.casefold():
            raise DeepSourceError("repository_identity_changed")
        result = {"repo_id": repo_id, "name": canonical, "default_branch": _branch(item.get("default_branch"))}
        self._metadata_cache[key] = result
        return result

    def _baseline_commit(self, repo, repo_id, name):
        key = repo.get("baseline_dossier_id")
        if not key:
            return None
        dossier = self.store.library.dossier(key)
        if dossier is None:
            return None
        identity = dossier.get("understanding", {})
        if (dossier.get("kind") != "baseline" or str(identity.get("repo_id")) != repo_id
                or identity.get("name", "").casefold() != name.casefold()):
            raise DeepSourceError("baseline_identity_mismatch")
        documents = {doc["id"]: doc for doc in self.store.library.documents(repo_id)}
        commits = set()
        for source in dossier.get("reading_sources", []):
            doc = documents.get(source.get("document_version_id"))
            if (str(source.get("repo_id")) != repo_id or doc is None
                    or doc["name"].casefold() != name.casefold()):
                raise DeepSourceError("baseline_identity_mismatch")
            if isinstance(doc.get("commit_sha"), str) and SHA.fullmatch(doc["commit_sha"]):
                commits.add(doc["commit_sha"].lower())
        if len(commits) > 1:
            raise DeepSourceError("baseline_revision_ambiguous")
        return next(iter(commits), None)

    def pin(self, repo: dict) -> dict:
        repo_id, name = self._identity(repo)
        key = (repo_id, name.casefold(), repo.get("baseline_dossier_id"))
        if key in self._pins:
            self.cache_hits += 1
            self.last_reused = True
            return dict(self._pins[key])
        metadata = self._metadata(repo_id, name)
        commit = self._baseline_commit(repo, repo_id, name)
        if commit is None:
            item = self._request(metadata["name"], "/commits/" + quote(metadata["default_branch"], safe=""))
            if not isinstance(item, dict):
                raise DeepSourceError("invalid_commit_response")
            commit = _sha(item.get("sha"))
        result = {**metadata, "commit": commit}
        self._pins[key] = result
        self.last_reused = False
        return dict(result)

    def _revision(self, revision):
        repo_id, name = self._identity(revision)
        commit = _sha(revision.get("commit"))
        branch = _branch(revision.get("default_branch"))
        metadata = self._metadata(repo_id, name)
        return {**metadata, "commit": commit, "default_branch": branch}

    def _tree(self, revision, path):
        key = "deep-sources:tree:1:" + digest([revision["repo_id"], revision["name"], revision["commit"], path])
        cached = self.store.checkpoint(key)
        if cached is not None:
            self.cache_hits += 1
            return cached
        object_sha = revision["commit"]
        if path:
            parent = path.rpartition("/")[0]
            entry = next((e for e in self._tree(revision, parent)["entries"] if e["path"] == path), None)
            if entry is None or entry["type"] != "dir":
                raise DeepSourceError("directory_unavailable_or_unsafe")
            object_sha = entry["sha"]
        item = self._request(revision["name"], "/git/trees/" + object_sha)
        if not isinstance(item, dict) or not isinstance(item.get("tree"), list) or type(item.get("truncated")) is not bool:
            raise DeepSourceError("invalid_tree_response")
        tree_sha = _sha(item.get("sha"))
        if path and tree_sha != object_sha:
            raise DeepSourceError("tree_identity_mismatch")
        entries, seen = [], set()
        for raw in item["tree"][:MAX_ENTRIES]:
            child = raw.get("path") if isinstance(raw, dict) else None
            if not isinstance(child, str) or "/" in child or child in seen:
                raise DeepSourceError("invalid_tree_child_path")
            seen.add(child)
            full_path = path + "/" + child if path else child
            try:
                _path(full_path)
            except DeepSourceError as exc:
                if str(exc) == "sensitive_source_path":
                    continue
                raise
            mode, kind = raw.get("mode"), raw.get("type")
            if (mode, kind) not in {("040000", "tree"), ("100644", "blob"), ("100755", "blob")}:
                continue
            if kind == "blob":
                try:
                    _kind(full_path)
                except DeepSourceError:
                    continue
            entry = {"path": full_path, "type": "dir" if kind == "tree" else "file", "sha": _sha(raw.get("sha"))}
            if kind == "blob":
                entry["size"] = _size(raw.get("size"))
            entries.append(entry)
        result = {"entries": entries, "truncated": item["truncated"] or len(item["tree"]) > MAX_ENTRIES}
        self.store.save_checkpoint(key, result)
        return result

    def directory(self, revision, path=""):
        path = _path(path, root=True)
        before = self.requests
        revision = self._revision(revision)
        result = self._tree(revision, path)
        self.last_reused = self.requests == before
        return {"entries": [{k: v for k, v in e.items() if k != "sha"} for e in result["entries"]],
                "truncated": result["truncated"]}

    def _validate_body(self, raw, entry):
        if len(raw) > MAX_FILE_BYTES:
            raise DeepSourceError("source_file_too_large")
        if len(raw) != entry["size"]:
            raise DeepSourceError("source_size_mismatch")
        blob_sha = hashlib.sha1(b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw).hexdigest()
        if blob_sha != entry["sha"]:
            raise DeepSourceError("source_blob_mismatch")
        try:
            text = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise DeepSourceError("source_not_utf8") from None
        if any((ord(c) < 32 and c not in "\t\r\n") or 127 <= ord(c) < 160 for c in text):
            raise DeepSourceError("binary_source_rejected")
        if re.search(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", text):
            raise DeepSourceError("private_key_material_rejected")
        return text

    def _body(self, revision, path, kind, url, entry):
        if entry["size"] > MAX_FILE_BYTES:
            raise DeepSourceError("source_file_too_large")
        for doc in self.store.library.documents(revision["repo_id"]):
            if (doc["commit_sha"] == revision["commit"] and doc["path"] == path
                    and doc["name"].casefold() == revision["name"].casefold() and doc["kind"] == kind
                    and doc["url"] == url and doc["completeness"] == "complete" and doc["start_line"] == 1):
                text = self.store.library.read_document(doc["id"])["text"]
                self.cache_hits += 1
                return self._validate_body(text.encode("utf-8"), entry), doc["fetched_at"]
        item = self._request(revision["name"], "/contents/" + quote(path, safe="/"), {"ref": revision["commit"]})
        if (not isinstance(item, dict) or item.get("type") != "file" or item.get("path") != path
                or item.get("target") is not None or item.get("submodule_git_url") is not None):
            raise DeepSourceError("unsafe_or_mismatched_file")
        size = _size(item.get("size"))
        if size > MAX_FILE_BYTES:
            raise DeepSourceError("source_file_too_large")
        if size != entry["size"] or _sha(item.get("sha")) != entry["sha"]:
            raise DeepSourceError("source_metadata_mismatch")
        content = item.get("content")
        if item.get("encoding") != "base64" or not isinstance(content, str):
            raise DeepSourceError("source_not_base64")
        limit = 4 * ((MAX_FILE_BYTES + 2) // 3)
        if len(content) > 2 * limit:
            raise DeepSourceError("source_file_too_large")
        content = content.replace("\n", "").replace("\r", "")
        if len(content) > limit:
            raise DeepSourceError("source_file_too_large")
        try:
            raw = base64.b64decode(content, validate=True)
        except (ValueError, binascii.Error):
            raise DeepSourceError("invalid_source_base64") from None
        return self._validate_body(raw, entry), now()

    def read(self, revision, path, start_line=1, end_line=None):
        path = _path(path)
        kind = _kind(path)
        if type(start_line) is not int or start_line < 1 or (end_line is not None and
                (type(end_line) is not int or end_line < start_line)):
            raise DeepSourceError("invalid_reading_range")
        before = self.requests
        revision = self._revision(revision)
        entries = self._tree(revision, path.rpartition("/")[0])["entries"]
        entry = next((e for e in entries if e["path"] == path and e["type"] == "file"), None)
        if entry is None:
            raise DeepSourceError("file_unavailable_or_unsafe")
        url = "https://github.com/" + quote(revision["name"], safe="/") + "/blob/" + revision["commit"] + "/" + quote(path, safe="/")
        text, fetched_at = self._body(revision, path, kind, url, entry)
        self.last_reused = before == self.requests
        return self.archive_read(revision, path, text, fetched_at, start_line, end_line)

    def archive_read(self, revision, path, text, fetched_at, start_line=1, end_line=None,
                     *, max_lines=MAX_LINES, max_chars=MAX_CHARS):
        """Admit a trusted acquisition adapter's raw text through the same citation path."""
        path = _path(path)
        kind = _kind(path)
        if type(start_line) is not int or start_line < 1 or (end_line is not None and
                (type(end_line) is not int or end_line < start_line)):
            raise DeepSourceError("invalid_reading_range")
        url = "https://github.com/" + quote(revision["name"], safe="/") + "/blob/" + revision["commit"] + "/" + quote(path, safe="/")
        snapshot_hash = digest([revision["repo_id"], revision["name"], revision["commit"], path,
                                hashlib.sha256(text.encode("utf-8")).hexdigest()])
        document_id = "deep:" + digest([revision["repo_id"], revision["commit"], path, snapshot_hash])
        full_document = {"id": document_id, "kind": kind, "path": path, "commit": revision["commit"],
                         "url": url, "text": text, "start_line": 1}
        snapshot = {"id": snapshot_hash, "hash": snapshot_hash, "repo_id": revision["repo_id"],
                    "name": revision["name"], "documents": [full_document],
                    "full_documents": [full_document], "fetched_at": fetched_at}
        # Register full citation coverage; AtlasStore below retains only the reading window.
        versions = self.store.library.archive_snapshot(snapshot)
        lines = text.splitlines(keepends=True)
        requested_end = start_line + max_lines - 1 if end_line is None else end_line
        if start_line > max(1, len(lines)):
            raise DeepSourceError("reading_range_outside_file", details={
                "total_lines": len(lines), "requested_start_line": start_line})
        end, chars = start_line - 1, 0
        for line in lines[start_line - 1:min(len(lines), requested_end, start_line + max_lines - 1)]:
            if chars + len(line) > max_chars:
                break
            end += 1
            chars += len(line)
        if lines and end < start_line:
            raise DeepSourceError("reading_char_limit", details={"max_chars": max_chars,
                                  "hint": "The first line alone exceeds the window limit; choose another source or line."})
        selected = "".join(lines[start_line - 1:end])
        document = {**full_document, "text": selected, "start_line": start_line}
        snapshot["documents"] = [document]
        self.store.snapshot(snapshot)
        return {**document, "snapshot_hash": snapshot_hash, "document_version_id": versions[0],
                "fetched_at": snapshot["fetched_at"], "end_line": end, "total_lines": len(lines),
                "requested_end_line": end_line,
                "end_clipped_to_eof": end_line is not None and end_line > len(lines) and end == len(lines),
                "end_clipped_to_limit": end < min(requested_end, len(lines)),
                "next_start_line": end + 1 if end < len(lines) else None}
