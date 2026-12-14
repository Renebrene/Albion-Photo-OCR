<script setup>
// Working (source) folder for INGEST: choose the folder on the server (in-app
// browser or the OS dialog), pre-check its composition and start the scan.
// The scan itself is a worker job - the browser only enqueues it.
import { computed, onActivated, onMounted, ref } from 'vue'
import { Notify } from 'quasar'

import {
  backfillPreviews,
  browseFolders,
  fetchIngestFolder,
  fetchIngestFolderMonthly,
  fetchJob,
  fetchPipelineMode,
  fetchPreviewsInventory,
  purgeOrphanPreviews,
  repointOriginals as repointOriginalsApi,
  runIngest,
  saveIngestFolder,
  savePipelineMode,
  scanIngestFolder,
} from '../api/client'
import { confirmDialog } from '../composables/confirmDialog'
import { usePoller } from '../composables/usePoller'
import { PERIODS, periodRange } from '../utils/periodRange'
import PipelineModeDiagram from './PipelineModeDiagram.vue'

const path = ref('')
const checkedPath = ref('')
const state = ref({
  configured: '',
  files: 0,
  photos: 0,
  videos: 0,
  media_files: 0,
  bytes: 0,
  photo_bytes: 0,
  video_bytes: 0,
  extensions: {},
  resolutions: {},
  monthly: [],
  problem_count: 0,
  photo_problem_count: null,
  video_problem_count: null,
  problems: [],
  preliminary: true,
  truncated: false,
  timed_out: false,
  exists: false,
  excluded_by_period: 0,
  in_period: 0,
  period_applied: false,
  last_inspection_at: null,
  new_photos: null,
  new_videos: null,
  new_bytes: null,
})
// Месячная сводка живёт отдельно от полного состояния папки: она берётся
// только из базы (taken_at) и перечитывается при любом изменении данных —
// дорого стоит файловый обход folder_state, а не группировка по месяцам.
const monthlyRows = ref([])
const busy = ref(false)
const jobId = ref(null)
// Когда пользователь нажал «Проверить» (или статистика загрузилась):
// подпись «Инспекция <дата> выявила: N фото / M видео» в статистике папки.
const checkedAt = ref(null)
// Итог задания: без него «зарегистрировано 0» выглядит так, будто инспектор
// не увидел файлы, хотя они просто уже есть в базе (владелец, 21.11.2026).
const job = ref(null)
const jobError = ref('')

const JOB_STATES = {
  PENDING: 'в очереди',
  RUNNING: 'выполняется',
  PAUSED: 'пауза',
  DONE: 'готово',
  FAILED: 'ошибка',
  CANCELLED: 'отменено',
}
const JOB_ACTIVE = ['PENDING', 'RUNNING', 'PAUSED']

// Какой завершившийся job уже обновил статистику, чтобы не перезагружать
// панель на каждом тике после остановки поллера.
const refreshedJobId = ref(null)

async function pollJob() {
  const id = jobId.value
  if (!id) return

  try {
    // Прогресс и итог читаются тем же endpoint'ом, что у остальных заданий.
    job.value = await fetchJob(id)
    jobError.value = ''
  } catch (err) {
    jobError.value = err.message
  } finally {
    const terminal = !job.value || !JOB_ACTIVE.includes(job.value.status)
    if (terminal) jobPoller.stop()
    // После инспекции в базе появились новые фото и их даты съёмки:
    // помесячная сводка и счётчики должны пересчитаться сразу, а не только
    // после перезагрузки страницы.
    if (terminal && job.value?.status === 'DONE' && refreshedJobId.value !== id) {
      refreshedJobId.value = id
      await Promise.all([load(), loadPreviews(), loadMonthly()])
    }
  }
}

const jobPoller = usePoller(pollJob, { intervalMs: 2000, immediate: true })

// Числа из result задания: что нашлось, что нового, что уже было в базе.
const jobSummary = computed(() => {
  const result = job.value?.result

  if (!result) return []

  const counters = result.counters || {}
  const videos = result.videos || {}

  const items = [
    { label: 'файлов найдено', value: Number(result.discovered || 0) },
    { label: 'новых фото', value: Number(result.registered || 0) },
    { label: 'уже в базе', value: Number(result.existing || 0) },
    // Превью для новых фото ставит сама инспекция — видно, что работа сделана.
    { label: 'превью поставлено', value: Number(result.preview?.queued || 0) },
    { label: 'битых', value: Number(counters.INVALID || 0) },
    { label: 'видео новых', value: Number(videos.registered || 0) },
    { label: 'видео уже в базе', value: Number(videos.existing || 0) },
  ]

  if (videos.removed_missing) {
    items.push({ label: 'записей видео без файла удалено', value: Number(videos.removed_missing) })
  }

  return items
})

const jobStateLabel = computed(() => JOB_STATES[job.value?.status] || job.value?.status || '')

// ---- глубина сканирования по времени --------------------------------------
// Тот же выбор периода и режима даты, что и в фильтре Грида («Дата» +
// «Период…» из utils/periodRange). Пустой период — вся папка.
const period = ref('all')
const customFrom = ref('')
const customTo = ref('')
const dateMode = ref('upload')

const dateModes = [
  { label: 'Дата загрузки', value: 'upload' },
  { label: 'Дата съёмки', value: 'capture' },
]
const periods = PERIODS

const periodBounds = computed(() =>
  periodRange(period.value, {
    customFrom: customFrom.value || null,
    customTo: customTo.value || null,
  }),
)
// «Период…» без дат ничего не ограничивает: пока границы не заданы, шлём
// запрос так же, как без периода, — иначе сервер отклонил бы пустой диапазон.
const periodActive = computed(
  () => periodBounds.value[0] !== null || periodBounds.value[1] !== null,
)
const requestPeriod = computed(() =>
  periodActive.value
    ? {
        dateFrom: periodBounds.value[0],
        dateTo: periodBounds.value[1],
        dateMode: dateMode.value,
      }
    : {},
)

// In-app folder browser (server directories only).
const browseOpen = ref(false)
const browseBusy = ref(false)
const browseError = ref('')
const browsed = ref({ path: null, parent: null, dirs: [], photos: 0 })

// Error log dialog.
const logOpen = ref(false)

