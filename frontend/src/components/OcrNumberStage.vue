<script setup>
// Этап «Нумерация»: читает номер таблички «Разр. № …» под щитом и сохраняет
// его в photo_regions. Не обязателен: без включения пайплайн работает без него.
// Номер можно сопоставить с адресом из справочника (колонка «Номер») и присвоить
// адрес напрямую, минуя Дино/Гибрид, — это режим «только по нумерации».
import { computed, onMounted, ref, watch } from 'vue'
import { Notify } from 'quasar'

import {
  fetchAddressPickerRows,
  fetchOcrNumberModels,
  fetchOcrNumberSettings,
  pauseOcrNumberJobs,
  resumeOcrNumberJobs,
  runOcrNumber,
  saveOcrNumberSettings,
  stopOcrNumberJobs,
} from '../api/client'
import { usePipelineStore } from '../stores/pipeline'

const loading = ref(false)
const saving = ref(false)
const running = ref(false)
const settings = ref({
  enabled: false,
  mode: 'off',
  backend: 'qwen',
  provider: 'ollama',
  model: '',
  variants: ['strip', 'edges'],
  workers: 0,
  device: 'cpu',
  gpu_ratio: 0.5,
  enhance: 'auto',
  enhance_modes: ['off', 'auto', 'always'],
  address_ids: [],
  numbering_only_enabled: false,
  numbering_only_address_ids: [],
  run_after_sort: true,
  scan_only_new: false,
  modes: ['off', 'all', 'disputed', 'addresses'],
  backends: ['qwen', 'paddle', 'both'],
  devices: ['cpu', 'gpu', 'both'],
  default_workers: 6,
})

const addressGroups = ref([])
const addressRows = ref([])
const models = ref([])
const providers = ref(['ollama', 'openai'])

// Выбранные группы верхней панели справочника; отдельный список адресов —
// поверх групп. Группа добавляет все свои адреса одним кликом.
const poolGroups = ref([])
const numberingGroups = ref([])

const runResult = ref(null)
const runError = ref(null)

async function load() {
  loading.value = true
  try {
    const [remote, picker] = await Promise.all([
      fetchOcrNumberSettings(),
      fetchAddressPickerRows(),
    ])

    settings.value = {
      ...settings.value,
      ...remote,
      modes: ['off', 'all', 'disputed', 'addresses'],
      backends: ['qwen', 'paddle', 'both'],
      devices: ['cpu', 'gpu', 'both'],
    }

    addressGroups.value = picker.groups || []
    addressRows.value = picker.items || []

    loadModels(settings.value.provider)

    // Восстанавливаем группы по сохранённому пулу адресов.
    poolGroups.value = groupsForAddresses(settings.value.address_ids)
    numberingGroups.value = groupsForAddresses(
      settings.value.numbering_only_address_ids,
    )
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    loading.value = false
  }
}

function groupsForAddresses(ids) {
  const selected = new Set((ids || []).map(Number))
  return addressGroups.value
    .filter((group) => group.items?.length)
    .filter((group) => group.items.every((item) => selected.has(Number(item.address_id))))
    .map((group) => group.key)
}

function addressOptions(groups) {
  const keys = new Set(groups || [])
  const items = keys.size
    ? addressRows.value.filter((item) => keys.has(item.panel_group))
    : addressRows.value

  return items.map((item) => ({
    label: `${item.number ? `№ ${item.number} · ` : ''}${item.simple_address || item.legal_address}`,
    value: item.address_id,
    caption: item.legal_address,
  }))
}

const poolAddressOptions = computed(() => addressOptions(poolGroups.value))
const numberingAddressOptions = computed(() => addressOptions(numberingGroups.value))

// Доля GPU в режиме «CPU + GPU»: хранится 0..1, в интерфейсе проценты.
const gpuPercent = computed({
  get: () => Math.round(Number(settings.value.gpu_ratio ?? 0.5) * 100),
  set: (value) => {
    const percent = Math.max(0, Math.min(100, Number(value) || 0))
    settings.value.gpu_ratio = percent / 100
  },
})

// Выключатели разделов — это те же режимы, а не второй независимый состояние:
// включил «Только спорные» — режим стал disputed, включил пул — addresses.
// Поэтому выключатели не могут противоречить селекту «Режим».
const disputedMode = computed({
  get: () => settings.value.mode === 'disputed',
  set: (value) => {
    settings.value.mode = value ? 'disputed' : 'all'
  },
})

