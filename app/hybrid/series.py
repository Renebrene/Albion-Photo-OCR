"""Series consensus for HYBRID.

Photos shot in one burst are often the same screen from the same folder.  A
low-margin outlier can then be corrected by the verdicts of its series even
when its own top-1 is nearly tied.

Since the OCR_NUMBER stage the series key can be the construction plate
(``Разр. № …``) instead of the source folder: a permit plate is the stable
identifier of one physical billboard across a whole burst, even when the ad
content rotates. When the plate is known the group is keyed by it; without a
plate the key is the **filename family + capture date** (19.12.2026): the
file name («нагибина_19_Б_008.JPG» → «нагибина 19 б») identifies the
address series even across a long pause inside one folder, while the date
keeps different days apart and different cameras («IMG_6655» vs «DSC_0123»)
in the same folder and second apart. Camera-style names without Cyrillic
letters fall back to the old folder + capture-time behaviour, so generic
bursts keep the 10-second gap boundary.

A misread plate splits a burst: one frame reads ``18`` where its neighbours
read ``48``.  The plate group of that frame is too small to vote, so it falls
back to the folder series of the same burst. The fallback compares votes by
the previous HYBRID verdict with votes by the DINO verdict; when the two
series disagree, the frame is left alone.
"""

from __future__ import annotations

import os
import re
from collections import Counter
from collections.abc import Collection
from datetime import datetime
from typing import Any, Iterable


DEFAULT_GAP_SECONDS = 10.0
# Адресное (кириллическое) семейство имени файла переживает короткую паузу
# внутри одной съёмки (например 49 с у «нагибина_19_Б»), но не переносит
# номер/голоса через большой разрыв: по месяцу медиана пауз внутри серии
# 1–20 с, p90 пауз >10 с — 53 с, p95 — 85 с. 60 с отсекает разрывы вроде
# «Таганрогская 157» (297 с), сохраняя реальные серии.
SERIES_FAMILY_GAP_SECONDS = 60.0
DEFAULT_MIN_GROUP = 3
DEFAULT_SHARE = 0.75

# Хвостовой номер кадра в имени файла: «…_008», «… (10)», «…-12».
_SEQUENCE_SUFFIX = re.compile(r"(?:\(\d+\)|[\s_\-]+\d+)$")
_CYRILLIC = re.compile(r"[а-яё]")


def _as_datetime(value: Any) -> datetime | None:
    return value if isinstance(value, datetime) else None


def same_burst(
    left: Any,
    right: Any,
    *,
    gap_seconds: float = DEFAULT_GAP_SECONDS,
) -> bool:
    """
    Кадры одного временного burst-а: та же папка, та же дата и |Δt| ≤ gap.

    Известные папки сравниваются всегда, даже если у кадра нет времени
    съёмки: фото без даты не должны получать голоса соседей из других папок.
    Если папка неизвестна, а также если дата неизвестна, но папка та же —
    возвращаем True, чтобы сохранить прежнее позиционное поведение (соседи
    по списку). Соседи из разных папок/дней или с паузой больше
    ``gap_seconds`` — не один burst.
    """

    left_taken = _as_datetime(getattr(left, "taken_at", None))
    right_taken = _as_datetime(getattr(right, "taken_at", None))
    left_dir = getattr(left, "source_dir", None)
    right_dir = getattr(right, "source_dir", None)

    if not left_dir or not right_dir:
        return True

    if str(left_dir) != str(right_dir):
        return False

    if left_taken is None or right_taken is None:
        return True

    if left_taken.date() != right_taken.date():
        return False

    return abs((left_taken - right_taken).total_seconds()) <= gap_seconds


def _is_clear_majority(winner_votes: int, total_votes: int, share: float) -> bool:
    """Устойчивое большинство: доля >= share или малая серия 2:1 (3 голоса)."""

    if total_votes <= 0 or winner_votes <= 0:
        return False
    if winner_votes / total_votes >= share:
        return True
    # Малая серия из трёх голосов: 2 против 1 — тоже консенсус (иначе
    # серии из 3 кадров не работают при пороге 0.75).
    return total_votes == 3 and winner_votes == 2


def _burst_group(
    items: list[Any],
    *,
    gap_seconds: float = DEFAULT_GAP_SECONDS,
) -> list[list[Any]]:
    """Разбить кадры на временные серии съёмки (папка + дата + пауза)."""

    ordered = sorted(
        items,
        key=lambda item: (
            str(getattr(item, "source_dir", "") or ""),
            item.taken_at,
            str(item.photo_id),
        ),
    )

    groups: list[list[Any]] = []
    current: list[Any] = []
    previous = None

    for item in ordered:
        if previous is not None:
            same_place = str(
                getattr(item, "source_dir", "") or ""
            ) == str(getattr(previous, "source_dir", "") or "")
            same_day = item.taken_at.date() == previous.taken_at.date()
            gap = (item.taken_at - previous.taken_at).total_seconds()
            if not same_place or not same_day or gap > gap_seconds:
                if current:
                    groups.append(current)
                current = []
        current.append(item)
        previous = item

    if current:
        groups.append(current)

    return groups