// Превью: число и вес файлов, «сироты» без оригиналов. Считается по всей базе
// (производные файлы не привязаны к папке инспекции), поэтому загружается
// отдельно от статистики папки.
const previews = ref(null)
const previewsLoading = ref(false)
const previewsError = ref('')
const purgeBusy = ref(false)

const orphanBreakdown = computed(() => {
  const reasons = previews.value?.orphans?.reasons || {}
  const labels = {
    root_unavailable: 'том не подключён',
    directory_missing: 'папка оригинала переехала',
    outside_roots: 'оригинал вне корней',
  }

  return Object.entries(labels)
    .filter(([key]) => Number(reasons[key]) > 0)
    .map(([key, label]) => `${label}: ${reasons[key]}`)
    .join(' · ')
})

const currentPathChecked = computed(() => checkedPath.value === path.value.trim())
const showStats = computed(() => Boolean(state.value.exists && currentPathChecked.value))
const canCheck = computed(() => Boolean(path.value.trim()) && !busy.value)
const canScan = computed(() => Boolean(path.value.trim()) && !busy.value)
const hasProblems = computed(() => Number(state.value.problem_count) > 0)
const extensionEntries = computed(() => Object.entries(state.value.extensions || {}))

// Ошибки отдельно по фото и видео. Старый сервер отдаёт только общий
// problem_count и проблемы без kind — тогда считаем по образцу проблем,
// а если и образца нет — относим всё к фото (прежнее поведение).
const photoProblemCount = computed(() => {
  if (state.value.photo_problem_count != null) {
    return Number(state.value.photo_problem_count) || 0
  }

  const problems = state.value.problems || []
  const derived = problems.filter((item) => item.kind === 'photo').length

  if (derived || problems.some((item) => item.kind === 'video')) return derived
  return Number(state.value.problem_count) || 0
})

const videoProblemCount = computed(() => {
  if (state.value.video_problem_count != null) {
    return Number(state.value.video_problem_count) || 0
  }

  return (state.value.problems || []).filter((item) => item.kind === 'video').length
})

// Разрешения: сначала самые частые, при равенстве — по ключу «WxH».
const resolutionEntries = computed(() =>
  Object.entries(state.value.resolutions || {}).sort(
    (a, b) => Number(b[1]) - Number(a[1]) || String(a[0]).localeCompare(String(b[0])),
  ),
)

// От текущего месяца к предыдущим.
const monthlyEntries = computed(() =>
  [...(monthlyRows.value.length ? monthlyRows.value : state.value.monthly || [])].sort(
    (a, b) => String(b.month).localeCompare(String(a.month)),
  ),
)

async function loadMonthly() {
  try {
    const data = await fetchIngestFolderMonthly()

    if (Array.isArray(data?.monthly)) monthlyRows.value = data.monthly
  } catch {
    // Месяцы — вспомогательная сводка: не удалось перечитать — показываем
    // прежние значения, а не роняем панель ошибкой.
  }
}

const MONTH_NAMES_RU = [
  'Январь',
  'Февраль',
  'Март',
  'Апрель',
  'Май',
  'Июнь',
  'Июль',
  'Август',
  'Сентябрь',
  'Октябрь',
  'Ноябрь',
  'Декабрь',
]

function monthLabel(key) {
  const [year, month] = String(key || '').split('-')
  const index = Number(month) - 1

  if (!year || !(index >= 0 && index < 12)) return String(key || '')
  return `${MONTH_NAMES_RU[index]} ${year}`
}

const inspectionDateLabel = computed(() => {
  if (checkedAt.value) return fmtDateTime(checkedAt.value)
  if (state.value.last_inspection_at) return fmtWhen(state.value.last_inspection_at)
  return '—'
})

function humanBytes(bytes) {
  const value = Number(bytes) || 0
  if (value < 1024) return `${value} Б`
  if (value < 1024 ** 2) return `${(value / 1024).toFixed(1)} КБ`
  if (value < 1024 ** 3) return `${(value / 1024 ** 2).toFixed(1)} МБ`
  return `${(value / 1024 ** 3).toFixed(2)} ГБ`
}

function fmtDateTime(value) {
  const date = value instanceof Date ? value : new Date(value)

  if (Number.isNaN(date.getTime())) return String(value || '')

  const pad = (part) => String(part).padStart(2, '0')

  return (
    `${pad(date.getDate())}.${pad(date.getMonth() + 1)}.${date.getFullYear()} ` +
    `${pad(date.getHours())}:${pad(date.getMinutes())}`
  )
}

// «21.11 01:26» — время последней инспекции без года: в панели оно рядом с
// сегодняшними числами, год только мешает.
function fmtWhen(value) {
  if (!value) return ''

  const [date, time = ''] = String(value).replace('T', ' ').split(' ')
  const [, month, day] = date.split('-')

  if (!month || !day) return String(value).slice(0, 16)

  return `${day}.${month} ${time.slice(0, 5)}`.trim()
}

async function load() {
  try {
    state.value = await fetchIngestFolder()
    if (Array.isArray(state.value.monthly)) monthlyRows.value = state.value.monthly
    path.value = state.value.configured || ''
    checkedPath.value = state.value.exists ? state.value.configured : ''
    // Статистика только что посчитана сервером — это и есть «текущий запуск».
    if (state.value.exists) checkedAt.value = new Date()
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  }
}

async function save() {
  busy.value = true
  try {
    state.value = await saveIngestFolder(path.value.trim())
    if (Array.isArray(state.value.monthly)) monthlyRows.value = state.value.monthly
    path.value = state.value.configured
    checkedPath.value = state.value.exists ? state.value.configured : ''
    Notify.create({ type: 'positive', message: 'Папка сохранена' })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    busy.value = false
  }
}

async function check() {
  busy.value = true
  // Снимок пути: за время запроса пользователь может исправить строку, и тогда
  // статистика относилась бы к проверенной папке, а подписывалась бы новым
  // путём. Проверяем ровно то, что ушло на сервер.
  const target = path.value.trim()
  const period = requestPeriod.value

  try {
    const stats = await scanIngestFolder(target, period)
    state.value = { ...state.value, ...stats, configured: target, exists: true }
    if (Array.isArray(stats.monthly)) monthlyRows.value = stats.monthly
    checkedPath.value = target
    checkedAt.value = new Date()

    // Дельта к прошлой инспекции: главное число для ответа «что добавится».
    const fresh = stats.last_inspection_at
      ? `; новых после инспекции ${fmtWhen(stats.last_inspection_at)}: ` +
        `${stats.new_photos ?? 0} фото, ${stats.new_videos ?? 0} видео`
      : '; прошлой инспекции этой папки нет'

    Notify.create({
      type: stats.problem_count ? 'warning' : 'positive',
      message:
        `Найдено: ${stats.photos} фото, ${stats.videos} видео ` +
        `(${humanBytes(stats.bytes)})` +
        (stats.problem_count ? `, проблем: ${stats.problem_count}` : '') +
        (stats.period_applied ? `, в периоде: ${stats.in_period}` : '') +
        fresh,
    })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    busy.value = false
  }
}

