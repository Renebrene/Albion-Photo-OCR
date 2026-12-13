from __future__ import annotations

import argparse
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial
from pathlib import Path

from app.core.config import settings
from app.core.embedder import SceneEmbedder
from app.core.errors import redact_absolute_paths
from app.core.parallel import bounded_submit, default_window
from app.core.fingerprint import FingerprintManager
from app.core.scene_analyzer import CompactDescriptor
from app.dino.database import (
    DinoWorkItem,
    MAX_CANDIDATES,
    abort_batch,
    finish_batch,
    get_batch,
    get_batch_items,
    requeue_interrupted_batch_runs,
    save_failure,
    save_success,
    start_batch,
    start_run,
)


HIGH_SCORE = 0.90
PROBABLE_SCORE = 0.80
HIGH_MARGIN = 0.03
PROBABLE_MARGIN = 0.015
DINO_THRESHOLD = 0.65


def default_workers() -> int:
    from app.dino import config as dino_config

    return dino_config.default_workers()


def resolve_batch(batch: int | None = None) -> int:
    """Resolve the DINO embedding batch size (images per forward pass)."""

    if batch is None:
        batch = settings.dino_batch

    if batch < 1:
        raise ValueError("batch must be >= 1")

    return batch


def resolve_workers(workers: int | None = None) -> int:
    """
    Resolve the DINO worker count.

    Explicit value wins; otherwise the «Сортировка» tab setting
    (``dino_workers`` in app_settings, then SCENE_DINO_WORKERS, then half
    the cores). Explicit 0 also means automatic half-CPU.
    """

    if workers is None:
        from app.dino import config as dino_config

        return dino_config.resolve_workers_setting()

    if workers == 0:
        workers = default_workers()

    if workers < 1:
        raise ValueError("workers must be >= 1")

    return workers


def resolve_device(device: str | None = None) -> str:
    """
    Resolve the DINO device: ``cpu`` | ``gpu`` | ``both``.

    Explicit value wins; otherwise the settings store/env (``SCENE_DINO_DEVICE``)
    is used. ``both`` without a working CUDA card degrades to ``cpu`` so an
    opt-in experiment cannot break sorting on a CPU-only machine.
    """

    from app.dino import config as dino_config

    if device is None:
        device = dino_config.resolve_device()

    value = str(device).strip().lower()

    if value not in {"cpu", "gpu", "both"}:
        raise ValueError("device must be one of: cpu, gpu, both")

    if value in {"gpu", "both"} and not dino_config.cuda_available():
        return "cpu"

    return value


def confidence_status(score: float, margin: float) -> tuple[str, str]:
    if score >= HIGH_SCORE and margin >= HIGH_MARGIN:
        return "HIGH", "CONFIDENT"

    if score >= PROBABLE_SCORE and margin >= PROBABLE_MARGIN:
        return "PROBABLE", "PROBABLE_MATCH"

    if score >= PROBABLE_SCORE:
        return "AMBIGUOUS", "AMBIGUOUS"

    return "NO_MATCH", "NO_MATCH"


def compare_loaded(
    query_global,
    query_environment,
    query_color,
    query_spatial,
    data,
) -> dict:
    centroid = data["centroid"]

    global_score = float(query_global @ centroid)

    image_scores = data["embeddings"] @ query_global
    best_index = int(image_scores.argmax())
    best_image_score = float(image_scores[best_index])

    image_names = data["metadata"].get("image_names", [])
    best_image = (
        image_names[best_index]
        if best_index < len(image_names)
        else None
    )

    def descriptor_similarity(query, references):
        scores = references @ query
        k = max(3, int(len(scores) * 0.10))
        k = min(k, len(scores))
        if k <= 0:
            return 0.0
        top_scores = sorted(
            (float(value) for value in scores),
            reverse=True,
        )[:k]
        return float(sum(top_scores) / len(top_scores))

    environment_score = descriptor_similarity(
        query_environment,
        data["environment_embeddings"],
    )

    color_score = descriptor_similarity(
        query_color,
        data["color_embeddings"],
    )

    spatial_score = descriptor_similarity(
        query_spatial,
        data["spatial_embeddings"],
    )

    final_score = (
        0.40 * global_score
        + 0.35 * environment_score
        + 0.00 * color_score
        + 0.25 * spatial_score
    )

    return {
        "score": float(final_score),
        "global": global_score,
        "environment": environment_score,
        "color": color_score,
        "spatial": spatial_score,
        "best_image": best_image,
        "best_image_score": best_image_score,
    }