def _filename_family(item: Any) -> str | None:
    """
    Семейство имени файла без хвостового номера кадра (в нижнем регистре).

    «нагибина_19_Б_008.JPG» / «Нагибина 19 Б (10).JPG» → «нагибина 19 б»:
    один и тот же адресный ряд даёт одно семейство, даже если кадры сняты с
    паузой. Без filename (старые объекты/тесты) — None: серия остаётся
    прежней, по папке и времени.
    """

    filename = getattr(item, "filename", None)
    if not filename:
        return None

    stem = os.path.splitext(str(filename))[0]
    family = _SEQUENCE_SUFFIX.sub("", stem).strip(" _-")
    if not family:
        return None

    # «нагибина_19_б» и «Нагибина 19 Б» — один ряд: склеиваем разделители.
    return re.sub(r"[\s_]+", " ", family).casefold()


def _series_key(item: Any) -> str:
    plate = getattr(item, "plate_number", None)
    if not plate:
        return _folder_key(item)

    has_owners = hasattr(item, "plate_address_ids")
    plate_addresses = getattr(item, "plate_address_ids", ()) or ()

    # Общий номер принадлежит двум сторонам одного щита. Серия по такому
    # номеру перемешала бы стороны, поэтому для него остаётся серия по папке.
    # Неизвестный/шумный номер (0 владельцев) тоже не повод склеивать разные
    # съёмки в одну «серию по табличке»: без владельца это обычная папка.
    if len(plate_addresses) == 1:
        return f"plate:{plate}"
    if not has_owners and not plate_addresses:
        # Старые тесты/объекты без plate_address_ids: сохраняем plate-серию.
        return f"plate:{plate}"

    return _folder_key(item)


def _folder_key(item: Any) -> str:
    """
    Ключ серии без номера таблички: семейство имени файла + дата съёмки.

    Кириллическое (адресное) семейство — ключ с префиксом ``series:``:
    пауза между кадрами серию не рвёт (одна папка, один адресный ряд за
    день). Латинские камеры («IMG_…») и файлы без имени — ключ ``src:``:
    прежнее поведение «папка + пауза 10 с», плюс разводка разных камер и
    дней внутри папки.
    """

    source_dir = getattr(item, "source_dir", None) or ""
    family = _filename_family(item)

    if family is None:
        return f"src:{source_dir}"

    taken = _as_datetime(getattr(item, "taken_at", None))
    day = taken.date().isoformat() if taken else "unknown"

    if _CYRILLIC.search(family):
        # Адресное имя: серия одного адреса за день целиком.
        return f"series:{source_dir}|{day}|{family}"

    # Камерное имя: дата + семейство разводят камеры, пауза рвёт серии.
    return f"src:{source_dir}|{day}|{family}"


def _group(
    items: list[Any],
    key,
    *,
    gap_seconds: float,
    family_gap_seconds: float = SERIES_FAMILY_GAP_SECONDS,
) -> list[list[Any]]:
    """Разбить кадры на серии по ключу; пауза рвёт только не-table серии."""

    ordered = sorted(
        items,
        key=lambda item: (key(item), item.taken_at, str(item.photo_id)),
    )

    groups: list[list[Any]] = []
    current: list[Any] = []
    previous = None

    for item in ordered:
        if previous is not None:
            same_key = key(item) == key(previous)
            gap = (item.taken_at - previous.taken_at).total_seconds()

            # Табличка «Разр. № …» — устойчивый идентификатор одного щита:
            # пауза между кадрами не рвёт такую серию. Адресное семейство
            # имени файла переживает короткую паузу (≤ SERIES_FAMILY_GAP_SECONDS),
            # но большой разрыв (как 297 с у «Таганрогской 157») рвёт серию
            # и не переносит номер. Камерные/безымянные серии по-прежнему
            # делятся по времени съёмки (10 с).
            current_key = key(item)
            if same_key and current_key.startswith("plate:"):
                max_gap = None
            elif same_key and current_key.startswith("series:"):
                max_gap = max(gap_seconds, family_gap_seconds)
            else:
                max_gap = gap_seconds
            too_far = max_gap is not None and gap > max_gap

            if not same_key or too_far:
                if current:
                    groups.append(current)
                current = []

        current.append(item)
        previous = item

    if current:
        groups.append(current)

    return groups