async function start() {
  busy.value = true
  // Тот же снимок пути: инспекция должна обойти именно то, что показано в
  // подтверждении, а не то, что успели дописать в поле.
  const target = path.value.trim() || null

  try {
    const result = await runIngest(target, requestPeriod.value)
    jobId.value = result.job_id
    job.value = null
    jobError.value = ''
    if (result.job_id) jobPoller.start()
    const depth = periodActive.value
      ? ` (${dateMode.value === 'capture' ? 'дата съёмки' : 'дата загрузки'}: ` +
        `${periodBounds.value[0] || '…'} — ${periodBounds.value[1] || '…'})`
      : ''
    Notify.create({
      type: result.skipped ? 'warning' : 'positive',
      message: result.skipped
        ? 'Обход этой папки уже в очереди'
        : `Задание инспектирования поставлено в очередь: ${result.job_id}${depth}`,
    })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    busy.value = false
  }
}

/**
 * Пересоздать превью для фото, у которых файлов нет.
 *
 * Работает по photo_id (путь к оригиналу берётся из базы), рабочая папка не
 * сканируется. Фото, чей оригинал недоступен, не удаляются и не меняются —
 * сервер сообщает их число отдельно.
 */
async function rebuildPreviews() {
  busy.value = true
  try {
    const result = await backfillPreviews({ limit: 500 })
    const parts = [
      `без файлов превью: ${result.selected}`,
      `заданий: ${result.queued}`,
    ]

    if (result.already_active) parts.push(`уже в очереди: ${result.already_active}`)

    if (result.originals_missing) {
      Notify.create({
        type: 'warning',
        message:
          `${parts.join(', ')}. Оригинал недоступен у ${result.originals_missing} фото — ` +
          'их записи и превью сохранены, файл нужно вернуть на том.',
      })
    } else {
      Notify.create({
        type: result.queued ? 'positive' : 'info',
        message: parts.join(', '),
      })
    }
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    busy.value = false
    // После пересоздания часть «сирот» может исчезнуть, а число фото с
    // превью — вырасти: пересчитываем сводку.
    loadPreviews()
  }
}

const repointPath = ref('/media/alexice/TEST/новаябазафото')
const repointBusy = ref('') // '' | 'check' | 'apply'
const repointResult = ref(null)
const repointError = ref('')

async function repointOriginalsAction(apply, folderOverride = null) {
  const fromFolder = (folderOverride || repointPath.value || path.value || '').trim()
  if (!fromFolder) {
    Notify.create({ type: 'warning', message: 'Укажите папку для перевески путей' })
    return
  }
  repointBusy.value = apply ? 'apply' : 'check'
  repointError.value = ''
  try {
    const queued = await repointOriginalsApi({ from_folder: fromFolder, apply })
    const jobId = queued?.job_id
    if (!jobId) throw new Error('Не удалось поставить задание перевески')
    // Poll job (scan can take minutes on full folder).
    for (;;) {
      await new Promise((r) => setTimeout(r, 1500))
      const j = await fetchJob(jobId)
      if (j.status === 'DONE') {
        const result = j.result || {}
        repointResult.value = result
        if (apply) {
          Notify.create({
            type: result.updated ? 'positive' : 'info',
            message: result.updated
              ? `Перевешено записей: ${result.updated}`
              : 'Нечего перевешивать (совпадений не найдено)',
          })
          loadPreviews()
        } else {
          Notify.create({
            type: result.repairable_count ? 'info' : 'positive',
            message: result.repairable_count
              ? `Найдены копии для ${result.repairable_count} записей (без файла: ${result.broken})`
              : `Совпадений нет (без файла: ${result.broken}, на месте: ${result.already_ok})`,
          })
        }
        return
      }
      if (j.status === 'FAILED' || j.status === 'CANCELLED') {
        throw new Error(j.error_message || `Задание ${j.status}`)
      }
      // RUNNING/PENDING — keep polling
    }
  } catch (err) {
    repointError.value = err.message
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    repointBusy.value = ''
  }
}

/**
 * «Проверить» у превью без оригиналов: не были ли оригиналы просто
 * перемещены/переименованы. Запускает тот же перевес (dry-run) по текущей
 * папке инспектора и опрашивает задание до результата; найденные копии
 * перевешиваются кнопкой «Перевесить» в модуле перевеса выше. Очищать
 * превью до этой проверки нельзя — живые превью можно потерять зря.
 */
async function checkMovedOriginals() {
  const folder = (checkedPath.value || path.value || '').trim()

  if (folder) repointPath.value = folder

  await repointOriginalsAction(false, folder || null)
}

async function confirmRepoint() {
  const n = repointResult.value?.repairable_count || 0
  if (!n) return
  const ok = await confirmDialog({
    title: 'Перевесить пути/названия?',
    message: `Будет обновлено записей: ${n}. Меняются только source_path и filename (photo_id/превью/DINO/HYBRID/QWEN не трогаются). Перед записью сохраняется отчёт.`,
    okLabel: 'Перевесить',
    cancelLabel: 'Отмена',
    okColor: 'warning',
  })
  if (!ok) return
  await repointOriginalsAction(true)
}

async function loadPreviews() {
  previewsLoading.value = true

  try {
    const data = await fetchPreviewsInventory()
    // Старый сервер без эндпоинта не должен ронять блок: показываем только
    // ожидаемую форму ответа.
    previews.value = data && data.previews ? data : null
    previewsError.value = ''
  } catch (err) {
    previews.value = null
    previewsError.value = err.message
  } finally {
    previewsLoading.value = false
  }
}

