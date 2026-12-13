<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { Notify } from 'quasar'

import { usePoller } from '../composables/usePoller'

import {
  createDinoBatch,
  fetchAddresses,
  fetchDinoSettings,
  fetchHybridSettings,
  previewHybridSettings,
  saveDinoSettings,
  saveHybridSettings,
  createHybridRun,
  fetchDinoBatchRuns,
  fetchDinoBatches,
  fetchHybridRuns,
  fetchJobs,
  fetchRunActivity,
  fetchRunLog,
  fetchSortStatus,
  continueSorting,
  pauseJob,
  resetSorting,
  resumeJob,
  stopSorting,
} from '../api/client'
import { useAsyncAction } from '../composables/useAsyncAction'
import { confirmDialog } from '../composables/confirmDialog'

const tab = ref('dino')

// Порог уверенности распознавания: ниже него фото уходит в «Требуют проверки».
const lowScore = ref(null)
const lowScoreSaved = ref(null)
const minMargin = ref(0)
const minMarginSaved = ref(0)
const lowScoreBusy = ref(false)
const reviewCount = ref(0)

// Устройство DINO: всегда GPU-процесс; без доступной CUDA раннер сам
// откатывается на CPU. Режима «CPU + GPU» в выборе больше нет — вместо него
// настраивается число активных ядер/потоков (по умолчанию половина).
const dinoEffective = ref('gpu')
const dinoWorkers = ref(6)
const dinoWorkersSaved = ref(6)
const dinoMaxWorkers = ref(12)
const dinoCuda = ref(false)
const dinoDeviceBusy = ref(false)

const dinoWorkerOptions = computed(() =>
  Array.from({ length: dinoMaxWorkers.value }, (_, index) => ({
    label: `${index + 1}`,
    value: index + 1,
  })),
)
// Предпросмотр: сколько фото попадёт в корзину при введённом значении.
const previewCount = ref(null)
const previewBusy = ref(false)
let previewTimer = null
const loading = ref(false)
const error = ref(null)
const starting = ref(false)

// Сортировка отдельного периода: тот же DINO/HYBRID, но FORCE_RERUN
// только по выбранным датам. Режим даты — загрузка или съёмка.
const periodOpen = ref(false)
const periodFrom = ref('')
const periodTo = ref('')
const periodMode = ref('capture')
const periodBusy = ref(false)
const periodError = ref('')

// Ручной запуск сортировки запрещён, пока идёт любой процесс, меняющий
// состояние описаний: полный прогон, тик планировщика или другая
// DINO/HYBRID-сортировка.
const activity = ref(null)
const operationActive = computed(() => Boolean(activity.value))
const operationText = computed(() => {
  const current = activity.value
  if (!current) return ''
  if (current.kind === 'pipeline') {
    return current.stage
      ? `«Обновление базы», стадия ${current.stage}`
      : '«Обновление базы»'
  }
  if (current.kind === 'scheduler') return 'тик планировщика'
  if (current.kind === 'sort') return 'сортировка DINO/HYBRID'
  return 'другая операция'
})
// Опрос состояния сортировки (идёт прогон — показываем прогресс).
const statusPoller = usePoller(
  async () => {
    await Promise.all([loadActivity(), loadSortStatus()])
  },
  { intervalMs: 3000, immediate: true },
)

async function loadReviewSettings() {
  try {
    const settings = await fetchHybridSettings()
    lowScore.value = settings.low_score
    lowScoreSaved.value = settings.low_score
    minMargin.value = settings.min_margin ?? 0
    minMarginSaved.value = settings.min_margin ?? 0
  } catch (err) {
    // Настройка необязательная: без неё вкладка работает как раньше.
    lowScore.value = null
  }

  try {
    const data = await fetchAddresses()
    const review = (data.items || []).find((item) => item.review)
    reviewCount.value = review ? review.count : 0
  } catch {
    reviewCount.value = 0
  }
}

/**
 * Живой счётчик: пока оператор подбирает порог, показываем размер корзины при
 * введённом значении. Запросы сглаживаются, чтобы не бить по базе на каждый
 * символ.
 */
// Номер запроса предпросмотра: ответ на прошлое значение не должен переписать
// счётчик для нового (пользователь печатает быстрее, чем отвечает сервер).
let previewRequest = 0

// Рекомендованное значение по текущему корпусу (57 541 вердикт):
// точность на подписанных фото 96,8%, в «Требуют проверки» — 37,8%.
// Остальные варианты перечислены в подсказке под полями.
const RECOMMENDED = { lowScore: 0.80, minMargin: 0.015 }

function applyRecommendedThresholds() {
  lowScore.value = RECOMMENDED.lowScore
  minMargin.value = RECOMMENDED.minMargin
  schedulePreview()
}

function schedulePreview() {
  if (previewTimer !== null) window.clearTimeout(previewTimer)

  previewTimer = window.setTimeout(async () => {
    const value = Number(lowScore.value)
    const request = ++previewRequest

    if (!Number.isFinite(value) || value < 0 || value > 1) {
      previewCount.value = null
      return
    }

    previewBusy.value = true
    try {
      const data = await previewHybridSettings(value, Number(minMargin.value) || 0)

      if (request !== previewRequest) return

      previewCount.value = data.review_count
    } catch {
      if (request === previewRequest) previewCount.value = null
    } finally {
      if (request === previewRequest) previewBusy.value = false
    }
  }, 350)
}

