# Ручное исправление юридического адреса фото

Дата: 2026-10-17

## Зачем

DINO/HYBRID иногда распознаёт адрес неверно. В карточке фото владелец
(Администратор/Менеджер) может выбрать правильный адрес из справочника;
исправление хранится в базе и имеет приоритет над результатом распознавания.

## Модель данных

`schema/041_photo_address_overrides.sql`:

```sql
photo_address_overrides (
    photo_id   TEXT PRIMARY KEY REFERENCES photos(photo_id) ON DELETE CASCADE,
    address_id INTEGER NOT NULL REFERENCES address_directory(address_id),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    source TEXT NOT NULL DEFAULT 'manual', -- manual | numbering | legacy
    plate_number TEXT                       -- automatic numbering evidence
)
```

Результаты DINO/HYBRID и оригиналы не изменяются. Удаление строки возвращает
распознанный адрес.

**Происхождение.** Отдельное `source` отличает `manual` (человек),
`numbering` (автоматика по номеру / сторона A арбитража) и `legacy`.
Явное сохранение человеком `set_photo_address_override` переводит строку в
`source='manual'`, сбрасывает `plate_number`, обновляет `updated_at`.
`set_numbering_override`, арбитраж и полный пересчёт используют
`ON CONFLICT DO NOTHING` либо `ON CONFLICT DO NOTHING` после удаления только
`source='numbering'`; автоматика не перезаписывает `manual` / `legacy`.
`updated_at` показывает «когда», но **кто** менял запись не хранится:
отдельного `updated_by` / `corrected_by` / `user_id` поля и audit-записи нет.
Полный пересчёт удаляет/пересоздаёт только `numbering`, не `manual` и не
`legacy`.

## Как учитывается

`repository._PHOTO_DERIVED` подмешивает override и подставляет его
`legal_address`/`simple_address` вместо распознанных (COALESCE приоритет у
override). Поэтому фото, изменившее юридический адрес, **отображается и
считается по новому адресу**, а не по распознанному.

Панель «Адреса» (`list_addresses`) строится по справочнику юридических
адресов, а не по слепкам: у одного адреса может быть несколько активных
слепков, их фото суммируются. Адрес без активных слепков остаётся в списке с
числом 0. Архивные слепки (`fingerprints.active = false`) не участвуют ни в
распознавании, ни в панели, ни в счётчиках.

Фильтр `list_photos(addresses=...)` принимает `addr:<address_id>` (так
отправляет панель) и находит фото по override-адресу либо по любому
активному слепку выбранного адреса. Старые значения — id слепка — остаются
поддержанными для существующих подборок и сохранённых поисков; на фронтенде
они разворачиваются в `addr:<id>` по списку слепков адреса.

Один и тот же override учитывается и в счётчике, и в фильтре — расхождения
«в панели 0, а в гриде есть» больше нет.

Фильтр и отображение требуют **активную** строку справочника
(`address_directory.active`). Деактивированный адрес исчезает из панели,
перестаёт находиться фильтром (включая старые подборки/сохранённые поиски) и
не принимается новым override (422 `address is inactive`). Override на
неактивный адрес, оставшийся от прошлых версий, не отображается и не
участвует в фильтрации.

При сохранении или снятии override грид и обе панели пересчитываются
(`refresh` + `loadAddresses` + `loadClients`), поэтому фото сразу
переезжает под новый адрес и в счётчиках. Меню снимка «В подборку»
определяет адрес по отображаемым `legal_address`/`simple_address`
(override уже применён сервером), а распознанный слепок используется только
как запасной путь.

## API

| Метод | Путь | Scope | Назначение |
|---|---|---|---|
| PUT | `/v1/photos/{photo_id}/address` | `addresses:write` | `{address_id}` — поставить/заменить исправление |
| DELETE | `/v1/photos/{photo_id}/address` | `addresses:write` | снять исправление |

`GET /v1/photos/{photo_id}/details` возвращает `address_override` (или `null`)
с `address_id`, `legal_address`, `simple_address`, `updated_at`, `source`,
`plate_number`.

## UI

В карточке фото у «Юридический адрес» есть кнопка с карандашом. Диалог
показывает список адресов справочника (`GET /v1/addresses/directory`),
сохраняет выбор и обновляет грид; при наличии исправления
виден бейдж по `source`: «исправлено вручную» (`manual`),
«назначено автоматически по номеру» (`numbering`),
«исправление сохранено ранее» (`legacy`); показываются `updated_at`,
`plate_number`, примечание «Кто: не записан»; кнопка «Сбросить».
