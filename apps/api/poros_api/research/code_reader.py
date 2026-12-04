"""Model-facing navigation adapter, isolated from discovery, graph decisions and prompts."""

from poros_api.research.code_index import CodeIndex
from poros_api.research.code_fallback import FileNavigation
from poros_api.research.code_snapshots import CodeSnapshots, check_cancel
from poros_api.research.deep_sources import DeepSourceError

NAVIGATION_TOOLS = frozenset({"repo_map", "search_code", "read_symbol", "follow_symbol"})
FALLBACK_ERRORS = frozenset({"archive_download_failed", "archive_download_timeout", "archive_download_limit",
                            "archive_expansion_limit", "archive_entry_limit", "archive_processing_timeout",
                            "code_index_time_limit"})


class CodeReader:
    def __init__(self, sources, *, store=None, snapshots=None, cancel=None):
        self.sources = sources
        self.snapshots = snapshots or CodeSnapshots(store or sources.store, cancel=cancel)
        self.indices = {}
        self.failures = {}
        self.file_navigation = {}
        self.capabilities = {}

    def bind(self, capabilities):
        self.capabilities = capabilities

    def prepare(self, revision):
        # Revalidate public identity before using a persisted manifest on a resumed run.
        revision = self.sources._revision(revision)
        key = (revision["repo_id"], revision["name"], revision["commit"])
        remembered = self.capabilities.get(revision["repo_id"], {})
        if remembered.get("name") == revision["name"] and remembered.get("commit") == revision["commit"] \
                and remembered.get("archive_error") in FALLBACK_ERRORS:
            self.failures[key] = remembered["archive_error"]
        if key in self.failures:
            raise DeepSourceError(self.failures[key])
        if key not in self.indices:
            try:
                snapshot = self.snapshots.ensure(revision)
                self.indices[key] = CodeIndex(self.snapshots, snapshot).build()
            except DeepSourceError as exc:
                if str(exc) != "code_reading_cancelled":
                    self.failures[key] = str(exc)
                raise
        return self.indices[key]

    def navigation(self, revision):
        try:
            return self.prepare(revision)
        except DeepSourceError as exc:
            if str(exc) not in FALLBACK_ERRORS:
                raise
            key = (revision["repo_id"], revision["name"], revision["commit"])
            status = self.capabilities.setdefault(revision["repo_id"], {})
            if status.get("commit") != revision["commit"] or status.get("name") != revision["name"]:
                status.clear()
            status.update(name=revision["name"], commit=revision["commit"], mode="files_fallback", archive_error=str(exc))
            if status.get("file_index_error"):
                raise DeepSourceError(status["file_index_error"], details={"hint": "Use list_files/read_files; both bulk navigation routes are unavailable this investigation."})
            if key not in self.file_navigation:
                try:
                    self.file_navigation[key] = FileNavigation(self.sources, revision, self.snapshots.cancel)
                except DeepSourceError as error:
                    if str(error) != "code_reading_cancelled":
                        status["file_index_error"] = str(error)
                    raise
            return self.file_navigation[key]

    def available(self, revision, path):
        key = (revision["repo_id"], revision["name"], revision["commit"])
        index = self.indices.get(key) or self.file_navigation.get(key)
        return index is not None and path in index.files

    def read(self, revision, path, start_line=1, end_line=None, *, symbol=False):
        index = self.navigation(revision)
        if isinstance(index, FileNavigation):
            return index.read(path, start_line, end_line)
        text = self.snapshots.text(index.snapshot, path)
        return self.sources.archive_read(revision, path, text, index.snapshot["fetched_at"], start_line, end_line,
                                         max_lines=400 if symbol else 160, max_chars=20000 if symbol else 12000)

    def execute(self, action, revision):
        index = self.navigation(revision)
        check_cancel(self.snapshots.cancel)
        documents = []
        fallback = isinstance(index, FileNavigation)
        if fallback and action.tool in {"read_symbol", "follow_symbol"}:
            raise DeepSourceError("symbol_navigation_unavailable", details={
                "hint": "Use search_code with directory=exact file path, then read_files at the returned lines."})
        if action.tool == "repo_map":
            result = index.map(action.query, action.offset)
        elif action.tool == "search_code":
            result = index.search(action.query, action.directory, action.offset)
        elif action.tool == "follow_symbol":
            result = index.related(action.symbol_id)
        elif action.tool == "read_symbol":
            symbol = index.symbol(action.symbol_id)
            lines = self.snapshots.text(index.snapshot, symbol["path"]).splitlines(keepends=True)
            start, end = symbol["start_line"], symbol["end_line"]
            size = len("".join(lines[start - 1:end]))
            complete = end - start + 1 <= 400 and size <= 20000
            if not complete:
                end, chars = start - 1, 0
                for line in lines[start - 1:min(start + 159, symbol["end_line"])]:
                    if chars + len(line) > 12000:
                        break
                    chars += len(line)
                    end += 1
                if end < start:
                    raise DeepSourceError("reading_char_limit")
            document = self.read(revision, symbol["path"], start, end, symbol=True)
            documents.append(document)
            result = {"symbol": symbol, "complete_symbol": complete,
                      "next_start_line": None if complete else end + 1,
                      "context": index.related(action.symbol_id)}
        else:
            raise DeepSourceError("unknown_code_tool")
        return {"tool": action.tool, "repo_id": revision["repo_id"], "commit": revision["commit"],
                "snapshot_reused": False if fallback else index.snapshot["reused"],
                "capabilities": self.capabilities.get(revision["repo_id"], {"mode": "source_index"}), "result": result}, documents
