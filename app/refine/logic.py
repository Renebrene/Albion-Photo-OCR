"""
Правила «Уточнения»: какие кадры считать одной серией и что с ними делать.

Серия — кадры одного экрана, снятые подряд, на которых одно и то же
изображение. Признаки подобраны по замерам (docs/series_merge.md):

- интервал ≤ 30 с: ролики обычно пятисекундные, поэтому одно время без
  картинки ничего не гарантирует;
- хеш кропа с разницей ≤ 6: разница ≤ 6 → бренд совпадает в 82 % случаев,
  ≥ 15 → в 14 %.

Внутри группы правила намеренно осторожные:

1. **Дополнить пустое** значение можно, только если все непустые значения
   группы — одно и то же имя (совпадают с точностью до регистра, пробелов и
   латиницы/кириллицы). Иначе группа спорная и не трогается.
2. **Заменить** можно только редкое короткое чтение, которое является началом
   общего: «Ян» → «Яндекс». Замены глобально по префиксу запрещены — «Яндекс»
   является префиксом «Яндекс Лавка», «Яндекс Маркет» и «Яндекс.Еда», а это
   разные бренды.
3. **Спорные** группы (разные имена внутри одной картинки) не меняются, а
   попадают в отчёт: их решает человек или повторное чтение моделью.

Модуль ничего не знает про базу: на вход кадры, на выход предложения.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

# Латинские буквы, неотличимые на вид от кириллических: MTC ↔ МТС.
_HOMOGLYPHS = str.maketrans(
    {
        "a": "а", "c": "с", "e": "е", "o": "о", "p": "р", "x": "х", "y": "у",
        "k": "к", "m": "м", "t": "т", "h": "н", "b": "в", "n": "п", "r": "г",
        "A": "А", "C": "С", "E": "Е", "O": "О", "P": "Р", "X": "Х", "Y": "У",
        "K": "К", "M": "М", "T": "Т", "H": "Н", "B": "В", "N": "П", "R": "Г",
    }
)

# Юридические формы в начале названия: «ООО «Лента»» и «Лента» — одно имя.
_LEGAL_FORMS = (
    "ооо", "оао", "зао", "пао", "ао", "ип", "ано", "нко", "мкп", "гуп", "муп",
    "гмбх", "ggmbh", "gmbh", "ohg", "kg", "ag", "inc", "llc", "ltd", "corp",
    "sarl", "bv", "nv", "oy", "ab", "as", "sa", "spa", "srl", "pty",
)

DEFAULT_GAP_SECONDS = 30.0
DEFAULT_MAX_DISTANCE = 6
DEFAULT_FIELDS = ("client", "brand")


@dataclass(frozen=True)
class Frame:
    """Один кадр: что нужно, чтобы отнести его к серии и сравнить значения."""

    photo_id: str
    screen: str | None
    taken_at: datetime | None
    phash: int | None
    client: str | None = None
    brand: str | None = None

    def value(self, field: str) -> str:
        return (getattr(self, field) or "").strip()


def skeleton(value: object) -> str:
    """
    Имя без регистра, пробелов, пунктуации, юридической формы и «ё».

    «ООО «ЛЕНТА»» и «Лента» дают одно и то же: иначе одна и та же сеть в
    группе считается двумя разными брендами и группа становится спорной.
    """

    raw = str(value or "").strip().lower().replace("ё", "е")
    text = raw.translate(_HOMOGLYPHS)
    raw_words = "".join(char if char.isalnum() else " " for char in raw).split()
    words = "".join(char if char.isalnum() else " " for char in text).split()

    if len(words) > 1 and (
        words[0] in _LEGAL_FORMS or (raw_words and raw_words[0] in _LEGAL_FORMS)
    ):
        words = words[1:]

    return "".join(words)


def strip_legal_form(value: object) -> str:
    """
    Видимое название без юридической формы: «ООО «Лента»» → «Лента».

    `skeleton()` и так склеивает такие написания для сравнения; эта функция
    нужна для того, чтобы и результат уточнения был без «ООО/АО/ГМБХ/…».
    """

    text = str(value or "").strip()
    if not text:
        return ""

    tokens = re.findall(r"\S+", text)
    while tokens:
        raw_head = tokens[0].strip("«»\"'.,()").lower()
        head = raw_head.translate(_HOMOGLYPHS)
        if raw_head not in _LEGAL_FORMS and head not in _LEGAL_FORMS:
            break
        tokens.pop(0)

    stripped = " ".join(tokens).strip()
    # Снимаем обрамляющие кавычки только если они обрамляют всё название:
    # «Пятёрочка» → Пятёрочка, но ЖК «Империя» остаётся как есть.
    if len(stripped) > 1 and stripped[0] in "«\"'":
        opening = stripped[0]
        closing = "»" if opening == "«" else opening
        if stripped.endswith(closing) and opening not in stripped[1:-1]:
            stripped = stripped[1:-1].strip()
        elif (
            opening == "«"
            and stripped.endswith("»")
            and stripped.count("«") > stripped.count("»")
        ):
            # «ООО «ММЦ «УРО-ПРО»»: после юрформы осталась лишняя открывающая.
            stripped = stripped[1:].strip()
    return stripped or text


def is_variant(short: str, long: str) -> bool:
    """`short` — усечённое или иначе набранное `long` (но не наоборот)."""

    short_key = skeleton(short)
    long_key = skeleton(long)

    if not short_key or not long_key or short_key == long_key:
        return False

    return long_key.startswith(short_key)


def _same_name(left: str, right: str) -> bool:
    left_key, right_key = skeleton(left), skeleton(right)

    return bool(left_key) and left_key == right_key


def _distance(left: int | None, right: int | None) -> int | None:
    if left is None or right is None:
        return None

    return int(left ^ right).bit_count()


def build_groups(
    frames: list[Frame],
    *,
    gap_seconds: float = DEFAULT_GAP_SECONDS,
    max_distance: int = DEFAULT_MAX_DISTANCE,
) -> list[list[Frame]]:
    """
    Разбить кадры на серии: один экран, короткий интервал, тот же кадр.

    Кадры без времени съёмки в серии не попадают: связать их не с чем.
    Если у кадра нет хеша (кроп не создавался), остаётся только время — это
    допущение явно слабее, поэтому такие кадры всё равно группируются по
    времени, но правило замены для них то же.
    """

    ordered = sorted(
        (frame for frame in frames if frame.taken_at is not None),
        key=lambda frame: (str(frame.screen or ""), frame.taken_at, frame.photo_id),
    )

    groups: list[list[Frame]] = []
    current: list[Frame] = []
    previous: Frame | None = None

    for frame in ordered:
        new_group = False

        if previous is not None:
            if frame.screen != previous.screen:
                new_group = True
            elif (frame.taken_at - previous.taken_at).total_seconds() > gap_seconds:
                new_group = True
            else:
                distance = _distance(frame.phash, previous.phash)
                new_group = distance is not None and distance > max_distance

        if new_group and current:
            groups.append(current)
            current = []

        current.append(frame)
        previous = frame

    if current:
        groups.append(current)

    return groups


def _canonical(values: list[str]) -> tuple[str, int]:
    """Самое частое значение; при равенстве — более длинное (полнее)."""

    counts: dict[str, int] = {}

    for value in values:
        counts[value] = counts.get(value, 0) + 1

    return max(counts.items(), key=lambda item: (item[1], len(item[0])))


def registry_preferred(value: str, registry: dict[str, str] | None) -> str | None:
    """
    Каноническое имя из реестра (name_registry), если skeleton совпадает.

    Реестр — внешний ориентир «правильных названий» (например из MEGA).
    """

    if not registry:
        return None

    key = skeleton(value)
    if not key:
        return None

    return registry.get(key)


def propose(group: list[Frame], field: str, registry: dict[str, str] | None = None) -> dict:
    """
    Что сделать с одним полем одной группы.

    Возвращает `{"fill": {...}, "replace": {...}, "disputed": [...]}`.
    Пустые словари и список — обычный случай: менять нечего.

    `registry` (norm -> каноническое имя) — внешний реестр правильных
    названий (например из MEGA). Если значение совпадает с записью реестра,
    оно приводится к имени из реестра. Это помогает этапу «Уточнение»
    ориентироваться на проверенные названия.
    """

    if len(group) < 2:
        return {"fill": {}, "replace": {}, "disputed": []}

    values = [frame.value(field) for frame in group]
    nonempty = [value for value in values if value]

    if not nonempty:
        return {"fill": {}, "replace": {}, "disputed": []}

    canonical, _ = _canonical(nonempty)
    canonical = strip_legal_form(canonical)

    # Внешний реестр может свести разные написания к одному каноническому имени.
    reg_targets = {registry_preferred(v, registry) for v in nonempty}
    reg_targets.discard(None)
    registry_canonical_name: str | None = None
    if len(reg_targets) == 1:
        registry_canonical_name = strip_legal_form(next(iter(reg_targets)))

    # Если лидер группы известен реестру — предпочитаем каноническое написание.
    preferred_canonical = registry_preferred(canonical, registry)
    preferred_canonical = strip_legal_form(preferred_canonical) if preferred_canonical else None
    if preferred_canonical is not None:
        canonical = preferred_canonical
    elif registry_canonical_name is not None:
        # Лидер не в реестре, но все известные реестру значения сходятся к одному имени.
        # Применяем реестр только когда остальные значения совместимы с этим именем.
        pass

    # Группа спорная, если непустые значения — не варианты одного имени.
    for value in nonempty:
        if value == canonical:
            continue
        if _same_name(value, canonical) or is_variant(value, canonical):
            continue
        preferred = registry_preferred(value, registry)
        if preferred is not None and registry_canonical_name is not None and _same_name(preferred, registry_canonical_name) and (
            _same_name(canonical, registry_canonical_name) or is_variant(canonical, registry_canonical_name) or is_variant(registry_canonical_name, canonical) or preferred_canonical is not None or all(
                (registry_preferred(v, registry) is None) or _same_name(registry_preferred(v, registry), registry_canonical_name)
                for v in nonempty
            )
        ):
            continue
        # Оба значения известны реестру и ведут к одному имени — не спор.
        reg_canonical = registry_preferred(canonical, registry)
        if preferred is not None and reg_canonical is not None and _same_name(preferred, reg_canonical):
            continue
        return {
            "fill": {},
            "replace": {},
            "disputed": sorted(set(nonempty)),
        }

    # Если реестр дал единое имя и все значения совместимы с ним — используем его.
    if registry_canonical_name is not None:
        compatible = True
        for value in nonempty:
            preferred = registry_preferred(value, registry)
            if preferred is not None:
                if not _same_name(preferred, registry_canonical_name):
                    compatible = False
                    break
                continue
            if not (_same_name(value, registry_canonical_name) or is_variant(value, registry_canonical_name) or is_variant(registry_canonical_name, value) or _same_name(value, canonical) or is_variant(value, canonical)):
                compatible = False
                break
        if compatible:
            canonical = registry_canonical_name

    fill: dict[str, str] = {}
    replace: dict[str, tuple[str, str]] = {}

    for frame in group:
        value = frame.value(field)

        if not value:
            fill[frame.photo_id] = canonical
            continue

        reg_target = registry_preferred(value, registry)
        target = strip_legal_form(reg_target) if reg_target else canonical

        if value == target:
            continue
        if _same_name(value, target):
            # То же имя, другое написание (регистр/пунктуация/юрид. форма/реестр).
            replace[frame.photo_id] = (value, target)
            continue
        if reg_target is not None and _same_name(reg_target, canonical):
            replace[frame.photo_id] = (value, target)
            continue
        if is_variant(value, canonical):
            replace[frame.photo_id] = (value, canonical)

    return {"fill": fill, "replace": replace, "disputed": []}


def propose_registry_single(frame: Frame, field: str, registry: dict[str, str] | None) -> tuple[str, tuple[str, str]] | None:
    """
    Канонизация одиночного кадра по внешнему реестру.

    Обычное `propose()` требует минимум два кадра: одному не с чем сравнивать.
    Реестр — независимый ориентир, поэтому одиночный кадр можно привести к
    каноническому написанию и без соседей. Возвращает ``(photo_id, (old, new))``.
    """

    if not registry:
        return None

    value = frame.value(field)
    if not value:
        return None

    target = registry_preferred(value, registry)
    if target is None:
        return None

    target = strip_legal_form(target)
    if not target or target == value:
        return None

    return frame.photo_id, (value, target)
