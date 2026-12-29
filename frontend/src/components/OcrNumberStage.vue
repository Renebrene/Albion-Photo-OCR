<script setup>
// Этап «Нумерация»: читает номер таблички «Разр. № …» под щитом и сохраняет
// его в photo_regions. Не обязателен: без включения пайплайн работает без него.
// Номер можно сопоставить с адресом из справочника (колонка «Номер») и присвоить
// адрес напрямую, минуя Дино/Гибрид, — это режим «только по нумерации».
import { computed, onMounted, ref, watch } from 'vue'
import { Notify } from 'quasar'

import { confirmDialog } from '../composables/confirmDialog'
import {
  fetchAddressPickerRows,
  fetchJobs,
  fetchOcrNumberModels,
  fetchOcrNumberSettings,
  pauseOcrNumberJobs,
  resetOcrNumberSettings,
  resumeOcrNumberJobs,
  runOcrNumber,
  saveOcrNumberSettings,
  stopOcrNumberJobs,
} from '../api/client'
import { usePipelineStore } from '../stores/pipeline'
import { usePoller } from '../composables/usePoller'

const loading = ref(false)
const saving = ref(false)
const running = ref(false)
const settings = ref({
  enabled: false,
  mode: 'off',
  backend: 'qwen',
  provider: 'ollama',
  model: '',
  base_url: '',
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
  deep_scan: true,
  modes: ['off', 'all', 'disputed', 'addresses'],
  backends: ['qwen', 'paddle', 'both'],
  devices: ['cpu', 'gpu', 'both'],
  default_workers: 6,
})

const addressGroups = ref([])
const addressRows = ref([])
const models = ref([])
const providers = ref(['ollama', 'openai'])

// Облачный OCR: ключ приходит только маской. Пустое поле при сохранении
// означает «не менять», отдельная кнопка очищает ключ.
const apiKey = ref('')
const apiKeySet = ref(false)
const apiKeyHint = ref('')
const clearingKey = ref(false)
const resetting = ref(false)

// Выбранные группы верхней панели справочника; отдельный список адресов —
// поверх групп. Группа добавляет все свои адреса одним кликом.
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
      // Бэкенд больше не выбирается: всегда основной (qwen). Спорные случаи и
      // пул адресов не выбираются здесь — объёмом OCR управляет режим
      // пайплайна (B — все новые, C — спорные).
      backend: 'qwen',
      modes: ['off', 'all'],
      backends: ['qwen'],
      devices: ['cpu', 'gpu'],
    }

    apiKey.value = ''
    apiKeySet.value = Boolean(remote?.api_key_set)
    apiKeyHint.value = remote?.api_key_hint || ''

    if (!['off', 'all'].includes(settings.value.mode)) {
      settings.value.mode = 'all'
    }

    addressGroups.value = picker.groups || []
    addressRows.value = picker.items || []

    loadModels(settings.value.provider)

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

const numberingAddressOptions = computed(() => addressOptions(numberingGroups.value))