class DinoRunner:
    """
    DINO v3.3 batch execution point.

    Device is chosen by ``app.dino.config`` (``cpu`` by default). ``gpu`` is
    opt-in and falls back to CPU when CUDA is unavailable; ``both`` is handled
    by ``run_batch``, which splits the batch between one GPU and one CPU
    runner.

    A batch is created separately and has fixed membership.
    Each completed photo is written to PostgreSQL immediately.
    """

    def __init__(self, workers: int = 1, device: str | None = None):
        self.workers = max(1, int(workers))

        from app.dino import config as dino_config

        requested = str(device or dino_config.resolve_device()).strip().lower()

        if requested == "both":
            requested = "cpu"

        if requested == "gpu" and not dino_config.cuda_available():
            print("[DINO Runner] CUDA is not available; falling back to CPU")
            requested = "cpu"

        if requested not in {"cpu", "gpu"}:
            requested = "cpu"

        self.device = requested
        # `gpu` — публичное имя режима; torch/device ожидает `cuda`.
        settings_device = "cuda" if requested == "gpu" else requested
        self.runner_settings = replace(settings, device=settings_device)
        # Совместимость: старые скрипты/тесты обращаются к cpu_settings.
        self.cpu_settings = self.runner_settings

        print(f"[DINO Runner] CPU workers={self.workers}")
        print(f"[DINO Runner] device={self.device}")
        print(f"[DINO Runner] torch_device={self.runner_settings.device}")
        print(f"[DINO Runner] model={self.runner_settings.model_name}")

        self.embedder = SceneEmbedder(self.runner_settings)

        self.manager = FingerprintManager(
            self.runner_settings,
            self.embedder,
        )

        # PCA whitening: loaded lazily on first access (tests create
        # instances via object.__new__ that bypasses __init__).
        self._pca = None

        self.fingerprints = self._load_fingerprints()

    @property
    def pca(self):
        """Lazily-initialised PCA whitening transform.

        Tests that create instances via ``object.__new__`` skip ``__init__``,
        so ``_pca`` may not exist — return inactive PCA in that case.
        """

        if not hasattr(self, "_pca") or self._pca is None:
            try:
                from app.fingerprint.pca import load_pca

                self._pca = load_pca()

                if self._pca.active:
                    print(f"[DINO Runner] PCA=active (v{self._pca.version}, "
                          f"{self._pca.fingerprint_count} fingerprints)")
            except Exception as exc:
                print(f"[DINO Runner] PCA not available: {exc}")
                from app.fingerprint.pca import PcaTransform

                self._pca = PcaTransform()

        return self._pca

    def _load_fingerprints(self):
        from app.api.fingerprints import active_fingerprint_ids

        # Hidden/archived fingerprints stay on disk but must not take part in
        # DINO ranking. None means the registry is unavailable -> old behaviour.
        active = active_fingerprint_ids()
        loaded = []

        for metadata in self.manager.list_fingerprints():
            fingerprint_id = metadata.get("id")

            if not fingerprint_id:
                continue

            if active is not None and str(fingerprint_id) not in active:
                print(
                    f"[DINO Runner] SKIP hidden fingerprint "
                    f"{fingerprint_id}"
                )
                continue

            try:
                data = self.manager.load(fingerprint_id)
            except (FileNotFoundError, ValueError, OSError) as exc:
                print(
                    f"[DINO Runner] SKIP fingerprint "
                    f"{fingerprint_id}: {exc}"
                )
                continue

            if (
                data.get("metadata", {}).get("version")
                not in FingerprintManager.SUPPORTED_VERSIONS
            ):
                continue

            if data["embeddings"].shape[1] != 768:
                continue

            loaded.append((str(fingerprint_id), data))

        if not loaded:
            raise ValueError(
                "No compatible v3.3/v3.5 / 768D active fingerprints found."
            )

        print(
            "[DINO Runner] Fingerprints: "
            + ", ".join(
                fingerprint_id
                for fingerprint_id, _ in loaded
            )
        )

        # Apply PCA whitening to centroids and embeddings of all fingerprints
        # so the per-comparison hot path (_rank → compare_loaded) has zero
        # overhead from the transformation.
        if self.pca.active and self.pca.mean is not None and self.pca.whiten is not None:
            for i, (fingerprint_id, data) in enumerate(loaded):
                # Work on a shallow copy so the original on-disk data is
                # never mutated.
                data = dict(data)

                centroid = self.pca.transform(data["centroid"].reshape(1, -1))
                data["centroid"] = centroid.flatten()

                data["embeddings"] = self.pca.transform(data["embeddings"])
                data["centroid"] = data["embeddings"].mean(axis=0)

                loaded[i] = (fingerprint_id, data)

        return loaded

    def _rank(
        self,
        query_global,
        query_environment,
        query_color,
        query_spatial,
        photo_id: str,
    ) -> dict:
        """Score, rank and finalize one query against all fingerprints."""

        ranked = []

        for fingerprint_id, data in self.fingerprints:
            result = compare_loaded(
                query_global=query_global,
                query_environment=query_environment,
                query_color=query_color,
                query_spatial=query_spatial,
                data=data,
            )

            ranked.append(
                {
                    "id": fingerprint_id,
                    "score": result["score"],
                    "global": result["global"],
                    "environment": result["environment"],
                    "color": result["color"],
                    "spatial": result["spatial"],
                    "best_image": result["best_image"],
                    "best_image_score": result["best_image_score"],
                }
            )

        ranked.sort(
            key=lambda candidate: candidate["score"],
            reverse=True,
        )
        ranked = ranked[:MAX_CANDIDATES]

        if not ranked:
            raise ValueError(
                f"No DINO candidates for {photo_id}"
            )

        best_score = float(ranked[0]["score"])
        second_score = (
            float(ranked[1]["score"])
            if len(ranked) > 1
            else 0.0
        )
        margin = best_score - second_score

        confidence, status = confidence_status(
            best_score,
            margin,
        )

        best_id = (
            ranked[0]["id"]
            if best_score >= DINO_THRESHOLD
            else None
        )

        return {
            "best_id": best_id,
            "score": best_score,
            "second_score": second_score,
            "margin": margin,
            "confidence": confidence,
            "status": status,
            "candidates": ranked,
        }

    def _input_path(self, item: DinoWorkItem) -> Path:
        """
        Read the MIDDLE preview when it exists, else the original.

        The model resizes to 518/128 px anyway; decoding a 1280 px WebP is
        about twice as fast as a full-size JPEG (docs/dino_preview_experiment.md).
        A missing preview is normal for a fresh ingest and never blocks a batch.
        """

        from app.preview.lookup import dino_input_path

        return dino_input_path(
            item.photo_id,
            item.source_path,
            use_preview=getattr(self.cpu_settings, "dino_use_preview", True),
        )

    def _query_descriptors(self, path: Path):
        image = CompactDescriptor._load(path)

        return CompactDescriptor.all_from_image(image)

    def recognize_one(self, item: DinoWorkItem) -> dict:
        started = time.perf_counter()
        path = self._input_path(item)

        query_global = self.embedder.embed_paths([path])[0]
        query_environment, query_color, query_spatial = (
            self._query_descriptors(path)
        )

        result = self._rank(
            query_global,
            query_environment,
            query_color,
            query_spatial,
            item.photo_id,
        )
        result["time_sec"] = time.perf_counter() - started

        return result

    def recognize_many(self, items: list[DinoWorkItem]) -> list[dict]:
        """
        Recognize several photos, embedding them in one batched DINO forward.

        The image batches are independent, so results must match recognize_one
        (verified by tests); batching mainly amortizes per-call overhead.
        """

        if not items:
            return []

        paths = [self._input_path(item) for item in items]
        embed_started = time.perf_counter()
        query_globals = self.embedder.embed_paths(paths)
        # Embed считается частью времени фото и делится поровну: раньше
        # time_sec батч-пути не включал embed вообще (только дескрипторы
        # и ранжирование), из-за чего dino_time_sec между путями был
        # несопоставим (0.025с против 0.20с при той же работе).
        embed_per_item = (time.perf_counter() - embed_started) / len(items)

        results = []

        for item, query_global, path in zip(items, query_globals, paths):
            item_started = time.perf_counter()

            query_environment, query_color, query_spatial = (
                self._query_descriptors(path)
            )

            result = self._rank(
                query_global,
                query_environment,
                query_color,
                query_spatial,
                item.photo_id,
            )
            result["time_sec"] = (
                time.perf_counter() - item_started + embed_per_item
            )

            results.append(result)

        return results


