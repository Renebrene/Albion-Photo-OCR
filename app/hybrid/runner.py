import argparse
import json
import os
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from functools import partial

from app.core.errors import redact_absolute_paths
from app.core.parallel import bounded_submit, default_window
from app.hybrid.database import (
    HybridWorkItem,
    completed_photo_ids,
    get_run,
    get_run_items,
    save_failure,
    save_success,
    start_run,
    finish_run,
)
from app.hybrid.series import same_burst


GLOBAL_WEIGHT = 10.0
# Окно правила соседей: вместо «левый+правый» (бонус 3.0 при их согласии)
# каждый сосед в ±NEIGHBOR_WINDOW, чей DINO-вердикт совпал с кандидатом,
# добавляет ему NEIGHBOR_VOTE_BONUS голоса. Виртуальный прогон на run 12
# (17.11.2026, 37 269 подписанных): ошибки 1170 → 735, +435 верных фото.
NEIGHBOR_WINDOW = 10
NEIGHBOR_VOTE_BONUS = 1.0
SWITCH_GAIN = 1.5

# When DINO's top two addresses are almost tied, the centroid score is not
# decisive. The best individual representative (best_image_score) proved more
# reliable on the corpus than the top-1 centroid score. The 0.01 threshold
# fired on too many near-ties where it was wrong more often than the plain
# score switch: run-11 replay 16.11.2026 (32,817 labelled) showed 46% of all
# errors came from this rule, and margin < 0.005 keeps the useful cases only
# (+39 photos).
BEST_IMAGE_MARGIN = 0.005

# Правило почти-равного отрыва: при ОЧЕНЬ малом разрыве candidate1/candidate2
# и отсутствии номера таблички проверяем 2–3 соседей с каждой стороны; если
# они похожи на кandidate2, берём candidate2. 
SMALL_MARGIN_THRESHOLD = 0.01
SIDE_NEIGHBOR_CHECK = 3