const addressesMode = computed({
  get: () => settings.value.mode === 'addresses',
  set: (value) => {
    settings.value.mode = value ? 'addresses' : 'all'
  },
})

// Группы и отдельные адреса — два уровня выбора. Отметка группы добавляет
// все её адреса, снятие группы убирает только адреса этой группы; вручную
// добавленные отдельные адреса и другие группы не трогаем. Отдельный адрес
// можно снять в мультиселекте не снимая саму группу.
function idsForGroup(group) {
  return addressRows.value
    .filter((item) => item.panel_group === group)
    .map((item) => Number(item.address_id))
}

function isVideoScreen(item) {
  const format = String(item.format || '').trim().toLocaleLowerCase('ru')
  return (
    item.scope === 'screens'
    || item.panel_group === 'screens'
    || format.includes('видеоэкран')
    || format.includes('экран')
    || format.includes('screen')
  )
}

function selectAllNonVideoScreens() {
  const ids = addressRows.value
    .filter((item) => !isVideoScreen(item))
    .map((item) => Number(item.address_id))
    .filter((id) => Number.isFinite(id))

  settings.value.numbering_only_enabled = true
  settings.value.numbering_only_address_ids = Array.from(new Set(ids)).sort((a, b) => a - b)
}

function syncGroups(listKey, groups, previous) {
  const before = new Set(previous || [])
  const after = new Set(groups || [])
  const current = new Set((settings.value[listKey] || []).map(Number))
  const result = new Set(current)

  for (const group of after) {
    if (before.has(group)) continue
    for (const id of idsForGroup(group)) result.add(id)
  }

  for (const group of before) {
    if (after.has(group)) continue
    for (const id of idsForGroup(group)) result.delete(id)
  }

  settings.value[listKey] = Array.from(result)
}

watch(poolGroups, (groups, previous) => {
  syncGroups('address_ids', groups, previous)
})

watch(numberingGroups, (groups, previous) => {
  syncGroups('numbering_only_address_ids', groups, previous)
})

async function save() {
  saving.value = true
  try {
    const payload = {
      enabled: settings.value.enabled,
      mode: settings.value.mode,
      backend: settings.value.backend,
      provider: settings.value.provider,
      model: settings.value.model,
      variants: settings.value.variants,
      workers: settings.value.workers,
      device: settings.value.device,
      gpu_ratio: settings.value.gpu_ratio,
      enhance: settings.value.enhance,
      address_ids: settings.value.address_ids,
      numbering_only_enabled: settings.value.numbering_only_enabled,
      numbering_only_address_ids: settings.value.numbering_only_address_ids,
      run_after_sort: settings.value.run_after_sort,
      scan_only_new: settings.value.scan_only_new,
    }
    const updated = await saveOcrNumberSettings(payload)
    settings.value = { ...settings.value, ...updated }
    Notify.create({ type: 'positive', message: 'Настройки нумерации сохранены' })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    saving.value = false
  }
}

async function runNow() {
  running.value = true
  runError.value = null
  runResult.value = null

  try {
    runResult.value = await runOcrNumber({
      mode: settings.value.mode,
      backend: settings.value.backend,
      provider: settings.value.provider,
      model: settings.value.model,
      variants: settings.value.variants,
      workers: settings.value.workers,
      device: settings.value.device,
      gpu_ratio: settings.value.gpu_ratio,
      enhance: settings.value.enhance,
      address_ids: settings.value.address_ids,
      numbering_only_enabled: settings.value.numbering_only_enabled,
      numbering_only_address_ids: settings.value.numbering_only_address_ids,
      scan_only_new: settings.value.scan_only_new,
    })
    Notify.create({ type: 'positive', message: 'Нумерация поставлена в очередь' })
  } catch (err) {
    runError.value = err.message || String(err)
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    running.value = false
  }
}

const ocrJobBusy = ref({ stop: false, pause: false, resume: false })

async function stopOcrNow() {
  ocrJobBusy.value.stop = true
  try {
    const res = await stopOcrNumberJobs()
    Notify.create({ type: 'positive', message: `OCR остановлен: ${res.cancelled ?? 0} заданий` })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    ocrJobBusy.value.stop = false
  }
}