def _save_result(run_id: int, result: dict) -> None:
    """Persist one successful DINO result (shared by both run modes)."""

    save_success(
        run_id,
        best_id=result["best_id"],
        score=result["score"],
        second_score=result["second_score"],
        margin=result["margin"],
        confidence=result["confidence"],
        status=result["status"],
        dino_time_sec=result["time_sec"],
        candidates=result["candidates"],
    )


def _process_item(runner: DinoRunner, item: DinoWorkItem) -> tuple[DinoWorkItem, dict]:
    run_item = start_run(item.run_id)

    started = time.perf_counter()

    try:
        result = runner.recognize_one(run_item)

        _save_result(run_item.run_id, result)

        return run_item, result

    except Exception as exc:
        save_failure(
            run_item.run_id,
            error_message=redact_absolute_paths(repr(exc)),
            dino_time_sec=time.perf_counter() - started,
        )
        raise


def _run_batched(
    runner: DinoRunner,
    items: list[DinoWorkItem],
    batch_size: int,
    *,
    control=None,
) -> tuple[int, int]:
    """
    Process items in batched embedding chunks, single-threaded.

    If a whole chunk fails, it falls back to per-item processing so one bad
    image cannot lose the rest of the chunk.
    """

    processed = 0
    failed = 0
    total = len(items)

    for start in range(0, total, batch_size):
        if control is not None:
            control(processed + failed, total, "dino")

        chunk = items[start:start + batch_size]

        started_runs: list[DinoWorkItem] = []

        for item in chunk:
            try:
                started_runs.append(start_run(item.run_id))
            except Exception as exc:
                failed += 1
                print(f"[DINO Runner] FAILED {item.photo_id}: {exc}")

        if not started_runs:
            continue

        try:
            results = runner.recognize_many(started_runs)
        except Exception as exc:
            print(
                f"[DINO Runner] batch of {len(started_runs)} failed "
                f"({exc}); falling back per item"
            )

            for item in started_runs:
                try:
                    result = runner.recognize_one(item)
                    _save_result(item.run_id, result)
                    processed += 1
                    print(
                        f"[DINO Runner] DONE {processed}/{total} "
                        f"{item.photo_id} score={result['score']:.4f} "
                        f"time={result['time_sec']:.2f}s"
                    )
                except Exception as item_exc:
                    failed += 1
                    save_failure(
                        item.run_id,
                        error_message=redact_absolute_paths(repr(item_exc)),
                        dino_time_sec=0.0,
                    )
                    print(f"[DINO Runner] FAILED {item.photo_id}: {item_exc}")

                if control is not None:
                    control(processed + failed, total, "dino")

            continue

        for item, result in zip(started_runs, results):
            try:
                _save_result(item.run_id, result)
                processed += 1
                print(
                    f"[DINO Runner] DONE {processed}/{total} "
                    f"{item.photo_id} score={result['score']:.4f} "
                    f"time={result['time_sec']:.2f}s"
                )
            except Exception as exc:
                failed += 1
                print(f"[DINO Runner] FAILED {item.photo_id}: {exc}")

            if control is not None:
                control(processed + failed, total, "dino")

    return processed, failed


