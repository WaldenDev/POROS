"""Content-addressed UTF-8 documents, with no repository-controlled file paths."""

import hashlib
import os
from pathlib import Path
import re
from uuid import uuid4

from markdown_it import MarkdownIt


def document_root(database):
    return Path(str(Path(database).resolve()) + ".documents")


def blob_path(root, key):
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise ValueError("Invalid document hash")
    return Path(root) / key[:2] / (key + ".md")


def read_blob(root, key):
    content = blob_path(root, key).read_bytes()
    if hashlib.sha256(content).hexdigest() != key:
        raise ValueError("Document integrity check failed")
    return content.decode("utf-8")


def write_blob(root, text):
    content = text.encode("utf-8")
    key = hashlib.sha256(content).hexdigest()
    path = blob_path(root, key)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.exists():
        read_blob(root, key)
        return key
    temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    try:
        with temporary.open("xb") as out:
            os.chmod(temporary, 0o600)
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            read_blob(root, key)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)
    return key


def sections(text, start_line=1):
    tokens = MarkdownIt("commonmark").parse(text)
    headings = [{"title": tokens[i + 1].content, "level": int(t.tag[1:]),
                 "start_line": t.map[0] + start_line}
                for i, t in enumerate(tokens) if t.type == "heading_open" and t.map]
    if not headings or headings[0]["start_line"] > start_line:
        headings.insert(0, {"title": "", "level": 0, "start_line": start_line})
    last = start_line + len(text.splitlines()) - 1
    return [{**h, "end_line": headings[i + 1]["start_line"] - 1 if i + 1 < len(headings) else last}
            for i, h in enumerate(headings) if h["start_line"] <= last]
