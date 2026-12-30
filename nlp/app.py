"""FastAPI service for local Intelligent Auto-Categorization."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from classifier import EmbeddingClassifier
from database import CategoryDatabase, make_file_id
from extractor import extract_content, is_path_authorized
from privacy import SensitiveDataScreener, VALID_PRIVACY_MODES
from watcher import FolderWatcher, is_ignored_file


app = FastAPI(title="IFS Intelligent Auto-Categorization Service", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

db = CategoryDatabase()
screener = SensitiveDataScreener()
classifier = EmbeddingClassifier(db)
executor = ThreadPoolExecutor(max_workers=2)

# Authorized local root directories (configured via env or /authorize_root)
AUTHORIZED_ROOTS: List[str] = []
if os.environ.get("IFS_WATCH_DIR"):
    AUTHORIZED_ROOTS.append(str(Path(os.environ["IFS_WATCH_DIR"]).resolve()))

JOBS: Dict[str, Dict[str, Any]] = {}


def _compute_content_hash(filename: str, size: int, mtime: float, content: str) -> str:
    h = hashlib.sha256()
    h.update(f"{filename}|{size}|{mtime}|".encode("utf-8"))
    h.update(content[:10_000].encode("utf-8", errors="ignore"))
    return h.hexdigest()[:24]


def categorize_single_file(
    file_path: str,
    filename: Optional[str] = None,
    file_size: int = 0,
    last_modified_ts: float = 0.0,
    inline_content: Optional[str] = None,
    content_base64: Optional[str] = None,
    force: bool = False,
    sensitive_override: bool = False,
    enforce_path_auth: bool = True,
) -> Dict[str, Any]:
    """Core virtual categorization pipeline for one file."""
    fname = filename or os.path.basename(file_path)
    ext = Path(fname).suffix.lower()
    file_id = make_file_id(file_path)
    settings = db.get_settings()
    privacy_mode = settings["privacy_mode"]

    existing = db.get_file_by_path(file_path) or db.get_file(file_id)

    # Preserve manual user corrections unless explicitly forced
    if existing and existing["user_correction_flag"] and not force:
        return existing

    # Restricted Mode: do not read or index file
    if privacy_mode == "restricted":
        return db.upsert_file_classification(
            {
                "file_id": file_id,
                "original_filename": fname,
                "file_path": file_path,
                "file_extension": ext,
                "file_size": file_size,
                "content_hash": "",
                "privacy_mode": "restricted",
                "category_id": "others-uncategorized",
                "category": "Others",
                "subcategory": "Uncategorized",
                "similarity_score": 0.0,
                "score_margin": 0.0,
                "top_suggestions_json": "[]",
                "classification_status": "restricted",
                "sensitive_flag": 0,
                "sensitive_types_json": "[]",
                "sensitive_approved": 0,
                "user_correction_flag": existing["user_correction_flag"] if existing else 0,
                "last_modified_ts": last_modified_ts,
                "last_classification_ts": time.time(),
                "model_version": settings["model_version"],
                "error_message": "Restricted privacy mode: file was not read or indexed",
            }
        )

    # Determine stat if reading from local disk
    disk_mode = inline_content is None and os.path.exists(file_path) and os.path.isfile(file_path)
    if disk_mode:
        if enforce_path_auth and not is_path_authorized(file_path, AUTHORIZED_ROOTS):
            return db.upsert_file_classification(
                {
                    "file_id": file_id,
                    "original_filename": fname,
                    "file_path": file_path,
                    "file_extension": ext,
                    "file_size": file_size,
                    "content_hash": "",
                    "privacy_mode": privacy_mode,
                    "category_id": "others-uncategorized",
                    "category": "Others",
                    "subcategory": "Uncategorized",
                    "similarity_score": 0.0,
                    "score_margin": 0.0,
                    "top_suggestions_json": "[]",
                    "classification_status": "error",
                    "sensitive_flag": 0,
                    "sensitive_types_json": "[]",
                    "sensitive_approved": 0,
                    "user_correction_flag": 0,
                    "last_modified_ts": last_modified_ts,
                    "last_classification_ts": time.time(),
                    "model_version": settings["model_version"],
                    "error_message": "Unauthorized file path: content access blocked",
                }
            )
        st = os.stat(file_path)
        file_size = st.st_size
        last_modified_ts = st.st_mtime

    # Metadata Only Mode: never open file or extract contents
    if privacy_mode == "metadata_only":
        content_hash = _compute_content_hash(fname, file_size, last_modified_ts, "")
        if existing and not force and existing["content_hash"] == content_hash and existing["privacy_mode"] == "metadata_only":
            return existing
        result = classifier.classify(fname, content_text="", file_path=file_path, metadata_only=True)
        return db.upsert_file_classification(
            {
                "file_id": file_id,
                "original_filename": fname,
                "file_path": file_path,
                "file_extension": ext,
                "file_size": file_size,
                "content_hash": content_hash,
                "privacy_mode": "metadata_only",
                "category_id": result.category_id,
                "category": result.category,
                "subcategory": result.subcategory,
                "similarity_score": result.similarity_score,
                "score_margin": result.score_margin,
                "top_suggestions_json": json.dumps(result.top_suggestions),
                "classification_status": result.status,
                "sensitive_flag": 0,
                "sensitive_types_json": "[]",
                "sensitive_approved": 0,
                "user_correction_flag": 0,
                "last_modified_ts": last_modified_ts,
                "last_classification_ts": time.time(),
                "model_version": settings["model_version"],
                "error_message": "",
            }
        )

    # Smart Mode: Extract content locally -> Screen for sensitive data -> Classify
    extracted_text = ""
    extract_error = ""
    if inline_content is not None:
        extracted_text = inline_content[:80_000]
    elif content_base64 is not None:
        tmp_path = None
        try:
            raw_bytes = base64.b64decode(content_base64, validate=False)
            file_size = len(raw_bytes)
            with tempfile.NamedTemporaryFile(delete=False, suffix=ext or ".bin") as tf:
                tf.write(raw_bytes)
                tmp_path = tf.name
            ext_res = extract_content(tmp_path, [], enforce_auth=False)
            if not ext_res.success:
                return db.upsert_file_classification(
                    {
                        "file_id": file_id,
                        "original_filename": fname,
                        "file_path": file_path,
                        "file_extension": ext,
                        "file_size": file_size,
                        "content_hash": "",
                        "privacy_mode": "smart",
                        "category_id": "others-uncategorized",
                        "category": "Others",
                        "subcategory": "Uncategorized",
                        "similarity_score": 0.0,
                        "score_margin": 0.0,
                        "top_suggestions_json": "[]",
                        "classification_status": "error",
                        "sensitive_flag": 0,
                        "sensitive_types_json": "[]",
                        "sensitive_approved": 0,
                        "user_correction_flag": 0,
                        "last_modified_ts": last_modified_ts,
                        "last_classification_ts": time.time(),
                        "model_version": settings["model_version"],
                        "error_message": ext_res.error,
                    }
                )
            extracted_text = ext_res.text
            extract_error = ext_res.error
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
    elif disk_mode:
        ext_res = extract_content(file_path, AUTHORIZED_ROOTS, enforce_auth=enforce_path_auth)
        if not ext_res.success:
            return db.upsert_file_classification(
                {
                    "file_id": file_id,
                    "original_filename": fname,
                    "file_path": file_path,
                    "file_extension": ext,
                    "file_size": file_size,
                    "content_hash": "",
                    "privacy_mode": "smart",
                    "category_id": "others-uncategorized",
                    "category": "Others",
                    "subcategory": "Uncategorized",
                    "similarity_score": 0.0,
                    "score_margin": 0.0,
                    "top_suggestions_json": "[]",
                    "classification_status": "error",
                    "sensitive_flag": 0,
                    "sensitive_types_json": "[]",
                    "sensitive_approved": 0,
                    "user_correction_flag": 0,
                    "last_modified_ts": last_modified_ts,
                    "last_classification_ts": time.time(),
                    "model_version": settings["model_version"],
                    "error_message": ext_res.error,
                }
            )
        extracted_text = ext_res.text
        extract_error = ext_res.error

    content_hash = _compute_content_hash(fname, file_size, last_modified_ts, extracted_text)

    # Avoid reprocessing unchanged files
    if (
        existing
        and not force
        and existing["content_hash"] == content_hash
        and existing["privacy_mode"] == "smart"
        and existing["model_version"] == settings["model_version"]
    ):
        return existing

    # Sensitive data screening BEFORE classification
    approved = sensitive_override or (existing["sensitive_approved"] if existing else False)
    if not approved and extracted_text.strip():
        sens = screener.screen(extracted_text)
        if sens.is_sensitive or sens.screening_failed:
            return db.upsert_file_classification(
                {
                    "file_id": file_id,
                    "original_filename": fname,
                    "file_path": file_path,
                    "file_extension": ext,
                    "file_size": file_size,
                    "content_hash": content_hash,
                    "privacy_mode": "smart",
                    "category_id": "others-uncategorized",
                    "category": "Others",
                    "subcategory": "Uncategorized",
                    "similarity_score": 0.0,
                    "score_margin": 0.0,
                    "top_suggestions_json": "[]",
                    "classification_status": "sensitive_pending",
                    "sensitive_flag": 1,
                    "sensitive_types_json": json.dumps(sens.detected_types),
                    "sensitive_approved": 0,
                    "user_correction_flag": 0,
                    "last_modified_ts": last_modified_ts,
                    "last_classification_ts": time.time(),
                    "model_version": settings["model_version"],
                    "error_message": sens.error or "Sensitive content detected; user permission required",
                }
            )

    result = classifier.classify(fname, content_text=extracted_text, file_path=file_path, metadata_only=False)
    return db.upsert_file_classification(
        {
            "file_id": file_id,
            "original_filename": fname,
            "file_path": file_path,
            "file_extension": ext,
            "file_size": file_size,
            "content_hash": content_hash,
            "privacy_mode": "smart",
            "category_id": result.category_id,
            "category": result.category,
            "subcategory": result.subcategory,
            "similarity_score": result.similarity_score,
            "score_margin": result.score_margin,
            "top_suggestions_json": json.dumps(result.top_suggestions),
            "classification_status": result.status,
            "sensitive_flag": 1 if (existing and existing["sensitive_flag"]) else 0,
            "sensitive_types_json": json.dumps(existing["sensitive_types"] if existing else []),
            "sensitive_approved": 1 if approved else 0,
            "user_correction_flag": 0,
            "last_modified_ts": last_modified_ts,
            "last_classification_ts": time.time(),
            "model_version": settings["model_version"],
            "error_message": extract_error,
        }
    )


# Watchdog callbacks
def _watch_upsert(path: str) -> None:
    executor.submit(categorize_single_file, path, None, 0, 0.0, None, False, False, True)


def _watch_delete(path: str) -> None:
    db.delete_file_by_path(path)


def _watch_move(old_path: str, new_path: str) -> None:
    db.move_file_path(old_path, new_path)


watcher = FolderWatcher(_watch_upsert, _watch_delete, _watch_move)


@app.on_event("startup")
def _startup() -> None:
    # Preload model once at startup so requests are fast
    classifier.get_model()
    if AUTHORIZED_ROOTS:
        try:
            watcher.start(AUTHORIZED_ROOTS[0])
        except Exception:
            pass


@app.on_event("shutdown")
def _shutdown() -> None:
    watcher.stop()
    executor.shutdown(wait=False)


# ------------------------------------------------------------------ Schemas
class FileInput(BaseModel):
    file_path: str
    filename: Optional[str] = None
    file_size: int = 0
    last_modified_ts: float = 0.0
    content: Optional[str] = None
    content_base64: Optional[str] = None
    force: bool = False


class BatchInput(BaseModel):
    files: List[FileInput] = Field(default_factory=list)
    scan_directory: Optional[str] = None
    background: bool = False
    force: bool = False


class CategoryCreate(BaseModel):
    name: str
    description: str = ""
    parent_id: Optional[str] = None


class CategoryUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None


class FeedbackInput(BaseModel):
    file_id: str
    category_id: str
    content_for_personalization: Optional[str] = None


class RecategorizeInput(BaseModel):
    file_id: str
    force: bool = True
    sensitive_override: bool = False


class PrivacyApproveInput(BaseModel):
    file_id: str
    approve: bool = True


class SettingsUpdate(BaseModel):
    privacy_mode: Optional[str] = None
    personalization_enabled: Optional[bool] = None
    auto_threshold: Optional[float] = None
    margin_threshold: Optional[float] = None
    review_threshold: Optional[float] = None


class AuthorizeRootInput(BaseModel):
    root_dir: str
    watch: bool = True


# ------------------------------------------------------------------ Endpoints
@app.get("/health")
def health() -> Dict[str, Any]:
    return {"ok": True, "model": db.get_settings()["model_name"], "watching": watcher.watched_dir}


@app.post("/authorize_root")
def authorize_root(body: AuthorizeRootInput) -> Dict[str, Any]:
    p = Path(body.root_dir).resolve()
    if not p.is_dir():
        raise HTTPException(status_code=400, detail="Directory does not exist")
    s = str(p)
    if s not in AUTHORIZED_ROOTS:
        AUTHORIZED_ROOTS.append(s)
    if body.watch:
        watcher.start(s)
    return {"ok": True, "authorized_roots": AUTHORIZED_ROOTS, "watching": watcher.watched_dir}


@app.post("/categorize")
def categorize(body: FileInput) -> Dict[str, Any]:
    rec = categorize_single_file(
        file_path=body.file_path,
        filename=body.filename,
        file_size=body.file_size,
        last_modified_ts=body.last_modified_ts,
        inline_content=body.content,
        content_base64=body.content_base64,
        force=body.force,
        enforce_path_auth=(body.content is None and body.content_base64 is None and os.path.exists(body.file_path)),
    )
    return {"ok": True, "file": rec}


def _run_batch_job(job_id: str, files: List[FileInput], force: bool) -> None:
    JOBS[job_id]["status"] = "running"
    results = []
    for idx, f in enumerate(files):
        try:
            rec = categorize_single_file(
                file_path=f.file_path,
                filename=f.filename,
                file_size=f.file_size,
                last_modified_ts=f.last_modified_ts,
                inline_content=f.content,
                force=force or f.force,
                enforce_path_auth=(f.content is None and os.path.exists(f.file_path)),
            )
            results.append(rec)
        except Exception as exc:
            JOBS[job_id]["errors"] += 1
        JOBS[job_id]["processed"] = idx + 1
    JOBS[job_id]["status"] = "completed"
    JOBS[job_id]["results"] = results


@app.post("/categorize/batch")
def categorize_batch(body: BatchInput) -> Dict[str, Any]:
    items = list(body.files)
    if body.scan_directory:
        p = Path(body.scan_directory).resolve()
        if not p.is_dir() or str(p) not in AUTHORIZED_ROOTS:
            raise HTTPException(status_code=403, detail="Directory is not authorized for scanning")
        for root_dir, _, filenames in os.walk(p):
            for name in filenames:
                full = os.path.join(root_dir, name)
                if not is_ignored_file(full):
                    items.append(FileInput(file_path=full, filename=name, force=body.force))

    if body.background:
        job_id = uuid.uuid4().hex[:12]
        JOBS[job_id] = {"job_id": job_id, "status": "queued", "total": len(items), "processed": 0, "errors": 0}
        executor.submit(_run_batch_job, job_id, items, body.force)
        return {"ok": True, "job_id": job_id, "total": len(items)}

    results = []
    for f in items:
        results.append(
            categorize_single_file(
                file_path=f.file_path,
                filename=f.filename,
                file_size=f.file_size,
                last_modified_ts=f.last_modified_ts,
                inline_content=f.content,
                force=body.force or f.force,
                enforce_path_auth=(f.content is None and os.path.exists(f.file_path)),
            )
        )
    return {"ok": True, "count": len(results), "results": results}


@app.get("/jobs/{job_id}")
def get_job(job_id: str) -> Dict[str, Any]:
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"ok": True, **job}


@app.get("/categories")
def get_categories() -> Dict[str, Any]:
    return {"ok": True, "categories": db.list_categories()}


@app.post("/categories")
def post_category(body: CategoryCreate) -> Dict[str, Any]:
    try:
        cat = db.create_category(body.name, body.description, body.parent_id)
        classifier.invalidate_cache()
        return {"ok": True, "category": cat}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.put("/categories/{cat_id}")
def put_category(cat_id: str, body: CategoryUpdate) -> Dict[str, Any]:
    try:
        cat = db.update_category(cat_id, body.name, body.description)
        classifier.invalidate_cache()
        return {"ok": True, "category": cat}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/categories/{cat_id}")
def del_category(cat_id: str) -> Dict[str, Any]:
    try:
        db.delete_category(cat_id)
        classifier.invalidate_cache()
        return {"ok": True}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/files/category/{cat_id}")
def files_by_category(cat_id: str) -> Dict[str, Any]:
    return {"ok": True, "files": db.list_files(category_id=cat_id)}


@app.get("/files/uncategorized")
def files_uncategorized() -> Dict[str, Any]:
    return {"ok": True, "files": db.list_files(status="uncategorized")}


@app.get("/files/review")
def files_review() -> Dict[str, Any]:
    return {"ok": True, "files": db.list_files(status="needs_review")}


@app.get("/files/sensitive")
def files_sensitive() -> Dict[str, Any]:
    return {"ok": True, "files": db.list_files(sensitive_only=True)}


@app.get("/files/all")
def files_all() -> Dict[str, Any]:
    return {"ok": True, "files": db.list_files()}


@app.post("/feedback")
def submit_feedback(body: FeedbackInput) -> Dict[str, Any]:
    f = db.get_file(body.file_id)
    if not f:
        raise HTTPException(status_code=404, detail="File record not found")
    cat = db.get_category(body.category_id)
    if not cat:
        raise HTTPException(status_code=404, detail="Target category not found")

    if cat["parent_id"]:
        parent = db.get_category(cat["parent_id"])
        cat_name = parent["name"] if parent else cat["name"]
        sub_name = cat["name"]
    else:
        cat_name = cat["name"]
        sub_name = cat["name"]

    settings = db.get_settings()
    emb_bytes: Optional[bytes] = None
    if settings["personalization_enabled"]:
        text_src = body.content_for_personalization or ""
        if not text_src and os.path.exists(f["file_path"]) and is_path_authorized(f["file_path"], AUTHORIZED_ROOTS):
            text_src = extract_content(f["file_path"], AUTHORIZED_ROOTS, enforce_auth=True).text
        doc_emb, _ = classifier.encode_document(text_src, f["original_filename"], f["file_path"])
        if doc_emb is not None:
            emb_bytes = doc_emb.astype("float32").tobytes()

    db.save_feedback(
        file_id=f["file_id"],
        original_category=f["category"],
        corrected_category=cat_name,
        corrected_subcategory=sub_name,
        embedding_bytes=emb_bytes,
    )

    updated = db.upsert_file_classification(
        {
            "file_id": f["file_id"],
            "original_filename": f["original_filename"],
            "file_path": f["file_path"],
            "file_extension": f["file_extension"],
            "file_size": f["file_size"],
            "content_hash": f["content_hash"],
            "privacy_mode": f["privacy_mode"],
            "category_id": cat["id"],
            "category": cat_name,
            "subcategory": sub_name,
            "similarity_score": f["similarity_score"],
            "score_margin": f["score_margin"],
            "top_suggestions_json": json.dumps(f["top_suggestions"]),
            "classification_status": "manual_override",
            "sensitive_flag": 1 if f["sensitive_flag"] else 0,
            "sensitive_types_json": json.dumps(f["sensitive_types"]),
            "sensitive_approved": 1 if f["sensitive_approved"] else 0,
            "user_correction_flag": 1,
            "last_modified_ts": f["last_modified_ts"],
            "last_classification_ts": time.time(),
            "model_version": settings["model_version"],
            "error_message": "",
        }
    )
    return {"ok": True, "file": updated}


@app.post("/recategorize")
def recategorize(body: RecategorizeInput) -> Dict[str, Any]:
    f = db.get_file(body.file_id)
    if not f:
        raise HTTPException(status_code=404, detail="File record not found")
    rec = categorize_single_file(
        file_path=f["file_path"],
        filename=f["original_filename"],
        file_size=f["file_size"],
        last_modified_ts=f["last_modified_ts"],
        force=body.force,
        sensitive_override=body.sensitive_override,
        enforce_path_auth=os.path.exists(f["file_path"]),
    )
    return {"ok": True, "file": rec}


@app.post("/privacy/approve")
def privacy_approve(body: PrivacyApproveInput) -> Dict[str, Any]:
    f = db.get_file(body.file_id)
    if not f:
        raise HTTPException(status_code=404, detail="File record not found")
    if not body.approve:
        return {"ok": True, "file": f}
    rec = categorize_single_file(
        file_path=f["file_path"],
        filename=f["original_filename"],
        file_size=f["file_size"],
        last_modified_ts=f["last_modified_ts"],
        force=True,
        sensitive_override=True,
        enforce_path_auth=os.path.exists(f["file_path"]),
    )
    return {"ok": True, "file": rec}


@app.get("/settings")
def get_settings() -> Dict[str, Any]:
    return {"ok": True, "settings": db.get_settings()}


@app.put("/settings")
def put_settings(body: SettingsUpdate) -> Dict[str, Any]:
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    if "privacy_mode" in updates and updates["privacy_mode"] not in VALID_PRIVACY_MODES:
        raise HTTPException(status_code=400, detail="Invalid privacy_mode")
    return {"ok": True, "settings": db.update_settings(updates)}


@app.delete("/personalization")
def delete_personalization() -> Dict[str, Any]:
    cleared = db.clear_personalization_history()
    return {"ok": True, "cleared": cleared}