def default_workers() -> int:
    return max(1, (os.cpu_count() or 1) // 2)


def hybrid_one(
    items: list[HybridWorkItem],
    index: int,
) -> dict:
    item = items[index]
    started = time.perf_counter()

    old = item.dino_best_id

    scores: dict[str, float] = {}

    for candidate in item.candidates:
        fingerprint_id = candidate.get("id")
        score = candidate.get("score")

        if not fingerprint_id or score is None:
            continue

        fingerprint_id = str(fingerprint_id)
        scores[fingerprint_id] = (
            scores.get(fingerprint_id, 0.0)
            + float(score) * GLOBAL_WEIGHT
        )

    neighbors: dict[str, object] = {}

    left_fp = None
    right_fp = None

    # Соседи и голоса окна — только из того же временного burst-а
    # (та же папка/дата, разрыв ≤ 10 с).  Без времени съёмки/папки
    # same_burst() сохраняет прежнее позиционное поведение.
    for offset in range(index - 1, max(-1, index - 1 - NEIGHBOR_WINDOW), -1):
        if same_burst(item, items[offset]):
            left_fp = items[offset].dino_best_id
            break
    if left_fp is not None:
        neighbors["left"] = left_fp

    for offset in range(
        index + 1,
        min(len(items), index + 1 + NEIGHBOR_WINDOW),
    ):
        if same_burst(item, items[offset]):
            right_fp = items[offset].dino_best_id
            break
    if right_fp is not None:
        neighbors["right"] = right_fp

    votes: Counter[str] = Counter()

    lo = max(0, index - NEIGHBOR_WINDOW)
    hi = min(len(items), index + NEIGHBOR_WINDOW + 1)

    for offset in range(lo, hi):
        if offset == index:
            continue

        neighbor = items[offset]
        if not same_burst(item, neighbor):
            continue

        neighbor_fp = neighbor.dino_best_id

        if neighbor_fp is not None:
            votes[neighbor_fp] += 1

    for fingerprint_id, count in votes.items():
        scores[fingerprint_id] = (
            scores.get(fingerprint_id, 0.0) + count * NEIGHBOR_VOTE_BONUS
        )

    best = old
    used_custom_rule = False

    candidate_ids = {
        str(candidate["id"])
        for candidate in item.candidates
        if candidate.get("id") is not None
    }

    # Номер таблички важнее вердикта (владелец, 06.12.2026):
    # 1) номер однозначно закреплён за одним адресом и его слепок есть среди
    #    кандидатов -> берём этот слепок, даже если вердикт уверенный;
    # 2) номер закреплён за двумя сторонами щита -> приоритет за уже
    #    присвоенным адресом, номер ничего не меняет;
    # 3) иначе (номер не сходится с вердиктом) -> усреднение по соседям ниже.
    pinned_fps = [
        fingerprint_id
        for fingerprint_id in item.plate_address_fingerprints
        if fingerprint_id in candidate_ids
    ]
    plate_addresses = item.plate_address_ids
    plate_ambiguous = len(plate_addresses) >= 2

    if len(plate_addresses) == 1 and pinned_fps:
        best = max(pinned_fps, key=lambda fingerprint_id: scores.get(fingerprint_id, 0.0))
        used_custom_rule = True
    elif len(plate_addresses) == 1 and item.plate_address_fingerprints:
        # Номер однозначен, но ни один слепок адреса не попал в кандидаты DINO.
        # Номер важнее визуального сходства: берём слепок адреса. Если
        # кандидатов владельца несколько, порядок детерминирован (score, id),
        # а не порядком строк из БД.
        best = max(
            item.plate_address_fingerprints,
            key=lambda fingerprint_id: (
                scores.get(fingerprint_id, 0.0),
                fingerprint_id,
            ),
        )
        used_custom_rule = True
    elif len(plate_addresses) >= 2 and pinned_fps:
        # Номер общий (две стороны одного щита), но всё равно сужает выбор
        # до владельцев номера. Сторону внутри владельцев выбирает DINO score.
        best = max(pinned_fps, key=lambda fingerprint_id: scores.get(fingerprint_id, 0.0))
        used_custom_rule = True
    elif len(plate_addresses) >= 2 and item.plate_address_fingerprints:
        # Общий номер, но слепки владельцев не попали в кандидаты DINO.
        # Всё равно ограничиваем владельцами номера (номер приоритетнее).
        best = max(
            item.plate_address_fingerprints,
            key=lambda fingerprint_id: (
                scores.get(fingerprint_id, 0.0),
                fingerprint_id,
            ),
        )
        used_custom_rule = True
    elif not item.plate_number:
        # Адресное правило (06.12.2026): Космонавтов 15 (06_*) vs 15-17 (07_*).
        # У 15-17 номер (1892) почти всегда виден; если номера нет и выбор
        # между этими двумя адресами — предпочитаем Космонавтов 15.
        best_is_1517 = str(best).startswith("07_")
        has_15_candidate = any(str(fp).startswith("06_") for fp in scores)
        if best_is_1517 and has_15_candidate:
            best_15 = max(
                (fp for fp in scores if str(fp).startswith("06_")),
                key=lambda fingerprint_id: scores.get(fingerprint_id, 0.0),
            )
            # Применяем только при реальном конфликте (15 тоже рядом по score).
            if scores.get(best_15, 0.0) >= scores.get(best, 0.0) - 0.05:
                best = best_15
                used_custom_rule = True

    # Серия по табличке: одна табличка = один физический щит, поэтому
    # согласие серии исправляет и уверенный выброс, а не только кадр без
    # вердикта или с почти равным центроидом. Для серий по папке остаётся
    # прежнее осторожное поведение (ниже). Если номер общий для двух сторон,
    # серию не применяем: стороны перемешивались бы.
    if (
        not used_custom_rule
        and not plate_ambiguous
        and item.series_fp is not None
        and item.series_fp in candidate_ids
        and getattr(item, "plate_number", None)
    ):
        best = item.series_fp
        used_custom_rule = True

    # Правило почти-равного отрыва (запрос владельца): если НЕТ номера
    # таблички и отрыв candidate1/candidate2 очень мал — посмотреть
    # 2–3 соседей с каждой стороны; если они похожи на candidate2, брать
    # candidate2. Не применяется при номере и при прочитанном/общем номере.
    if (
        not used_custom_rule
        and not plate_ambiguous
        and not item.plate_number
        and item.dino_margin is not None
        and item.dino_margin < SMALL_MARGIN_THRESHOLD
    ):
        ordered_candidates = sorted(
            (
                candidate
                for candidate in item.candidates
                if candidate.get("id") is not None
            ),
            key=lambda candidate: float(candidate.get("score") or 0.0),
            reverse=True,
        )

        if len(ordered_candidates) >= 2:
            candidate1 = str(ordered_candidates[0]["id"])
            candidate2 = str(ordered_candidates[1]["id"])

            if candidate2 != candidate1:
                k = SIDE_NEIGHBOR_CHECK
                left_neighbors = [
                    neighbor
                    for neighbor in items[max(0, index - k) : index]
                    if same_burst(item, neighbor)
                ]
                right_neighbors = [
                    neighbor
                    for neighbor in items[index + 1 : index + 1 + k]
                    if same_burst(item, neighbor)
                ]

                def _matches_candidate2(neighbor: HybridWorkItem) -> bool:
                    neighbor_id = getattr(neighbor, "dino_best_id", None)
                    if not neighbor_id or str(neighbor_id) != candidate2:
                        return False
                    # Сосед со своим номером: его вердикт всё равно
                    # перетирает номер, поэтому «за candidate2» он голосует
                    # только если candidate2 — владелец его таблички.
                    # Иначе правило соседей уводило кадр по сырому DINO
                    # соседа, чей номер уже указывал на другой адрес
                    # (серия «нагибина_19_Б»: соседи с №7925 дали 35_v34).
                    neighbor_owners = list(
                        getattr(neighbor, "plate_address_fingerprints", ()) or ()
                    )
                    if (
                        getattr(neighbor, "plate_number", None)
                        and neighbor_owners
                        and candidate2 not in neighbor_owners
                    ):
                        return False
                    return True

                left_match = any(_matches_candidate2(n) for n in left_neighbors)
                right_match = any(_matches_candidate2(n) for n in right_neighbors)

                if (left_match or right_match) and candidate2 in candidate_ids:
                    best = candidate2
                    used_custom_rule = True
                    neighbors["margin_small_candidate2"] = {
                        "candidate1": candidate1,
                        "candidate2": candidate2,
                        "left_match": left_match,
                        "right_match": right_match,
                        "k": k,
                        "margin": item.dino_margin,
                    }

    # Согласие соседей в окне (>=2 голоса за один слепок) перевешивает
    # почти равный центроид — серии однотипных кадров обычно надёжнее
    # одного сходства.
    consensus_fp = None

    if votes:
        top_fp, top_count = votes.most_common(1)[0]

        if top_count >= 2:
            consensus_fp = top_fp
            neighbors["votes"] = dict(votes.most_common(3))

    # DINO may have no best_id because its absolute score is below 0.65 even
    # though the top candidate is the right scene. With zero review thresholds
    # HYBRID must still produce an address: series/neighbour consensus first,
    # then the best DINO candidate (rank 1). This is not a relaxation of the
    # confidence label; the read-time confidence/margin thresholds still decide
    # whether the verdict is shown as trusted or as "Требуют проверки".
    if used_custom_rule:
        pass
    elif old is None:
        if (
            not plate_ambiguous
            and item.series_fp is not None
            and item.series_fp in candidate_ids
        ):
            best = item.series_fp
        elif consensus_fp is not None and consensus_fp in candidate_ids:
            best = consensus_fp
        else:
            ranked = sorted(
                scores.items(),
                key=lambda pair: pair[1],
                reverse=True,
            )
            if ranked:
                best = ranked[0][0]

        used_custom_rule = True

    elif (
        item.dino_margin is not None
        and item.dino_margin < BEST_IMAGE_MARGIN
    ):
        if (
            not plate_ambiguous
            and item.series_fp is not None
            and item.series_fp in candidate_ids
        ):
            best = item.series_fp
            used_custom_rule = True
        elif consensus_fp is not None and consensus_fp in candidate_ids:
            best = consensus_fp
            used_custom_rule = True
        elif (
            not item.plate_number
            and votes
            and len(votes) == 1
        ):
            # Один согласный сосед из того же burst-а (серия из 2 кадров,
            # 9455/9456): его вердикт важнее best_image_score.
            agreed_fp = next(iter(votes))
            if agreed_fp in candidate_ids:
                best = agreed_fp
                used_custom_rule = True
                neighbors["votes"] = dict(votes)
        else:
            with_best_image = [
                candidate
                for candidate in item.candidates
                if candidate.get("id") is not None
                and candidate.get("best_image_score") is not None
            ]

            if with_best_image:
                chosen = max(
                    with_best_image,
                    key=lambda candidate: float(candidate["best_image_score"]),
                )
                best = str(chosen["id"])
                used_custom_rule = True

    if old is not None and not used_custom_rule:
        ranked = sorted(
            scores.items(),
            key=lambda pair: pair[1],
            reverse=True,
        )

        if ranked:
            candidate = ranked[0][0]
            candidate_score = scores[candidate]
            old_score = scores.get(old, 0.0)

            gain = candidate_score - old_score

            if candidate != old and gain > SWITCH_GAIN:
                best = candidate

    old_score = scores.get(old, 0.0) if old is not None else 0.0
    new_score = scores.get(best, 0.0) if best is not None else 0.0

    hybrid_changed = best != old

    elapsed = time.perf_counter() - started

    return {
        "photo_id": item.photo_id,
        "dino_run_id": item.dino_run_id,
        "hybrid_original_id": old,
        "hybrid_final_id": best,
        "hybrid_changed": hybrid_changed,
        "hybrid_old_score": old_score,
        "hybrid_score": new_score,
        "hybrid_margin": item.dino_margin,
        "hybrid_neighbors": json.dumps(
            neighbors,
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        "hybrid_time_sec": elapsed,
    }


def _process_item(
    hybrid_run_id: int,
    items: list[HybridWorkItem],
    index: int,
) -> tuple[str, bool]:
    item = items[index]
    started = time.perf_counter()

    try:
        result = hybrid_one(items, index)

        save_success(
            hybrid_run_id=hybrid_run_id,
            photo_id=result["photo_id"],
            dino_run_id=result["dino_run_id"],
            hybrid_original_id=result["hybrid_original_id"],
            hybrid_final_id=result["hybrid_final_id"],
            hybrid_changed=result["hybrid_changed"],
            hybrid_old_score=result["hybrid_old_score"],
            hybrid_score=result["hybrid_score"],
            hybrid_margin=result["hybrid_margin"],
            hybrid_neighbors=result["hybrid_neighbors"],
            hybrid_time_sec=result["hybrid_time_sec"],
        )

        return item.photo_id, True

    except Exception as exc:
        elapsed = time.perf_counter() - started

        try:
            save_failure(
                hybrid_run_id=hybrid_run_id,
                photo_id=item.photo_id,
                dino_run_id=item.dino_run_id,
                error_message=redact_absolute_paths(str(exc)),
                hybrid_time_sec=elapsed,
            )
        except Exception:
            raise

        return item.photo_id, False


def run(
    hybrid_run_id: int,
    workers: int | None = None,
    control=None,
) -> None:
    workers = default_workers() if workers is None else max(1, int(workers))

    run_info = get_run(hybrid_run_id)

    # Only a PENDING run may be claimed; a RUNNING one belongs to another
    # executor (or was left by a crashed one and must be recovered first).
    if run_info.status != "PENDING":
        raise ValueError(
            f"HYBRID run {hybrid_run_id} cannot be claimed from status "
            f"{run_info.status}"
        )

    items = get_run_items(hybrid_run_id)

    if len(items) != run_info.total_count:
        raise ValueError(
            f"HYBRID input mismatch: "
            f"{len(items)} items, expected {run_info.total_count}"
        )

    # Atomic PENDING -> RUNNING claim (UPDATE ... WHERE status='PENDING').
    start_run(hybrid_run_id)

    # On a recovered rerun, skip items that already produced a DONE result.
    already_done = completed_photo_ids(hybrid_run_id)
    pending_indexes = [
        index
        for index in range(len(items))
        if items[index].photo_id not in already_done
    ]

    print("=" * 80)
    print("HYBRID RUNNER")
    print("=" * 80)
    print(f"run_id={hybrid_run_id}")
    print(f"dino_batch_id={run_info.dino_batch_id}")
    print(f"items={len(items)}")
    print(f"already_done={len(already_done)}")
    print(f"to_process={len(pending_indexes)}")
    print(f"workers={workers}")
    print(f"GLOBAL_WEIGHT={GLOBAL_WEIGHT}")
    print(f"NEIGHBOR_WINDOW={NEIGHBOR_WINDOW}")
    print(f"NEIGHBOR_VOTE_BONUS={NEIGHBOR_VOTE_BONUS}")
    print(f"SWITCH_GAIN={SWITCH_GAIN}")
    print("SUBFINGERPRINTS=DISABLED")
    print("IMAGE_READS=DISABLED")
    print()

    started = time.perf_counter()

    completed = 0
    failed = 0

    def tick() -> None:
        """Report progress and honour cancel/pause from the queue."""
        if control is None:
            return

        try:
            control(completed + failed, len(pending_indexes), "hybrid")
        except Exception as exc:  # noqa: BLE001 - pause/cancel finalizes the run
            try:
                from app.hybrid import database as hybrid_db

                hybrid_db.abort_run(
                    hybrid_run_id,
                    f"HYBRID interrupted: {type(exc).__name__}",
                )
            except Exception:
                pass
            raise

    if workers == 1:
        for index in pending_indexes:
            photo_id, ok = _process_item(
                hybrid_run_id,
                items,
                index,
            )

            if ok:
                completed += 1
            else:
                failed += 1

            print(
                f"[HYBRID] {completed + failed}/{len(pending_indexes)} "
                f"photo={photo_id} "
                f"status={'DONE' if ok else 'FAILED'}"
            )
            tick()

    else:
        worker = partial(_process_item, hybrid_run_id, items)

        with ThreadPoolExecutor(max_workers=workers) as executor:
            for _index, future in bounded_submit(
                executor,
                worker,
                pending_indexes,
                window=default_window(workers),
            ):
                photo_id, ok = future.result()

                if ok:
                    completed += 1
                else:
                    failed += 1

                print(
                    f"[HYBRID] {completed + failed}/{len(pending_indexes)} "
                    f"photo={photo_id} "
                    f"status={'DONE' if ok else 'FAILED'}"
                )
                tick()

    final_run = finish_run(hybrid_run_id)

    elapsed = time.perf_counter() - started

    print()
    print("=" * 80)
    print("HYBRID FINISHED")
    print("=" * 80)
    print(f"run_id={final_run.hybrid_run_id}")
    print(f"status={final_run.status}")
    print(f"processed={completed + failed}")
    print(f"completed={final_run.completed_count}")
    print(f"failed={final_run.failed_count}")
    print(f"elapsed={elapsed:.2f}s")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run Hybrid recognition from PostgreSQL DINO results."
    )
    parser.add_argument(
        "hybrid_run_id",
        type=int,
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
    )

    args = parser.parse_args()

    run(
        hybrid_run_id=args.hybrid_run_id,
        workers=args.workers,
    )


if __name__ == "__main__":
    main()