def _vote(item: Any, attr: str) -> str | None:
    value = getattr(item, attr, None)
    return str(value) if value else None


def _voters(group: list[Any], attr: str = "previous_final_id") -> list[str]:
    return [vote for item in group if (vote := _vote(item, attr)) is not None]


def _winner(
    group: list[Any],
    *,
    min_group: int,
    share: float,
    attr: str = "previous_final_id",
) -> str | None:
    voters = _voters(group, attr)

    if len(voters) < min_group:
        return None

    counts = Counter(voters)
    winner, votes = counts.most_common(1)[0]

    if not _is_clear_majority(votes, len(voters), share):
        return None

    return winner


def series_consensus(
    items: Iterable[Any],
    *,
    gap_seconds: float = DEFAULT_GAP_SECONDS,
    family_gap_seconds: float = SERIES_FAMILY_GAP_SECONDS,
    min_group: int = DEFAULT_MIN_GROUP,
    share: float = DEFAULT_SHARE,
) -> dict[str, str]:
    """
    Return ``photo_id -> consensus fingerprint`` for low-confidence outliers.

    Frames without capture time or source folder are never grouped: there is
    no reliable series boundary. Only frames with an existing previous HYBRID
    verdict vote; the denominator is the number of such voters in the group.

    When a plate group has fewer than ``min_group`` voters (usually a misread
    plate), its frames are voted again together with the whole folder burst.
    Frames without a plate vote in that burst too: their own series excludes
    the plated neighbours, so without this pass they would not see the
    numbers' verdicts at all.
    """

    if gap_seconds < 0:
        raise ValueError("gap_seconds must be >= 0")
    if min_group < 2:
        raise ValueError("min_group must be >= 2")
    if not 0 < share <= 1:
        raise ValueError("share must be in (0, 1]")

    usable = [
        item
        for item in items
        if _as_datetime(getattr(item, "taken_at", None)) is not None
        and getattr(item, "source_dir", None)
    ]

    result: dict[str, str] = {}
    plate_voters: dict[str, int] = {}

    for group in _group(usable, _series_key, gap_seconds=gap_seconds):
        winner = _winner(group, min_group=min_group, share=share)

        for item in group:
            if getattr(item, "plate_number", None):
                plate_voters[str(item.photo_id)] = len(_voters(group))

        if winner is None:
            continue

        for item in group:
            if getattr(item, "previous_final_id", None) != winner:
                result[str(item.photo_id)] = winner

    # Запасное голосование по папке (семейство имени + дата): кадры с
    # табличкой, чья группа по номеру слишком мала, чтобы что-то решить, и
    # кадры без номера — их основная серия не видит соседей с номером
    # (номер у соседа вынес его в группу «plate:…»). Основная серия уже
    # полученный результат не перетирает.
    #
    # Голосуем дважды: по прошлому вердикту Hybrid и по вердикту DINO. Если
    # оба согласны (или есть только один) — берём его; если расходятся,
    # ничего не меняем: серия неоднозначна.
    for group in _group(
        usable,
        _folder_key,
        gap_seconds=gap_seconds,
        family_gap_seconds=family_gap_seconds,
    ):
        hybrid_winner = _winner(group, min_group=min_group, share=share)
        dino_winner = _winner(
            group, min_group=min_group, share=share, attr="dino_best_id"
        )

        if hybrid_winner and dino_winner and hybrid_winner != dino_winner:
            continue

        winner = hybrid_winner or dino_winner

        if winner is None:
            continue

        for item in group:
            photo_id = str(item.photo_id)

            if photo_id in result:
                continue
            if plate_voters.get(photo_id, 0) >= min_group:
                continue
            if _vote(item, "previous_final_id") != winner:
                result[photo_id] = winner

    return result