def _execute_items(
    runner: DinoRunner,
    items: list[DinoWorkItem],
    batch_size: int,
    *,
    control=None,
) -> tuple[int, int]:
    """Run one partition with one runner (shared by single/dual device paths)."""

    processed = 0
    failed = 0
    total = len(items)

    if runner.workers == 1 and batch_size > 1:
        return _run_batched(runner, items, batch_size, control=control)

    if runner.workers == 1:
        for item in items:
            if control is not None:
                control(processed + failed, total, "dino")

            try:
                run_item, result = _process_item(runner, item)
                processed += 1
                print(
                    f"[DINO Runner] DONE {processed}/{total} "
                    f"{run_item.photo_id} score={result['score']:.4f} "
                    f"time={result['time_sec']:.2f}s"
                )
            except Exception as exc:
                failed += 1
                print(f"[DINO Runner] FAILED {item.photo_id}: {exc}")

            if control is not None:
                control(processed + failed, total, "dino")

        return processed, failed

    worker = partial(_process_item, runner)

    with ThreadPoolExecutor(max_workers=runner.workers) as executor:
        # The bounded window caps post-cancel in-flight work at ~2x
        # workers. The coordinator checks control as each future ends;
        # no new future is submitted after a pause/cancel is observed.
        for item, future in bounded_submit(
            executor,
            worker,
            items,
            window=default_window(runner.workers),
        ):
            try:
                run_item, result = future.result()
                processed += 1
                print(
                    f"[DINO Runner] DONE {processed}/{total} "
                    f"{run_item.photo_id} score={result['score']:.4f} "
                    f"time={result['time_sec']:.2f}s"
                )
            except Exception as exc:
                failed += 1
                print(f"[DINO Runner] FAILED {item.photo_id}: {exc}")

            if control is not None:
                control(processed + failed, total, "dino")

    return processed, failed


