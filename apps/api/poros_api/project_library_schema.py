"""Immutable migrations for local project knowledge, independent of graph sessions."""


def library_v1(conn):
    conn.execute("""CREATE TABLE document_blobs (
        hash TEXT PRIMARY KEY, bytes INTEGER NOT NULL CHECK(bytes>=0))""")
    conn.execute("""CREATE TABLE repository_documents (
        id TEXT PRIMARY KEY, repo_id TEXT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL,
        path TEXT NOT NULL, commit_sha TEXT NOT NULL, url TEXT NOT NULL,
        content_hash TEXT NOT NULL REFERENCES document_blobs(hash),
        completeness TEXT NOT NULL CHECK(completeness IN ('complete','fragment')),
        start_line INTEGER NOT NULL CHECK(start_line>0), sections TEXT NOT NULL CHECK(json_valid(sections)),
        fetched_at TEXT NOT NULL, UNIQUE(repo_id,id))""")
    conn.execute("CREATE INDEX repository_documents_repo ON repository_documents(repo_id,fetched_at DESC,id)")
    conn.execute("""CREATE TABLE reading_sources (
        snapshot_hash TEXT NOT NULL, source_id TEXT NOT NULL, repo_id TEXT NOT NULL,
        document_version_id TEXT NOT NULL, start_line INTEGER NOT NULL, end_line INTEGER NOT NULL,
        PRIMARY KEY(snapshot_hash,source_id),
        FOREIGN KEY(repo_id,document_version_id) REFERENCES repository_documents(repo_id,id))""")
    conn.execute("""CREATE TABLE project_dossiers (
        id TEXT PRIMARY KEY, repo_id TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('baseline','focused')),
        focus TEXT NOT NULL, model TEXT NOT NULL, prompt_version TEXT NOT NULL,
        payload TEXT NOT NULL CHECK(json_valid(payload)), created_at TEXT NOT NULL, UNIQUE(repo_id,id))""")
    conn.execute("CREATE INDEX project_dossiers_lookup ON project_dossiers(repo_id,kind,focus,created_at DESC,id)")
    conn.execute("""CREATE TABLE dossier_documents (
        dossier_id TEXT NOT NULL, document_id TEXT NOT NULL, repo_id TEXT NOT NULL,
        PRIMARY KEY(dossier_id,document_id),
        FOREIGN KEY(repo_id,dossier_id) REFERENCES project_dossiers(repo_id,id),
        FOREIGN KEY(repo_id,document_id) REFERENCES repository_documents(repo_id,id))""")
    for table in ("document_blobs", "repository_documents", "reading_sources", "project_dossiers", "dossier_documents"):
        conn.execute(f"CREATE TRIGGER {table}_immutable BEFORE UPDATE ON {table} BEGIN SELECT RAISE(ABORT,'Knowledge versions are immutable'); END")