async function pauseOcrNow() {
  ocrJobBusy.value.pause = true
  try {
    const res = await pauseOcrNumberJobs()
    Notify.create({ type: 'positive', message: `OCR поставлена на паузу: ${res.paused ?? 0} заданий` })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    ocrJobBusy.value.pause = false
  }
}

async function resumeOcrNow() {
  ocrJobBusy.value.resume = true
  try {
    // С фильтром: если последний прогон остановлен — поднимаем только его
    // задания с паузы; иначе — только задания ручной паузы из этой вкладки.
    // Стор лениво: компонент может монтироваться без Pinia (тесты).
    let runId = null
    try {
      const pipeline = usePipelineStore()
      if (pipeline.runStatus === 'STOPPED') runId = pipeline.runId
    } catch {
      runId = null
    }
    const res = await resumeOcrNumberJobs(runId)
    Notify.create({
      type: 'positive',
      message: runId
        ? `OCR прогона ${runId} возобновлена: ${res.resumed ?? 0} заданий`
        : `OCR возобновлена: ${res.resumed ?? 0} заданий`,
    })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    ocrJobBusy.value.resume = false
  }
}

const modeOptions = computed(() => [
  { label: 'Выключен', value: 'off' },
  { label: 'Все billboard-фото', value: 'all' },
  { label: 'Только спорные кадры', value: 'disputed' },
  { label: 'По пулу адресов', value: 'addresses' },
])

const providerOptions = computed(() => [
  { label: 'Ollama (локально)', value: 'ollama' },
  { label: 'OpenAI-compatible', value: 'openai' },
])

const modelOptions = computed(() => {
  const options = (models.value || []).map((item) => ({
    label: item.name || item.id || item,
    value: item.name || item.id || item,
  }))

  // Текущая сохранённая модель не должна пропасть, даже если провайдер
  // сейчас недоступен или не отдаёт её в списке.
  if (
    settings.value.model &&
    !options.some((option) => option.value === settings.value.model)
  ) {
    options.unshift({
      label: `${settings.value.model} (сохранено)`,
      value: settings.value.model,
    })
  }

  return options
})

async function loadModels(provider) {
  try {
    const data = await fetchOcrNumberModels(provider || settings.value.provider)
    models.value = data.models || []
    if (Array.isArray(data.providers) && data.providers.length) {
      providers.value = data.providers
    }
    if (data.current_model && !settings.value.model) {
      settings.value.model = data.current_model
    }
  } catch {
    // Провайдер недоступен / список не отдался: модель можно ввести вручную.
    models.value = []
  }
}

watch(
  () => settings.value.provider,
  (provider) => loadModels(provider),
)

const backendOptions = computed(() => [
  { label: 'Qwen3-VL 4B (Ollama, CPU/GPU)', value: 'qwen' },
  { label: 'PaddleOCR (быстрый baseline)', value: 'paddle' },
  { label: 'Оба бэкенда', value: 'both' },
])

const deviceOptions = computed(() => [
  { label: 'CPU', value: 'cpu' },
  // Нумерация — чисто GPU-процесс; CPU+GPU-разделение исключено.
  { label: 'GPU (чисто GPU-процесс)', value: 'gpu' },
])

const groupOptions = computed(() =>
  addressGroups.value.map((group) => ({
    label: `${group.label} (${group.count})`,
    value: group.key,
  })),
)

onMounted(load)
</script>