async function loadDinoSettings() {
  try {
    const data = await fetchDinoSettings()
    dinoEffective.value = data.effective_device || data.device || 'gpu'
    dinoWorkers.value = data.workers ?? data.default_workers ?? 6
    dinoWorkersSaved.value = dinoWorkers.value
    dinoMaxWorkers.value = data.max_workers || 12
    dinoCuda.value = Boolean(data.cuda_available)
  } catch {
    // Настройка необязательная: без неё DINO работает на GPU с фолбэком.
    dinoEffective.value = 'gpu'
    dinoWorkers.value = 6
    dinoWorkersSaved.value = 6
  }
}

async function saveDinoDevice() {
  if (dinoDeviceBusy.value) return

  dinoDeviceBusy.value = true
  try {
    const data = await saveDinoSettings({ device: 'gpu', workers: dinoWorkers.value })
    dinoEffective.value = data.effective_device || data.device || 'gpu'
    dinoWorkers.value = data.workers ?? dinoWorkers.value
    dinoWorkersSaved.value = dinoWorkers.value
    if (data.max_workers) dinoMaxWorkers.value = data.max_workers
    dinoCuda.value = Boolean(data.cuda_available)
    Notify.create({
      type: 'positive',
      message:
        `Сохранено: GPU-процесс, активных ядер ${dinoWorkers.value}` +
        (dinoEffective.value === 'gpu'
          ? ''
          : ' (CUDA недоступна — работает CPU-фолбэк)'),
    })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    dinoDeviceBusy.value = false
  }
}

async function saveReviewSettings() {
  if (lowScore.value === null || lowScoreBusy.value) return

  lowScoreBusy.value = true
  try {
    const settings = await saveHybridSettings({
      low_score: Number(lowScore.value),
      min_margin: Number(minMargin.value) || 0,
    })
    lowScoreSaved.value = settings.low_score
    minMarginSaved.value = settings.min_margin ?? 0
    previewCount.value = null
    Notify.create({
      type: 'positive',
      message: `Порог сохранён: ${settings.low_score}`,
    })
    await loadReviewSettings()
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    lowScoreBusy.value = false
  }
}

// Сводка последней виртуальной сортировки.
const sortStatus = ref(null)
const sortPauseBusy = ref(false)
const sortJob = computed(() =>
  sortStatus.value?.active?.kind === 'sort' ? sortStatus.value.active : null,
)
const sortPaused = computed(() => sortJob.value?.status === 'PAUSED')

async function toggleSortPause() {
  if (!sortJob.value || sortPauseBusy.value) return

  sortPauseBusy.value = true
  try {
    if (sortPaused.value) {
      await resumeJob(sortJob.value.job_id)
      Notify.create({ type: 'positive', message: 'Сортировка продолжена' })
    } else {
      await pauseJob(sortJob.value.job_id)
      Notify.create({ type: 'info', message: 'Сортировка поставлена на паузу' })
    }
    await Promise.all([loadSortStatus(), loadActivity()])
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    sortPauseBusy.value = false
  }
}

const stoppingSort = ref(false)
const continuingSort = ref(false)

async function stopSort() {
  if (!sortJob.value || stoppingSort.value) return

  const confirmed = await confirmDialog({
    title: 'Остановить сортировку?',
    message:
      'Текущий DINO/HYBRID-прогон остановится после текущей пачки фото. '
      + 'Уже обработанные результаты сохранятся. Потом можно продолжить '
      + 'с недоделанных фото или запустить всё заново.',
    okLabel: 'Остановить',
    color: 'negative',
  })
  if (!confirmed) return

  stoppingSort.value = true
  try {
    await stopSorting()
    Notify.create({
      type: 'info',
      message: 'Сортировка остановлена. Доступны «Продолжить» и «Заново».',
    })
    await Promise.all([loadSortStatus(), loadActivity()])
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    stoppingSort.value = false
  }
}

async function continueSort() {
  if (continuingSort.value) return

  continuingSort.value = true
  try {
    const result = await continueSorting()
    Notify.create({
      type: 'positive',
      message: result.job_id
        ? `Сортировка продолжена: ${result.total_count || ''} фото`
        : 'Сортировка продолжена',
    })
    await Promise.all([loadSortStatus(), loadActivity()])
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    continuingSort.value = false
  }
}

const sortLogOpen = ref(false)
const sortLogText = ref('')
const sortLogLoading = ref(false)
const sortLogError = ref(null)

const sortState = computed(() => {
  const current = sortStatus.value?.current
  const last = sortStatus.value?.last
  const stats = current || last?.stats || null
  const status = last?.status || null

  if (current) return { label: 'ПРОЦЕСС', color: 'primary', stats }

  if (!last) return { label: 'НЕТ ДАННЫХ', color: 'grey', stats: null }

  if (status === 'DONE') return { label: 'ОК', color: 'positive', stats }
  if (status === 'FAILED') return { label: 'ОШИБКА', color: 'negative', stats }

  return { label: status === 'STOPPED' ? 'ПРЕРВАНО' : status, color: 'orange', stats }
})

const dinoStats = computed(() => sortStatus.value?.dino || null)
const hybridStats = computed(() => sortStatus.value?.hybrid || null)