def _execute_dual_device(
    items: list[DinoWorkItem],
    *,
    workers: int,
    batch_size: int,
    control=None,
    gpu_ratio: float = 0.5,
) -> tuple[int, int]:
    """
    CPU+GPU: доля кадров `gpu_ratio` — GPU, остальное — CPU, параллельно.

    Оба раннера пишут результаты в БД независимо; прогресс складывается из
    двух счётчиков, чтобы полоса не «прыгала» назад. `gpu_ratio=0.75` отдаёт
    75% фото сразу GPU, `0.5` — равное деление.
    """

    import threading

    ratio = max(0.0, min(1.0, float(gpu_ratio or 0.0)))
    gpu_count = int(round(len(items) * ratio))
    gpu_count = max(0, min(len(items), gpu_count))
    gpu_items = items[:gpu_count]
    cpu_items = items[gpu_count:]

    gpu_runner = DinoRunner(workers=1, device="gpu")
    cpu_runner = DinoRunner(workers=max(1, int(workers)), device="cpu")

    progress = {"gpu": 0, "cpu": 0}
    progress_lock = threading.Lock()

    def partition_control(key: str):
        def callback(done: int, _partition_total: int, stage: str) -> None:
            with progress_lock:
                progress[key] = max(progress[key], int(done))
                current = min(len(items), progress["gpu"] + progress["cpu"])

            if control is not None:
                control(current, len(items), stage)

        return callback

    with ThreadPoolExecutor(max_workers=2) as executor:
        gpu_future = executor.submit(
            _execute_items,
            gpu_runner,
            gpu_items,
            batch_size,
            control=partition_control("gpu"),
        )
        cpu_future = executor.submit(
            _execute_items,
            cpu_runner,
            cpu_items,
            batch_size,
            control=partition_control("cpu"),
        )

        gpu_processed, gpu_failed = gpu_future.result()
        cpu_processed, cpu_failed = cpu_future.result()

    return gpu_processed + cpu_processed, gpu_failed + cpu_failed


