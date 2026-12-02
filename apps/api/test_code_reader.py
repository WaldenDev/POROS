"""Offline security, navigation and evidence integration checks; no real API calls."""

import gzip
import io
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from poros_api.atlas_store import AtlasStore
from poros_api.code_index import CodeIndex, parse_file
from poros_api.code_reader import CodeReader
from poros_api.code_snapshots import CodeSnapshots, SnapshotLimits, download_archive
from poros_api.deep_agent import run_deep_dive
from poros_api.deep_contracts import DeepAction
from poros_api.deep_sources import DeepSourceError, DeepSources
from poros_api.document_files import blob_path
from poros_api.explorer_agent import AgentRequest
from test_deep_sources import COMMIT, FakeGitHub, REPO


PYTHON = '''from .store import persist

class Memory:
    def remember(self, observation):
        """Normalize observations before persistence."""
        entry = observation.strip()
        return persist(entry)
'''
TYPESCRIPT = '''import { persist } from "./store";
export class Memory {
  async remember(observation: string) {
    const entry = observation.trim();
    return persist(entry);
  }
}
export const recall = (key: string) => {
  return key.toLowerCase();
};
'''
FILES = {"src/memory.py": PYTHON, "src/memory.ts": TYPESCRIPT,
         "src/store.py": "def persist(entry):\n    return {'stored': entry}\n",
         "tests/test_memory.py": "def test_memory():\n    assert Memory().remember(' hi ')\n",
         "README.md": "# Memory\nStores normalized observations.\n"}
REVISION = {"repo_id": "42", "name": "owner/tool", "commit": COMMIT, "default_branch": "main"}


def archive(files, extra=()):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for path, body in files.items():
            raw = body.encode() if isinstance(body, str) else body
            info = tarfile.TarInfo("tool-commit/" + path)
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
        for info in extra:
            tar.addfile(info)
    return out.getvalue()