function triggerLabel(mode) {
  return (
    {
      manual: 'вручную',
      schedule: 'по расписанию',
      outofqueue: 'вне очереди',
      pipeline: 'обновление базы',
    }[mode] || mode || '—'
  )
}

function percentOf(done, total) {
  if (!total) return 0
  return Math.round((Number(done || 0) * 1000) / Number(total)) / 10
}

const lastDoneBatchId = computed(
  () =>
    dinoStats.value?.batch_id ||
    dinoBatches.value.find((batch) => batch.status === 'DONE')?.batch_id ||
    null,
)

async function startHybridForLastBatch() {
  if (!lastDoneBatchId.value || operationActive.value) return
  await startHybrid({ batch_id: lastDoneBatchId.value })
}

const sortSource = computed(() => {
  const last = sortStatus.value?.last
  if (!last) return ''
  if (last.kind === 'pipeline') return 'обновление базы'
  if (last.mode === 'schedule') return 'по расписанию'
  if (last.mode === 'outofqueue') return 'вне очереди'
  return 'вручную'
})

function fmtDate(value) {
  return value ? String(value).replace('T', ' ').slice(0, 16) : '—'
}

function modeDate(mode) {
  return fmtDate(sortStatus.value?.modes?.[mode]?.started_at)
}

async function loadSortStatus() {
  try {
    sortStatus.value = await fetchSortStatus()
  } catch {
    sortStatus.value = null
  }
}

async function openSortLog() {
  const run = sortStatus.value?.last
  if (!run?.run_id) return

  sortLogOpen.value = true
  sortLogLoading.value = true
  sortLogText.value = ''
  sortLogError.value = null

  try {
    sortLogText.value = await fetchRunLog(run.run_id)
  } catch (err) {
    sortLogError.value = err.message
  } finally {
    sortLogLoading.value = false
  }
}

const dinoBatches = ref([])
const hybridRuns = ref([])
const jobs = ref([])

const runsDialog = ref(false)
const runsLoading = ref(false)
const currentBatch = ref(null)
const runs = ref([])

const dinoColumns = [
  { name: 'batch_id', label: 'Batch', field: 'batch_id', align: 'left', sortable: true },
  { name: 'run_type', label: 'Тип', field: 'run_type', align: 'left' },
  { name: 'status', label: 'Статус', field: 'status', align: 'left' },
  { name: 'counts', label: 'Готово / Всего', field: 'completed_count', align: 'left' },
  { name: 'failed_count', label: 'Ошибки', field: 'failed_count', align: 'left' },
  { name: 'actions', label: 'Действия', field: 'actions', align: 'left' },
]

const hybridColumns = [
  { name: 'hybrid_run_id', label: 'Run', field: 'hybrid_run_id', align: 'left', sortable: true },
  { name: 'dino_batch_id', label: 'DINO batch', field: 'dino_batch_id', align: 'left' },
  { name: 'status', label: 'Статус', field: 'status', align: 'left' },
  { name: 'counts', label: 'Готово / Всего', field: 'completed_count', align: 'left' },
  { name: 'failed_count', label: 'Ошибки', field: 'failed_count', align: 'left' },
  { name: 'finished_at', label: 'Завершён', field: 'finished_at', align: 'left' },
]

const jobColumns = [
  { name: 'id', label: 'Job', field: 'id', align: 'left', sortable: true },
  { name: 'job_type', label: 'Тип', field: 'job_type', align: 'left' },
  { name: 'status', label: 'Статус', field: 'status', align: 'left' },
  { name: 'attempts', label: 'Попытки', field: 'attempts', align: 'left' },
  { name: 'error_message', label: 'Ошибка', field: 'error_message', align: 'left' },
]

const runColumns = [
  { name: 'run_id', label: 'Run', field: 'run_id', align: 'left' },
  { name: 'photo_id', label: 'photo_id', field: 'photo_id', align: 'left' },
  { name: 'status', label: 'Статус', field: 'status', align: 'left' },
  { name: 'dino_best_id', label: 'Best', field: 'dino_best_id', align: 'left' },
  { name: 'dino_score', label: 'Score', field: 'dino_score', align: 'left' },
  { name: 'dino_status', label: 'DINO', field: 'dino_status', align: 'left' },
]

function statusColor(status) {
  switch (status) {
    case 'DONE':
      return 'positive'
    case 'FAILED':
      return 'negative'
    case 'RUNNING':
      return 'primary'
    default:
      return 'grey'
  }
}

async function loadDino() {
  loading.value = true
  error.value = null

  try {
    dinoBatches.value = (await fetchDinoBatches()).items
  } catch (err) {
    error.value = err.message
  } finally {
    loading.value = false
  }
}

async function loadHybrid() {
  loading.value = true
  error.value = null

  try {
    hybridRuns.value = (await fetchHybridRuns()).items
  } catch (err) {
    error.value = err.message
  } finally {
    loading.value = false
  }
}

async function loadJobs() {
  loading.value = true
  error.value = null

  try {
    jobs.value = (await fetchJobs()).items
  } catch (err) {
    error.value = err.message
  } finally {
    loading.value = false
  }
}

// Переключение вкладки перечитывает данные СВОЕЙ вкладки. Порог уверенности
// (карточка «Требуют проверки») перечитывать нельзя: незасохранённое значение
// стиралось бы при каждом переходе между вкладками.
function reloadTab() {
  if (tab.value === 'dino') loadDino()
  else if (tab.value === 'hybrid') loadHybrid()
  else loadJobs()
}

