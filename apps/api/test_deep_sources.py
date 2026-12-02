import base64
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import unquote

from poros_api.atlas_contracts import UnderstandingDraft
from poros_api.atlas_sources import digest, now
from poros_api.atlas_store import AtlasStore
from poros_api.atlas_validation import ground_understanding
from poros_api.deep_sources import DeepSourceError, DeepSources, MAX_ENTRIES, MAX_FILE_BYTES
from poros_api.document_files import blob_path


COMMIT = "a" * 40
OTHER_COMMIT = "b" * 40
REPO = {"id": "42", "name": "owner/tool"}


def blob_sha(raw):
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


class FakeGitHub:
    def __init__(self):
        self.calls = []
        self.metadata = {"id": 42, "full_name": "owner/tool", "default_branch": "main", "private": False}
        self.commit = COMMIT
        self.files = {"README.md": b"# Project\nA documented project.\n", "src/main.py": b"def run():\n    return 42\n"}
        self.modes = {}
        self.tree_changes = {}
        self.file_changes = {}
        self.error = False

    def tree_sha(self, path):
        return hashlib.sha1(("tree:" + path).encode()).hexdigest()

    def __call__(self, path, params=None):
        self.calls.append((path, params))
        if self.error:
            raise RuntimeError("secret-token-upstream-body")
        prefix = "/repos/owner/tool"
        if not path.startswith(prefix):
            raise AssertionError("Unexpected repository endpoint")
        suffix = path[len(prefix):]
        if not suffix:
            return deepcopy(self.metadata)
        if suffix.startswith("/commits/"):
            return {"sha": self.commit}
        if suffix.startswith("/git/trees/"):
            self.last_tree = suffix.rsplit("/", 1)[1]
            directories = {""}
            for file in self.files:
                parts = file.split("/")[:-1]
                directories.update("/".join(parts[:n]) for n in range(1, len(parts) + 1))
            directory = "" if self.last_tree in {COMMIT, OTHER_COMMIT} else next(
                d for d in directories if self.tree_sha(d) == self.last_tree)
            head = directory + "/" if directory else ""
            children = {}
            if params == {"recursive": "1"}:
                entries = [{"path": d, "type": "tree", "mode": self.modes.get(d, "040000"), "sha": self.tree_sha(d)}
                           for d in sorted(directories) if d]
                entries.extend({"path": file, "type": "blob", "mode": self.modes.get(file, "100644"),
                                "size": len(raw), "sha": blob_sha(raw)} for file, raw in self.files.items())
                result = {"sha": self.tree_sha(""), "tree": entries, "truncated": False}
                result.update(deepcopy(self.tree_changes.get("recursive", {})))
                return result
            for file, raw in self.files.items():
                if not file.startswith(head):
                    continue
                child = file[len(head):].split("/", 1)[0]
                full = head + child
                if full == file:
                    children[child] = {"path": child, "type": "blob", "mode": self.modes.get(file, "100644"),
                                       "size": len(raw), "sha": blob_sha(raw)}
                else:
                    children[child] = {"path": child, "type": "tree", "mode": self.modes.get(full, "040000"),
                                       "sha": self.tree_sha(full)}
            result = {"sha": self.tree_sha(directory), "tree": list(children.values()), "truncated": False}
            result.update(deepcopy(self.tree_changes.get(directory, {})))
            return result
        if suffix.startswith("/contents/"):
            if params is None or params.get("ref") not in {COMMIT, OTHER_COMMIT}:
                raise AssertionError("Unpinned contents request")
            file = unquote(suffix[len("/contents/"):])
            raw = self.files[file]
            result = {"type": "file", "path": file, "size": len(raw), "sha": blob_sha(raw),
                      "encoding": "base64", "content": base64.b64encode(raw).decode()}
            result.update(deepcopy(self.file_changes.get(file, {})))
            return result
        raise AssertionError("Unexpected endpoint")


class DeepSourcesTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = AtlasStore(Path(temporary.name) / "test.sqlite")
        self.github = FakeGitHub()
        self.sources = DeepSources(self.store, self.github)

    def pin(self):
        return self.sources.pin(REPO)

    def baseline(self, commit=COMMIT, repo_id="42", name="owner/tool"):
        doc = {"id": "baseline-readme", "kind": "readme", "path": "README.md", "commit": commit,
               "url": f"https://github.com/{name}/blob/{commit}/README.md", "start_line": 1,
               "text": self.github.files["README.md"].decode()}
        snapshot = {"repo_id": repo_id, "name": name, "documents": [doc], "full_documents": [doc],
                    "hash": digest(doc), "fetched_at": now()}
        self.store.snapshot(snapshot)
        draft = UnderstandingDraft.model_validate({"repo_id": repo_id, "role": "application", "facts": [{
            "kind": "purpose", "claim": "A project", "citation": {"document_id": doc["id"], "excerpt": "A documented project."}}], "unknowns": []})
        item = ground_understanding(draft, snapshot)[0]
        return self.store.library.save_dossier(item, kind="baseline", focus="", model="fake", prompt_version="test")

    def test_public_pin_and_branch_encoding(self):
        self.github.metadata["default_branch"] = "release/v1#test"
        revision = self.pin()
        self.assertEqual(revision, {"repo_id": "42", "name": "owner/tool", "commit": COMMIT,
                                    "default_branch": "release/v1#test"})
        self.assertEqual(self.github.calls[1][0], "/repos/owner/tool/commits/release%2Fv1%23test")
        self.github.commit = OTHER_COMMIT
        self.assertEqual(self.pin(), revision)
        self.assertEqual(self.sources.requests, 2)
        self.assertTrue(self.sources.last_reused)

    def test_baseline_pins_original_commit_without_head_lookup(self):
        dossier = self.baseline()
        self.github.commit = OTHER_COMMIT
        revision = self.sources.pin({**REPO, "baseline_dossier_id": dossier})
        self.assertEqual(revision["commit"], COMMIT)
        self.assertEqual(self.github.calls, [("/repos/owner/tool", None)])

    def test_legacy_baseline_commit_falls_back_to_fixed_head(self):
        dossier = self.baseline(commit="main")
        self.assertEqual(self.sources.pin({**REPO, "baseline_dossier_id": dossier})["commit"], COMMIT)
        self.assertEqual(self.sources.requests, 2)

    def test_baseline_and_repository_identity_rejected(self):
        dossier = self.baseline(repo_id="43")
        with self.assertRaisesRegex(DeepSourceError, "baseline_identity"):
            self.sources.pin({**REPO, "baseline_dossier_id": dossier})
        for updates in ({"id": 43}, {"full_name": "other/tool"}):
            with self.subTest(updates=updates):
                github = FakeGitHub()
                github.metadata.update(updates)
                with self.assertRaisesRegex(DeepSourceError, "identity_changed"):
                    DeepSources(self.store, github).pin(REPO)

    def test_private_and_unknown_visibility_rejected(self):
        for updates in ({"private": True}, {"private": None}, {"visibility": "internal"}):
            with self.subTest(updates=updates):
                github = FakeGitHub()
                github.metadata.update(updates)
                sources = DeepSources(self.store, github)
                with self.assertRaisesRegex(DeepSourceError, "public_repository"):
                    sources.pin(REPO)
                self.assertEqual(sources.requests, 1)
        with self.assertRaisesRegex(DeepSourceError, "public_repository"):
            self.sources.pin({**REPO, "private": True})
        self.assertEqual(self.sources.requests, 0)

    def test_name_id_and_revision_validation(self):
        for name in ("../tool", "owner/..", "https://github.com/owner/tool", "owner/tool?ref=x", "owner/a/b", "owner%2ftool"):
            with self.subTest(name=name), self.assertRaises(DeepSourceError):
                self.sources.pin({**REPO, "name": name})
        for repo_id in (None, True, "../42", 0):
            with self.subTest(repo_id=repo_id), self.assertRaises(DeepSourceError):
                self.sources.pin({**REPO, "id": repo_id})
        with self.assertRaises(DeepSourceError):
            self.sources.directory({"repo_id": "42", "name": "owner/tool", "commit": "main", "default_branch": "main"})
        self.assertFalse(self.github.calls)

    def test_directory_is_bounded_nonrecursive_and_cached(self):
        revision = self.pin()
        listing = self.sources.directory(revision)
        self.assertEqual({e["path"] for e in listing["entries"]}, {"README.md", "src"})
        self.assertFalse(listing["truncated"])
        self.assertNotIn("src/main.py", str(listing))
        self.assertEqual(self.sources.requests, 3)
        self.assertEqual(self.sources.directory(revision), listing)
        self.assertTrue(self.sources.last_reused)
        self.assertEqual(self.sources.requests, 3)
        self.assertEqual(self.sources.directory(revision, "src")["entries"], [
            {"path": "src/main.py", "type": "file", "size": len(self.github.files["src/main.py"])}])
        self.assertTrue(all(params is None for path, params in self.github.calls if "/git/trees/" in path))

    def test_tree_cap_and_upstream_truncation(self):
        self.github.files = {f"file{i}.py": b"pass\n" for i in range(MAX_ENTRIES + 1)}
        result = self.sources.directory(self.pin())
        self.assertEqual(len(result["entries"]), MAX_ENTRIES)
        self.assertTrue(result["truncated"])
        self.github.tree_changes[""] = {"truncated": True}
        revision = {**self.pin(), "commit": OTHER_COMMIT}
        self.assertTrue(self.sources.directory(revision)["truncated"])

    def test_path_traversal_and_sensitive_files_before_requests(self):
        revision = {"repo_id": "42", "name": "owner/tool", "commit": COMMIT, "default_branch": "main"}
        for path in ("../main.py", "/main.py", "src/../main.py", "src//main.py", "src/./main.py",
                     "src\\main.py", "src/%2e%2e/main.py", "src/%252e%252e/main.py", "main.py?ref=x",
                     "main.py#x", "src/\x00.py", "src/\n.py", "src/ main.py", ".env", ".env.example",
                     ".aws/config.json", ".ssh/config", "id_rsa", "id_ed25519.pub", "private-key.json",
                     "credentials.json", "secrets.yaml", "key.pem", "key.pfx", ".npmrc", "asset.png"):
            with self.subTest(path=path), self.assertRaises(DeepSourceError):
                self.sources.read(revision, path)
        self.assertFalse(self.github.calls)

    def test_upstream_directory_prefix_escape_and_duplicates_rejected(self):
        for path in ("../evil.py", "src/evil.py", "src2/evil.py", "/evil.py", "..", "%2e%2e.py"):
            with self.subTest(path=path):
                github = FakeGitHub()
                github.tree_changes["src"] = {"tree": [{"path": path, "type": "blob", "mode": "100644", "size": 0, "sha": "c" * 40}]}
                sources = DeepSources(self.store, github)
                with self.assertRaises(DeepSourceError):
                    sources.directory(sources.pin(REPO), "src")
        self.github.tree_changes[""] = {"tree": [{"path": "x.py", "type": "blob", "mode": "100644", "size": 0, "sha": "c" * 40}] * 2}
        # The previous root cache is valid; use another commit to inspect this response.
        with self.assertRaisesRegex(DeepSourceError, "child_path"):
            self.sources.directory({**self.pin(), "commit": OTHER_COMMIT})

    def test_symlink_submodule_and_unsafe_listing_entries_are_not_exposed(self):
        self.github.files.update({"link.py": b"src/main.py", "module.py": b"submodule", ".env": b"secret",
                                  "asset.png": b"binary"})
        self.github.modes.update({"link.py": "120000", "module.py": "160000"})
        revision = self.pin()
        self.assertEqual({e["path"] for e in self.sources.directory(revision)["entries"]}, {"README.md", "src"})
        for path in ("link.py", "module.py"):
            with self.assertRaisesRegex(DeepSourceError, "unsafe"):
                self.sources.read(revision, path)
        self.assertFalse(any("/contents/" in p for p, _ in self.github.calls))

    def test_symlink_parent_is_not_walked(self):
        self.github.modes["src"] = "120000"
        with self.assertRaisesRegex(DeepSourceError, "unsafe"):
            self.sources.read(self.pin(), "src/main.py")
        self.assertEqual(len([p for p, _ in self.github.calls if "/git/trees/" in p]), 1)

    def test_read_archives_full_text_and_returns_full_version_and_mapping(self):
        self.github.files["src/main.py"] = "".join(f"line {i}\n" for i in range(1, 301)).encode()
        revision = self.pin()
        window = self.sources.read(revision, "src/main.py", 170, 180)
        self.assertEqual(window["text"], "".join(f"line {i}\n" for i in range(170, 181)))
        self.assertEqual(window["kind"], "code")
        self.assertEqual(window["start_line"], 170)
        self.assertIn("fetched_at", window)
        self.assertIn(f"/blob/{COMMIT}/src/main.py", window["url"])
        archived = self.store.library.read_document(window["document_version_id"])
        self.assertEqual(archived["text"].encode(), self.github.files["src/main.py"])
        self.assertEqual(archived["completeness"], "complete")
        with self.store.connect() as conn:
            source = dict(conn.execute("SELECT * FROM reading_sources WHERE snapshot_hash=? AND source_id=?",
                                       (window["snapshot_hash"], window["id"])).fetchone())
            snapshot = json.loads(conn.execute("SELECT payload FROM atlas_sources WHERE hash=?", (window["snapshot_hash"],)).fetchone()[0])
            checkpoints = [r[0] for r in conn.execute("SELECT payload FROM atlas_checkpoints")]
        self.assertEqual(source["document_version_id"], window["document_version_id"])
        self.assertEqual((source["start_line"], source["end_line"]), (1, 300))
        self.assertEqual(snapshot["documents"][0]["text"], window["text"])
        self.assertNotIn("full_documents", snapshot)
        self.assertNotIn("line 170", "".join(checkpoints))
        self.assertNotIn('"content"', "".join(checkpoints))

    def test_citation_grounding_and_focused_dossier_for_later_window(self):
        self.github.files["src/main.py"] = b"def run():\n    return 42  # documented result\n"
        revision = self.pin()
        first = self.sources.read(revision, "src/main.py", 1, 1)
        second = self.sources.read(revision, "src/main.py", 2, 2)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(first["snapshot_hash"], second["snapshot_hash"])
        self.assertEqual(first["document_version_id"], second["document_version_id"])
        draft = UnderstandingDraft.model_validate({"repo_id": "42", "role": "application", "facts": [{
            "kind": "purpose", "claim": "Returns 42", "citation": {"document_id": second["id"], "excerpt": "return 42  # documented result"}}], "unknowns": []})
        snapshot = {"repo_id": "42", "name": "owner/tool", "documents": [second],
                    "hash": second["snapshot_hash"], "fetched_at": second["fetched_at"]}
        item, rejected = ground_understanding(draft, snapshot)
        self.assertEqual(rejected, 0)
        key = self.store.library.save_dossier(item, kind="focused", focus="return value", model="fake", prompt_version="test")
        citation = self.store.library.dossier(key)["understanding"]["facts"][0]["citation"]
        self.assertEqual(citation["document_version_id"], second["document_version_id"])
        self.assertEqual(citation["start_line"], 2)

    def test_persistent_reuse_no_file_fetch_and_no_checkpoint_body(self):
        revision = self.pin()
        first = self.sources.read(revision, "README.md")
        requests = self.sources.requests
        self.sources.read(revision, "README.md")
        self.assertEqual(self.sources.requests, requests)
        self.assertTrue(self.sources.last_reused)
        reopened = DeepSources(AtlasStore(self.store.path), self.github)
        second = reopened.read(revision, "README.md")
        self.assertEqual(second["document_version_id"], first["document_version_id"])
        self.assertEqual(second["fetched_at"], first["fetched_at"])
        self.assertEqual(reopened.requests, 1)  # Revalidate public identity, then reuse local material.
        self.assertGreaterEqual(reopened.cache_hits, 2)
        self.assertEqual(len([p for p, _ in self.github.calls if "/contents/" in p]), 1)
        self.assertEqual(len(self.store.library.documents("42")), 1)

    def test_existing_baseline_archive_is_reused(self):
        dossier = self.baseline()
        revision = self.sources.pin({**REPO, "baseline_dossier_id": dossier})
        window = self.sources.read(revision, "README.md")
        self.assertEqual(window["kind"], "readme")
        self.assertFalse(any("/contents/" in p for p, _ in self.github.calls))
        self.assertEqual(len(self.store.library.documents("42")), 1)

    def test_corrupt_local_archive_fails_without_refetch(self):
        revision = self.pin()
        window = self.sources.read(revision, "README.md")
        document = self.store.library.read_document(window["document_version_id"])
        blob_path(self.store.library.root, document["content_hash"]).write_bytes(b"corrupt")
        requests = self.sources.requests
        with self.assertRaisesRegex(ValueError, "integrity"):
            self.sources.read(revision, "README.md")
        self.assertEqual(self.sources.requests, requests)

    def test_multibyte_utf8_crlf_and_base64_newlines_preserved(self):
        raw = "# Project\r\nUnicode: \\u4e2d\\u6587\r\n".replace("\\u4e2d\\u6587", chr(0x4e2d) + chr(0x6587)).encode()
        self.github.files["README.md"] = raw
        encoded = base64.b64encode(raw).decode()
        self.github.file_changes["README.md"] = {"content": "\n".join(encoded[i:i + 16] for i in range(0, len(encoded), 16))}
        window = self.sources.read(self.pin(), "README.md", 2, 2)
        self.assertEqual(window["text"], raw.decode().splitlines(keepends=True)[1])
        self.assertEqual(self.store.library.read_document(window["document_version_id"])["text"].encode(), raw)

    def test_invalid_commit_and_zero_request_budget(self):
        self.github.commit = "main"
        with self.assertRaisesRegex(DeepSourceError, "invalid_commit"):
            self.pin()
        sources = DeepSources(self.store, self.github, request_limit=0)
        with self.assertRaisesRegex(DeepSourceError, "github_request_limit"):
            sources.pin(REPO)
        self.assertEqual(sources.requests, 0)
        self.assertEqual(DeepSources(self.store, self.github).request_limit, 80)

    def test_cache_keys_and_document_ids_include_commit_and_path(self):
        revision = self.pin()
        first = self.sources.read(revision, "README.md")
        second = self.sources.read({**revision, "commit": OTHER_COMMIT}, "README.md")
        third = self.sources.read(revision, "src/main.py")
        self.assertEqual(len({first["id"], second["id"], third["id"]}), 3)
        self.assertNotEqual(first["document_version_id"], second["document_version_id"])
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM atlas_checkpoints").fetchone()[0], 3)
        self.assertEqual(len([p for p, _ in self.github.calls if "/contents/" in p]), 3)

    def test_ranges_remain_bounded_and_eof_clipping_is_explicit(self):
        self.github.files["README.md"] = b"line\n" * 200
        revision = self.pin()
        for start, end in ((0, None), (-1, None), (True, 1), (1, True), (2, 1), (1, 2.0)):
            with self.subTest(start=start, end=end), self.assertRaisesRegex(DeepSourceError, "reading_range"):
                self.sources.read(revision, "README.md", start, end)
        window = self.sources.read(revision, "README.md")
        self.assertEqual(len(window["text"].splitlines()), 160)
        self.assertEqual(window["total_lines"], 200)
        oversized = self.sources.read(revision, "README.md", 1, 161)
        self.assertEqual((oversized["end_line"], oversized["next_start_line"]), (160, 161))
        self.assertEqual(oversized["requested_end_line"], 161)
        self.assertTrue(oversized["end_clipped_to_limit"])
        self.assertFalse(oversized["end_clipped_to_eof"])
        tail = self.sources.read(revision, "README.md", 199, 201)
        self.assertEqual(tail["text"], "line\n" * 2)
        self.assertEqual((tail["start_line"], tail["end_line"], tail["total_lines"]), (199, 200, 200))
        self.assertEqual(tail["requested_end_line"], 201)
        self.assertTrue(tail["end_clipped_to_eof"])
        self.assertIsNone(tail["next_start_line"])
        self.assertFalse(tail["end_clipped_to_limit"])
        with self.assertRaisesRegex(DeepSourceError, "outside_file") as raised:
            self.sources.read(revision, "README.md", 201)
        self.assertEqual(raised.exception.details, {"total_lines": 200, "requested_start_line": 201})

    def test_character_bounded_windows_and_single_longline_failure_leave_full_archive(self):
        for raw in (b"x" * 12001, (b"x" * 80 + b"\n") * 160):
            with self.subTest(size=len(raw)):
                github = FakeGitHub()
                github.files["README.md"] = raw
                sources = DeepSources(self.store, github)
                # Separate pinned revision to prevent fixture collisions with immutable cached trees.
                revision = sources.pin(REPO)
                if raw.endswith(b"\n"):
                    revision["commit"] = OTHER_COMMIT
                if raw.endswith(b"\n"):
                    window = sources.read(revision, "README.md")
                    self.assertEqual((window["end_line"], window["next_start_line"]), (148, 149))
                    self.assertTrue(window["end_clipped_to_limit"])
                    self.assertLessEqual(len(window["text"]), 12000)
                else:
                    with self.assertRaisesRegex(DeepSourceError, "reading_char_limit"):
                        sources.read(revision, "README.md")
                docs = self.store.library.documents("42")
                self.assertTrue(any(self.store.library.read_document(d["id"])["text"].encode() == raw for d in docs))

    def test_exact_character_and_byte_boundaries_and_empty_file(self):
        self.github.files = {"exact.txt": b"x" * 12000, "empty.py": b"",
                             "max.py": (b"x\n" * (MAX_FILE_BYTES // 2))}
        revision = self.pin()
        self.assertEqual(len(self.sources.read(revision, "exact.txt")["text"]), 12000)
        self.assertEqual(self.sources.read(revision, "empty.py")["text"], "")
        result = self.sources.read(revision, "max.py", 1, 1)
        self.assertEqual(len(self.store.library.read_document(result["document_version_id"])["text"]), MAX_FILE_BYTES)

    def test_binary_non_utf8_and_private_key_content_rejected(self):
        revision = self.pin()
        for index, raw in enumerate((b"abc\x00def", b"\xff\xfe", b"abc\x1bdef", b"-----BEGIN RSA PRIVATE KEY-----\n")):
            path = f"bad{index}.py"
            self.github.files[path] = raw
        for index in range(4):
            with self.subTest(index=index), self.assertRaises(DeepSourceError):
                self.sources.read(revision, f"bad{index}.py")
        self.assertEqual(self.store.library.documents("42"), [])

    def test_oversize_tree_rejected_before_contents(self):
        self.github.files["README.md"] = b"x" * (MAX_FILE_BYTES + 1)
        with self.assertRaisesRegex(DeepSourceError, "too_large"):
            self.sources.read(self.pin(), "README.md")
        self.assertFalse(any("/contents/" in p for p, _ in self.github.calls))
        self.assertEqual(self.store.library.documents("42"), [])

    def test_contents_validation_cannot_escape_or_lie_about_bytes(self):
        changes = [{"path": "README.md/child"}, {"path": "README.md2"}, {"path": "../README.md"},
                   {"type": "symlink"}, {"type": "submodule"}, {"target": "other.md"},
                   {"submodule_git_url": "https://bad.example/repo"}, {"size": MAX_FILE_BYTES + 1},
                   {"size": 1}, {"sha": "c" * 40}, {"encoding": "none"}, {"content": "!bad"},
                   {"content": "A" * (4 * MAX_FILE_BYTES)}, {"content": base64.b64encode(b"wrong bytes").decode()}]
        for change in changes:
            with self.subTest(change=list(change)):
                github = FakeGitHub()
                github.file_changes["README.md"] = change
                sources = DeepSources(self.store, github)
                with self.assertRaises(DeepSourceError):
                    sources.read(sources.pin(REPO), "README.md")
        self.assertEqual(self.store.library.documents("42"), [])

    def test_paths_are_encoded_and_upstream_urls_never_followed(self):
        self.github.files["src/my module.py"] = b"pass\n"
        self.github.file_changes["src/my module.py"] = {"download_url": "http://127.0.0.1/private", "html_url": "https://bad.example"}
        window = self.sources.read(self.pin(), "src/my module.py")
        self.assertTrue(window["url"].endswith("src/my%20module.py"))
        self.assertEqual(self.github.calls[-1], ("/repos/owner/tool/contents/src/my%20module.py", {"ref": COMMIT}))
        self.assertTrue(all(p.startswith("/repos/owner/tool") for p, _ in self.github.calls))

    def test_failure_is_single_attempt_sanitized_and_request_limit_counts_it(self):
        self.github.error = True
        sources = DeepSources(self.store, self.github, request_limit=1)
        with self.assertRaisesRegex(DeepSourceError, "^github_request_failed$"):
            sources.pin(REPO)
        self.assertEqual(len(self.github.calls), 1)
        self.assertEqual(sources.requests, 1)
        with self.assertRaisesRegex(DeepSourceError, "^github_request_limit$"):
            sources.pin(REPO)
        self.assertEqual(len(self.github.calls), 1)

    def test_tree_and_file_failure_never_retry(self):
        revision = self.pin()
        self.github.error = True
        with self.assertRaisesRegex(DeepSourceError, "github_request_failed"):
            self.sources.directory(revision)
        self.assertEqual(self.sources.requests, 3)
        self.github.error = False
        self.sources.directory(revision)
        self.github.error = True
        with self.assertRaisesRegex(DeepSourceError, "github_request_failed"):
            self.sources.read(revision, "README.md")
        self.assertEqual(self.sources.requests, 5)


if __name__ == "__main__":
    unittest.main()
