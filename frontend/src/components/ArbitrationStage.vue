<script setup>
// Этап «Арбитраж»: после HYBRID посмотреть номер таблички и соседей,
// проверить, что серия адресов сходится, и выдать финальный вердикт.
import { onMounted, ref } from 'vue'
import { Notify } from 'quasar'

import {
  fetchArbitrationOverloads,
  fetchPhotoTrace,
  originalUrl,
  runArbitration,
  updateArbitrationOverloads,
} from '../api/client'

const running = ref(false)
const result = ref(null)
const error = ref('')
const hybridRunId = ref(null)

// Overload-правила адресов: переключатели в этой вкладке (настройки
// `overload_*_enabled`); применяются арбитражем прогона и кнопкой ниже.
const overloadDefs = [
  {
    key: 'double_plate',
    label: '«Дабл» Малиновского 25',
    hint: 'таблички 3623/3659, стороны разделительной полосы',
  },
  {
    key: 'dachnaya_vavilova',
    label: 'Дачная/Вавилова',
    hint: 'только правый экран (табличка 8310)',
  },
  {
    key: 'shared_number_pair',
    label: 'Пары с общей табличкой',
    hint: 'Космонавтов 14-16 и 42: сторону уточняют серия и DINO',
  },
  {
    key: 'cluster_anchor',
    label: 'Якорь кластера по серии',
    hint: 'большинство финалов соседей в кластерах Космонавтов и Стачки',
  },
]
const overloads = ref({
  double_plate: true,
  dachnaya_vavilova: true,
  shared_number_pair: true,
  cluster_anchor: true,
})

function applyOverloadSettings(data) {
  const next = {}
  for (const rule of overloadDefs) {
    next[rule.key] = data?.[rule.key] !== false
  }
  overloads.value = next
}
const savingOverload = ref('')

async function loadOverloads() {
  try {
    const data = await fetchArbitrationOverloads()
    applyOverloadSettings(data)
  } catch {
    // Настройки недоступны — оставляем включёнными по умолчанию.
  }
}

async function saveOverload(key, next) {
  const previous = overloads.value[key]
  const value = Boolean(next)
  overloads.value = { ...overloads.value, [key]: value }
  savingOverload.value = key
  try {
    const data = await updateArbitrationOverloads({ [key]: value })
    applyOverloadSettings(data)
    Notify.create({
      type: 'positive',
      message: value ? 'Overload включён' : 'Overload выключен',
    })
  } catch (err) {
    overloads.value = { ...overloads.value, [key]: previous }
    Notify.create({
      type: 'negative',
      message: err.message || 'Не удалось сохранить настройку overload',
    })
  } finally {
    savingOverload.value = ''
  }
}

onMounted(loadOverloads)

const seriesChecks = [
  { key: 'series_checked', label: 'серия по адресу есть' },
  { key: 'series_match', label: 'финальный вердикт совпадает с серией' },
  { key: 'series_conflicts', label: 'финальный вердикт противоречит серии' },
  { key: 'hybrid_series_match', label: 'вердикт Гибрида совпадает с серией' },
  { key: 'hybrid_series_conflicts', label: 'вердикт Гибрида расходится с серией' },
  { key: 'series_clean', label: 'серия без сбоев' },
  { key: 'plate_series_checked', label: 'устойчивая серия по номерам' },
  { key: 'plate_series_fit', label: 'номер + соседи в серии без сбоев' },
  { key: 'plate_series_conflicts', label: 'номер противоречит серии соседей' },
]

async function run() {
  running.value = true
  error.value = ''
  try {
    const payload = hybridRunId.value ? { hybrid_run_id: Number(hybridRunId.value) } : {}
    result.value = await runArbitration(payload)
    Notify.create({ type: 'positive', message: 'Арбитраж завершён' })
  } catch (err) {
    error.value = err.message || String(err)
    Notify.create({ type: 'negative', message: error.value })
  } finally {
    running.value = false
  }
}

// --- Проверка одного фото по ID ---------------------------------------------
// Цепочка из базы: номер таблички → DINO → HYBRID → итоговый арбитраж
// (финальный слепок гибрида с учётом ручных/номерных правок), плюс путь
// оригинала. Отвечает на вопрос «почему фото получило этот адрес».

const tracePhotoId = ref('')
const trace = ref(null)
const traceLoading = ref(false)
const traceError = ref('')

function fmt4(value) {
  return value == null ? '—' : Number(value).toFixed(4)
}

function fmtWhen(value) {
  return value ? String(value).replace('T', ' ').slice(0, 16) : '—'
}

function fmtBytes(bytes) {
  const value = Number(bytes) || 0
  if (value < 1024) return `${value} Б`
  if (value < 1024 ** 2) return `${(value / 1024).toFixed(1)} КБ`
  if (value < 1024 ** 3) return `${(value / 1024 ** 2).toFixed(1)} МБ`
  return `${(value / 1024 ** 3).toFixed(2)} ГБ`
}

