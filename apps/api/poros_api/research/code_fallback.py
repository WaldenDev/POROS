"""Pinned file navigation when a whole-repository archive is unavailable."""

from pathlib import PurePosixPath
from urllib.parse import quote

from poros_api.knowledge.atlas_sources import digest
from poros_api.research.code_index import tokens
from poros_api.research.code_snapshots import IGNORED, check_cancel
from poros_api.research.deep_sources import DeepSourceError, MAX_FILE_BYTES, _kind, _path, _sha, _size

MAX_TREE_ENTRIES = 20000


class FileNavigation:
    def __init__(self, sources, revision, cancel=None):
        self.sources, self.revision, self.cancel = sources, revision, cancel
        self.bodies = {}
        key = "code-file-tree:1:" + digest([revision["repo_id"], revision["name"], revision["commit"]])
        tree = sources.store.checkpoint(key)
        if tree is None:
            check_cancel(cancel)
            raw = sources._request(revision["name"], "/git/trees/" + revision["commit"], {"recursive": "1"})
            tree = self._validate_tree(raw)
            sources.store.save_checkpoint(key, tree)
        self.files = {entry["path"]: entry for entry in tree["files"]}
        self.coverage = {"mode": "files_fallback", "path_index": "limited" if tree["truncated"] else "filtered",
                         "indexed_files": len(self.files), "content_index": "explicit_file_only",
                         "symbol_navigation": False}

    @staticmethod
    def _validate_tree(raw):
        if not isinstance(raw, dict) or not isinstance(raw.get("tree"), list) or type(raw.get("truncated")) is not bool:
            raise DeepSourceError("invalid_tree_response")
        _sha(raw.get("sha"))
        entries, seen, blocked = [], set(), set()
        for row in raw["tree"][:MAX_TREE_ENTRIES]:
            if not isinstance(row, dict):
                raise DeepSourceError("invalid_tree_response")
            try:
                path = _path(row.get("path"))
            except DeepSourceError as exc:
                if str(exc) == "sensitive_source_path":
                    continue
                raise
            if path in seen:
                raise DeepSourceError("duplicate_tree_path")
            seen.add(path)
            if (row.get("mode"), row.get("type")) == ("040000", "tree"):
                continue
            if (row.get("mode"), row.get("type")) not in {("100644", "blob"), ("100755", "blob")}:
                blocked.add(path)
                continue
            if set(PurePosixPath(path).parts) & IGNORED:
                continue
            try:
                _kind(path)
            except DeepSourceError:
                continue
            size = _size(row.get("size"))
            if size <= MAX_FILE_BYTES:
                entries.append({"path": path, "sha": _sha(row.get("sha")), "size": size})
        entries = [e for e in entries if not any(str(p) in blocked for p in PurePosixPath(e["path"]).parents)]
        return {"files": entries, "truncated": raw["truncated"] or len(raw["tree"]) > MAX_TREE_ENTRIES}

    def map(self, query="", offset=0):
        terms = tokens(query)
        paths = sorted(self.files, key=lambda path: (-sum(t in path.casefold() for t in terms), path))
        page = paths[offset:offset + 24]
        return {"files": [{"path": path, "size": self.files[path]["size"]} for path in page],
                "total": len(paths), "next_offset": offset + 24 if offset + 24 < len(paths) else None,
                "coverage": self.coverage,
                "hint": "These paths are ready for read_files without listing parent directories. For long files, search_code with directory=exact path locates implementation lines before reading."}

    def body(self, path):
        check_cancel(self.cancel)
        path = _path(path)
        if path not in self.files:
            raise DeepSourceError("file_not_in_navigation", details={"hint": "Use repo_map or list_files to locate a readable file."})
        if path not in self.bodies:
            rev = self.revision
            url = "https://github.com/" + quote(rev["name"], safe="/") + "/blob/" + rev["commit"] + "/" + quote(path, safe="/")
            self.bodies[path] = self.sources._body(rev, path, _kind(path), url, self.files[path])
        return self.bodies[path]

    def search(self, query, path="", offset=0):
        path = _path(path, root=True)
        terms = tokens(query)
        if not terms:
            raise DeepSourceError("empty_code_query")
        if path not in self.files:
            # Filename discovery is not a repository-wide content search.
            paths = [p for p in sorted(self.files) if (not path or p.startswith(path.rstrip("/") + "/"))
                     and any(t in p.casefold() for t in terms)]
            return {"search_scope": "paths_only", "files": [{"path": p} for p in paths[offset:offset + 24]],
                    "total_paths": len(paths), "next_offset": offset + 24 if offset + 24 < len(paths) else None,
                    "coverage": self.coverage,
                    "hint": "Content was NOT searched. Set directory to an exact file path to search its full text, or use repo_map with a filename term."}
        text, _ = self.body(path)
        matches = [{"path": path, "line": n, "text": line[:400]} for n, line in enumerate(text.splitlines(), 1)
                   if any(t in line.casefold() for t in terms)]
        return {"search_scope": "single_file", "path": path, "matches": matches[offset:offset + 20],
                "total": len(matches), "next_offset": offset + 20 if offset + 20 < len(matches) else None,
                "coverage": self.coverage}

    def read(self, path, start_line=1, end_line=None):
        text, fetched_at = self.body(path)
        return self.sources.archive_read(self.revision, path, text, fetched_at, start_line, end_line)
