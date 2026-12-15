"""Lightweight offline ONNX semantic similarity via FastEmbed (no PyTorch/GPU)."""

from __future__ import annotations

import logging
import os
import threading
from typing import Any

import numpy as np

logger = logging.getLogger("shared-research.semantic")

DEFAULT_MODEL = os.getenv("FASTEMBED_MODEL", "BAAI/bge-small-en-v1.5")
CACHE_DIR = os.getenv("FASTEMBED_CACHE_PATH", "/app/.cache/fastembed")

_model: Any = None
_model_lock = threading.Lock()
_load_failed = False


def get_embedding_model() -> Any | None:
    """Lazy-load FastEmbed ONNX model once per process."""
    global _model, _load_failed
    if _model is not None:
        return _model
    if _load_failed:
        return None
    with _model_lock:
        if _model is not None:
            return _model
        if _load_failed:
            return None
        try:
            from fastembed import TextEmbedding

            logger.info("Loading FastEmbed ONNX model '%s' (cache=%s)...", DEFAULT_MODEL, CACHE_DIR)
            _model = TextEmbedding(
                model_name=DEFAULT_MODEL,
                cache_dir=CACHE_DIR,
                threads=2,
            )
            logger.info("FastEmbed ONNX model '%s' ready.", DEFAULT_MODEL)
            return _model
        except Exception as exc:
            _load_failed = True
            logger.warning("FastEmbed unavailable, falling back to lexical-only relevance: %s", exc)
            return None


def compute_similarities(anchor_text: str, candidate_texts: list[str]) -> list[float] | None:
    """
    Compute cosine similarity [0.0 .. 1.0] between anchor_text and each candidate_text
    in a single batched ONNX inference pass. Returns None if model unavailable.
    """
    if not anchor_text.strip() or not candidate_texts:
        return []
    model = get_embedding_model()
    if model is None:
        return None
    try:
        inputs = [anchor_text[:1000]] + [c[:1000] for c in candidate_texts]
        vecs = list(model.embed(inputs))
        if len(vecs) != len(inputs):
            return None
        anchor_vec = np.asarray(vecs[0], dtype=np.float32)
        anchor_norm = float(np.linalg.norm(anchor_vec))
        if anchor_norm <= 1e-8:
            return [0.0] * len(candidate_texts)
        anchor_vec = anchor_vec / anchor_norm

        scores: list[float] = []
        for raw in vecs[1:]:
            v = np.asarray(raw, dtype=np.float32)
            v_norm = float(np.linalg.norm(v))
            if v_norm <= 1e-8:
                scores.append(0.0)
            else:
                sim = float(np.dot(anchor_vec, v / v_norm))
                scores.append(max(0.0, min(1.0, sim)))
        return scores
    except Exception as exc:
        logger.warning("FastEmbed similarity inference failed: %s", exc)
        return None
