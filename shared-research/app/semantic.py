"""Lightweight offline ONNX semantic similarity via FastEmbed (no PyTorch/GPU)."""

from __future__ import annotations

import gc
import logging
import os
import threading
import time
from typing import Any

import numpy as np

logger = logging.getLogger("shared-research.semantic")

DEFAULT_MODEL = os.getenv("FASTEMBED_MODEL", "BAAI/bge-small-en-v1.5")
CACHE_DIR = os.getenv("FASTEMBED_CACHE_PATH", "/app/.cache/fastembed")
IDLE_UNLOAD_SEC = int(os.getenv("FASTEMBED_IDLE_UNLOAD_SEC", "900"))

_model: Any = None
_model_lock = threading.Lock()
_load_failed = False
_last_used_at: float = 0.0
_unload_timer: threading.Timer | None = None


def _schedule_idle_unload() -> None:
    """Schedule releasing the ~200MB ONNX model after IDLE_UNLOAD_SEC of inactivity."""
    global _unload_timer
    if IDLE_UNLOAD_SEC <= 0:
        return
    if _unload_timer is not None:
        _unload_timer.cancel()
    timer = threading.Timer(IDLE_UNLOAD_SEC, unload_if_idle)
    timer.daemon = True
    timer.start()
    _unload_timer = timer


def unload_if_idle() -> None:
    global _model, _unload_timer
    with _model_lock:
        if _model is None:
            return
        if time.monotonic() - _last_used_at < max(60, IDLE_UNLOAD_SEC - 5):
            _schedule_idle_unload()
            return
        logger.info("Unloading idle FastEmbed ONNX model to reclaim RAM.")
        _model = None
        _unload_timer = None
        gc.collect()


def get_embedding_model() -> Any | None:
    """Lazy-load FastEmbed ONNX model once per process (auto-unloads when idle)."""
    global _model, _load_failed, _last_used_at
    if _model is not None:
        _last_used_at = time.monotonic()
        return _model
    if _load_failed:
        return None
    with _model_lock:
        if _model is not None:
            _last_used_at = time.monotonic()
            return _model
        if _load_failed:
            return None
        try:
            from fastembed import TextEmbedding

            logger.info("Loading FastEmbed ONNX model '%s' (cache=%s, threads=1)...", DEFAULT_MODEL, CACHE_DIR)
            _model = TextEmbedding(
                model_name=DEFAULT_MODEL,
                cache_dir=CACHE_DIR,
                threads=1,
            )
            _last_used_at = time.monotonic()
            _schedule_idle_unload()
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