function reload() {
  reloadTab()
}

async function startPeriodBatch() {
  periodError.value = ''

  if (!periodFrom.value || !periodTo.value) {
    periodError.value = 'Укажите начало и конец периода'
    return
  }

  periodBusy.value = true

  try {
    const result = await createDinoBatch({
      run_type: 'FORCE_RERUN',
      auto_hybrid: true,
      date_from: periodFrom.value,
      date_to: periodTo.value,
      date_mode: periodMode.value,
    })

    if (result.job_id) {
      Notify.create({
        type: 'positive',
        message: `Период поставлен в сортировку: batch ${result.batch_id}, фото ${result.total_count}`,
      })
      periodOpen.value = false
    } else {
      Notify.create({
        type: 'info',
        message: 'За выбранный период нет фотографий',
      })
    }

    await loadDino()
    await loadActivity()
  } catch (err) {
    periodError.value = err.message
  } finally {
    periodBusy.value = false
  }
}

async function startNormalBatch() {
  starting.value = true

  try {
    const result = await createDinoBatch({
      run_type: 'NORMAL',
      auto_hybrid: true,
    })

    if (result.job_id) {
      Notify.create({ type: 'positive', message: `Задание ${result.job_id} создано (batch ${result.batch_id})` })
    } else {
      Notify.create({ type: 'info', message: 'Нет фотографий, требующих DINO' })
    }

    await loadDino()
    await loadActivity()
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    starting.value = false
  }
}

// Полный пересчёт: обычная «виртуальная сортировка» берёт только фото без
// DINO-прогона, поэтому новые слепки не влияют на уже отсортированные кадры.
const resetting = ref(false)

async function resetSort() {
  if (resetting.value || operationActive.value) return

  const totalPhotos =
    sortStatus.value?.stats?.total ||
    sortStatus.value?.dino?.total ||
    dinoBatches.value[0]?.total_count ||
    null
  const estimate = totalPhotos
    ? ` Для ~${Number(totalPhotos).toLocaleString('ru-RU')} фото DINO стеной — `
      + `ориентировочно ${Math.max(1, Math.round((totalPhotos * 0.035) / 60))}`
      + `–${Math.round((totalPhotos * 0.15) / 60)} мин `
      + '(GPU-батчи идут 0,03–0,15 с/фото), плюс HYBRID.'
    : ' Время зависит от числа фото и устройства DINO — ориентир: '
      + '0,03–0,15 с на фото по DINO стеной плюс HYBRID.'

  const confirmed = await confirmDialog({
    title: 'Сбросить сортировку и пересчитать?',
    message:
      'Текущее состояние сначала сохраняется в архив базы данных '
      + '(*_archive: прогоны DINO с кандидатами и вердикты HYBRID), затем '
      + 'помечается SUPERSEDED: адресная колонка очистится, пока идёт '
      + 'пересчёт, и заполнится заново после HYBRID. Все фотографии '
      + 'сопоставляются со всеми активными слепками заново (FORCE_RERUN).'
      + estimate
      + ' Превью, кропы, номера табличек, QWEN, ручные правки адресов и '
      + 'оригиналы не затрагиваются. Это не полный пересчёт базы: '
      + 'Инспекция, Нумерация, Арбитраж и QWEN здесь не повторяются.',
    okLabel: 'Сбросить и пересчитать',
    color: 'negative',
  })

  if (!confirmed) return

  resetting.value = true
  try {
    const result = await resetSorting()

    if (result.job_id) {
      const archived = result.archived || {}
      const archivedText =
        archived.dino_runs || archived.hybrid_results
          ? ` В архив: DINO ${archived.dino_runs ?? 0}, HYBRID ${archived.hybrid_results ?? 0}.`
          : ''
      Notify.create({
        type: 'positive',
        message:
          `Пересчёт запущен: ${result.total_count} фото, задание ${result.job_id}.`
          + archivedText,
      })
    } else {
      Notify.create({ type: 'info', message: 'Нет фотографий для пересчёта' })
    }

    await loadDino()
    await loadActivity()
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    resetting.value = false
  }
}

const { busy: hybridBusy, run: hybridRun } = useAsyncAction()

async function startHybrid(batch) {
  await hybridRun(async () => {
  try {
    const result = await createHybridRun(batch.batch_id)

    if (result.job_id) {
      Notify.create({ type: 'positive', message: `HYBRID задание ${result.job_id} создано` })
    } else {
      Notify.create({ type: 'info', message: 'Нет данных для HYBRID' })
    }

    await loadDino()
    await loadActivity()
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  }
  })
}
async function openBatch(batch) {
  currentBatch.value = batch
  runs.value = []
  runsDialog.value = true
  runsLoading.value = true

  try {
    runs.value = (await fetchDinoBatchRuns(batch.batch_id)).items
  } catch (err) {
    error.value = err.message
  } finally {
    runsLoading.value = false
  }
}

async function loadActivity() {
  try {
    const data = await fetchRunActivity()
    activity.value = data.active || null
  } catch {
    // Endpoint unavailable: do not block manual work on a status read error.
    activity.value = null
  }
}

onMounted(() => {
  loadDino()
  loadDinoSettings()
  loadReviewSettings()
  // Состояние сортировки: скрытая вкладка молчит, тики не накладываются,
  // уход со страницы останавливает опрос (usePoller). Раньше был свой
  // setInterval — он продолжал бить API в невидимой вкладке (второй аудит, 2.6).
  statusPoller.start()
})