def run_batch(
    batch_id: int,
    workers: int | None = None,
    limit: int | None = None,
    batch_size: int | None = None,
    *,
    device: str | None = None,
    control=None,
    recover_running: bool = False,
    gpu_ratio: float | None = None,
):
    workers = resolve_workers(workers)
    batch_size = resolve_batch(batch_size)
    device = resolve_device(device)

    from app.dino import config as dino_config

    resolved_gpu_ratio = dino_config.resolve_gpu_ratio(gpu_ratio)

    batch = get_batch(batch_id)

    if batch is None:
        raise ValueError(
            f"DINO batch {batch_id} not found"
        )

    if batch.status not in {"PENDING", "RUNNING"}:
        raise ValueError(
            f"DINO batch {batch_id} cannot run from "
            f"status {batch.status}"
        )

    if recover_running and batch.status == "RUNNING":
        requeue_interrupted_batch_runs(batch_id)

    items = get_batch_items(batch_id)

    if not items:
        raise ValueError(
            f"DINO batch {batch_id} has no PENDING items"
        )

    if limit is not None:
        limit = int(limit)
        if limit < 1:
            raise ValueError("limit must be >= 1")
        items = items[:limit]

    print()
    print("=" * 70)
    print(f"[DINO Runner] BATCH {batch.batch_id}")
    print(f"[DINO Runner] type={batch.run_type}")
    print(f"[DINO Runner] status={batch.status}")
    print(f"[DINO Runner] pending_selected={len(items)}")
    print(f"[DINO Runner] workers={max(1, int(workers))}")
    print(f"[DINO Runner] batch={batch_size}")
    print(f"[DINO Runner] device={device}")
    print(f"[DINO Runner] gpu_ratio={resolved_gpu_ratio if device == 'both' else None}")
    if limit is not None:
        print(f"[DINO Runner] limit={limit}")
    print("=" * 70)

    if batch.status == "PENDING":
        start_batch(batch_id)

    started = time.perf_counter()
    processed = 0
    failed = 0
    total = len(items)

    try:
        if control is not None:
            control(0, total, "dino")

        if device == "both":
            processed, failed = _execute_dual_device(
                items,
                workers=workers,
                batch_size=batch_size,
                control=control,
                gpu_ratio=resolved_gpu_ratio,
            )
        else:
            # cpu — исторический путь без аргумента device: тесты и внешние
            # обёртки подменяют DinoRunner(workers=...) старым конструктором.
            if device == "cpu":
                runner = DinoRunner(workers=workers)
            else:
                runner = DinoRunner(workers=workers, device=device)
            processed, failed = _execute_items(
                runner, items, batch_size, control=control
            )

        if control is not None:
            control(processed + failed, total, "dino")
    except Exception as exc:
        # Completed results stay DONE. Any item not finished before pause
        # timeout/cancel (or an infrastructure error) becomes terminal FAILED
        # so the batch cannot sit RUNNING with no worker attached.
        try:
            final_batch = abort_batch(
                batch_id,
                redact_absolute_paths(f"DINO batch interrupted: {exc}"),
            )
            print(
                f"[DINO Runner] ABORTED BATCH {batch_id}: "
                f"status={final_batch.status} done={final_batch.completed_count} "
                f"failed={final_batch.failed_count}",
                flush=True,
            )
        except Exception as abort_exc:
            print(
                f"[DINO Runner] could not finalize interrupted batch {batch_id}: "
                f"{type(abort_exc).__name__}",
                flush=True,
            )
        raise

    final_batch = finish_batch(batch_id)

    if limit is None and final_batch.status == "RUNNING":
        # A full queue batch must not be reported complete while run rows remain
        # PENDING/RUNNING (for example, if a DB write failed after an item was
        # submitted). Make the partial result terminal and visible to the caller.
        final_batch = abort_batch(
            batch_id,
            "DINO runner finished with unfinished photo runs",
        )

    elapsed = time.perf_counter() - started

    print()
    print("=" * 70)
    print(f"[DINO Runner] FINISHED BATCH {batch_id}")
    print(f"[DINO Runner] status={final_batch.status}")
    print(f"[DINO Runner] processed={processed}")
    print(f"[DINO Runner] failed={failed}")
    print(f"[DINO Runner] elapsed={elapsed:.2f}s")
    print("=" * 70)

    return final_batch


def main():
    parser = argparse.ArgumentParser(
        description="Run an existing DINO batch."
    )

    parser.add_argument(
        "batch_id",
        type=int,
    )

    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help="worker threads; default from SCENE_DINO_WORKERS (0 = half CPU)",
    )

    parser.add_argument(
        "--limit",
        type=int,
        default=None,
    )

    parser.add_argument(
        "--batch",
        type=int,
        default=None,
        help="images per DINO forward pass; default SCENE_DINO_BATCH (1)",
    )

    parser.add_argument(
        "--device",
        default=None,
        choices=("cpu", "gpu", "both"),
        help="cpu (default), gpu, or both; gpu falls back to CPU without CUDA",
    )

    parser.add_argument(
        "--gpu-ratio",
        type=float,
        default=None,
        help="доля фото для GPU в режиме both (0..1, default 0.5; 0.75 = 75%% GPU)",
    )

    args = parser.parse_args()

    run_batch(
        batch_id=args.batch_id,
        workers=args.workers,
        limit=args.limit,
        batch_size=args.batch,
        device=args.device,
        gpu_ratio=args.gpu_ratio,
    )


if __name__ == "__main__":
    main()