/** Удалить превью без оригиналов — только те, где оригинал точно удалён. */
async function purgePreviews() {
  const info = previews.value?.orphans

  if (!info?.purgeable) return

  const ok = await confirmDialog({
    title: 'Удалить превью без оригиналов?',
    message:
      `Будет удалено превью: ${info.purgeable} ` +
      `(${humanBytes(info.purgeable_bytes)}). Записи фото и оригиналы ` +
      'не затрагиваются — удаляются только производные файлы и их записи.',
    okLabel: 'Удалить',
  })

  if (!ok) return

  purgeBusy.value = true

  try {
    const result = await purgeOrphanPreviews()
    Notify.create({
      type: result.photos ? 'positive' : 'info',
      message: result.photos
        ? `Удалено превью: ${result.photos}, файлов: ${result.deleted_files}, ` +
          `освобождено ${humanBytes(result.freed_bytes)}`
        : 'Удалять нечего',
    })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    purgeBusy.value = false
    await loadPreviews()
  }
}

// ---- выбор папки ----------------------------------------------------------

async function openBrowser() {
  browseOpen.value = true
  await loadBrowse(path.value.trim() || null)
}

async function loadBrowse(target) {
  browseBusy.value = true
  browseError.value = ''
  try {
    browsed.value = await browseFolders(target)
  } catch (err) {
    browseError.value = err.message
  } finally {
    browseBusy.value = false
  }
}

async function chooseBrowsed() {
  if (!browsed.value.path) return
  path.value = browsed.value.path
  browseOpen.value = false
  await save()
}

// ---- режим пайплайна ------------------------------------------------------
// Переключатель «старый / number-first». Настройка серверная: применяется к
// следующему прогону, текущий прогон продолжает в зафиксированном режиме.
// Дефолт — number-first (вариант B): так показали тесты A/B/C на всём пуле
// и на пуле сен–дек 2026 (справка по кнопке рядом с переключателем).
const pipelineMode = ref('number_first')
const pipelineModeOptions = [
  { label: 'Старый · A', value: 'legacy' },
  { label: 'Актуальный · B', value: 'number_first' },
  { label: 'Экспериментальный · C', value: 'dino_first_disputed' },
]
const pipelineModeBusy = ref(false)
const pipelineHelpOpen = ref(false)

async function loadPipelineMode() {
  try {
    const data = await fetchPipelineMode()
    if (data?.mode) pipelineMode.value = data.mode
  } catch {
    // Старый сервер без настройки — оставляем дефолтный number-first молча.
    pipelineMode.value = 'number_first'
  }
}

async function changePipelineMode(value) {
  if (value === pipelineMode.value) return

  pipelineModeBusy.value = true

  try {
    const data = await savePipelineMode(value)
    pipelineMode.value = data?.mode || value
    Notify.create({
      type: 'positive',
      message:
        value === 'number_first'
          ? 'Актуальный режим B: следующий прогон пойдёт «номер-первым».'
          : value === 'dino_first_disputed'
            ? 'Экспериментальный режим C: DINO и HYBRID по всем, OCR только спорных.'
            : 'Старый режим A: DINO по всем фото, затем OCR.',
    })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
    await loadPipelineMode()
  } finally {
    pipelineModeBusy.value = false
  }
}

onMounted(() => {
  load()
  loadMonthly()
  loadPreviews()
  loadPipelineMode()
})

// Вкладка Инспекции живёт в keep-alive: при возврате на неё после любого
// процесса (инспекция, прогон обновления базы) месяцы перечитываются из БД.
onActivated(loadMonthly)
</script>

