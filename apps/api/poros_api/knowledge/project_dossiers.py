"""Read-only, pinned project dossier delivery. Never fetches GitHub or calls an LLM."""

from fastapi import APIRouter, HTTPException, Query

from poros_api.infra.project_library import ProjectLibrary

router = APIRouter(prefix="/api/explore")


def dossier_view(library, name, version):
    if not version:
        return {"status": "legacy", "dossier": None, "documents": []}
    value = library.dossier(version)
    if not value or value["kind"] != "baseline" or value["understanding"]["name"].casefold() != name.casefold():
        raise KeyError("Dossier does not belong to this repository")
    documents = []
    for source in value["reading_sources"]:
        doc = library.read_document(source["document_version_id"])
        documents.append({k: doc[k] for k in ("id", "path", "kind", "url", "commit_sha", "completeness", "range", "sections")})
    return {"status": "ready", "dossier": {k: value[k] for k in
            ("id", "kind", "model", "prompt_version", "created_at", "understanding", "reading") if k in value},
            "documents": list({d["id"]: d for d in documents}.values())}


def document_view(library, dossier_id, document_id, start_line):
    dossier = library.dossier(dossier_id)
    source = next((s for s in (dossier or {}).get("reading_sources", []) if s["document_version_id"] == document_id), None)
    if not source:
        raise KeyError("Document is not a source of this dossier")
    doc = library.read_document(document_id)
    first, last = doc["range"]
    if not first <= start_line <= last:
        raise ValueError("Line is outside the source document")
    end = min(last, start_line + 79)
    return {"id": doc["id"], "path": doc["path"], "url": doc["url"], "range": [start_line, end],
            "total_range": [first, last], "lines": [
                {"number": n, "text": line} for n, line in
                enumerate(doc["text"].splitlines()[start_line-first:end-first+1], start_line)]}


@router.get("/repos/{owner}/{name}/dossier")
def get_dossier(owner: str, name: str, version: str | None = Query(default=None, pattern=r"^[a-f0-9]{64}$")):
    try:
        return dossier_view(ProjectLibrary(), f"{owner}/{name}", version)
    except KeyError:
        raise HTTPException(404, "未找到此项目绑定的档案；未切换到其他版本。") from None
    except (OSError, ValueError):
        raise HTTPException(409, "本地材料缺失或校验失败，暂不能展示该档案。") from None


@router.get("/dossiers/{dossier_id}/documents/{document_id}")
def get_document(dossier_id: str, document_id: str, start_line: int = Query(default=1, ge=1)):
    try:
        return document_view(ProjectLibrary(), dossier_id, document_id, start_line)
    except KeyError:
        raise HTTPException(404, "未找到此档案的原文。") from None
    except (OSError, ValueError):
        raise HTTPException(409, "原文不可用或请求行号超出范围。") from None
