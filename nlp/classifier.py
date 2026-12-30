"""Embedding-based document classification using all-MiniLM-L6-v2 and cosine similarity."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from sentence_transformers import SentenceTransformer
from sklearn.metrics.pairwise import cosine_similarity

from database import CategoryDatabase
from preprocessor import chunk_text, tokenize_filename


@dataclass
class CategoryTarget:
    id: str
    category: str
    subcategory: str
    text_for_embedding: str


@dataclass
class ClassificationOutput:
    category_id: str
    category: str
    subcategory: str
    similarity_score: float
    score_margin: float
    status: str  # auto_categorized | needs_review | uncategorized
    top_suggestions: List[Dict[str, Any]]
    doc_embedding: Optional[np.ndarray] = None


class EmbeddingClassifier:
    """Loads all-MiniLM-L6-v2 once, caches category embeddings, and classifies via cosine similarity."""

    _model_lock = threading.Lock()
    _shared_model: Optional[SentenceTransformer] = None

    def __init__(self, db: CategoryDatabase, model_name: str = "all-MiniLM-L6-v2") -> None:
        self.db = db
        self.model_name = model_name
        self._cache_lock = threading.Lock()
        self._targets: List[CategoryTarget] = []
        self._target_embeddings: Optional[np.ndarray] = None

    def get_model(self) -> SentenceTransformer:
        with self._model_lock:
            if self._shared_model is None:
                self._shared_model = SentenceTransformer(self.model_name)
            return self._shared_model

    def invalidate_cache(self) -> None:
        with self._cache_lock:
            self._targets = []
            self._target_embeddings = None

    def _ensure_category_embeddings(self) -> Tuple[List[CategoryTarget], np.ndarray]:
        with self._cache_lock:
            if self._target_embeddings is not None and self._targets:
                return self._targets, self._target_embeddings

            rows = self.db.list_categories()
            by_id = {r["id"]: r for r in rows}
            targets: List[CategoryTarget] = []

            for r in rows:
                # Classify into leaf subcategories (or standalone custom top-level categories with no children)
                if r["id"] == "others-uncategorized" or r["id"] == "others":
                    continue
                if r["parent_id"] is not None:
                    parent = by_id.get(r["parent_id"])
                    parent_name = parent["name"] if parent else "General"
                    desc = r["description"] or r["name"]
                    prompt = f"{parent_name} - {r['name']}: {desc}"
                    targets.append(
                        CategoryTarget(
                            id=r["id"],
                            category=parent_name,
                            subcategory=r["name"],
                            text_for_embedding=prompt,
                        )
                    )
                else:
                    has_children = any(c["parent_id"] == r["id"] for c in rows)
                    if not has_children:
                        desc = r["description"] or r["name"]
                        prompt = f"{r['name']}: {desc}"
                        targets.append(
                            CategoryTarget(
                                id=r["id"],
                                category=r["name"],
                                subcategory=r["name"],
                                text_for_embedding=prompt,
                            )
                        )

            model = self.get_model()
            texts = [t.text_for_embedding for t in targets]
            embs = model.encode(texts, normalize_embeddings=True, show_progress_bar=False)
            self._targets = targets
            self._target_embeddings = np.asarray(embs, dtype=np.float32)
            return self._targets, self._target_embeddings

    def encode_document(self, content_text: str, filename: str, file_path: str = "") -> Tuple[Optional[np.ndarray], np.ndarray]:
        """Return (mean_doc_embedding, chunk_embeddings) for content + metadata."""
        model = self.get_model()
        chunks = chunk_text(content_text)
        meta_text = tokenize_filename(filename, file_path)

        if chunks:
            chunk_embs = np.asarray(
                model.encode(chunks, normalize_embeddings=True, batch_size=16, show_progress_bar=False),
                dtype=np.float32,
            )
            mean_emb = chunk_embs.mean(axis=0)
            norm = np.linalg.norm(mean_emb)
            if norm > 0:
                mean_emb = mean_emb / norm
            return mean_emb, chunk_embs

        meta_emb = np.asarray(
            model.encode([meta_text or filename], normalize_embeddings=True, show_progress_bar=False),
            dtype=np.float32,
        )
        return meta_emb[0], meta_emb

    def classify(
        self,
        filename: str,
        content_text: str = "",
        file_path: str = "",
        metadata_only: bool = False,
    ) -> ClassificationOutput:
        targets, target_embs = self._ensure_category_embeddings()
        settings = self.db.get_settings()
        auto_th = settings["auto_threshold"]
        margin_th = settings["margin_threshold"]
        review_th = settings["review_threshold"]
        personalization = settings["personalization_enabled"]

        model = self.get_model()
        meta_text = tokenize_filename(filename, file_path) or filename
        meta_emb = np.asarray(
            model.encode([meta_text], normalize_embeddings=True, show_progress_bar=False),
            dtype=np.float32,
        )
        meta_sims = cosine_similarity(meta_emb, target_embs)[0]

        chunks = [] if metadata_only else chunk_text(content_text)
        if chunks:
            chunk_embs = np.asarray(
                model.encode(chunks, normalize_embeddings=True, batch_size=16, show_progress_bar=False),
                dtype=np.float32,
            )
            sim_matrix = cosine_similarity(chunk_embs, target_embs)  # (num_chunks, num_targets)
            # Aggregate chunk similarities: prioritize strongest matching chunks
            max_sims = sim_matrix.max(axis=0)
            if sim_matrix.shape[0] > 1:
                sorted_sims = np.sort(sim_matrix, axis=0)
                top2_mean = sorted_sims[-2:, :].mean(axis=0)
                content_sims = 0.70 * max_sims + 0.30 * top2_mean
            else:
                content_sims = max_sims

            # Content dominates; filename/extension acts as supplementary signal
            combined_sims = 0.90 * content_sims + 0.10 * meta_sims

            doc_emb = chunk_embs.mean(axis=0)
            norm = np.linalg.norm(doc_emb)
            if norm > 0:
                doc_emb = doc_emb / norm
        else:
            combined_sims = meta_sims
            doc_emb = meta_emb[0]

        # Optional KNN similarity boost from user feedback (when personalization is enabled)
        if personalization and doc_emb is not None:
            fb_rows = self.db.get_feedback_embeddings()
            if fb_rows:
                fb_vecs = []
                fb_labels = []
                for cat, subcat, blob in fb_rows:
                    vec = np.frombuffer(blob, dtype=np.float32)
                    if vec.shape == doc_emb.shape:
                        fb_vecs.append(vec)
                        fb_labels.append((cat, subcat))
                if fb_vecs:
                    fb_mat = np.vstack(fb_vecs)
                    fb_sims = cosine_similarity(doc_emb.reshape(1, -1), fb_mat)[0]
                    top_k_idx = np.argsort(fb_sims)[::-1][:3]
                    for idx_k in top_k_idx:
                        sim_val = float(fb_sims[idx_k])
                        if sim_val >= 0.45:
                            fb_cat, fb_sub = fb_labels[idx_k]
                            for t_idx, t in enumerate(targets):
                                if t.category == fb_cat and t.subcategory == fb_sub:
                                    combined_sims[t_idx] = max(combined_sims[t_idx], 0.65 * combined_sims[t_idx] + 0.35 * sim_val)

        ranked_indices = np.argsort(combined_sims)[::-1]
        top3: List[Dict[str, Any]] = []
        for idx in ranked_indices[:3]:
            t = targets[int(idx)]
            top3.append(
                {
                    "category_id": t.id,
                    "category": t.category,
                    "subcategory": t.subcategory,
                    "similarity_score": round(float(combined_sims[int(idx)]), 4),
                }
            )

        best = top3[0]
        second_score = top3[1]["similarity_score"] if len(top3) > 1 else 0.0
        best_score = best["similarity_score"]
        margin = round(best_score - second_score, 4)

        if best_score >= auto_th and margin >= margin_th:
            return ClassificationOutput(
                category_id=best["category_id"],
                category=best["category"],
                subcategory=best["subcategory"],
                similarity_score=best_score,
                score_margin=margin,
                status="auto_categorized",
                top_suggestions=top3,
                doc_embedding=doc_emb,
            )
        if best_score >= review_th:
            return ClassificationOutput(
                category_id=best["category_id"],
                category=best["category"],
                subcategory=best["subcategory"],
                similarity_score=best_score,
                score_margin=margin,
                status="needs_review",
                top_suggestions=top3,
                doc_embedding=doc_emb,
            )

        return ClassificationOutput(
            category_id="others-uncategorized",
            category="Others",
            subcategory="Uncategorized",
            similarity_score=best_score,
            score_margin=margin,
            status="uncategorized",
            top_suggestions=top3,
            doc_embedding=doc_emb,
        )
