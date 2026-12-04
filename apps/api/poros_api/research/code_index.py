"""Rebuildable syntax navigation; name matches are leads, never resolved call edges."""

from collections import Counter
from functools import lru_cache
from pathlib import PurePosixPath
import re
import time

from tree_sitter import Language, Parser
import tree_sitter_javascript
import tree_sitter_python
import tree_sitter_typescript

from poros_api.knowledge.atlas_sources import digest
from poros_api.research.code_snapshots import check_cancel
from poros_api.research.deep_sources import DeepSourceError

VERSION = "syntax-index.1"
LANGUAGES = {".py": "python", ".pyi": "python", ".ts": "typescript", ".tsx": "tsx",
             ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript"}
DEFINITIONS = {"function_definition", "class_definition", "function_declaration", "generator_function_declaration",
               "class_declaration", "method_definition", "interface_declaration", "type_alias_declaration"}
FUNCTIONS = {"arrow_function", "function_expression", "function", "generator_function"}
IMPORTS = {"import_statement", "import_from_statement", "import_alias", "import_require_clause"}


@lru_cache(maxsize=4)
def language(name):
    capsule = {"python": tree_sitter_python.language, "javascript": tree_sitter_javascript.language,
               "typescript": tree_sitter_typescript.language_typescript,
               "tsx": tree_sitter_typescript.language_tsx}[name]()
    return Language(capsule)


def tokens(query):
    return list(dict.fromkeys(re.findall(r"[\w$]+", query.casefold())))[:12]


def is_test(path):
    return bool(re.search(r"(^|[/_.-])(tests?|specs?)([/_.-]|$)", path.casefold()))


def parse_file(path, text):
    dialect = LANGUAGES.get(PurePosixPath(path).suffix.casefold())
    if not dialect:
        return {"language": "text", "symbols": [], "calls": [], "imports": [], "parse_errors": False}
    raw = text.encode()
    parser = Parser(language(dialect))
    # A per-file native parser deadline bounds pathological but size-valid sources.
    parser.timeout_micros = 100000
    try:
        root = parser.parse(raw).root_node
    except ValueError:
        return {"language": dialect, "symbols": [], "calls": [], "imports": [], "parse_errors": True}
    symbols, calls, imports = [], [], []
    pending, visited = [(root, "")], 0

    def content(node):
        return raw[node.start_byte:node.end_byte].decode() if node else ""

    while pending:
        node, scope = pending.pop()
        visited += 1
        if visited > 100000:
            break
        name_node = node.child_by_field_name("name")
        definition = node.type in DEFINITIONS
        value = node.child_by_field_name("value")
        if node.type in {"variable_declarator", "pair"} and value and value.type in FUNCTIONS:
            definition = True
            name_node = name_node or node.child_by_field_name("key")
        if definition and name_node:
            name = content(name_node)
            qualified = scope + "." + name if scope else name
            span = node
            if node.parent and node.parent.type in {"decorated_definition", "export_statement"}:
                span = node.parent
            start, end = span.start_point.row + 1, span.end_point.row + (span.end_point.column > 0)
            symbols.append({"id": digest([path, name, start, end, digest(text)])[:24], "path": path,
                            "name": name, "qualified_name": qualified, "kind": node.type,
                            "start_line": start, "end_line": max(start, end),
                            "signature": content(node).splitlines()[0][:200]})
            scope = qualified
        if node.type in {"call", "call_expression", "new_expression"}:
            callee = node.child_by_field_name("function") or node.child_by_field_name("constructor")
            if callee:
                target = callee.child_by_field_name("attribute") or callee.child_by_field_name("property") or callee
                if target.type in {"identifier", "property_identifier", "type_identifier"}:
                    calls.append({"name": content(target), "expression": content(callee)[:160],
                                  "line": node.start_point.row + 1, "scope": scope})
        if node.type in IMPORTS:
            imports.append({"line": node.start_point.row + 1, "text": content(node)[:240]})
        pending.extend((child, scope) for child in reversed(node.named_children))
    return {"language": dialect, "symbols": symbols[:2000], "calls": calls[:5000], "imports": imports[:200],
            "parse_errors": root.has_error, "truncated": visited > 100000 or len(symbols) > 2000
            or len(calls) > 5000 or len(imports) > 200}


class CodeIndex:
    def __init__(self, snapshots, snapshot):
        self.snapshots, self.snapshot = snapshots, snapshot
        self.files = {}

    def build(self):
        started = time.monotonic()
        for entry in self.snapshot["files"]:
            check_cancel(self.snapshots.cancel)
            if time.monotonic() - started > 40:
                raise DeepSourceError("code_index_time_limit")
            key = VERSION + ":" + digest([entry["path"], entry["hash"]])
            item = self.snapshots.store.checkpoint(key)
            if item is None:
                item = parse_file(entry["path"], self.snapshots.text(self.snapshot, entry["path"]))
                self.snapshots.store.save_checkpoint(key, item)
            self.files[entry["path"]] = item
        return self

    def coverage(self):
        return {"files": len(self.files), "syntax_files": sum(i["language"] != "text" for i in self.files.values()),
                "syntax_errors": sum(bool(i["parse_errors"]) for i in self.files.values()),
                "syntax_truncated_files": sum(bool(i.get("truncated")) for i in self.files.values()),
                "languages": dict(Counter(i["language"] for i in self.files.values())),
                "skipped": self.snapshot["skipped"], "source_coverage": self.snapshot["coverage"],
                "note": "Filtered static snapshot; text matches and same-name calls are navigation hints, not proven references."}

    def symbols(self):
        return [symbol for item in self.files.values() for symbol in item["symbols"]]

    def map(self, query="", offset=0):
        words = tokens(query)
        def score(path):
            names = " ".join(s["qualified_name"] for s in self.files[path]["symbols"]).casefold()
            return sum(4 * (w in path.casefold()) + 2 * (w in names) for w in words) - is_test(path)
        paths = sorted(self.files, key=lambda p: (-score(p), len(PurePosixPath(p).parts), p))
        return {"coverage": self.coverage(), "total": len(paths), "offset": offset,
                "next_offset": offset + 24 if offset + 24 < len(paths) else None,
                "files": [{"path": path, "language": self.files[path]["language"],
                           "symbols": self.files[path]["symbols"][:6],
                           "symbol_count": len(self.files[path]["symbols"])} for path in paths[offset:offset + 24]]}

    def search(self, query, path="", offset=0):
        words = tokens(query)
        if not words:
            raise DeepSourceError("search_terms_required")
        hits = []
        for filename, info in self.files.items():
            check_cancel(self.snapshots.cancel)
            if path and not (filename == path or filename.startswith(path.rstrip("/") + "/")):
                continue
            body = self.snapshots.text(self.snapshot, filename)
            for line, content in enumerate(body.splitlines(), 1):
                matched = sum(w in content.casefold() for w in words)
                if not matched:
                    continue
                enclosing = [s for s in info["symbols"] if s["start_line"] <= line <= s["end_line"]]
                symbol = min(enclosing, key=lambda s: s["end_line"] - s["start_line"], default=None)
                hits.append({"path": filename, "line": line, "snippet": content[:400],
                             "symbol": symbol, "score": matched + sum(w in filename.casefold() for w in words),
                             "is_test": is_test(filename)})
                if len(hits) >= 5000:
                    break
            if len(hits) >= 5000:
                break
        hits.sort(key=lambda h: (-h["score"], h["path"], h["line"]))
        return {"matches": hits[offset:offset + 20], "total": len(hits), "truncated": len(hits) >= 5000,
                "next_offset": offset + 20 if offset + 20 < len(hits) else None, "coverage": self.coverage()}

    def symbol(self, symbol_id):
        found = next((s for s in self.symbols() if s["id"] == symbol_id), None)
        if found is None:
            raise DeepSourceError("symbol_not_in_current_snapshot")
        return found

    def related(self, symbol_id):
        symbol = self.symbol(symbol_id)
        calls = self.files[symbol["path"]]["calls"]
        outgoing = [c for c in calls if symbol["start_line"] <= c["line"] <= symbol["end_line"]]
        names = {c["name"] for c in outgoing}
        definitions = [s for s in self.symbols() if s["name"] in names]
        incoming = [{"path": path, **c, "is_test": is_test(path)} for path, info in self.files.items()
                    for c in info["calls"] if c["name"] == symbol["name"]]
        return {"symbol": symbol, "outgoing_calls": outgoing[:20], "possible_definitions": definitions[:20],
                "possible_callers": incoming[:20], "imports": self.files[symbol["path"]]["imports"][:20],
                "truncated": len(outgoing) > 20 or len(definitions) > 20 or len(incoming) > 20,
                "basis": "syntax_and_name_matching", "coverage": self.coverage()}
