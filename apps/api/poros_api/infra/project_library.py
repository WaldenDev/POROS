"""Durable documents and versioned project dossiers; no LLM, search or graph ownership."""

from copy import deepcopy
import json
from pathlib import Path

from poros_api.knowledge.atlas_sources import digest, now
from poros_api.config import get_settings
from poros_api.infra.database import connect, migrate
from poros_api.infra.document_files import document_root, read_blob, sections, write_blob
from poros_api.infra.project_library_schema import library_v1


class ProjectLibrary:
    def __init__(self, path=None):
        self.path = Path(path or get_settings().db_path)
        self.root = document_root(self.path)
        migrate(self.path, "project_library", [library_v1])

    def archive_snapshot(self, snapshot):
        """Store whole fetched documents before registering the bounded reading view."""
        originals = snapshot.get("full_documents")
        documents = originals if originals is not None else snapshot["documents"]
        prepared = []
        for doc in documents:
            key = write_blob(self.root, doc["text"])
            start = doc.get("start_line", 1)
            metadata = {"repo_id": snapshot["repo_id"], "name": snapshot["name"], "kind": doc["kind"],
                        "path": doc.get("path") or doc["kind"], "commit_sha": doc.get("commit") or "",
                        "url": doc["url"], "content_hash": key,
                        "completeness": "complete" if originals is not None or doc["kind"] == "description" else "fragment",
                        "start_line": start}
            prepared.append({**metadata, "id": digest(metadata), "text": doc["text"],
                             "sections": sections(doc["text"], start)})
        with connect(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            for doc in prepared:
                conn.execute("INSERT OR IGNORE INTO document_blobs VALUES (?,?)", (doc["content_hash"], len(doc["text"].encode())))
                conn.execute("""INSERT OR IGNORE INTO repository_documents
                    (id,repo_id,name,kind,path,commit_sha,url,content_hash,completeness,start_line,sections,fetched_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                             tuple(doc[k] for k in ("id", "repo_id", "name", "kind", "path", "commit_sha", "url", "content_hash", "completeness", "start_line"))
                             + (json.dumps(doc["sections"], ensure_ascii=False), snapshot["fetched_at"]))
            for source in snapshot["documents"]:
                start = source.get("start_line", 1)
                length = len(source["text"].splitlines(keepends=True))
                matches = [d for d in prepared if d["kind"] == source["kind"] and d["url"] == source["url"]
                           and start >= d["start_line"] and "".join(d["text"].splitlines(keepends=True)[start-d["start_line"]:start-d["start_line"]+length]) == source["text"]]
                if not matches:
                    raise ValueError("Reading source does not match archived document")
                conn.execute("INSERT OR IGNORE INTO reading_sources VALUES (?,?,?,?,?,?)",
                             (snapshot["hash"], source["id"], snapshot["repo_id"], matches[0]["id"], start, start + length - 1))
        return [d["id"] for d in prepared]

    def documents(self, repo_id):
        with connect(self.path, readonly=True) as conn:
            return [{**dict(r), "sections": json.loads(r["sections"])} for r in conn.execute(
                "SELECT * FROM repository_documents WHERE repo_id=? ORDER BY fetched_at DESC,id", (repo_id,))]

    def read_document(self, version_id, start_line=None, end_line=None):
        with connect(self.path, readonly=True) as conn:
            row = conn.execute("SELECT * FROM repository_documents WHERE id=?", (version_id,)).fetchone()
        if row is None:
            raise KeyError("Document version not found")
        text = read_blob(self.root, row["content_hash"])
        lines = text.splitlines(keepends=True)
        first, last = row["start_line"], row["start_line"] + len(lines) - 1
        start = first if start_line is None else start_line
        end = last if end_line is None else end_line
        if start < first or end > last or (end < start and (lines or start_line is not None or end_line is not None)):
            raise ValueError("Requested lines are outside archived material")
        return {**dict(row), "sections": json.loads(row["sections"]),
                "text": "".join(lines[start-first:end-first+1]), "range": [start, end]}

    def save_dossier(self, understanding, *, kind, focus, model, prompt_version, reading=None):
        if kind not in {"baseline", "focused"} or (kind == "baseline" and focus.strip()) or (kind == "focused" and not focus.strip()):
            raise ValueError("Baseline has no focus; focused dossiers require a question")
        item = deepcopy(understanding)
        if not item.get("facts"):
            raise ValueError("A dossier requires grounded facts")
        sources = {}
        with connect(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("SELECT * FROM reading_sources WHERE snapshot_hash=? AND repo_id=? ORDER BY source_id",
                                (item["snapshot_hash"], item["repo_id"])).fetchall()
            for row in rows:
                sources[row["source_id"]] = dict(row)
            for fact in item["facts"]:
                citation = fact["citation"]
                source = sources.get(citation["document_id"])
                if fact["repo_id"] != item["repo_id"] or citation["snapshot_hash"] != item["snapshot_hash"] or source is None:
                    raise ValueError("Fact references another project or unknown source")
                start, end = citation["start_line"], citation["end_line"]
                if not source["start_line"] <= start <= end <= source["end_line"]:
                    raise ValueError("Citation exceeds the material actually read")
                doc = self.read_document(source["document_version_id"], start, end)
                if citation["excerpt"] not in doc["text"] or citation["url"].split("#L", 1)[0] != doc["url"]:
                    raise ValueError("Citation does not match archived original")
                citation["document_version_id"] = doc["id"]
                citation["content_hash"] = doc["content_hash"]
            payload = {"understanding": item, "kind": kind, "focus": focus.strip(), "model": model,
                       "prompt_version": prompt_version, "reading_sources": list(sources.values())}
            if reading is not None:
                payload["reading"] = deepcopy(reading)
            key = digest(payload)
            conn.execute("INSERT OR IGNORE INTO project_dossiers VALUES (?,?,?,?,?,?,?,?)",
                         (key, item["repo_id"], kind, focus.strip().casefold(), model, prompt_version,
                          json.dumps(payload, ensure_ascii=False), now()))
            for source in sources.values():
                conn.execute("INSERT OR IGNORE INTO dossier_documents VALUES (?,?,?)", (key, source["document_version_id"], item["repo_id"]))
        return key

    def dossier(self, id):
        with connect(self.path, readonly=True) as conn:
            row = conn.execute("SELECT payload,created_at FROM project_dossiers WHERE id=?", (id,)).fetchone()
        return {"id": id, **json.loads(row[0]), "created_at": row[1]} if row else None

    def dossiers(self, repo_id, *, kind="focused", focus="", limit=20):
        with connect(self.path, readonly=True) as conn:
            return [dict(r) for r in conn.execute("""SELECT id,kind,focus,model,prompt_version,created_at
                FROM project_dossiers WHERE repo_id=? AND kind=? AND focus=? ORDER BY created_at DESC,id LIMIT ?""",
                (repo_id, kind, focus.strip().casefold(), max(1, min(limit, 100))))]

    def focused_at_revision(self, repo_id, name, commit, *, limit=100):
        """Candidate evidence only; callers still validate each citation and choose relevance."""
        with connect(self.path, readonly=True) as conn:
            rows = conn.execute("""SELECT p.id,p.payload FROM project_dossiers p
                WHERE p.repo_id=? AND p.kind='focused' AND EXISTS (
                    SELECT 1 FROM dossier_documents x JOIN repository_documents d ON d.id=x.document_id
                    WHERE x.dossier_id=p.id AND d.repo_id=p.repo_id
                    AND lower(d.name)=lower(?) AND d.commit_sha=?)
                ORDER BY p.created_at DESC,p.id LIMIT ?""", (repo_id, name, commit, max(1, min(limit, 100))))
            return [{"id": row[0], **json.loads(row[1])} for row in rows]