onBeforeUnmount(() => {
  // Таймер предпросмотра иначе срабатывал после ухода со страницы и трогал
  // refs уже удалённого компонента.
  if (previewTimer !== null) {
    window.clearTimeout(previewTimer)
    previewTimer = null
  }
})
</script>

<template>
  <div>
    <div class="row items-center q-gutter-md q-mb-md">
      <div class="text-h6">Сортировка</div>
      <q-btn
        color="primary"
        icon="play_arrow"
        label="Запустить виртуальную сортировку"
        :loading="starting"
        :disable="starting || operationActive"
        @click="startNormalBatch"
      >
        <q-tooltip>
          Запускает вне очереди процесс виртуальной сортировки / пересчёт
          имеющейся сортировки файлов на основании алгоритмов Dino/Hybrid
          сопоставления адресов слепкам.
          <template v-if="operationActive">
            <br />Недоступно, пока идёт {{ operationText }}.
          </template>
        </q-tooltip>
      </q-btn>
      <q-btn
        color="secondary"
        outline
        icon="date_range"
        label="Сортировать период"
        :disable="operationActive"
        @click="periodOpen = true; periodError = ''"
      >
        <q-tooltip>
          Пересчитать DINO/HYBRID только для фото выбранного периода.
          Остальные результаты не затрагиваются.
        </q-tooltip>
      </q-btn>
      <q-btn
        color="negative"
        outline
        icon="restart_alt"
        label="Сбросить сортировку и пересчитать"
        :loading="resetting"
        :disable="resetting || operationActive"
        @click="resetSort"
      >
        <q-tooltip>
          Единственный сброс сортировки: текущие вердикты DINO/HYBRID сначала
          сохраняются в архив базы (*_archive), затем все фотографии заново
          сопоставляются со всеми активными слепками и запускается HYBRID.
          Нужно после добавления новых слепков: обычная сортировка не трогает
          фото, у которых уже есть DINO-результат.
        </q-tooltip>
      </q-btn>
      <q-btn
        v-if="sortJob"
        :icon="sortPaused ? 'play_arrow' : 'pause'"
        :label="sortPaused ? 'Продолжить сортировку' : 'Пауза сортировки'"
        color="orange-9"
        outline
        :loading="sortPauseBusy"
        @click="toggleSortPause"
      >
        <q-tooltip>
          Останавливает DINO/HYBRID после текущей пачки фото. Продолжение —
          той же кнопкой; завершённые результаты сохраняются.
        </q-tooltip>
      </q-btn>
      <q-btn
        v-if="sortJob"
        icon="stop_circle"
        label="Остановить сортировку"
        color="negative"
        flat
        :loading="stoppingSort"
        @click="stopSort"
      >
        <q-tooltip>
          Остановить прогон и запомнить точку. Потом можно продолжить с
          недоделанных фото или запустить всё заново.
        </q-tooltip>
      </q-btn>
      <q-btn
        v-if="sortStatus?.resume && !sortJob"
        icon="play_circle"
        label="Продолжить сортировку"
        color="primary"
        outline
        :loading="continuingSort"
        @click="continueSort"
      >
        <q-tooltip>
          Продолжить с недоделанных фото остановленного прогона.
        </q-tooltip>
      </q-btn>
      <q-btn icon="refresh" flat dense @click="reload" />
      <q-space />
    </div>

    <div v-if="operationActive" class="text-caption text-orange-8 q-mb-sm">
      Идёт {{ operationText }}: ручной запуск сортировки временно недоступен.
    </div>

    <div v-if="error" class="q-mb-md">
      <q-banner class="bg-red-1 text-negative">
        Ошибка загрузки: {{ error }}
      </q-banner>
    </div>

    <!-- Устройство DINO: GPU-процесс с фолбэком на CPU + число активных ядер. -->
    <q-card flat bordered class="q-mb-md">
      <q-card-section>
        <div class="text-subtitle2 q-mb-xs">Устройство DINO</div>
        <div class="row items-center q-gutter-md">
          <div class="text-body2">
            Счёт: <b>GPU</b>
            <span class="text-caption text-grey-7">
              (без доступной CUDA — автоматический фолбэк на CPU; сейчас эффективно:
              {{ dinoEffective === 'gpu' ? 'GPU' : 'CPU (фолбэк)' }})
            </span>
          </div>
          <q-select
            v-model="dinoWorkers"
            :options="dinoWorkerOptions"
            dense
            outlined
            emit-value
            map-options
            label="Активных ядер (потоков DINO)"
            style="max-width: 240px"
          >
            <q-tooltip>
              Сколько потоков одновременно считают фото. По умолчанию — половина
              ядер машины ({{ dinoMaxWorkers }} всего).
            </q-tooltip>
          </q-select>
          <q-btn
            color="primary"
            no-caps
            label="Сохранить"
            :loading="dinoDeviceBusy"
            :disable="dinoWorkers === dinoWorkersSaved"
            @click="saveDinoDevice"
          />
          <div class="text-caption" :class="dinoCuda ? 'text-grey-8' : 'text-orange-8'">
            {{ dinoCuda ? 'CUDA доступна' : 'CUDA не найдена: работает CPU-фолбэк' }}
          </div>
        </div>
        <div class="text-caption text-grey-7 q-mt-xs">
          Режима «CPU + GPU» в выборе больше нет: счёт всегда идёт GPU-процессом
          (при недоступности CUDA — CPU). Число потоков по умолчанию — половина
          ядер; на GPU замер на 6 потоков давал лучшую стеновую скорость.
        </div>
      </q-card-section>
    </q-card>

    <!-- Сводка сортировки: первой, таблицы — ниже. -->
    <q-card flat bordered class="q-mb-md">
      <q-card-section>
        <div class="text-subtitle2 q-mb-xs">
          Уверенность распознавания: корзина «Требуют проверки»
        </div>
        <div class="row items-center q-gutter-md">
          <q-input
            v-model.number="lowScore"
            type="number"
            dense
            outlined
            step="0.01"
            min="0"
            max="1"
            label="Нижний порог"
            style="max-width: 180px"
            :disable="lowScore === null"
            @update:model-value="schedulePreview"
          >
            <q-tooltip>
              Сходство выбранного кандидата (0…1). Ниже порога фото адреса не
              получает и попадает в «Требуют проверки». 0 — проверка выключена.
            </q-tooltip>
          </q-input>
          <q-input
            v-model.number="minMargin"
            type="number"
            dense
            outlined
            step="0.005"
            min="0"
            max="1"
            label="Минимальный отрыв"
            style="max-width: 200px"
            @update:model-value="schedulePreview"
          >
            <q-tooltip>
              Насколько лучший адрес должен опережать второй. Меньше значения —
              фото уходит в «Требуют проверки»: выбор был почти равным.
              0 — проверка выключена.
            </q-tooltip>
          </q-input>
          <q-btn
            color="primary"
            no-caps
            label="Сохранить"
            :loading="lowScoreBusy"
            :disable="
              lowScore === null
              || (lowScore === lowScoreSaved && minMargin === minMarginSaved)
            "
            @click="saveReviewSettings"
          />
          <div class="text-caption text-grey-8">
            Требуют проверки сейчас: <b>{{ reviewCount }}</b> фото
            <template v-if="previewCount !== null">
              <br />
              при {{ Number(lowScore).toFixed(2) }} будет:
              <b>{{ previewCount }}</b> фото
            </template>
          </div>
        </div>
        <div class="text-caption text-grey-7 q-mt-xs">
          Порог применяется при чтении: данные не пересчитываются, значение
          можно менять и смотреть, сколько фото требует ручного разбора.
          Переопределение адреса в карточке фото выводит его из корзины.
        </div>
        <div class="confidence-hint q-mt-sm">
          <b>Ориентиры по текущей базе (57 541 фото):</b> медиана сходства
          кандидата 0,873, медиана отрыва 0,034. Точность — доля верных
          адресов среди фото с подписью улицы в имени файла.
          <br />
          <b>Рекомендуемый:</b> 0,80 / 0,015 — проверка 37,8%, точность 96,8%;
          <b>сбалансированный:</b> 0,80 / 0,010 — 33,6%, 96,2%;
          <b>экономный:</b> 0,70 / 0,002 — 14,9%, 93,9%;
          <b>полный контроль:</b> 0,90 / 0,030 — 57,2%, 97,8%.
          Начните с рекомендованного и подстройте по числу «Требуют проверки».
          <q-btn
            dense
            flat
            no-caps
            color="primary"
            label="Подставить 0,80 / 0,015"
            class="q-ml-xs"
            @click="applyRecommendedThresholds"
          />
        </div>
      </q-card-section>
    </q-card>

    <q-card flat bordered class="q-mb-md">
      <q-card-section>
        <div class="row items-center q-gutter-sm">
          <div class="text-subtitle1 col">Статистика сортировки</div>
          <q-badge :color="sortState.color" :label="sortState.label" />
          <q-btn
            v-if="sortStatus?.last?.has_log"
            dense
            flat
            size="sm"
            icon="receipt_long"
            label="Лог ошибок"
            @click="openSortLog"
          />
        </div>

        <div class="text-body2 q-mt-sm">
          Совпадений:
          <b>{{ sortState.stats?.matched ?? 0 }}</b>
          из
          <b>{{ sortState.stats?.total ?? 0 }}</b>
          <span v-if="sortState.stats?.failed" class="text-negative">
            · ошибок: {{ sortState.stats.failed }}
          </span>
          <span v-if="sortSource" class="text-caption text-grey-7">
            · источник: {{ sortSource }}
          </span>
        </div>

        <div class="text-caption text-grey-7 q-mt-sm">
          Последний запуск: Вручную — {{ modeDate('manual') }} ·
          По расписанию — {{ modeDate('schedule') }} ·
          Вне очереди — {{ modeDate('outofqueue') }} ·
          Обновление базы — {{ modeDate('pipeline') }}
        </div>

        <q-separator class="q-my-sm" />

        <div class="text-subtitle2 q-mb-xs">DINO</div>
        <template v-if="dinoStats">
          <div class="text-body2">
            Последний прогон: batch {{ dinoStats.batch_id }} ·
            {{ fmtDate(dinoStats.started_at || dinoStats.created_at) }}
            (<b>{{ triggerLabel(dinoStats.mode) }}</b>) · статус {{ dinoStats.status }}
          </div>
          <div class="text-body2">
            Обработано: <b>{{ dinoStats.done }}</b> из <b>{{ dinoStats.total }}</b>
            ({{ percentOf(dinoStats.done, dinoStats.total) }}%)
            <span v-if="dinoStats.failed" class="text-negative">
              · ошибок: {{ dinoStats.failed }}
            </span>
          </div>
        </template>
        <div v-else class="text-caption text-grey-7">Данных о прогонах DINO нет.</div>
        <div class="text-caption text-grey-8 q-mt-xs">
          <b>Параметры DINO и их смысл.</b> Для каждого фото DINO возвращает кандидатов
          (слепки адресов) с оценками: <i>score</i> — сходство лучшего слепка (0…1),
          <i>second_score</i> — сходство второго, <i>margin</i> = score − second_score —
          отрыв лидера, <i>confidence</i> — класс уверенности (HIGH ≥0,90 при отрыве
          ≥0,03; PROBABLE ≥0,80 при отрыве ≥0,015; ниже — AMBIGUOUS, без лидера —
          NO_MATCH), <i>best_image_score</i> — лучший отдельный эталонный кадр лидера.
          Ниже порога 0,65 вердикта нет. Гибрид строит свой выбор именно на этих
          кандидатах и оценках, а пороги «Требуют проверки» выше (low_score/min_margin)
          отсекают слабые и почти равные исходы.
        </div>

        <q-separator class="q-my-sm" />

        <div class="row items-center q-gutter-sm">
          <div class="text-subtitle2">HYBRID (Гибрид)</div>
          <q-btn
            dense
            outline
            size="sm"
            color="primary"
            icon="play_arrow"
            label="Запустить гибрид по последнему DINO"
            :loading="hybridBusy"
            :disable="!lastDoneBatchId || operationActive"
            @click="startHybridForLastBatch"
          >
            <q-tooltip>
              Отдельный запуск HYBRID по последнему завершённому DINO-батчу,
              без повторного DINO.
            </q-tooltip>
          </q-btn>
        </div>
        <template v-if="hybridStats">
          <div class="text-body2 q-mt-xs">
            Последний прогон: run {{ hybridStats.hybrid_run_id }} ·
            {{ fmtDate(hybridStats.started_at || hybridStats.created_at) }} ·
            статус {{ hybridStats.status }}
          </div>
          <div class="text-body2">
            Обработано: <b>{{ hybridStats.done }}</b> из <b>{{ hybridStats.total }}</b>
            ({{ percentOf(hybridStats.done, hybridStats.total) }}%)
            <span v-if="hybridStats.failed" class="text-negative">
              · ошибок: {{ hybridStats.failed }}
            </span>
          </div>
          <div class="text-body2">
            Разногласий с DINO: <b>{{ hybridStats.disagreements }}</b>
            ({{ hybridStats.disagreement_pct }}% от обработанных) ·
            без вердикта: {{ hybridStats.no_verdict }}
          </div>
        </template>
        <div v-else class="text-caption text-grey-7 q-mt-xs">
          Данных о прогонах HYBRID нет.
        </div>
        <div class="text-caption text-grey-8 q-mt-xs">
          <b>Как работает Гибрид.</b> Он берёт кандидатов DINO и взвешенно суммирует
          компоненты слепка (global / environment / color / spatial), учитывает
          <i>соседей и серии</i>: адреса соседних кадров съёмки голосуют за свои слепки,
          устойчивая серия заполняет пропуски и подтверждает лидера. Лидер меняется
          только при достаточном выигрыше (правило best_image и порог смены), поэтому
          разногласия с DINO — мера того, как часто соседи/серия перебивают одиночный
          визуальный выбор. Итог гибрида уточняет Арбитраж (номер таблички и серии).
          Отдельный запуск выше пересчитывает HYBRID по сохранённым кандидатам DINO
          без повторного DINO — полезно после изменения правил гибрида и чтобы
          сравнить разногласия на том же батче.
          <span class="text-grey-7">
            Сводка по последнему прогону: согласие с DINO —
            {{ hybridStats ? 100 - Number(hybridStats.disagreement_pct || 0) : '—' }}%.
          </span>
        </div>
      </q-card-section>
    </q-card>

    <q-tabs v-model="tab" dense align="left" class="text-primary q-mb-sm" @update:model-value="reloadTab">
      <q-tab name="dino" label="DINO batches" />
      <q-tab name="hybrid" label="HYBRID runs" />
      <q-tab name="jobs" label="Задания" />
    </q-tabs>

    <q-tab-panels v-model="tab" animated>
      <q-tab-panel name="dino" class="q-pa-none">
        <q-table
          :rows="dinoBatches"
          :columns="dinoColumns"
          row-key="batch_id"
          :loading="loading"
          flat
          bordered
          no-data-label="Нет batch-ей"
          @row-click="(evt, row) => openBatch(row)"
        >
          <template #body-cell-status="props">
            <q-td :props="props">
              <q-badge :color="statusColor(props.row.status)" :label="props.row.status" />
            </q-td>
          </template>
          <template #body-cell-counts="props">
            <q-td :props="props">
              {{ props.row.completed_count }} / {{ props.row.total_count }}
            </q-td>
          </template>
          <template #body-cell-actions="props">
            <q-td :props="props" @click.stop>
              <q-btn
                v-if="props.row.status === 'DONE'"
                size="sm"
                flat
                dense
                color="primary"
                label="HYBRID"
                :loading="hybridBusy" @click="startHybrid(props.row)"
              />
            </q-td>
          </template>
        </q-table>
      </q-tab-panel>

      <q-tab-panel name="hybrid" class="q-pa-none">
        <q-table
          :rows="hybridRuns"
          :columns="hybridColumns"
          row-key="hybrid_run_id"
          :loading="loading"
          flat
          bordered
          no-data-label="Нет HYBRID-запусков"
        >
          <template #body-cell-status="props">
            <q-td :props="props">
              <q-badge :color="statusColor(props.row.status)" :label="props.row.status" />
            </q-td>
          </template>
          <template #body-cell-counts="props">
            <q-td :props="props">
              {{ props.row.completed_count }} / {{ props.row.total_count }}
            </q-td>
          </template>
        </q-table>
      </q-tab-panel>

      <q-tab-panel name="jobs" class="q-pa-none">
        <q-table
          :rows="jobs"
          :columns="jobColumns"
          row-key="id"
          :loading="loading"
          flat
          bordered
          no-data-label="Нет заданий"
        >
          <template #body-cell-status="props">
            <q-td :props="props">
              <q-badge :color="statusColor(props.row.status)" :label="props.row.status" />
            </q-td>
          </template>
        </q-table>
      </q-tab-panel>
    </q-tab-panels>

    <q-dialog v-model="runsDialog">
      <q-card style="min-width: 720px; max-width: 95vw">
        <q-card-section class="row items-center q-gutter-sm">
          <div class="text-subtitle1">
            Batch {{ currentBatch?.batch_id }} — runs
          </div>
          <q-space />
          <q-badge
            v-if="currentBatch"
            :color="statusColor(currentBatch.status)"
            :label="currentBatch.status"
          />
        </q-card-section>

        <q-separator />

        <q-card-section>
          <q-table
            :rows="runs"
            :columns="runColumns"
            row-key="run_id"
            :loading="runsLoading"
            dense
            flat
            no-data-label="Нет runs"
          >
            <template #body-cell-status="props">
              <q-td :props="props">
                <q-badge :color="statusColor(props.row.status)" :label="props.row.status" />
              </q-td>
            </template>
            <template #body-cell-dino_score="props">
              <q-td :props="props">
                {{ props.row.dino_score != null ? props.row.dino_score.toFixed(4) : '—' }}
              </q-td>
            </template>
          </q-table>
        </q-card-section>

        <q-card-actions align="right">
          <q-btn flat label="Закрыть" v-close-popup />
        </q-card-actions>
      </q-card>
    </q-dialog>

    <q-dialog v-model="sortLogOpen">
      <q-card style="min-width: 640px; max-width: 94vw">
        <q-card-section class="text-subtitle1">Лог сортировки</q-card-section>
        <q-separator />
        <q-card-section style="max-height: 60vh; overflow: auto">
          <div v-if="sortLogLoading" class="row justify-center">
            <q-spinner-dots color="primary" size="32px" />
          </div>
          <q-banner v-else-if="sortLogError" dense class="bg-red-1 text-negative">
            {{ sortLogError }}
          </q-banner>
          <pre v-else class="sort-log">{{ sortLogText || 'Лог пуст' }}</pre>
        </q-card-section>
        <q-card-actions align="right">
          <q-btn flat label="Закрыть" v-close-popup />
        </q-card-actions>
      </q-card>
    </q-dialog>

    <!-- Сортировка отдельного периода: копия логики QWEN-пересканирования,
         но для DINO/HYBRID. -->
    <q-dialog v-model="periodOpen">
      <q-card style="min-width: 520px; max-width: 94vw">
        <q-card-section class="text-subtitle1">Сортировка периода</q-card-section>
        <q-separator />
        <q-card-section class="q-gutter-sm">
          <div class="text-caption text-grey-8">
            Будут пересчитаны DINO и HYBRID только для фотографий выбранного
            периода. Остальные адреса и результаты не затрагиваются.
          </div>
          <q-select
            v-model="periodMode"
            :options="[
              { label: 'По дате съёмки (EXIF)', value: 'capture' },
              { label: 'По дате загрузки', value: 'upload' },
            ]"
            dense
            outlined
            emit-value
            map-options
            option-label="label"
            option-value="value"
            label="Дата периода"
          />
          <div class="row q-gutter-sm">
            <q-input v-model="periodFrom" type="date" dense outlined label="С" />
            <q-input v-model="periodTo" type="date" dense outlined label="По" />
          </div>
          <q-banner v-if="periodError" dense class="bg-red-1 text-negative">
            {{ periodError }}
          </q-banner>
        </q-card-section>
        <q-card-actions align="right">
          <q-btn flat label="Отмена" v-close-popup :disable="periodBusy" />
          <q-btn
            color="primary"
            label="Запустить сортировку периода"
            :loading="periodBusy"
            :disable="!periodFrom || !periodTo || operationActive"
            @click="startPeriodBatch"
          />
        </q-card-actions>
      </q-card>
    </q-dialog>
  </div>
</template>

<style scoped>
.confidence-hint {
  background: #eef5ff;
  border: 1px solid rgba(25, 118, 210, 0.18);
  border-radius: 8px;
  padding: 8px 10px;
  font-size: 12px;
  line-height: 1.45;
}

.sort-log {
  margin: 0;
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-word;
}
</style>