<template>
  <q-card flat bordered>
    <q-card-section>
      <div class="text-subtitle2 q-mb-xs">Нумерация</div>
      <div class="text-caption text-grey-8 q-mb-md">
        Этап читает номер таблички «Разр. № …» под рекламным щитом и сохраняет
        его в регионы. Не обязателен: без включения пайплайн работает как
        раньше, Гибрид — без номера. Номер сопоставляется с колонкой «Номер»
        справочника адресов; для выбранных адресов можно присвоить адрес
        напрямую, минуя Дино и Гибрид.
      </div>

      <div class="row items-center q-gutter-md q-mb-md">
        <q-toggle
          :model-value="settings.enabled"
          label="Включить этап"
          color="primary"
          @update:model-value="settings.enabled = $event"
        />
        <q-btn
          color="primary"
          no-caps
          label="Сохранить"
          :loading="saving"
          @click="save"
        />
      </div>

      <div class="row items-center q-gutter-md q-mb-md">
        <q-select
          v-model="settings.mode"
          :options="modeOptions"
          dense
          outlined
          emit-value
          map-options
          label="Режим"
          style="max-width: 240px"
        />
        <q-select
          v-model="settings.device"
          :options="deviceOptions"
          dense
          outlined
          emit-value
          map-options
          label="Устройство"
          style="max-width: 200px"
        />
        <q-input
          v-model.number="settings.workers"
          type="number"
          dense
          outlined
          min="0"
          :max="64"
          label="CPU-процессов"
          hint="0 — половина ядер"
          style="max-width: 170px"
        />
        <q-input
          v-if="settings.device === 'both'"
          v-model.number="gpuPercent"
          type="number"
          dense
          outlined
          min="0"
          max="100"
          suffix="%"
          label="Доля GPU"
          hint="75% — GPU быстрее"
          style="max-width: 150px"
        />
        <q-select
          v-model="settings.enhance"
          :options="[
            { label: 'Без подготовки', value: 'off' },
            { label: 'Только тёмные (авто)', value: 'auto' },
            { label: 'Все кадры', value: 'always' },
          ]"
          dense
          outlined
          emit-value
          map-options
          label="Подготовка кропа"
          style="max-width: 220px"
        />
        <q-select
          v-model="settings.backend"
          :options="backendOptions"
          dense
          outlined
          emit-value
          map-options
          label="Бэкенд"
          style="max-width: 260px"
        />
        <template v-if="settings.backend === 'qwen' || settings.backend === 'both'">
          <q-select
            v-model="settings.provider"
            :options="providerOptions"
            dense
            outlined
            emit-value
            map-options
            label="Провайдер OCR"
            style="max-width: 200px"
          />
          <q-select
            v-model="settings.model"
            :options="modelOptions"
            dense
            outlined
            emit-value
            map-options
            use-input
            fill-input
            input-debounce="300"
            label="Модель"
            style="max-width: 320px"
            hint="Список от провайдера; можно ввести вручную. Пусто — по умолчанию."
            @filter="(val, update) => update(() => {})"
            @new-value="(val) => { settings.model = val }"
          >
            <template v-if="!modelOptions.length" #no-option>
              <q-item><q-item-section class="text-grey">
                Список пуст — введите имя модели
              </q-item-section></q-item>
            </template>
          </q-select>
        </template>
        <q-select
          v-model="settings.variants"
          :options="[
            { label: 'strip', value: 'strip' },
            { label: 'edges', value: 'edges' },
            { label: 'cv', value: 'cv' },
          ]"
          multiple
          dense
          outlined
          emit-value
          map-options
          label="Варианты"
          style="max-width: 300px"
        />
      </div>

      <div class="text-caption text-grey-7 q-mb-xs">
        <b>Нумерация — чисто GPU-процесс</b>; разделение CPU + GPU исключено.
        Число CPU-процессов по умолчанию — половина ядер
        ({{ settings.default_workers }}); на GPU-прогоне оно не ускоряет чтение.
      </div>

      <q-separator class="q-my-md" />

      <div class="row items-center q-gutter-md q-mb-xs">
        <q-toggle
          v-model="disputedMode"
          label="Только спорные случаи"
          color="primary"
        />
      </div>
      <div class="text-caption text-grey-8 q-mb-sm">
        Режим «Только спорные кадры» читает номер там, где Дино/Гибрид сменил
        адрес или уверенность ниже порога.
      </div>

      <q-separator class="q-my-md" />

      <div class="row items-center q-gutter-md q-mb-xs">
        <q-toggle
          v-model="addressesMode"
          label="Пул адресов для OCR"
          color="primary"
        />
      </div>
      <div class="text-caption text-grey-8 q-mb-sm">
        Действует в режиме «По пулу адресов». Группа выбирает все свои адреса,
        ниже можно снять отдельные.
      </div>

      <div class="row items-start q-gutter-md q-mb-md">
        <q-select
          v-model="poolGroups"
          :options="groupOptions"
          :disable="!addressesMode"
          multiple
          use-chips
          dense
          outlined
          emit-value
          map-options
          label="Группы"
          style="min-width: 260px; max-width: 420px"
        />
        <q-select
          v-model="settings.address_ids"
          :options="poolAddressOptions"
          :disable="!addressesMode"
          multiple
          use-chips
          dense
          outlined
          emit-value
          map-options
          label="Адреса пула"
          style="min-width: 340px; max-width: 640px"
        />
      </div>

      <q-separator class="q-my-md" />

      <div class="row items-center q-gutter-md q-mb-xs">
        <q-toggle
          v-model="settings.numbering_only_enabled"
          label="Только по нумерации: назначить адрес напрямую"
          color="primary"
        />
        <q-btn
          dense
          no-caps
          color="primary"
          label="Выбрать все не видеоэкраны"
          :disable="!addressRows.length"
          @click="selectAllNonVideoScreens"
        />
      </div>
      <div class="text-caption text-grey-8 q-mb-sm">
        Для выбранных адресов номер таблички ищется в колонке «Номер»
        справочника. Совпадение записывается `source='numbering'`, приоритетнее
        вердиктов Дино/Гибрида; существующие `manual`, `legacy`, `numbering`
        и ручные правки не перезаписываются.
      </div>

      <div class="row items-start q-gutter-md q-mb-md">
        <q-select
          v-model="numberingGroups"
          :options="groupOptions"
          multiple
          use-chips
          dense
          outlined
          emit-value
          map-options
          label="Группы"
          style="min-width: 260px; max-width: 420px"
        />
        <q-select
          v-model="settings.numbering_only_address_ids"
          :options="numberingAddressOptions"
          multiple
          use-chips
          dense
          outlined
          emit-value
          map-options
          label="Адреса только по нумерации"
          class="numbering-address-select"
          style="min-width: 0; width: 100%; max-width: none; flex: 1 1 100%"
          menu-shrink
          popup-content-class="numbering-address-menu"
        />
      </div>

      <div class="text-caption text-grey-7 q-mb-md">
        Этап всегда идёт отдельным шагом между Дино и Гибридой; при отключённом
        или сбойном OCR Гибрид продолжает без номеров. OCR можно также
        запустить самостоятельно, вне порядка прогона, кнопкой ниже.
      </div>

      <q-btn
        color="secondary"
        no-caps
        label="Запустить нумерацию сейчас"
        :loading="running"
        :disable="!settings.enabled"
        @click="runNow"
      />

      <q-separator class="q-my-md" />

      <div class="row items-center q-gutter-md q-mb-md">
        <q-toggle
          v-model="settings.scan_only_new"
          label="Сканировать только новые фото"
          color="primary"
        />
      </div>
      <div class="text-caption text-grey-8 q-mb-md">
        При включённом флаге повторный прогон обрабатывает только фото без
        успешного результата OCR (новые для стадии); уже прочитанные номера
        не перезаписываются.
      </div>

      <div class="row items-center q-gutter-md q-mb-md">
        <q-btn
          color="negative"
          no-caps
          label="Стоп OCR"
          :loading="ocrJobBusy.stop"
          @click="stopOcrNow"
        />
        <q-btn
          color="secondary"
          no-caps
          label="Пауза OCR"
          :loading="ocrJobBusy.pause"
          @click="pauseOcrNow"
        />
        <q-btn
          color="secondary"
          no-caps
          label="Продолжить OCR"
          :loading="ocrJobBusy.resume"
          @click="resumeOcrNow"
        />
      </div>

      <div v-if="runError" class="text-caption text-negative q-mt-sm">Ошибка: {{ runError }}</div>
      <div v-if="runResult" class="text-caption text-grey-7 q-mt-sm">
        Запущено: {{ runResult.photos }} фото · заданий: {{ runResult.jobs }} · режим: {{ runResult.mode }}
      </div>
    </q-card-section>
  </q-card>
</template>

<style scoped>
.numbering-address-select {
  min-width: 0;
}
</style>

<style>
/* Выпадающий список «Адреса только по нумерации»: широкий, с прокруткой.
   QMenu позиционируется инлайном, поэтому здесь нужны !important. */
.numbering-address-menu {
  left: 16px !important;
  right: auto !important;
  width: calc(100vw - 32px) !important;
  max-width: calc(100vw - 32px) !important;
  max-height: 32vh !important;
  overflow-y: auto !important;
  overflow-x: hidden !important;
}
</style>