<template>
  <q-card flat bordered>
    <q-card-section class="row q-col-gutter-md">
      <!-- Слева: выбор папки и действия -->
      <div class="col-12 col-md-7">
        <div class="text-subtitle2 q-mb-sm">Инспекция: папка с рабочими фотографиями</div>

        <q-input
          v-model="path"
          dense
          outlined
          label="Путь на сервере"
          @keyup.enter="save"
        >
          <template #append>
            <q-btn
              dense
              flat
              icon="save"
              :loading="busy"
              :disable="!path.trim()"
              @click="save"
            >
              <q-tooltip>Сохранить как рабочую папку</q-tooltip>
            </q-btn>
          </template>
        </q-input>

        <div class="row q-gutter-sm q-mt-sm">
          <q-btn
            dense
            outline
            color="primary"
            icon="folder_open"
            label="Выбрать на сервере"
            @click="openBrowser"
          />
          <q-btn
            dense
            color="primary"
            icon="fact_check"
            label="Проверить"
            :loading="busy"
            :disable="!canCheck"
            @click="check"
          />
          <q-btn
            dense
            color="secondary"
            icon="play_arrow"
            label="Инспектировать"
            :loading="busy"
            :disable="!canScan"
            @click="start"
          >
            <q-tooltip>
              Запустить инспектирование: файлы проверяются декодером и вносятся
              в базу. DINO/HYBRID автоматически не запускаются — сортировка
              запускается отдельно в «Сортировке».
            </q-tooltip>
          </q-btn>
        </div>

        <!-- Глубина сканирования: те же «Дата» и «Период…», что в фильтре Грида -->
        <div class="row q-gutter-sm q-mt-sm items-center">
          <q-select
            v-model="dateMode"
            :options="dateModes"
            dense
            outlined
            emit-value
            map-options
            option-label="label"
            option-value="value"
            label="Дата"
            style="min-width: 140px"
          >
            <q-tooltip>
              «Дата загрузки» — по дате самого файла (файл вне периода не
              читается). «Дата съёмки» — по EXIF: файл всё равно читается,
              но в базу попадут только снимки за период.
            </q-tooltip>
          </q-select>
          <q-select
            v-model="period"
            :options="periods"
            dense
            outlined
            emit-value
            map-options
            option-label="label"
            option-value="value"
            label="Период"
            style="min-width: 150px"
          />
          <template v-if="period === 'custom'">
            <q-input
              v-model="customFrom"
              dense
              outlined
              type="date"
              label="с"
              style="max-width: 150px"
            />
            <q-input
              v-model="customTo"
              dense
              outlined
              type="date"
              label="по"
              style="max-width: 150px"
            />
          </template>
        </div>

        <div class="text-caption text-grey-7 q-mt-sm">
          Фото и видео берутся из этой же папки (обход рекурсивный, включая
          подпапки); исходники только читаются. «Проверить» — предварительная
          оценка состава (размеры и расширения без декодирования). Для папки на
          своём ПК укажите её сетевой/смонтированный путь на сервере.
          <span v-if="periodActive">
            Глубина сканирования: {{ dateMode === 'capture' ? 'по дате съёмки' : 'по дате загрузки' }}
            ({{ periodBounds[0] || '…' }} — {{ periodBounds[1] || '…' }}); счёт
            в «Проверить» — по дате файла.
          </span>
        </div>

        <!-- Итог проверки без ошибок показывает «Статистика папки» справа
             («Все ОК. Переходите к этапу «Нумерация»»); здесь остаются только
             действия при ошибках. -->
        <q-banner
          v-if="showStats && hasProblems"
          dense
          rounded
          class="bg-orange-1 text-dark q-mt-md"
        >
          <div class="text-weight-medium">
            ОК, но есть ошибки: {{ state.problem_count }}
          </div>
          <div class="text-caption q-mb-xs">
            Такие файлы будут пропущены при инспектировании. Можно пересканировать
            папку или всё равно запустить инспектирование.
          </div>
          <div class="row q-gutter-sm">
            <q-btn
              dense
              flat
              size="sm"
              color="dark"
              icon="receipt_long"
              label="Лог ошибок"
              @click="logOpen = true"
            />
            <q-btn
              dense
              flat
              size="sm"
              color="dark"
              icon="refresh"
              label="Пересканировать"
              :loading="busy"
              @click="check"
            />
            <q-btn
              dense
              color="secondary"
              size="sm"
              icon="skip_next"
              label="Пропустить и инспектировать"
              :loading="busy"
              @click="start"
            />
          </div>
        </q-banner>

        <div v-if="jobId" class="q-mt-sm">
          <div class="text-caption text-grey-8">
            Задание №{{ jobId }}<template v-if="jobStateLabel">: {{ jobStateLabel }}</template>
          </div>

          <div v-if="jobSummary.length" class="row q-gutter-lg q-mt-xs">
            <div v-for="item in jobSummary" :key="item.label">
              <div class="text-subtitle1">{{ item.value }}</div>
              <div class="text-caption text-grey-7">{{ item.label }}</div>
            </div>
          </div>

          <div v-else class="text-caption text-grey-8 q-mt-xs">
            Уже зарегистрированные фото и видео пропускаются: совпали метаданные
            снимка (камера, время, размер) или имя и размер файла. Поэтому
            «новых» может быть 0, хотя файлы на месте.
          </div>

          <div v-if="jobError" class="text-caption text-negative q-mt-xs">{{ jobError }}</div>
        </div>

        <!-- Модуль «Перевес путей/названий» -->
        <div class="q-mt-md">
          <div class="text-subtitle2 q-mb-xs">Перевес путей/названий</div>
          <div class="text-caption text-grey-7 q-mb-xs">
            Перевеска путей/названий после переименования, перекладки или удаления файлов
            (меняются только source_path и filename; photo_id/превью/DINO/HYBRID/QWEN не трогаются).
          </div>
          <div class="row q-gutter-sm items-center">
            <q-input
              v-model="repointPath"
              dense
              outlined
              label="Папка для поиска копий"
              style="min-width: 420px; max-width: 100%"
              clearable
            />
            <q-btn
              dense
              outline
              color="primary"
              icon="search"
              label="Проверить"
              :loading="repointBusy === 'check'"
              :disable="repointBusy === 'apply'"
              @click="repointOriginalsAction(false)"
            />
            <q-btn
              dense
              outline
              color="warning"
              icon="swap_horiz"
              label="Перевесить"
              :loading="repointBusy === 'apply'"
              :disable="repointBusy === 'check' || !repointResult || !repointResult.repairable_count"
              @click="confirmRepoint"
            />
          </div>
          <div v-if="repointResult" class="text-caption q-mt-xs" :class="repointResult.repairable_count ? 'text-primary' : 'text-grey-7'">
            Проверено: <b>{{ repointResult.checked }}</b>, на месте: {{ repointResult.already_ok }},
            без файла: {{ repointResult.broken }},
            найдены копии: <b>{{ repointResult.repairable_count }}</b>
            <template v-if="repointResult.ambiguous_count">, неоднозначные: {{ repointResult.ambiguous_count }}</template>
            <template v-if="repointResult.outside_roots_count">, вне разрешённых корней: {{ repointResult.outside_roots_count }}</template>
            <template v-if="repointResult.applied">, обновлено: <b>{{ repointResult.updated }}</b></template>
          </div>
          <div v-if="repointError" class="text-caption text-negative q-mt-xs">{{ repointError }}</div>
        </div>

        <!-- Модуль «Превью» -->
        <div class="q-mt-md">
          <div class="text-subtitle2 q-mb-xs">Превью</div>
          <div class="text-caption text-grey-7 q-mb-sm">
            Превью создаются Инспектором при инспектировании новых фото.
            Пересоздание может пригодиться в некоторых случаях: после очистки
            производных файлов или переноса хранилища.
          </div>
          <div class="row q-gutter-sm items-center">
            <q-btn
              dense
              outline
              color="primary"
              icon="image"
              label="Пересоздать превью"
              :loading="busy"
              @click="rebuildPreviews"
            >
              <q-tooltip>
                Поставить задания PREVIEW для фото, у которых файлы превью
                отсутствуют. Работает по photo_id, папка не сканируется; фото с
                недоступным оригиналом не трогаются.
              </q-tooltip>
            </q-btn>
          </div>

        <!-- Превью: сколько создано, сколько занимают и есть ли «сироты».
             Счёт по всей базе: производные файлы не привязаны к папке. -->
        <div class="q-mt-sm">
          <div v-if="previewsLoading" class="text-caption text-grey-7">
            Считаю превью…
          </div>

          <div v-else-if="previews" class="text-caption text-grey-8">
            Превью: <b>{{ previews.previews.photos }}</b> фото ·
            <b>{{ humanBytes(previews.previews.bytes) }}</b>
            (small {{ humanBytes(previews.previews.small.bytes) }} ·
            middle {{ humanBytes(previews.previews.middle.bytes) }})
          </div>

          <div v-if="previewsError" class="text-caption text-negative q-mt-xs">
            Превью: {{ previewsError }}
          </div>

          <div
            v-if="previews && previews.orphans.count"
            class="row items-center q-gutter-sm q-mt-xs"
          >
            <q-icon name="warning" color="warning" size="18px" />
            <span class="text-caption text-warning">
              Превью без оригиналов: <b>{{ previews.orphans.count }}</b>
              ({{ humanBytes(previews.orphans.bytes) }}).
              <template v-if="previews.orphans.purgeable">
                Можно удалить {{ previews.orphans.purgeable }} — освободит
                {{ humanBytes(previews.orphans.purgeable_bytes) }}.
              </template>
              <template v-else>
                Удаление недоступно: {{ orphanBreakdown }} — сначала нажмите
                «Проверить»: возможно, оригиналы просто перемещены, тогда их
                вернёт перевес путей.
              </template>
            </span>
            <q-btn
              dense
              outline
              color="primary"
              icon="search"
              label="Проверить"
              :loading="repointBusy === 'check'"
              :disable="repointBusy === 'apply'"
              @click="checkMovedOriginals"
            >
              <q-tooltip>
                Проверить, не были ли оригиналы перемещены: запустить перевес
                путей по текущей папке (поиск копий) и дождаться результата.
                Если копии найдутся, перевесить пути кнопкой «Перевесить» в
                модуле «Перевес путей/названий» — только после этого очищать.
              </q-tooltip>
            </q-btn>
            <q-btn
              v-if="previews.orphans.purgeable"
              dense
              outline
              color="warning"
              label="Очистить"
              :loading="purgeBusy"
              @click="purgePreviews"
            >
              <q-tooltip>
                Удаляет только превью, чей оригинал точно удалён. Записи фото
                и оригиналы не трогаются; отчёт пишется в data/reports.
              </q-tooltip>
            </q-btn>
          </div>

          <div
            v-else-if="previews"
            class="text-caption text-positive q-mt-xs"
          >
            Превью без оригиналов не найдено.
          </div>
        </div>
        </div>

        <!-- Модуль «Архитектура»: режим пайплайна (старый или number-first). -->
        <div class="q-mt-md">
          <div class="text-subtitle2">Архитектура (режим пайплайна)</div>
          <div class="text-caption text-grey-7 q-mb-sm">
            Применяется к следующему прогону «Обновление базы». Текущий прогон
            доигрывает в том режиме, в котором начат.
          </div>
          <div class="row items-center q-gutter-sm q-mb-sm">
            <q-btn-toggle
              v-model="pipelineMode"
              :options="pipelineModeOptions"
              :disable="pipelineModeBusy"
              :loading="pipelineModeBusy"
              dense
              unelevated
              no-caps
              toggle-color="primary"
              @update:model-value="changePipelineMode"
            />
            <q-btn
              flat
              round
              dense
              icon="help_outline"
              aria-label="Описание режимов и тесты A/B/C"
              @click="pipelineHelpOpen = true"
            >
              <q-tooltip>Описание режимов и тесты A/B/C</q-tooltip>
            </q-btn>
          </div>
          <PipelineModeDiagram :mode="pipelineMode" />
        </div>
      </div>

      <!-- Справа: блок статистики -->
      <div class="col-12 col-md-5">
        <q-card flat bordered class="fit">
          <q-card-section>
            <div class="text-subtitle2 q-mb-sm">Статистика папки</div>

            <template v-if="showStats">
              <!-- Итоги: фото и видео по отдельности — число, вес, ошибки. -->
              <div class="row q-col-gutter-sm">
                <div class="col-6">
                  <div class="text-caption text-grey">Фото</div>
                  <div class="text-h6">{{ state.photos }}</div>
                  <div class="text-caption">
                    вес: {{ humanBytes(state.photo_bytes) }}
                  </div>
                  <div
                    class="text-caption"
                    :class="photoProblemCount ? 'text-orange-9' : 'text-grey-7'"
                  >
                    с ошибками: {{ photoProblemCount }}
                  </div>
                </div>
                <div class="col-6">
                  <div class="text-caption text-grey">Видео</div>
                  <div class="text-h6">{{ state.videos }}</div>
                  <div class="text-caption">
                    вес: {{ humanBytes(state.video_bytes) }}
                  </div>
                  <div
                    class="text-caption"
                    :class="videoProblemCount ? 'text-orange-9' : 'text-grey-7'"
                  >
                    с ошибками: {{ videoProblemCount }}
                  </div>
                </div>
                <div class="col-6">
                  <div class="text-caption text-grey">Суммарный вес</div>
                  <div>{{ humanBytes(state.bytes) }}</div>
                </div>
                <div v-if="state.period_applied" class="col-6">
                  <div class="text-caption text-grey">В периоде</div>
                  <div>{{ state.in_period }}</div>
                </div>
                <div v-if="state.period_applied" class="col-6">
                  <div class="text-caption text-grey">Вне периода</div>
                  <div class="text-grey-7">{{ state.excluded_by_period }}</div>
                </div>
              </div>

              <div v-if="extensionEntries.length" class="q-mt-sm">
                <div class="text-caption text-grey q-mb-xs">По расширениям</div>
                <div class="row q-gutter-xs">
                  <q-chip
                    v-for="[ext, count] in extensionEntries"
                    :key="ext"
                    dense
                    size="sm"
                    color="grey-3"
                    text-color="grey-9"
                  >
                    {{ ext }}: {{ count }}
                  </q-chip>
                </div>
              </div>

              <div class="q-mt-sm">
                <div class="text-caption text-grey q-mb-xs">
                  По разрешению (пиксели)
                </div>
                <div v-if="resolutionEntries.length" class="row q-gutter-xs">
                  <q-chip
                    v-for="[res, count] in resolutionEntries"
                    :key="res"
                    dense
                    size="sm"
                    color="grey-3"
                    text-color="grey-9"
                  >
                    {{ String(res).replace('x', '×') }}: {{ count }}
                  </q-chip>
                </div>
                <div v-else class="text-caption text-grey-7">
                  Разрешение не определено (заголовки не прочитаны).
                </div>
              </div>

              <q-separator class="q-my-md" />

              <!-- Этот запуск проверки: что нашлось сейчас. -->
              <div class="text-caption text-grey">
                Инспекция {{ inspectionDateLabel }} выявила:
              </div>
              <div class="row q-gutter-md items-baseline">
                <div>
                  <span class="text-h6">{{ state.photos }}</span>
                  <span class="text-caption text-grey q-ml-xs">фото</span>
                </div>
                <div>
                  <span class="text-h6">{{ state.videos }}</span>
                  <span class="text-caption text-grey q-ml-xs">видео</span>
                </div>
              </div>

              <div v-if="state.last_inspection_at" class="q-mt-sm">
                <div class="text-caption text-grey">
                  Новых после инспекции {{ fmtWhen(state.last_inspection_at) }}
                </div>
                <div class="row q-gutter-md items-baseline">
                  <div>
                    <span class="text-h6">{{ state.new_photos ?? 0 }}</span>
                    <span class="text-caption text-grey q-ml-xs">фото</span>
                  </div>
                  <div>
                    <span class="text-h6">{{ state.new_videos ?? 0 }}</span>
                    <span class="text-caption text-grey q-ml-xs">видео</span>
                  </div>
                  <div class="text-caption text-grey-7">
                    {{ humanBytes(state.new_bytes) }}
                  </div>
                </div>
              </div>
              <div v-else class="text-caption text-grey-7 q-mt-xs">
                Прошлой инспекции этой папки нет — следующая прогонит всё, что
                найдёт.
              </div>

              <q-separator class="q-my-md" />

              <!-- Вердикт проверки: дальше — этап «Нумерация». -->
              <div
                v-if="!hasProblems"
                class="row items-center q-gutter-sm text-positive"
              >
                <q-icon name="check_circle" size="20px" />
                <span>Все ОК. Переходите к этапу «Нумерация».</span>
              </div>
              <div v-else>
                <div class="text-weight-medium text-orange-9">
                  Есть ошибки: фото — {{ photoProblemCount }}, видео —
                  {{ videoProblemCount }} (всего: {{ state.problem_count }}).
                </div>
                <div class="text-caption text-grey-8 q-mt-xs">
                  Такие файлы будут пропущены при инспектировании:
                </div>
                <ul class="q-mt-none q-mb-xs q-pl-md text-caption text-grey-8">
                  <li
                    v-for="problem in (state.problems || []).slice(0, 5)"
                    :key="`${problem.filename}-${problem.reason}`"
                  >
                    {{ problem.filename }} — {{ problem.reason }}
                  </li>
                </ul>
                <q-btn
                  dense
                  flat
                  size="sm"
                  color="orange-9"
                  icon="receipt_long"
                  label="Лог ошибок"
                  @click="logOpen = true"
                />
              </div>

              <q-banner
                v-if="state.timed_out"
                dense
                class="bg-orange-1 text-dark q-mt-sm"
              >
                Проверка остановлена по времени — показаны не все файлы.
                Сканирование продолжит полный обход.
              </q-banner>
              <q-banner
                v-else-if="state.truncated"
                dense
                class="bg-orange-1 text-dark q-mt-sm"
              >
                Достигнут лимит предварительного просмотра — показаны не все
                файлы.
              </q-banner>

              <q-separator class="q-my-md" />

              <!-- Данные по месяцам — по дате съёмки из базы. -->
              <div class="text-subtitle2 q-mb-sm">
                Данные по месяцам
                <span class="text-caption text-grey-7">(по дате съёмки)</span>
              </div>
              <q-markup-table
                v-if="monthlyEntries.length"
                dense
                flat
                bordered
              >
                <thead>
                  <tr>
                    <th class="text-left">Месяц</th>
                    <th class="text-right">Фото</th>
                    <th class="text-right">Видео</th>
                    <th class="text-right">Объём</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="row in monthlyEntries" :key="row.month">
                    <td class="text-left">{{ monthLabel(row.month) }}</td>
                    <td class="text-right">{{ row.photos }}</td>
                    <td class="text-right">{{ row.videos }}</td>
                    <td class="text-right">{{ humanBytes(row.bytes) }}</td>
                  </tr>
                </tbody>
              </q-markup-table>
              <div v-else class="text-caption text-grey-7">
                Данных по месяцам нет — появятся после инспектирования
                (даты съёмки берутся из базы).
              </div>
            </template>

            <div v-else class="text-caption text-grey-7">
              Выберите папку и нажмите «Проверить» — здесь появятся количество
              фото и видео, их вес и ошибки, расширения, разрешения и данные
              по месяцам. Сводка превью — в модуле «Превью» слева.
            </div>
          </q-card-section>
        </q-card>
      </div>
    </q-card-section>

    <!-- Справка по режимам пайплайна: описание A/B/C и тесты на пулах -->
    <q-dialog v-model="pipelineHelpOpen">
      <q-card style="width: 780px; max-width: 94vw">
        <q-card-section class="row items-center q-pb-none">
          <div class="text-h6 col">Режимы пайплайна: описание и тесты A/B/C</div>
          <q-btn flat round dense icon="close" v-close-popup />
        </q-card-section>

        <q-card-section class="q-pt-sm" style="max-height: 72vh; overflow-y: auto">
          <div class="text-subtitle2">Актуальный · B — «номер-первым» (по умолчанию)</div>
          <p class="q-mt-xs q-mb-sm">
            Инспекция → Превью → Нумерация (OCR всех новых фото) → DINO → Гибрид →
            Арбитраж → Описание. Каскада: номер однозначен (один владелец, со
            слепками или без — слепок не нужен) — адрес по номеру без DINO, с
            защитой screen-final. Номер не дал однозначного ответа (не виден,
            не зарегистрирован в пуле номеров, две стороны адреса) — сначала
            правило соседей и серий по адресам и номерам, затем слепки владельца
            и его сторон (DINO внутри круга). Нет номера/владельца — прогон по
            всем слепкам. Если слепки сторон не дали уверенного ответа, решают
            соседи/серия в гибриде; автоматического второго полного прогона пока
            нет — фото без уверенного вердикта уходит в «Требуют проверки».
          </p>

          <div class="text-subtitle2">Старый · A</div>
          <p class="q-mt-xs q-mb-sm">
            DINO по всем фото → Нумерация → Гибрид → Арбитраж → Описание.
            Положение стадии «Нумерация» после DINO, номер решает только через арбитраж.
          </p>

          <div class="text-subtitle2">Экспериментальный · C — DINO-первым, OCR по спорам</div>
          <p class="q-mt-xs q-mb-sm">
            DINO по всем → Гибрид → свежий OCR только спорных
            (гибрид сменил адрес или margin &lt; 0.015) → Арбитраж → Описание.
            Внутри спорных арбитраж выбирает filtered-решением среди владельцев номера.
            Проверен тестами ниже; на всём пуле — 96.85% при теоретических 14.1ч против 18.8–20.8ч у B.
          </p>

          <div class="text-subtitle2 q-mt-md">Тесты на сохранённых слоях (12.12.2026, experiment_results 19–27 в БД)</div>
          <q-markup-table dense bordered flat class="q-mb-sm">
            <thead>
              <tr><th class="text-left">Пул</th><th>A</th><th>B</th><th>C</th></tr>
            </thead>
            <tbody>
              <tr><td class="text-left">Весь (46 438)</td><td>96.82%</td><td>96.90%</td><td>96.85%</td></tr>
              <tr><td class="text-left">Сен–дек 2026 (15 426)</td><td>95.54%</td><td>95.69%</td><td>95.63%</td></tr>
            </tbody>
          </q-markup-table>
          <p class="q-mb-sm">
            Качество — доля верных адресов среди размеченных фото. Разница B−C —
            0.05 п.п.; почти весь выигрыш B/C — бакет «2 владельца номера»
            (79.5% у A). OCR-слой в тестах — номера из БД, DINO-слой пула —
            сохранённые кандидаты; время OCR/DINO посчитано по измеренным средним.
          </p>

          <div class="text-subtitle2">Теоретический финальный пайплайн на 100 новых фото (вариант B)</div>
          <q-markup-table dense bordered flat>
            <thead>
              <tr><th class="text-left">Этап</th><th class="text-right">секунд</th><th class="text-left">База среднего</th></tr>
            </thead>
            <tbody>
              <tr><td class="text-left">Инспекция (регистрация)</td><td class="text-right">1.5</td><td class="text-left">2539 фото / 36.9с</td></tr>
              <tr><td class="text-left">Превью</td><td class="text-right">54</td><td class="text-left">0.54с × 100</td></tr>
              <tr><td class="text-left">Нумерация OCR</td><td class="text-right">154</td><td class="text-left">~99 billboard, job wall 156с/100</td></tr>
              <tr><td class="text-left">DINO (только ~20 фото)</td><td class="text-right">~1</td><td class="text-left">стеной 0.03–0.15с/фото × 20</td></tr>
              <tr><td class="text-left">Гибрид + Арбитраж</td><td class="text-right">1</td><td class="text-left">оценка ≤1с</td></tr>
              <tr><td class="text-left">Детект щитов (кропы под QWEN)</td><td class="text-right">46</td><td class="text-left">0.46с × 100</td></tr>
              <tr><td class="text-left">Описание QWEN</td><td class="text-right">281</td><td class="text-left">2.81с × 100</td></tr>
              <tr><td class="text-left"><b>Итого B</b></td><td class="text-right"><b>≈538 (≈9.0 мин)</b></td><td class="text-left">A ≈9.0 мин, C ≈7.0 мин</td></tr>
            </tbody>
          </q-markup-table>
          <p class="q-mt-sm q-mb-none text-grey-7">
            Сумма последовательной работы стадий (DINO — стеновая пропускная
            способность батчей, не сумма латентностей). Превью и детект идут параллельными
            воркерами; GPU-стадии (OCR + DINO + QWEN ≈ 436с из 538) сериализуются.
            Разовый скан папки (~35с) и загрузка моделей — на прогон, не на 100 фото.
            Уточнение (REFINE) в расчёт не входит.
          </p>
        </q-card-section>
      </q-card>
    </q-dialog>

    <!-- Выбор папки на сервере -->
    <q-dialog v-model="browseOpen">
      <q-card style="min-width: 560px; max-width: 92vw">
        <q-card-section class="row items-center">
          <div class="text-subtitle1 col ellipsis">
            {{ browsed.path || 'Корневые папки' }}
          </div>
          <q-btn
            v-if="browsed.parent"
            dense
            flat
            icon="arrow_upward"
            @click="loadBrowse(browsed.parent)"
          >
            <q-tooltip>На уровень выше</q-tooltip>
          </q-btn>
        </q-card-section>
        <q-separator />

        <q-card-section style="max-height: 60vh; overflow: auto">
          <q-banner v-if="browseError" dense class="bg-red-1 text-negative">
            {{ browseError }}
          </q-banner>
          <q-list v-else dense>
            <q-item
              v-for="dir in browsed.dirs"
              :key="dir.path"
              clickable
              @click="loadBrowse(dir.path)"
            >
              <q-item-section avatar>
                <q-icon name="folder" color="amber-8" />
              </q-item-section>
              <q-item-section>
                <q-item-label>{{ dir.name }}</q-item-label>
                <q-item-label caption>{{ dir.path }}</q-item-label>
              </q-item-section>
              <q-item-section side class="text-caption text-grey">
                {{ dir.photos }} фото
              </q-item-section>
            </q-item>
            <q-item v-if="!browsed.dirs.length">
              <q-item-section class="text-grey">Подпапок нет</q-item-section>
            </q-item>
          </q-list>
        </q-card-section>

        <q-card-actions align="right">
          <q-btn flat label="Отмена" v-close-popup />
          <q-btn
            color="primary"
            label="Выбрать эту папку"
            :disable="!browsed.path"
            :loading="browseBusy"
            @click="chooseBrowsed"
          />
        </q-card-actions>
      </q-card>
    </q-dialog>

    <!-- Лог ошибок проверки -->
    <q-dialog v-model="logOpen">
      <q-card style="min-width: 620px; max-width: 94vw">
        <q-card-section class="text-subtitle1">
          Ошибки проверки ({{ state.problem_count }})
        </q-card-section>
        <q-separator />
        <q-card-section style="max-height: 60vh; overflow: auto">
          <q-markup-table dense flat bordered>
            <thead>
              <tr>
                <th class="text-left">Файл</th>
                <th class="text-left">Причина</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="problem in state.problems" :key="`${problem.filename}-${problem.reason}`">
                <td>{{ problem.filename }}</td>
                <td>{{ problem.reason }}</td>
              </tr>
              <tr v-if="!state.problems?.length">
                <td colspan="2" class="text-center text-grey">Список пуст</td>
              </tr>
            </tbody>
          </q-markup-table>
          <div v-if="state.timed_out || state.truncated" class="text-caption text-grey-7 q-mt-sm">
            Список неполный: проверка ограничена по времени/количеству. Полный
            результат даст сканирование.
          </div>
        </q-card-section>
        <q-card-actions align="right">
          <q-btn flat label="Закрыть" v-close-popup />
        </q-card-actions>
      </q-card>
    </q-dialog>
  </q-card>
</template>