def plate_series_corrections(
    items: Iterable[Any],
    *,
    gap_seconds: float = DEFAULT_GAP_SECONDS,
    family_gap_seconds: float = SERIES_FAMILY_GAP_SECONDS,
    min_group: int = DEFAULT_MIN_GROUP,
    share: float = DEFAULT_SHARE,
    known_plates: Collection[str] | None = None,
) -> dict[str, str]:
    """
    Исправить одиночные выбросы номера таблички внутри серии.

    «Секундная проверка»: серия номеров должна соответствовать серии адресов
    подряд. Если в одном кадре номер прочитан иначе (или потерян), а соседние
    кадры той же папки/временного ряда дают один и тот же номер с однозначным
    адресом, номер кадра приводится к серии.

    Не трогаем неоднозначные номера (общий номер двух сторон щита) и случаи,
    где в серии нет устойчивого большинства. Зарегистрированные в
    ``address_directory`` номера не перетираем серией вообще: корректный read
    (например, 8875 → «Стачки 190 Б») не должен быть переписан серией.
    """

    if gap_seconds < 0:
        raise ValueError("gap_seconds must be >= 0")
    if min_group < 2:
        raise ValueError("min_group must be >= 2")
    if not 0 < share <= 1:
        raise ValueError("share must be in (0, 1]")
    known = set(known_plates) if known_plates is not None else None

    usable = [
        item
        for item in items
        if _as_datetime(getattr(item, "taken_at", None)) is not None
        and getattr(item, "source_dir", None)
    ]

    corrections: dict[str, str] = {}

    for group in _group(
        usable,
        _folder_key,
        gap_seconds=gap_seconds,
        family_gap_seconds=family_gap_seconds,
    ):
        numbers = [
            str(item.plate_number)
            for item in group
            if getattr(item, "plate_number", None)
            and len(getattr(item, "plate_address_ids", ()) or ()) == 1
        ]
        if len(numbers) < min_group:
            continue

        counts = Counter(numbers)
        winner, votes = counts.most_common(1)[0]
        if not _is_clear_majority(votes, len(numbers), share):
            continue

        for item in group:
            current = getattr(item, "plate_number", None)
            if current == winner:
                continue
            if current:
                owner_ids = getattr(item, "plate_address_ids", ()) or ()
                # Прочитанный номер с известным владельцем не перетираем серией
                # (может быть реальный переход/другой адрес). Но OCR-шум без
                # владельца (071/80711/28071...) исправляем, если серия
                # устойчива и winner имеет известного владельца.
                if len(owner_ids) == 1:
                    continue
                if len(owner_ids) > 1:
                    # Общий номер двух сторон щита — неоднозначный, серия не
                    # должна его перетирать (docstring: «не трогаем неоднозначные
                    # номера»).
                    continue
                if current and known and str(current) in known:
                    # Зарегистрированный номер (адрес-директория) не перетираем
                    # серией: корректный read (8875 → «Стачки 190 Б») не должен
                    # быть переписан выбившимся номером серии.
                    continue
                winner_owner_ids: tuple[int, ...] = ()
                for it in group:
                    if str(getattr(it, "plate_number", None) or "") == winner:
                        winner_owner_ids = tuple(getattr(it, "plate_address_ids", ()) or ())
                        if len(winner_owner_ids) == 1:
                            break
                if len(winner_owner_ids) != 1:
                    continue
                # Нормализация шума: применяем только когда misread явно выбивается
                # (одиночка) или очень редкий относительно победителя.
                current_votes = counts.get(str(current), 0)
                if current_votes >= 2 and current_votes * 3 >= votes:
                    continue
            corrections[str(item.photo_id)] = winner

    # Перенос номера на кадры без номера внутри одного временного burst-а
    # (та же папка/дата, разрыв ≤ 10 с): если все пронумерованные кадры
    # burst-а согласны об одном номере с единственным владельцем, кадр без
    # номера получает его. Учитываем уже исправленные номера (9710:
    # 123456 → 4154), иначе шумный read сломал бы согласие серии.
    def _effective_number(item: Any) -> str | None:
        corrected = corrections.get(str(item.photo_id))
        if corrected is not None:
            return str(corrected)
        number = getattr(item, "plate_number", None)
        return str(number) if number else None

    for group in _burst_group(usable, gap_seconds=gap_seconds):
        numbered = [
            number
            for item in group
            if (number := _effective_number(item))
        ]
        if not numbered:
            continue

        counts = Counter(numbered)
        winner, votes = counts.most_common(1)[0]
        # Burst-перенос: либо все согласны, либо явное большинство и остальные
        # — пустые/шум (нет владельца, не зарегистрированы).
        if len(counts) != 1:
            if not _is_clear_majority(votes, len(numbered), share):
                continue

        winner_owner_sets = {
            tuple(getattr(item, "plate_address_ids", ()) or ())
            for item in group
            if _effective_number(item) == winner
            and getattr(item, "plate_address_ids", ())
        }
        if len(winner_owner_sets) != 1:
            continue
        winner_owner_ids = next(iter(winner_owner_sets))
        if len(winner_owner_ids) != 1:
            continue

        for item in group:
            current = _effective_number(item)
            if current == winner:
                continue
            if current:
                owner_ids = getattr(item, "plate_address_ids", ()) or ()
                if len(owner_ids) == 1:
                    continue
                if len(owner_ids) > 1:
                    continue
                if known and str(current) in known:
                    continue
                # При неединогласном burst-е шумной номер должен быть редким.
                if len(counts) != 1:
                    current_votes = counts.get(str(current), 0)
                    if current_votes >= 2 and current_votes * 3 >= votes:
                        continue
            corrections[str(item.photo_id)] = winner

    return corrections