// Доля GPU в режиме «CPU + GPU»: хранится 0..1, в интерфейсе проценты.
const gpuPercent = computed({
  get: () => Math.round(Number(settings.value.gpu_ratio ?? 0.5) * 100),
  set: (value) => {
    const percent = Math.max(0, Math.min(100, Number(value) || 0))
    settings.value.gpu_ratio = percent / 100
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

watch(numberingGroups, (groups, previous) => {
  syncGroups('numbering_only_address_ids', groups, previous)
})

async function save() {
  saving.value = true
  try {
    const payload = {
      enabled: settings.value.enabled,
      mode: settings.value.mode,
      // Выбор бэкенда убран: по умолчанию и всегда — qwen.
      backend: 'qwen',
      provider: settings.value.provider,
      model: settings.value.model,
      base_url: settings.value.base_url || '',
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
      deep_scan: settings.value.deep_scan,
    }
    if (apiKey.value) payload.api_key = apiKey.value
    const updated = await saveOcrNumberSettings(payload)
    settings.value = { ...settings.value, ...updated, backend: 'qwen' }
    apiKey.value = ''
    apiKeySet.value = Boolean(updated?.api_key_set)
    apiKeyHint.value = updated?.api_key_hint || ''
    Notify.create({ type: 'positive', message: 'Настройки нумерации сохранены' })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    saving.value = false
  }
}

async function clearKey() {
  clearingKey.value = true
  try {
    const updated = await saveOcrNumberSettings({ api_key: '' })
    apiKey.value = ''
    apiKeySet.value = Boolean(updated?.api_key_set)
    apiKeyHint.value = updated?.api_key_hint || ''
    Notify.create({ type: 'info', message: 'API-ключ нумерации очищен' })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    clearingKey.value = false
  }
}

async function resetDefaults() {
  const confirmed = await confirmDialog({
    title: 'Вернуть настройки нумерации по умолчанию',
    message:
      'Текущие настройки этапа будут заменены запомненным снимком: режим, ' +
      'провайдер и модель, варианты чтения, подготовка кропа, число ' +
      'процессов и список адресов «только по нумерации».',
    okLabel: 'Вернуть',
  })
  if (!confirmed) return

  resetting.value = true
  try {
    const updated = await resetOcrNumberSettings()
    settings.value = {
      ...settings.value,
      ...updated,
      backend: 'qwen',
      modes: ['off', 'all'],
      devices: ['cpu', 'gpu'],
    }
    apiKey.value = ''
    apiKeySet.value = Boolean(updated?.api_key_set)
    apiKeyHint.value = updated?.api_key_hint || ''
    numberingGroups.value = groupsForAddresses(
      settings.value.numbering_only_address_ids,
    )
    await loadModels(settings.value.provider)
    Notify.create({
      type: 'positive',
      message: 'Настройки нумерации возвращены к значениям по умолчанию',
    })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    resetting.value = false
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
      deep_scan: settings.value.deep_scan,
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
    void loadOcrJobs()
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

// --- Состояние заданий OCR для единой кнопки старт/пауза ------------------
const ocrJobs = ref([])

const ocrActivity = computed(() => {
  const jobs = ocrJobs.value || []
  const active = jobs.filter((job) => ['PENDING', 'RUNNING'].includes(job.status))
  const paused = jobs.filter((job) => job.status === 'PAUSED')

  if (active.length) {
    return { state: 'running', label: `идёт (${active.length} заданий)` }
  }

  if (paused.length) {
    return { state: 'paused', label: `пауза (${paused.length} заданий)` }
  }

  return { state: 'idle', label: 'нет активных заданий' }
})

const ocrToggleLabel = computed(() => {
  if (ocrActivity.value.state === 'running') return 'Пауза нумерации'
  if (ocrActivity.value.state === 'paused') return 'Продолжить нумерацию'
  return 'Старт нумерации'
})

const ocrToggleIcon = computed(() =>
  ocrActivity.value.state === 'running' ? 'pause' : 'play_arrow',
)

const ocrActivityColor = computed(() => {
  if (ocrActivity.value.state === 'running') return 'primary'
  if (ocrActivity.value.state === 'paused') return 'orange-9'
  return 'grey-7'
})

async function loadOcrJobs() {
  try {
    // fetchJobs может отсутствовать в моках тестов — индикация необязательна.
    if (typeof fetchJobs !== 'function') return
    const data = await fetchJobs()
    ocrJobs.value = (data.items || []).filter(
      (job) => job.job_type === 'OCR_NUMBER',
    )
  } catch {
    // Опрос состояния не должен мешать настройкам.
  }
}

const ocrPoller = usePoller(loadOcrJobs, { intervalMs: 3000, immediate: true })

// Во время «Обновления базы» ручной старт/возобновление нумерации запрещены
// (сервер отвечает 409): прогон сам ставит OCR-задания по новым правилам.
// Пауза уже идущих заданий остаётся доступной. Стор лениво: без Pinia — null.
const pipelineStoreSafe = (() => {
  try {
    return usePipelineStore()
  } catch {
    return null
  }
})()
const pipelineLocked = computed(() =>
  Boolean(pipelineStoreSafe?.pipelineRunning),
)
const manualStartLocked = computed(
  () => pipelineLocked.value && ocrActivity.value.state !== 'running',
)

async function toggleOcrNow() {
  if (manualStartLocked.value) return

  if (ocrActivity.value.state === 'running') {
    await pauseOcrNow()
  } else if (ocrActivity.value.state === 'paused') {
    await resumeOcrNow()
  } else {
    await runNow()
  }
  await loadOcrJobs()
}

const modeOptions = computed(() => [
  { label: 'Выключен', value: 'off' },
  { label: 'Все billboard-фото', value: 'all' },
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

onMounted(() => {
  load()
  ocrPoller.start()
})
</script>

<template>
  <q-card flat bordered>
    <q-card-section>
      <div class="text-subtitle2 q-mb-xs">Нумерация</div>

      <!-- Сначала — включение этапа: выключен — вся страница ниже неактивна. -->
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
        <q-btn
          flat
          no-caps
          color="negative"
          icon="restore"
          label="Вернуть настройки по умолчанию"
          :loading="resetting"
          @click="resetDefaults"
        />
      </div>

      <div class="text-caption text-grey-8 q-mb-md">
        Этап читает номер таблички «Разр. № …» под рекламным щитом и сохраняет
        его в регионы. Не обязателен: без включения пайплайн работает как
        раньше, Гибрид — без номера. Номер сопоставляется с колонкой «Номер»
        справочника адресов; для выбранных адресов можно присвоить адрес
        напрямую, минуя Дино и Гибрид.
      </div>

      <fieldset class="ocr-fieldset" :disabled="!settings.enabled">
      <!-- Старт/пауза одной кнопкой с индикацией, рядом стоп и «только новые». -->
      <div class="row items-center q-gutter-md q-mb-xs">
        <q-btn
          :icon="ocrToggleIcon"
          :label="ocrToggleLabel"
          color="primary"
          no-caps
          :loading="running || ocrJobBusy.pause || ocrJobBusy.resume"
          :disable="manualStartLocked"
          @click="toggleOcrNow"
        />
        <q-badge :color="ocrActivityColor" :label="`Сейчас: ${ocrActivity.label}`" />
        <q-separator vertical />
        <q-btn
          color="negative"
          outline
          no-caps
          icon="stop_circle"
          label="Стоп OCR"
          :loading="ocrJobBusy.stop"
          @click="stopOcrNow"
        />
        <q-toggle
          v-model="settings.scan_only_new"
          label="Только новые фото"
          color="primary"
        />
        <q-toggle
          v-model="settings.deep_scan"
          label="Повторное чтение без номера (весь кадр)"
          color="primary"
        />
      </div>
      <div class="text-caption text-grey-8 q-mb-md">
        Одна кнопка по фактическому состоянию заданий: старт → пауза →
        продолжить. «Только новые фото»: повторный запуск обрабатывает лишь
        фото без успешного результата OCR (известного номера из
        справочника); уже прочитанные номера не перезаписываются.
        «Повторное чтение без номера»: после основного
        прохода фото без прочитанного номера проверяются по верхней части
        всего кадра полосами (щит мог не попасть в детектор). Настройки выше
        сохраняются кнопкой «Сохранить».
        <span v-if="pipelineLocked" class="text-orange-9 text-weight-medium">
          Идёт обновление базы: ручной запуск нумерации недоступен до его
          завершения, паузы или прерывания.
        </span>
      </div>

      <q-separator class="q-my-md" />

      <!-- Настройки — сетка: контролы выровнены по верхнему краю, подписи
           под ними, чтобы длинные подсказки не разъезжали строку. -->
      <div class="ocr-settings-grid q-mb-md">
        <div class="ocr-setting">
          <q-select
            v-model="settings.mode"
            :options="modeOptions"
            dense
            outlined
            emit-value
            map-options
            aria-label="Режим нумерации"
          />
          <div class="ocr-setting__label">Режим</div>
        </div>
        <div class="ocr-setting">
          <q-select
            v-model="settings.device"
            :options="deviceOptions"
            dense
            outlined
            emit-value
            map-options
            aria-label="Устройство"
          />
          <div class="ocr-setting__label">Устройство</div>
        </div>
        <div class="ocr-setting">
          <q-input
            v-model.number="settings.workers"
            type="number"
            dense
            outlined
            min="0"
            :max="64"
            aria-label="CPU-процессов"
          />
          <div class="ocr-setting__label">CPU-процессов · 0 — половина ядер</div>
        </div>
        <div v-if="settings.device === 'both'" class="ocr-setting">
          <q-input
            v-model.number="gpuPercent"
            type="number"
            dense
            outlined
            min="0"
            max="100"
            suffix="%"
            aria-label="Доля GPU"
          />
          <div class="ocr-setting__label">Доля GPU · 75% — GPU быстрее</div>
        </div>
        <div class="ocr-setting">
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
            aria-label="Подготовка кропа"
          />
          <div class="ocr-setting__label">Подготовка кропа</div>
        </div>
        <div class="ocr-setting">
          <q-select
            v-model="settings.provider"
            :options="providerOptions"
            dense
            outlined
            emit-value
            map-options
            aria-label="Провайдер OCR"
            class="ocr-provider-select"
          />
          <div class="ocr-setting__label">Провайдер OCR</div>
        </div>
        <div class="ocr-setting ocr-setting--wide">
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
            aria-label="Модель"
            @filter="(val, update) => update(() => {})"
            @new-value="(val) => { settings.model = val }"
          >
            <template v-if="!modelOptions.length" #no-option>
              <q-item><q-item-section class="text-grey">
                Список пуст — введите имя модели
              </q-item-section></q-item>
            </template>
          </q-select>
          <div class="ocr-setting__label">
            Модель · список от провайдера, можно ввести вручную; пусто — по умолчанию
          </div>
        </div>
        <div class="ocr-setting">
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
            aria-label="Варианты чтения"
          />
          <div class="ocr-setting__label">Варианты чтения</div>
        </div>
      </div>

      <q-banner
        v-if="settings.provider === 'openai'"
        dense
        class="bg-orange-1 text-orange-10 q-mb-sm"
      >
        Облачный провайдер отправляет кропы табличек на внешний сервис.
        Включайте только по согласованию и без персональных данных.
      </q-banner>
      <div v-if="settings.provider === 'openai'" class="ocr-settings-grid q-mb-sm">
        <div class="ocr-setting ocr-setting--wide">
          <q-input
            v-model="settings.base_url"
            dense
            outlined
            aria-label="Base URL облачного OCR"
            class="ocr-base-url"
          />
          <div class="ocr-setting__label">
            Base URL · например, https://api.openai.com/v1
          </div>
        </div>
        <div class="ocr-setting">
          <q-input
            v-model="apiKey"
            type="password"
            dense
            outlined
            aria-label="API-ключ"
          />
          <div class="ocr-setting__label">
            API-ключ{{
              apiKeySet
                ? ` · сохранён ${apiKeyHint || ''}, пусто — не менять`
                : ''
            }}
          </div>
        </div>
        <div v-if="apiKeySet" class="ocr-setting">
          <q-btn
            flat
            dense
            no-caps
            color="negative"
            label="Очистить ключ"
            :loading="clearingKey"
            @click="clearKey"
          />
        </div>
      </div>

      <div class="text-caption text-grey-7 q-mb-xs">
        <b>Нумерация — чисто GPU-процесс</b>; разделение CPU + GPU исключено.
        Число CPU-процессов по умолчанию — половина ядер
        ({{ settings.default_workers }}); на GPU-прогоне оно не ускоряет чтение.
      </div>

      <div class="text-caption text-grey-7 q-mb-md">
        Объём чтения в прогоне определяет режим пайплайна на вкладке «Инспектор» (B — все новые фото, C — только спорные вердикты), поэтому отдельные переключатели здесь не нужны.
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
          class="numbering-address-select numbering-address-field"
          style="min-width: 0; width: 100%; max-width: none; flex: 1 1 100%"
          menu-shrink
          popup-content-class="numbering-address-menu"
        />
      </div>

      <div class="text-caption text-grey-7 q-mb-md">
        Этап всегда идёт отдельным шагом между Дино и Гибридой; при отключённом
        или сбойном OCR Гибрид продолжает без номеров. OCR можно также
        запустить самостоятельно, вне порядка прогона, кнопкой выше.
      </div>

      <div v-if="runError" class="text-caption text-negative q-mt-sm">Ошибка: {{ runError }}</div>
      <div v-if="runResult" class="text-caption text-grey-7 q-mt-sm">
        Запущено: {{ runResult.photos }} фото · заданий: {{ runResult.jobs }} · режим: {{ runResult.mode }}
      </div>
      </fieldset>

      <q-separator class="q-my-md" />

      <!-- Что такое нумерация и на чём она работает. -->
      <div class="text-subtitle2 q-mb-xs">Что такое нумерация и технологии</div>
      <div class="text-caption text-grey-8 q-mb-sm">
        <b>Что это.</b> Под каждым рекламным щитом висит табличка «Разр. № …».
        Нумерация находит её и читает номер; номер сопоставляется с колонкой
        «Номер» справочника адресов. Однозначный владелец номера решает адрес
        без DINO (режим пайплайна B), в режиме C номер уточняет спорные
        вердикты в Арбитраже, а для выбранных не-видеоэкранов номер назначает
        адрес напрямую (источник <code>numbering</code>, ручные правки не
        трогаются). Без номера фото идёт обычным путём DINO → Гибрид.
      </div>
      <div class="text-caption text-grey-8 q-mb-sm">
        <b>Как находит табличку.</b> Детектор щитов (YOLO-World) даёт рамку щита;
        зона таблички вырезается из оригинала ниже рамки. Варианты чтения —
        <i>strip</i> (вся полоса под щитом), <i>edges</i> (левая и правая оконечности
        полосы, где табличка обычно стоит) и <i>cv</i> (поиск светлых прямоугольников).
        Подготовка кропа (усиление тёмных/всех кадров) включается настройкой ниже;
        при пустом чтении strip автоматически догоняется edges.
      </div>
      <div class="text-caption text-grey-8">
        <b>Чем читает.</b> Основной бэкенд — зрительная модель Qwen3-VL через Ollama
        на GPU (по умолчанию strip, GPU-процесс): она надёжно читает размытые и мелкие
        таблички. PaddleOCR оставлен запасным быстрым вариантом (на стенде слабых
        табличек дал 0/80 и в прод не пошёл). «CPU-процессов» — это воркеры подготовки
        кропов; само чтение на GPU от них почти не зависит. Замер: ~1,5 с на фото
        (154 с на 100 фото), в дневном инкременте нумерация — самая долгая GPU-стадия
        после QWEN.
      </div>
    </q-card-section>
  </q-card>
</template>

<style scoped>
/* Настройки: все контролы стартуют с одной линии; подпись — под контролом. */
.ocr-settings-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
  align-items: start;
  column-gap: 16px;
  row-gap: 10px;
}

.ocr-setting {
  min-width: 0;
}

.ocr-setting--wide {
  grid-column: span 2;
}

.ocr-setting__label {
  margin-top: 2px;
  font-size: 12px;
  line-height: 1.25;
  color: #616161;
}

.numbering-address-select {
  min-width: 0;
}

/* Выбранные адреса: не выше 5 строк чипсов, дальше — вертикальная прокрутка. */
.numbering-address-field :deep(.q-field__control) {
  max-height: 185px;
  overflow-y: auto;
  align-items: flex-start;
}

/* Всё ниже переключателя этапа неактивно, пока этап выключен. */
.ocr-fieldset {
  border: 0;
  margin: 0;
  padding: 0;
  min-width: 0;
}

.ocr-fieldset:disabled {
  opacity: 0.55;
}
</style>

<style>
/* Выпадающий список «Адреса только по нумерации»: широкий, 5 строк, прокрутка.
   QMenu позиционируется инлайном, поэтому здесь нужны !important. */
.numbering-address-menu {
  left: 16px !important;
  right: auto !important;
  width: calc(100vw - 32px) !important;
  max-width: calc(100vw - 32px) !important;
  max-height: 265px !important;
  overflow-y: auto !important;
  overflow-x: hidden !important;
}
</style>
