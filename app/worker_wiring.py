"""Worker assembly and lifecycle wiring, separated from HTTP app setup."""
from __future__ import annotations

import importlib
from typing import Any


def build_workers(cfg: Any, key: bytes | None) -> dict[str, Any]:
    """Instantiate all background workers and caches for FastAPI app.state."""
    thumb_mod = importlib.import_module("app.thumb_cache")
    warmup_mod = importlib.import_module("app.studio_warmup")
    edit_mod = importlib.import_module("app.editor")
    studio_mod = importlib.import_module("app.studio")
    proxy_mod = importlib.import_module("app.proxy")
    dl_mod = importlib.import_module("app.downloader")
    ingest_mod = importlib.import_module("app.ingest")
    sem_mod = importlib.import_module("app.semantic_search")
    ai_mod = importlib.import_module("app.ai_search")

    thumb_cache = thumb_mod.ThumbLRUCache()
    studio_warmup = warmup_mod.StudioWarmupCache(cfg, key)
    edit_worker = edit_mod.EditWorker(cfg, key, thumb_cache=thumb_cache, warmup_cache=studio_warmup)
    studio_worker = studio_mod.StudioWorker(cfg, key, warmup_cache=studio_warmup)
    proxy_worker = proxy_mod.ProxyWorker(cfg, key)
    download_worker = dl_mod.DownloadWorker(cfg, key)
    ingest_worker = ingest_mod.IngestWorker(cfg, key)
    semantic_service = sem_mod.SemanticSearchService(cfg, key)
    ai_engine = ai_mod.AISearchEngine(cfg, key)

    edit_worker.ai_engine = ai_engine
    edit_worker.semantic_service = semantic_service

    def _on_media_ingested(_mid: Any, _uid: Any) -> None:
        proxy_mod.notify_proxy_workers(str(_mid) if _mid else None)
        semantic_service.notify()
        if _uid is not None:
            ai_engine.notify_owner(int(_uid))

    download_worker.set_on_media_ingested(_on_media_ingested)

    return {
        "thumb_cache": thumb_cache,
        "studio_warmup": studio_warmup,
        "edit_worker": edit_worker,
        "studio_worker": studio_worker,
        "proxy_worker": proxy_worker,
        "download_worker": download_worker,
        "ingest_worker": ingest_worker,
        "semantic_service": semantic_service,
        "ai_engine": ai_engine,
    }