function neighborsText(raw) {
  if (!raw) return '—'

  try {
    const parsed = typeof raw === 'string' ? JSON.parse(raw) : raw
    const votes = parsed.votes
      ? Object.entries(parsed.votes)
          .map(([id, count]) => `${id}: ${count}`)
          .join(', ')
      : ''
    const parts = []
    if (parsed.left) parts.push(`слева ${parsed.left}`)
    if (parsed.right) parts.push(`справа ${parsed.right}`)
    if (votes) parts.push(`голоса соседей: ${votes}`)
    return parts.length ? parts.join(' · ') : String(raw)
  } catch {
    return String(raw)
  }
}

async function lookupPhoto() {
  const photoId = tracePhotoId.value.trim()

  if (!photoId || traceLoading.value) return

  traceLoading.value = true
  traceError.value = ''
  trace.value = null

  try {
    trace.value = await fetchPhotoTrace(photoId)
  } catch (err) {
    traceError.value = err.message || String(err)
  } finally {
    traceLoading.value = false
  }
}
</script>

<template>
  <q-card flat bordered>
    <q-card-section>
      <div class="text-subtitle2 q-mb-xs">Арбитраж</div>
      <div class="text-caption text-grey-8 q-mb-md">
        Финальный этап конвейера после «Гибрида» и перед «Описанием».
        Он собирает вердикт Гибрида + номер таблички (Нумерация) + серии и
        выдаёт окончательный адрес фото. Порядок проверки: сначала номер
        таблички и соседи — если номер и кадры укладываются в устойчивую
        серию без сбоев, это плюс; отдельно проверяется, что серия адресов по
        Гибриду совпадает с консенсусом серии. Номер закрепляет адрес за
        владельцем номера; без номера вердикт Гибрида остаётся, серия может
        только заполнить пропуск или подтвердить.
      </div>

      <div class="text-subtitle2 q-mb-xs">Overload-правила адресов</div>
      <div class="text-caption text-grey-8 q-mb-sm">
        Особые правила финального вердикта для отдельных адресов: «дабл» —
        две конструкции с общими номерами на разделительной полосе,
        Дачная/Вавилова — только правый экран. Работают в арбитраже
        прогона «Обновление базы» и при ручном запуске ниже.
      </div>
      <div
        v-for="rule in overloadDefs"
        :key="rule.key"
        class="row items-center q-gutter-sm q-mb-sm"
      >
        <q-toggle
          :model-value="overloads[rule.key]"
          :label="rule.label"
          :loading="savingOverload === rule.key"
          dense
          @update:model-value="(value) => saveOverload(rule.key, value)"
        />
        <span class="text-caption text-grey-8">{{ rule.hint }}</span>
      </div>

      <div class="row items-center q-gutter-md q-mb-md">
        <q-input
          v-model.number="hybridRunId"
          type="number"
          dense
          outlined
          clearable
          label="HYBRID run id (пусто — последний завершённый)"
          style="max-width: 320px"
        />
        <q-btn
          color="secondary"
          no-caps
          label="Запустить арбитраж"
          :loading="running"
          @click="run"
        />
      </div>

      <div v-if="result" class="q-mt-md">
        <div class="row items-center q-gutter-md q-mb-sm">
          <div class="text-subtitle2">HYBRID run {{ result.hybrid_run_id }}</div>
        </div>
        <div class="row q-gutter-md q-mb-md">
          <q-chip dense color="grey-3" :label="`решено: ${result.decided}`" />
          <q-chip dense color="grey-3" :label="`изменено: ${result.changed}`" />
        </div>

        <div class="text-caption text-grey-8 q-mb-xs">Источники вердикта</div>
        <div class="row q-gutter-sm q-mb-md">
          <q-chip
            v-for="(count, source) in (result.sources || {})"
            :key="source"
            dense
            color="grey-3"
            :label="`${source}: ${count}`"
          />
        </div>

        <div class="text-caption text-grey-8 q-mb-xs">Проверки серий</div>
        <table class="q-table full-width">
          <tbody>
            <tr v-for="check in seriesChecks" :key="check.key">
              <td>{{ check.label }}</td>
              <td class="text-right">{{ result[check.key] ?? '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="error" class="text-caption text-negative q-mt-sm">Ошибка: {{ error }}</div>

      <q-separator class="q-my-md" />

      <!-- Проверка одного фото по ID: вся цепочка распознавания из базы. -->
      <div class="text-subtitle2 q-mb-xs">Проверка одного фото</div>
      <div class="text-caption text-grey-8 q-mb-sm">
        Введите photo_id — покажем номер таблички, вердикты DINO и HYBRID,
        итоговый арбитраж и путь оригинала.
      </div>
      <div class="row items-center q-gutter-md q-mb-md">
        <q-input
          v-model="tracePhotoId"
          dense
          outlined
          clearable
          label="photo_id"
          placeholder="PH_…"
          style="min-width: 320px; max-width: 100%"
          @keyup.enter="lookupPhoto"
        />
        <q-btn
          color="primary"
          no-caps
          label="Показать"
          :loading="traceLoading"
          :disable="!tracePhotoId.trim()"
          @click="lookupPhoto"
        />
      </div>

      <div v-if="traceError" class="text-caption text-negative">
        Фото не найдено или запрос не выполнен: {{ traceError }}
      </div>

      <template v-if="trace">
        <q-markup-table dense bordered flat class="q-mb-md">
          <tbody>
            <tr>
              <td class="text-weight-medium" style="width: 180px">Фото</td>
              <td>
                {{ trace.photo.filename }}<br />
                <code class="text-caption">{{ trace.photo.source_path }}</code>
                <div class="q-mt-xs">
                  <q-btn
                    dense
                    flat
                    size="sm"
                    color="primary"
                    icon="open_in_new"
                    label="Открыть оригинал"
                    :href="originalUrl(trace.photo.photo_id)"
                    target="_blank"
                  />
                </div>
              </td>
            </tr>
            <tr>
              <td class="text-weight-medium">Съёмка / размер</td>
              <td>
                {{ fmtWhen(trace.photo.taken_at) }} ·
                {{ trace.photo.width }}×{{ trace.photo.height }} ·
                {{ fmtBytes(trace.photo.size_bytes) }}
              </td>
            </tr>
            <tr>
              <td class="text-weight-medium">Номер таблички</td>
              <td>
                <template v-if="trace.plate">
                  <b>{{ trace.plate.number }}{{ trace.plate.suffix || '' }}</b>
                  ({{ trace.plate.status || '—' }})
                </template>
                <span v-else class="text-grey-7">не прочитан</span>
              </td>
            </tr>
            <tr>
              <td class="text-weight-medium">DINO</td>
              <td>
                <template v-if="trace.dino">
                  <b>{{ trace.dino.best_label }}</b>
                  <span class="text-caption text-grey-8">
                    (слепок {{ trace.dino.best_id }}, прогон {{ trace.dino.run_id }},
                    батч {{ trace.dino.batch_id }}, {{ fmtWhen(trace.dino.finished_at) }})
                  </span>
                  <div class="text-caption text-grey-8">
                    score {{ fmt4(trace.dino.score) }} · второй
                    {{ fmt4(trace.dino.second_score) }} · отрыв
                    {{ fmt4(trace.dino.margin) }} · уверенность
                    {{ trace.dino.confidence || '—' }} · статус {{ trace.dino.status }}
                    <span v-if="trace.dino.error">· ошибка: {{ trace.dino.error }}</span>
                  </div>
                </template>
                <span v-else class="text-grey-7">нет вердикта DINO</span>
              </td>
            </tr>
            <tr>
              <td class="text-weight-medium">HYBRID</td>
              <td>
                <template v-if="trace.hybrid">
                  DINO: <b>{{ trace.hybrid.original_label }}</b> → финал:
                  <b>{{ trace.hybrid.final_label }}</b>
                  <span class="text-caption text-grey-8">
                    (прогон {{ trace.hybrid.run_id }},
                    {{ fmtWhen(trace.hybrid.finished_at) }})
                  </span>
                  <div class="text-caption text-grey-8">
                    разногласие с DINO:
                    {{ trace.hybrid.differs_from_dino ? 'да' : 'нет' }} ·
                    score {{ fmt4(trace.hybrid.old_score) }} →
                    {{ fmt4(trace.hybrid.score) }} · отрыв
                    {{ fmt4(trace.hybrid.margin) }}
                  </div>
                  <div class="text-caption text-grey-8">
                    Соседи/серия: {{ neighborsText(trace.hybrid.neighbors) }}
                  </div>
                </template>
                <span v-else class="text-grey-7">нет вердикта HYBRID</span>
              </td>
            </tr>
            <tr>
              <td class="text-weight-medium">Итоговый арбитраж</td>
              <td>
                <template v-if="trace.arbitration.final.label">
                  <b>{{ trace.arbitration.final.label }}</b>
                  <span class="text-caption text-grey-8">
                    (источник: {{ trace.arbitration.final.source }})
                  </span>
                </template>
                <span v-else class="text-grey-7">адрес не назначен</span>
                <div
                  v-if="trace.arbitration.override"
                  class="text-caption text-grey-8"
                >
                  Правка поверх: {{ trace.arbitration.override.simple_address }}
                  ({{ trace.arbitration.override.source
                  }}<template v-if="trace.arbitration.override.plate_number">
                    , номер {{ trace.arbitration.override.plate_number }}</template>)
                </div>
              </td>
            </tr>
          </tbody>
        </q-markup-table>
      </template>
    </q-card-section>
  </q-card>
</template>