class CodeFixture(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = AtlasStore(Path(temporary.name) / "test.sqlite")
        self.download = Mock(return_value=archive(FILES))
        self.cancel = Event()
        self.snapshots = CodeSnapshots(self.store, download=self.download, cancel=self.cancel)
        self.github = FakeGitHub()
        self.sources = DeepSources(self.store, self.github)
        self.reader = CodeReader(self.sources, snapshots=self.snapshots)

    def index(self):
        return CodeIndex(self.snapshots, self.snapshots.ensure(REVISION)).build()

    def action(self, tool, **kwargs):
        return DeepAction(tool=tool, repo_id="42", **kwargs)


class SnapshotTests(CodeFixture):
    def test_pin_cache_reopen_and_no_evidence_from_indexing(self):
        first = self.snapshots.ensure(REVISION)
        self.assertFalse(first["reused"])
        reopened = CodeSnapshots(AtlasStore(self.store.path), download=self.download)
        second = reopened.ensure(REVISION)
        self.assertTrue(second["reused"])
        self.assertEqual(self.download.call_count, 1)
        self.assertEqual(reopened.text(second, "src/memory.py"), PYTHON)
        self.assertEqual(self.store.library.documents("42"), [])
        self.snapshots.ensure({**REVISION, "commit": "b" * 40})
        self.assertEqual(self.download.call_count, 2)

    def test_unsafe_paths_fail_without_extraction(self):
        for path in ("../escape.py", "/escape.py", "src/../../escape.py", "src\\escape.py"):
            with self.subTest(path=path):
                self.download.return_value = archive({path: "bad"})
                with self.assertRaisesRegex(DeepSourceError, "unsafe_archive_path"):
                    self.snapshots.ensure(REVISION)
        self.assertFalse((self.store.path.parent / "escape.py").exists())

    def test_filter_links_secrets_vendor_and_binary(self):
        link = tarfile.TarInfo("tool-commit/link.py")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        self.download.return_value = archive({**FILES, ".env": "SECRET", ".ssh/config.json": "SECRET",
            "src/key.py": "-----BEGIN PRIVATE KEY-----", "node_modules/a.py": "pass",
            "image.png": b"\xff", "binary.py": b"\x00", "build/out.ts": "x",
            "large.py": "a" * (256 * 1024 + 1)}, [link])
        snapshot = self.snapshots.ensure(REVISION)
        self.assertEqual({f["path"] for f in snapshot["files"]}, set(FILES))
        self.assertEqual(snapshot["skipped"]["links_or_special"], 1)
        self.assertEqual(snapshot["skipped"]["large_file"], 1)
        self.assertTrue(snapshot["skipped"]["sensitive_source_path"])

    def test_source_caps_report_partial_coverage(self):
        snapshots = CodeSnapshots(self.store, download=self.download, limits=SnapshotLimits(files=2))
        item = snapshots.ensure(REVISION)
        self.assertEqual(len(item["files"]), 2)
        self.assertEqual(item["coverage"], "limited")
        self.assertEqual(item["skipped"]["source_limit"], 3)

    def test_download_expansion_and_entry_caps_abort(self):
        for limits, code in ((SnapshotLimits(download_bytes=20), "archive_download_limit"),
                             (SnapshotLimits(expanded_bytes=100), "archive_expansion_limit"),
                             (SnapshotLimits(entries=1), "archive_entry_limit")):
            with self.subTest(code=code), self.assertRaisesRegex(DeepSourceError, code):
                CodeSnapshots(self.store, download=self.download, limits=limits).ensure(REVISION)

    def test_gzip_bomb_and_invalid_archive(self):
        self.download.return_value = gzip.compress(b"x" * 1000000)
        with self.assertRaises(DeepSourceError):
            CodeSnapshots(self.store, download=self.download, limits=SnapshotLimits(expanded_bytes=100)).ensure(REVISION)
        self.download.return_value = b"not gzip"
        with self.assertRaisesRegex(DeepSourceError, "invalid_source_archive"):
            self.snapshots.ensure(REVISION)

    def test_duplicate_paths_and_roots_rejected(self):
        duplicate = tarfile.TarInfo("tool-commit/README.md")
        other = tarfile.TarInfo("different-root/file.py")
        for info, code in ((duplicate, "duplicate_path"), (other, "multiple_roots")):
            with self.subTest(code=code):
                self.download.return_value = archive(FILES, [info])
                with self.assertRaisesRegex(DeepSourceError, code):
                    self.snapshots.ensure(REVISION)

    def test_cancel_before_network(self):
        self.cancel.set()
        with self.assertRaisesRegex(DeepSourceError, "cancelled"):
            self.snapshots.ensure(REVISION)
        self.download.assert_not_called()

    def test_corrupted_cache_is_not_silently_trusted(self):
        item = self.snapshots.ensure(REVISION)
        entry = next(e for e in item["files"] if e["path"] == "src/memory.py")
        blob_path(self.snapshots.root, entry["hash"]).write_bytes(b"changed")
        with self.assertRaisesRegex(DeepSourceError, "integrity"):
            self.snapshots.text(item, "src/memory.py")

    def test_missing_derived_cache_rebuilds_after_database_restore(self):
        item = self.snapshots.ensure(REVISION)
        blob_path(self.snapshots.root, item["files"][0]["hash"]).unlink()
        restored = self.snapshots.ensure(REVISION)
        self.assertFalse(restored["reused"])
        self.assertEqual(self.download.call_count, 2)

    def test_archive_failure_not_downloaded_repeatedly_in_same_run(self):
        self.download.side_effect = DeepSourceError("archive_download_limit")
        for _ in range(2):
            with self.assertRaisesRegex(DeepSourceError, "archive_download_limit"):
                self.reader.prepare(REVISION)
        self.assertEqual(self.download.call_count, 1)

    def test_download_has_fixed_origin_no_credentials_and_no_redirects(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.side_effect = [b"body", b""]
        opener = Mock()
        opener.open.return_value = response
        with patch("poros_api.code_snapshots.build_opener", return_value=opener):
            self.assertEqual(download_archive(REVISION, SnapshotLimits(), self.cancel), b"body")
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, f"https://codeload.github.com/owner/tool/tar.gz/{COMMIT}")
        self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(SnapshotLimits().seconds, 120)
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 120)

    def test_download_can_finish_after_old_90_second_limit(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.side_effect = [b"body", b""]
        opener = Mock()
        opener.open.return_value = response
        with patch("poros_api.code_snapshots.build_opener", return_value=opener), \
                patch("poros_api.code_snapshots.time.monotonic", side_effect=[0, 100, 110]):
            self.assertEqual(download_archive(REVISION, SnapshotLimits(), self.cancel), b"body")

    def test_download_still_checks_120_second_budget(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        opener = Mock()
        opener.open.return_value = response
        with patch("poros_api.code_snapshots.build_opener", return_value=opener), \
                patch("poros_api.code_snapshots.time.monotonic", side_effect=[0, 121]), \
                self.assertRaisesRegex(DeepSourceError, "archive_download_timeout"):
            download_archive(REVISION, SnapshotLimits(), self.cancel)
        response.read.assert_not_called()


class NavigationTests(CodeFixture):
    def test_python_decorator_and_multiline_symbol_boundaries(self):
        text = "@decorator\ndef remember(\n    observation,\n):\n    return observation.strip()\n"
        item = parse_file("memory.py", text)
        symbol = item["symbols"][0]
        self.assertEqual((symbol["start_line"], symbol["end_line"]), (1, 5))
        self.assertEqual(symbol["name"], "remember")
        self.assertFalse(item["parse_errors"])

    def test_typescript_classes_methods_arrows_and_unicode(self):
        item = parse_file("memory.ts", "// 中文\n" + TYPESCRIPT)
        self.assertEqual([s["qualified_name"] for s in item["symbols"]], ["Memory", "Memory.remember", "recall"])
        self.assertEqual(item["symbols"][1]["start_line"], 4)
        self.assertFalse(item["parse_errors"])

    def test_jsx_and_unsupported_language(self):
        self.assertTrue(parse_file("view.tsx", "export const View = () => <div/>;")["symbols"])
        self.assertTrue(parse_file("view.jsx", "function View() {return <div/>;}")["symbols"])
        self.assertEqual(parse_file("main.go", "func main() {}")["language"], "text")

    def test_search_finds_unread_files_and_enclosing_function(self):
        index = self.index()
        result = index.search("observation")
        matches = result["matches"]
        self.assertTrue(any(m["symbol"] and m["symbol"]["qualified_name"] == "Memory.remember" for m in matches))
        self.assertTrue(any(m["path"] == "src/memory.ts" for m in matches))
        self.assertEqual(index.search("not_a_real_keyword")["total"], 0)
        self.assertEqual(self.store.library.documents("42"), [])
        self.assertTrue(all(m["path"] == "src/memory.py" for m in index.search("observation", "src/memory.py")["matches"]))

    def test_map_pagination_and_query_priority(self):
        self.download.return_value = archive({f"a/{n}.py": f"def function_{n}():\n    pass\n" for n in range(30)})
        index = self.index()
        page = index.map("function_29")
        self.assertEqual(page["files"][0]["path"], "a/29.py")
        self.assertEqual(page["next_offset"], 24)
        self.assertEqual(len(index.map("function_29", 24)["files"]), 6)

    def test_related_returns_ambiguous_leads_and_tests(self):
        index = self.index()
        symbol = next(s for s in index.symbols() if s["path"] == "src/memory.py" and s["name"] == "remember")
        result = index.related(symbol["id"])
        self.assertEqual(result["basis"], "syntax_and_name_matching")
        self.assertTrue(any(s["name"] == "persist" for s in result["possible_definitions"]))
        self.assertTrue(any(c["is_test"] for c in result["possible_callers"]))
        self.assertTrue(result["imports"])

    def test_read_symbol_archives_original_with_fixed_citation(self):
        result, _ = self.reader.execute(self.action("search_code", query="observation"), REVISION)
        hit = next(h for h in result["result"]["matches"] if h["symbol"] and h["path"] == "src/memory.py")
        result, documents = self.reader.execute(self.action("read_symbol", symbol_id=hit["symbol"]["id"]), REVISION)
        self.assertTrue(result["result"]["complete_symbol"])
        doc = documents[0]
        self.assertIn("return persist(entry)", doc["text"])
        archived = self.store.library.read_document(doc["document_version_id"])
        self.assertEqual(archived["text"], PYTHON)
        self.assertIn(COMMIT, doc["url"])
        self.assertFalse(any("/contents/" in p for p, _ in self.github.calls))

    def test_large_symbol_returns_explicit_continuation(self):
        self.download.return_value = archive({"src/big.py": "def big():\n" + "    print('value')\n" * 500})
        index = self.reader.prepare(REVISION)
        result, docs = self.reader.execute(self.action("read_symbol", symbol_id=index.symbols()[0]["id"]), REVISION)
        self.assertFalse(result["result"]["complete_symbol"])
        self.assertEqual(result["result"]["next_start_line"], 161)
        self.assertEqual(docs[0]["end_line"], 160)

    def test_medium_symbol_is_complete_beyond_old_160_lines(self):
        self.download.return_value = archive({"src/big.py": "def big():\n" + "    print('value')\n" * 200})
        symbol = self.reader.prepare(REVISION).symbols()[0]
        result, docs = self.reader.execute(self.action("read_symbol", symbol_id=symbol["id"]), REVISION)
        self.assertTrue(result["result"]["complete_symbol"])
        self.assertEqual(docs[0]["end_line"], 201)

    def test_unknown_symbol_and_file_do_not_read_arbitrary_paths(self):
        with self.assertRaisesRegex(DeepSourceError, "symbol_not_in_current_snapshot"):
            self.reader.execute(self.action("read_symbol", symbol_id="bad"), REVISION)
        with self.assertRaises(DeepSourceError):
            self.reader.read(REVISION, "../../.env")

    def test_parse_errors_explicit_and_source_still_searchable(self):
        self.download.return_value = archive({"broken.py": "def memory(\n", "main.go": "func memory() {}"})
        index = self.index()
        self.assertEqual(index.coverage()["syntax_errors"], 1)
        self.assertEqual(index.coverage()["syntax_files"], 1)
        self.assertEqual(index.search("memory")["total"], 2)

    def test_reopen_reuses_both_snapshot_and_syntax_cache(self):
        first = self.index().map()
        with patch("poros_api.code_index.parse_file", side_effect=AssertionError("Index should be reused")):
            second = self.index().map()
        self.assertEqual(first, second)
        self.assertEqual(self.download.call_count, 1)


class AgentNavigationTests(CodeFixture):
    def test_repeated_search_reuses_pinned_result_without_rerunning_reader(self):
        from test_deep_agent import ScriptedCompletion, verdict

        search = {"tool": "search_code", "repo_id": "42", "query": "observation"}
        model = ScriptedCompletion([search, search,
            {"tool": "finish", "summary": "Only navigation inspected, not source evidence.",
             "pairs": [verdict("42", "43")]}])
        payload = AgentRequest(action="deep_dive", repositories=["owner/tool", "owner/other"],
                               messages=[{"role": "user", "content": "Read implementations"}])
        final = {}
        with patch.object(self.reader, "execute", wraps=self.reader.execute) as execute:
            run_deep_dive(payload, lambda **v: final.update(v), self.cancel,
                {"graph": {"repos": [REPO, {"id": "43", "name": "owner/other"}], "edges": []}},
                store=self.store, sources=self.sources, reader=self.reader, complete=model)
        self.assertEqual(execute.call_count, 1)
        history = final["checkpoint"]["deep"]["history"]
        self.assertFalse(history[0]["navigation_reused"])
        self.assertTrue(history[1]["navigation_reused"])
        self.assertEqual(history[0]["reference"], history[1]["reference"])
        self.assertEqual(history[1]["recovery"]["code"], "inspect_located_targets")
        self.assertEqual(model.attempts, 3)

    def test_resume_search_then_read_file_keeps_snapshot_without_directory_walk(self):
        from test_deep_agent import ScriptedCompletion, verdict

        previous = {"graph": {"repos": [REPO, {"id": "43", "name": "owner/other"}], "edges": []}}
        payload = AgentRequest(action="deep_dive", repositories=["owner/tool", "owner/other"],
                               messages=[{"role": "user", "content": "Read observation normalization"}])
        saved = {}
        def publish(**values):
            saved.update(values)
            if values["checkpoint"]["deep"].get("code_repositories"):
                self.cancel.set()
        model = ScriptedCompletion([{"tool": "search_code", "repo_id": "42", "query": "observation"}])
        run_deep_dive(payload, publish, self.cancel, previous, store=self.store,
                      sources=self.sources, reader=self.reader, complete=model)
        self.assertEqual(saved["status"], "paused")
        self.cancel.clear()
        reopened = CodeReader(self.sources, snapshots=self.snapshots)
        model = ScriptedCompletion([{"tool": "read_files", "repo_id": "42", "files": [{"path": "src/memory.py"}]},
            {"tool": "finish", "summary": "Examined one implementation only.", "pairs": [verdict("42", "43")]}])
        resumed = {}
        run_deep_dive(payload, lambda **v: resumed.update(v), self.cancel, saved, store=self.store,
                      sources=self.sources, reader=reopened, complete=model)
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(resumed["checkpoint"]["deep"]["documents"][0]["text"], PYTHON)
        self.assertEqual(self.download.call_count, 1)
        self.assertFalse(any("/git/trees/" in p for p, _ in self.github.calls))

    def test_failed_archive_falls_back_to_existing_file_tools(self):
        from test_deep_agent import ScriptedCompletion, verdict

        self.download.side_effect = DeepSourceError("archive_download_limit")
        model = ScriptedCompletion([{"tool": "repo_map", "repo_id": "42"},
            {"tool": "list_files", "repo_id": "42"},
            {"tool": "read_files", "repo_id": "42", "files": [{"path": "README.md"}]},
            {"tool": "finish", "summary": "The source archive was too large; only README was read.",
             "pairs": [verdict("42", "43")]}])
        payload = AgentRequest(action="deep_dive", repositories=["owner/tool", "owner/other"],
                               messages=[{"role": "user", "content": "Read implementations"}])
        final = {}
        run_deep_dive(payload, lambda **v: final.update(v), self.cancel,
                      {"graph": {"repos": [REPO, {"id": "43", "name": "owner/other"}], "edges": []}},
                      store=self.store, sources=self.sources, reader=self.reader, complete=model)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(len(final["checkpoint"]["deep"]["documents"]), 1)
        self.assertIn("archive_download_limit", str(final["checkpoint"]["deep"]["history"]))

    def test_agent_search_read_record_and_finish_without_directory_walk(self):
        from test_deep_agent import ScriptedCompletion, verdict

        events = []
        def read(prompt):
            matches = prompt["code_navigation"][-1]["result"]["matches"]
            hit = next(h for h in matches if h["path"] == "src/memory.py" and h["symbol"])
            return {"tool": "read_symbol", "repo_id": "42", "symbol_id": hit["symbol"]["id"]}
        def record(prompt):
            doc = prompt["recent_reading_windows"][-1]
            return {"tool": "record_facts", "facts": [{"repo_id": "42", "kind": "mechanism",
                "claim": "Observations are stripped before persistence.",
                "citation": {"document_id": doc["id"], "excerpt": "entry = observation.strip()"}}]}
        model = ScriptedCompletion([{"tool": "search_code", "repo_id": "42", "query": "observation"}, read, record,
            {"tool": "finish", "summary": "Read a concrete normalization path; the other implementation remains unverified.",
             "pairs": [verdict("42", "43")]}])
        payload = AgentRequest(action="deep_dive", repositories=["owner/tool", "owner/other"],
                               messages=[{"role": "user", "content": "Compare observation storage"}])
        with patch("poros_api.deep_agent.llm_provider", return_value="test"), patch("poros_api.deep_agent.llm_model", return_value="test"):
            run_deep_dive(payload, lambda **kwargs: events.append(kwargs), self.cancel,
                {"graph": {"repos": [REPO, {"id": "43", "name": "owner/other"}], "edges": []}},
                store=self.store, sources=self.sources, reader=self.reader, complete=model)
        final = events[-1]
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["budget"]["used"], 4)
        self.assertEqual(len(final["checkpoint"]["deep"]["items"]["42"]["facts"]), 1)
        self.assertFalse(any("/git/trees/" in p for p, _ in self.github.calls))
        self.assertEqual(self.download.call_count, 1)


class FileFallbackTests(CodeFixture):
    def setUp(self):
        super().setUp()
        self.download.side_effect = DeepSourceError("archive_download_failed")
        self.path = "src/main/java/example/tools/Decompiler.java"
        self.github.files[self.path] = ("// line\n" * 800 + "int limit = 50;\n" + "// line\n" * 40).encode()

    def test_map_search_read_directly_without_directory_walk(self):
        result, _ = self.reader.execute(self.action("repo_map", query="Decompiler"), REVISION)
        self.assertEqual(result["result"]["files"][0]["path"], self.path)
        self.assertEqual(result["capabilities"]["archive_error"], "archive_download_failed")
        result, _ = self.reader.execute(self.action("search_code", query="limit", directory=self.path), REVISION)
        self.assertEqual(result["result"]["matches"][0]["line"], 801)
        self.assertEqual(result["result"]["search_scope"], "single_file")
        self.assertEqual(self.store.library.documents("42"), [])
        self.assertTrue(self.reader.available(REVISION, self.path))
        doc = self.reader.read(REVISION, self.path, 795, 810)
        self.assertIn("int limit = 50", doc["text"])
        self.assertEqual(self.store.library.read_document(doc["document_version_id"])["text"], self.github.files[self.path].decode())
        self.assertEqual(self.download.call_count, 1)
        self.assertEqual(len([p for p, _ in self.github.calls if "/git/trees/" in p]), 1)
        self.assertEqual(len([p for p, _ in self.github.calls if "/contents/" in p]), 1)

    def test_path_only_search_does_not_claim_no_content(self):
        result, _ = self.reader.execute(self.action("search_code", query="limit"), REVISION)
        self.assertEqual(result["result"]["search_scope"], "paths_only")
        self.assertNotIn("matches", result["result"])
        self.assertNotIn("total", result["result"])
        self.assertIn("NOT searched", result["result"]["hint"])

    def test_failure_memory_survives_resume_but_not_new_investigation(self):
        memory = {}
        self.reader.bind(memory)
        self.reader.execute(self.action("repo_map"), REVISION)
        reopened = CodeReader(self.sources, snapshots=self.snapshots)
        reopened.bind(memory)
        reopened.execute(self.action("search_code", query="limit", directory=self.path), REVISION)
        self.assertEqual(self.download.call_count, 1)
        fresh = CodeReader(self.sources, snapshots=self.snapshots)
        fresh.execute(self.action("repo_map"), REVISION)
        self.assertEqual(self.download.call_count, 2)

    def test_index_failure_remembered_without_blocking_manual_reads(self):
        self.github.tree_changes["recursive"] = {"truncated": "bad"}
        for tool in ("repo_map", "search_code"):
            with self.assertRaisesRegex(DeepSourceError, "invalid_tree_response"):
                self.reader.execute(self.action(tool, query="limit"), REVISION)
        self.assertEqual(len([p for p, params in self.github.calls if params == {"recursive": "1"}]), 1)
        self.assertIn("README.md", str(self.sources.directory(REVISION)))
        self.assertIn("documented", self.sources.read(REVISION, "README.md")["text"])

    def test_security_and_cancellation_errors_do_not_trigger_fallback(self):
        for error in ("unsafe_archive_path", "code_reading_cancelled"):
            reader = CodeReader(self.sources, snapshots=self.snapshots)
            self.download.side_effect = DeepSourceError(error)
            with self.assertRaisesRegex(DeepSourceError, error):
                reader.execute(self.action("repo_map"), REVISION)
            self.assertEqual(reader.capabilities, {})
        self.assertFalse(any("/git/trees/" in p for p, _ in self.github.calls))

    def test_filtered_paths_modes_truncation_and_exact_file_integrity(self):
        self.github.files.update({".env": b"secret", "vendor/x.py": b"pass", "linked/file.py": b"pass",
                                  "key.py": b"secret", "image.png": b"binary"})
        self.github.modes.update({"linked": "120000", "key.py": "120000"})
        self.github.tree_changes["recursive"] = {"truncated": True}
        result, _ = self.reader.execute(self.action("repo_map"), REVISION)
        paths = {f["path"] for f in result["result"]["files"]}
        self.assertFalse(paths & {".env", "vendor/x.py", "linked/file.py", "key.py", "image.png"})
        self.assertEqual(result["result"]["coverage"]["path_index"], "limited")
        self.github.file_changes[self.path] = {"sha": "f" * 40}
        with self.assertRaisesRegex(DeepSourceError, "source_metadata_mismatch"):
            self.reader.execute(self.action("search_code", query="limit", directory=self.path), REVISION)

    def test_search_pagination_and_symbol_unavailable_are_explicit(self):
        self.github.files[self.path] = b"int limit = 50;\n" * 25
        first, _ = self.reader.execute(self.action("search_code", query="limit", directory=self.path), REVISION)
        second, _ = self.reader.execute(self.action("search_code", query="limit", directory=self.path, offset=20), REVISION)
        self.assertEqual(first["result"]["next_offset"], 20)
        self.assertEqual(len(second["result"]["matches"]), 5)
        with self.assertRaisesRegex(DeepSourceError, "symbol_navigation_unavailable"):
            self.reader.execute(self.action("read_symbol", symbol_id="invented"), REVISION)
        self.assertEqual(self.download.call_count, 1)

    def test_agent_resumes_fallback_map_then_direct_read(self):
        from test_deep_agent import ScriptedCompletion, verdict

        payload = AgentRequest(action="deep_dive", repositories=["owner/tool", "owner/other"],
                               messages=[{"role": "user", "content": "Compare tool boundaries"}])
        saved = {}
        def publish(**values):
            saved.update(values)
            if values["checkpoint"]["deep"].get("code_repositories"):
                self.cancel.set()
        run_deep_dive(payload, publish, self.cancel,
            {"graph": {"repos": [REPO, {"id": "43", "name": "owner/other"}], "edges": []}},
            store=self.store, sources=self.sources, reader=self.reader,
            complete=ScriptedCompletion([{"tool": "repo_map", "repo_id": "42", "query": "Decompiler"}]))
        self.cancel.clear()
        def read(prompt):
            self.assertEqual(prompt["code_capabilities"]["42"]["mode"], "files_fallback")
            return {"tool": "read_files", "repo_id": "42", "files": [{"path": self.path, "start_line": 795, "end_line": 810}]}
        final = {}
        run_deep_dive(payload, lambda **v: final.update(v), self.cancel, saved, store=self.store,
            sources=self.sources, reader=CodeReader(self.sources, snapshots=self.snapshots),
            complete=ScriptedCompletion([read, {"tool": "finish", "summary": "Read the first boundary; comparison remains unverified.",
                                               "pairs": [verdict("42", "43")]}]))
        self.assertEqual(final["status"], "completed")
        self.assertIn("int limit = 50", final["checkpoint"]["deep"]["documents"][0]["text"])
        self.assertEqual(self.download.call_count, 1)


if __name__ == "__main__":
    unittest.main()
