<script setup>
// Fingerprint management window (schema/023).
//
// The vectors live on disk; this table mirrors them from
// data/fingerprints/*/metadata.json and adds the human layer: a name, a
// description, the source folder, archiving and a version journal.
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { Notify } from 'quasar'

import AuthImage from './AuthImage.vue'
import { pollUntil, usePollToken } from '../composables/pollUntil'
import {
  browseFolders,
  buildFingerprint,
  buildFingerprintBatch,
  cancelFingerprintUpload,
  cancelJob,
  createFingerprintUpload,
  deleteFingerprint,
  fetchAddressDirectory,
  fetchAddressSides,
  fetchFingerprintBatch,
  fetchFingerprintPickerCapability,
  fetchFingerprintRegistry,
  fetchFingerprintVersions,
  fetchJob,
  fetchPcaStatus,
  fingerprintPreviewUrl,
  pauseJob,
  pickFolderNative,
  rebuildPca,
  resumeJob,
  setFingerprintAddress,
  syncFingerprints,
  togglePcaActive,
  updateFingerprint,
  uploadFingerprintFile,
} from '../api/client'
import {
  FINGERPRINT_ID_RE,
  VERSION_SUFFIX,
  assignBatchIds,
  slugifyName,
  uniqueId,
} from '../utils/fingerprint-id'
import { useAsyncAction } from '../composables/useAsyncAction'
import { confirmDialog } from '../composables/confirmDialog'
import { useSessionStore } from '../stores/session'
import { useDisplayStore } from '../stores/display'

const session = useSessionStore()
const display = useDisplayStore()
const isAdmin = computed(() => session.user?.role === 'Администратор')

// Анализ корпуса 2026-11: доля ошибок резко падает до ~50-60 эталонов,
// дальше кривая выполаживается. Это ориентир в UI, не жёсткий лимит сборки.
const RECOMMENDED_IMAGES = 60

// Сохранение правки шлёт два запроса и может запустить пересчёт базы —
// повторный клик делал это дважды.
const { busy: editBusy, run: editRun } = useAsyncAction()
// Поколение опроса: закрытие диалога и уход со вкладки гасят цикл сбора.
const poll = usePollToken()

// ---- PCA-отбеливание ---------------------------------------------------
const pca = ref(null)
const pcaBusy = ref(false)

async function loadPca() {
  try {
    pca.value = await fetchPcaStatus()
  } catch {
    pca.value = null
  }
}

async function computePca() {
  pcaBusy.value = true
  try {
    const result = await rebuildPca()
    pca.value = result
    Notify.create({ type: 'positive', message: 'PCA пересчитан' })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message || 'PCA не рассчитан' })
  } finally {
    pcaBusy.value = false
  }
}

async function togglePca(value) {
  try {
    const result = await togglePcaActive(Boolean(value))
    pca.value = result
    Notify.create({
      type: 'positive',
      message: `PCA ${result.active ? 'включён' : 'выключен'}`,
    })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
    await loadPca()
  }
}

// ------------------------------------------------------------------------

const items = ref([])

// Закладки раздела (задание, п. 5в): закладки — фильтр по общей таблице.
// К какой закладке относится слепок, решает сервер (row.tab) по его адресу;
// «Без адреса» показываем только когда такие есть.
const FINGERPRINT_TABS = [
  { value: 'screens', label: 'Экраны' },
  { value: 'small', label: 'Малые форматы РнД' },
  { value: 'rostov', label: 'Ростов 6х3' },
  { value: 'roads', label: 'Районы и трассы 6х3' },
  { value: 'cities', label: 'Города области' },
  { value: '', label: 'Без адреса' },
  // Архив общий: сюда попадают неактивные слепки из всех закладок.
  { value: '__archive__', label: 'Архив' },
]

const tab = ref('screens')

const tabsWithCounts = computed(() => {
  const counts = {}
  let archived = 0

  for (const row of items.value) {
    if (!row.active) {
      archived += 1
      continue
    }

    const key = row.tab || ''
    counts[key] = (counts[key] || 0) + 1
  }

  return FINGERPRINT_TABS
    .map((option) => ({
      ...option,
      count: option.value === '__archive__' ? archived : (counts[option.value] || 0),
    }))
    .filter(
      (option) =>
        option.value === '__archive__'
        || option.value !== ''
        || option.count > 0,
    )
})

const visibleItems = computed(() =>
  items.value.filter((row) =>
    tab.value === '__archive__'
      ? !row.active
      : row.active && (row.tab || '') === tab.value,
  ),
)

/** Формат слепка — из его адреса; на «Экранах» всегда «Видеоэкран». */
function formatOf(row) {
  if (!row.address) return '—'
  if (row.address.scope === 'screens' || row.tab === 'screens') return 'Видеоэкран'
  return row.address.format || '—'
}

// --- колонки: порядок, ширина, новые поля ---------------------------------

const COLUMN_DEFS = [
  { name: 'id', label: 'ID', field: 'fingerprint_id', align: 'left', sortable: true },
  { name: 'preview', label: 'Превью', field: 'fingerprint_id', align: 'center' },
  { name: 'name', label: 'Имя', field: 'name', align: 'left', sortable: true },
  { name: 'address', label: 'Адрес', field: (row) => addressLabel(row), align: 'left', sortable: true },
  { name: 'format', label: 'Формат', field: (row) => formatOf(row), align: 'left', sortable: true },
  {
    name: 'dino',
    label: 'Версия DINO',
    field: (row) => dinoVersionLabel(row),
    align: 'left',
    sortable: true,
  },
  { name: 'images', label: 'Фото', field: 'images_count', align: 'right', sortable: true },
  {
    name: 'comment',
    label: 'Комментарий',
    field: (row) => row.description || '',
    align: 'left',
    sortable: true,
  },
  { name: 'updated', label: 'Версия обновлена', field: (row) => day(row.current_version && row.current_version.created_at), align: 'left' },
  { name: 'active', label: 'Активен', field: 'active', align: 'center' },
  { name: 'actions', label: '', field: 'fingerprint_id', align: 'right' },
]
const COLUMN_NAMES = COLUMN_DEFS.map((column) => column.name)
const COLUMN_LAYOUT_KEY = 'fingerprints.table.layout.v1'
const columnOrder = ref([...COLUMN_NAMES])
const columnWidths = reactive({})
const draggedColumn = ref(null)
let resizeState = null

const columns = computed(() =>
  columnOrder.value.map((name) => {
    const def = COLUMN_DEFS.find((column) => column.name === name)
    if (!def) return null

    const width = Number(columnWidths[name] || 0)
    if (!width) return { ...def }

    const size = { width: `${width}px`, minWidth: `${width}px` }
    return { ...def, style: size, headerStyle: size }
  }).filter(Boolean),
)

function dinoVersionLabel(row) {
  const version = String(row?.algorithm_version || '').trim()
  if (version === '3.5') return 'Контекст'
  if (version === '3.3') return 'Базовый'
  return version || '—'
}

function dinoVersionColor(row) {
  const version = String(row?.algorithm_version || '').trim()
  if (version === '3.5') return 'teal-6'
  if (version === '3.3') return 'grey-6'
  return 'orange-7'
}

function loadColumnLayout() {
  try {
    const raw = localStorage.getItem(COLUMN_LAYOUT_KEY)
    if (!raw) return
    const saved = JSON.parse(raw)
    const known = new Set(COLUMN_NAMES)
    const order = Array.isArray(saved.order)
      ? saved.order.filter((name) => known.has(name))
      : []
    const missing = COLUMN_NAMES.filter((name) => !order.includes(name))
    columnOrder.value = [...order, ...missing]

    if (saved.widths && typeof saved.widths === 'object') {
      for (const name of COLUMN_NAMES) {
        const width = Number(saved.widths[name] || 0)
        if (Number.isFinite(width) && width >= 48 && width <= 800) {
          columnWidths[name] = width
        }
      }
    }
  } catch {
    // Повреждённая настройка не должна ломать таблицу.
  }
}

function saveColumnLayout() {
  try {
    localStorage.setItem(
      COLUMN_LAYOUT_KEY,
      JSON.stringify({ order: columnOrder.value, widths: { ...columnWidths } }),
    )
  } catch {
    // localStorage может быть недоступен (приватный режим) — это не ошибка.
  }
}

function startColumnDrag(event, name) {
  draggedColumn.value = name
  if (event?.dataTransfer) {
    event.dataTransfer.effectAllowed = 'move'
    event.dataTransfer.setData('text/plain', name)
  }
}

function dropColumn(event, target) {
  const source = draggedColumn.value || event?.dataTransfer?.getData('text/plain')
  draggedColumn.value = null
  if (!source || source === target) return

  const order = [...columnOrder.value]
  const from = order.indexOf(source)
  const to = order.indexOf(target)
  if (from < 0 || to < 0) return

  order.splice(from, 1)
  order.splice(to, 0, source)
  columnOrder.value = order
  saveColumnLayout()
}

function endColumnDrag() {
  draggedColumn.value = null
}

function startColumnResize(event, name) {
  const header = event?.currentTarget?.closest?.('th')
  const current = Number(columnWidths[name] || header?.getBoundingClientRect?.().width || 100)
  resizeState = { name, startX: Number(event?.clientX || 0), startWidth: current }

  window.addEventListener('mousemove', onColumnResize)
  window.addEventListener('mouseup', stopColumnResize, { once: true })
  if (document.body) document.body.style.userSelect = 'none'
}

function onColumnResize(event) {
  if (!resizeState) return
  const width = Math.max(
    48,
    Math.min(800, Math.round(resizeState.startWidth + Number(event.clientX || 0) - resizeState.startX)),
  )
  columnWidths[resizeState.name] = width
}

function stopColumnResize() {
  if (!resizeState) return
  resizeState = null
  saveColumnLayout()

  window.removeEventListener('mousemove', onColumnResize)
  window.removeEventListener('mouseup', stopColumnResize)
  if (document.body) document.body.style.userSelect = ''
}

onBeforeUnmount(stopColumnResize)
const loading = ref(false)
const syncing = ref(false)
const error = ref(null)

// edit dialog
const editOpen = ref(false)
const editTarget = ref(null)

// delete dialog (admin only; destroys the registry row and vector files)
const deleteOpen = ref(false)
const deleteTarget = ref(null)
const deleteBusy = ref(false)
const deleteError = ref(null)

function openDelete(item) {
  deleteTarget.value = item
  deleteError.value = null
  deleteOpen.value = true
}

async function doDelete() {
  if (!deleteTarget.value || deleteBusy.value) return

  deleteBusy.value = true
  deleteError.value = null

  try {
    const result = await deleteFingerprint(deleteTarget.value.fingerprint_id)
    deleteOpen.value = false
    Notify.create({
      type: result.error ? 'warning' : 'positive',
      message: result.error
        ? `Реестр очищен, файлы остались: ${result.error}`
        : `Слепок удалён, файлов: ${result.files_removed}`,
    })
    await load()
  } catch (err) {
    deleteError.value = err.message || 'Не удалось удалить слепок'
  } finally {
    deleteBusy.value = false
  }
}

// versions dialog
const versionsOpen = ref(false)
const versionsTarget = ref(null)
const versions = ref([])
const versionsLoading = ref(false)

async function load() {
  loading.value = true
  try {
    items.value = (await fetchFingerprintRegistry()).items || []
    // A rebuilt fingerprint gets a new montage: forget the old failures.
    previewFailed.clear()
    error.value = null
  } catch (err) {
    error.value = err.message
  } finally {
    loading.value = false
  }
}

// ---- build / rebuild ------------------------------------------------------

const buildOpen = ref(false)
const buildBusy = ref(false)
const buildJob = ref(null) // { id, status, result, error }
const buildForm = ref({
  fingerprint_id: '',
  folder: '',
  // 0 — «все фото в папке»: это значение по умолчанию (задание, п. 5а).
  max_photos: 0,
  replace: false,
  // Юридический адрес выбирается при сборке; формат берётся из него.
  address_id: null,
  // v3.5 is optional and adds whole-scene context descriptors; v3.3 remains
  // the default for every existing address.
  version: '3.3',
})

// folder picker
const browseOpen = ref(false)
const browseBusy = ref(false)
const browsed = ref({ path: null, parent: null, dirs: [], photos: 0 })
const browseError = ref('')
const nativePicker = reactive({ available: false, reason: '' })
// Куда вернуть выбранную папку: в одиночную сборку или в пакетную.
const browseTarget = ref('build')

async function loadNativePicker() {
  try {
    nativePicker.available = Boolean(
      (await fetchFingerprintPickerCapability()).available,
    )
  } catch {
    nativePicker.available = false
  }
}

// ---- откуда брать фотографии: сервер или компьютер менеджера -------------
// Второй вариант — удалённая загрузка (задание, п. 5а/5б): браузер не может
// отдать папку путём, поэтому файлы едут на сервер по одному в его временную
// папку, а сборка идёт уже по её билету.
const buildSource = ref('server')
const localFiles = ref([])
const localError = ref('')
const localInput = ref(null)
// Ход отправки: сколько файлов и байт уже ушло.
const uploadProgress = ref(null)

const LOCAL_EXTENSIONS = ['.jpg', '.jpeg', '.png', '.webp', '.bmp', '.tif', '.tiff']

const localSummary = computed(() => {
  const files = localFiles.value
  const bytes = files.reduce((total, file) => total + (file.size || 0), 0)

  return {
    files: files.length,
    megabytes: Math.round((bytes / (1024 * 1024)) * 10) / 10,
  }
})

/**
 * Подставить ID из имени папки, если пользователь его ещё не ввёл.
 * Без ID кнопка «Собрать» остаётся неактивной, и выбор папки выглядел
 * как поломка.
 */
function fillBuildIdFromFolder(path) {
  if (buildForm.value.fingerprint_id.trim()) return

  const name = String(path || '')
    .split(/[\\/]/)
    .filter(Boolean)
    .pop()

  if (name) {
    buildForm.value.fingerprint_id = slugifyName(name, { suffix: VERSION_SUFFIX })
  }
}

function pickLocalFolder() {
  localError.value = ''
  localInput.value?.click()
}

function onLocalFiles(event) {
  const chosen = Array.from(event.target.files || [])
  // Служебные файлы (`.DS_Store` и подобное) в папке не нужны.
  const images = chosen.filter((file) => {
    const name = file.name || ''

    if (name.startsWith('.')) return false

    return LOCAL_EXTENSIONS.some((suffix) => name.toLowerCase().endsWith(suffix))
  })

  if (!images.length) {
    localFiles.value = []
    localError.value = 'В выбранной папке нет фотографий'
  } else {
    localFiles.value = images
    localError.value = ''

    const relative = images[0]?.webkitRelativePath || ''
    const folderName = relative.split('/')[0]
    if (folderName) fillBuildIdFromFolder(folderName)
  }

  // Тот же файл можно выбрать повторно — сбрасываем значение поля.
  event.target.value = ''
}

/** Отправить выбранную папку на сервер; возвращает билет загрузки. */
async function uploadLocalFolder() {
  const started = await createFingerprintUpload()
  const uploadId = started.upload_id
  const total = localFiles.value.length
  let sent = 0

  uploadProgress.value = { done: 0, total, bytes: 0, totalBytes: localSummary.value.megabytes }

  try {
    for (const file of localFiles.value) {
      if (uploadProgress.value?.cancelled) throw new Error('Загрузка отменена')

      await uploadFingerprintFile(uploadId, file)
      sent += 1
      uploadProgress.value = { done: sent, total, file: file.name }
    }
  } catch (err) {
    // Не оставляем на сервере недособранную папку.
    await cancelFingerprintUpload(uploadId).catch(() => {})
    throw err
  } finally {
    uploadProgress.value = null
  }

  return uploadId
}

async function cancelLocalUpload() {
  if (uploadProgress.value) uploadProgress.value.cancelled = true
}

// Сборка идёт прямо сейчас: показываем паузу/отмену вместо кнопки запуска.
const runningBuild = computed(() =>
  ['PENDING', 'RUNNING', 'PAUSED'].includes(buildJob.value?.status),
)

const PHOTO_CHOICES = [
  { label: `все фото в папке (рекомендуется ≥${RECOMMENDED_IMAGES})`, value: 0 },
  { label: `${RECOMMENDED_IMAGES} фото — рекомендуемый минимум`, value: RECOMMENDED_IMAGES },
  { label: '30 фото — меньше рекомендуемого', value: 30 },
  { label: '20 фото — меньше рекомендуемого', value: 20 },
]

function recommendedImages(row) {
  return Number(row?.recommended_images || RECOMMENDED_IMAGES)
}

function isSmallFingerprint(row) {
  return Number(row?.images_count || 0) < recommendedImages(row)
}

// Адреса для окна сборки: стороны из справочника, только те, что относятся к
// открытой закладке (у «Экранов» свой список, у остальных — адреса из XLS).
const addressGroups = ref([])
const addressFilter = ref('')

const buildAddressOptions = computed(() => {
  const needle = addressFilter.value.trim().toLowerCase()

  return addressGroups.value
    .filter((group) => (group.tab || '') === tab.value)
    .map((group) => ({
      label:
        (group.side ? `${group.base}, ${group.side}` : group.base) +
        (group.count > 1 ? ` · поверхностей: ${group.count}` : ''),
      value: group.surfaces[0]?.address_id ?? null,
      format: group.format,
      caption: group.format || '',
    }))
    .filter((option) => option.value !== null)
    .filter(
      (option) =>
        !needle
        || option.label.toLowerCase().includes(needle)
        || String(option.caption || '').toLowerCase().includes(needle),
    )
})

const buildFormat = computed(
  () => buildAddressOptions.value.find((option) => option.value === buildForm.value.address_id)?.format || '',
)

function filterAddresses(value, update) {
  update(() => {
    addressFilter.value = value || ''
  })
}

async function loadAddressGroups() {
  try {
    addressGroups.value = (await fetchAddressSides()).items || []
  } catch {
    addressGroups.value = []
  }
}

function openBuild(item = null) {
  buildForm.value = {
    fingerprint_id: item?.fingerprint_id || '',
    folder: item?.source_folder || display.lastFolders.build || '',
    // По умолчанию — все фото в папке (задание, п. 5а).
    max_photos: 0,
    replace: false,
    address_id: item?.address?.address_id ?? null,
    version: '3.3',
  }
  addressFilter.value = ''
  void loadAddressGroups()
  poll.bump()
  buildJob.value = null
  buildOpen.value = true
}

async function loadBrowse(path) {
  browseBusy.value = true
  browseError.value = ''

  try {
    browsed.value = await browseFolders(path)
  } catch (err) {
    browseError.value = err.message
  } finally {
    browseBusy.value = false
  }
}

function openBrowser(target = 'build') {
  browseTarget.value = target
  browseOpen.value = true
  loadBrowse(
    target === 'batch'
      ? batchParent.value || null
      : buildForm.value.folder || null,
  )
}

async function chooseFolder(path) {
  if (browseTarget.value === 'batch') {
    browseOpen.value = false
    await loadBatchDirs(path)
    return
  }

  buildForm.value.folder = path
  display.rememberFolder('build', path)
  fillBuildIdFromFolder(path)
  browseOpen.value = false
}

function pickerUnavailable(message) {
  return /системный диалог|SCENE_NATIVE_PICKER|zenity|графической сессии/i.test(
    String(message || ''),
  )
}

async function pickNative() {
  browseBusy.value = true

  try {
    const result = await pickFolderNative()
    buildForm.value.folder = result.path
    display.rememberFolder('build', result.path)
    fillBuildIdFromFolder(result.path)
    browseOpen.value = false
  } catch (err) {
    if (pickerUnavailable(err.message)) {
      nativePicker.available = false
      browseError.value =
        'Системный диалог недоступен — выберите папку встроенным браузером.'
    } else {
      browseError.value = err.message
    }
  } finally {
    browseBusy.value = false
  }
}

async function startBuild() {
  const form = buildForm.value

  if (!form.fingerprint_id.trim()) {
    Notify.create({ type: 'warning', message: 'Укажите ID слепка' })
    return
  }

  const fromLocal = buildSource.value === 'local'

  if (fromLocal && !localFiles.value.length) {
    Notify.create({ type: 'warning', message: 'Выберите папку с фотографиями на компьютере' })
    return
  }

  if (!fromLocal && !form.folder.trim()) {
    Notify.create({ type: 'warning', message: 'Выберите папку с фотографиями' })
    return
  }

  // Конфликт ID: старый слепок не перезаписываем — архивируем и добавляем
  // итерацию к ID (base_1, base_2 …).
  let buildId = form.fingerprint_id.trim()
  const existing = items.value.find(
    (row) => row.fingerprint_id === buildId,
  )

  if (existing) {
    const taken = items.value.map((row) => row.fingerprint_id)
    const nextId = uniqueId(buildId, taken)
    const confirmed = await confirmDialog({
      title: 'Слепок с таким ID уже существует',
      message:
        `Слепок «${buildId}» уже есть. Он будет отправлен в архив, `
        + `а новый соберётся с ID «${nextId}».`,
      okLabel: 'В архив и собрать',
      color: 'warning',
    })

    if (!confirmed) return

    try {
      await updateFingerprint(buildId, { active: false })
      existing.active = false
    } catch (err) {
      Notify.create({
        type: 'negative',
        message: `Не удалось отправить старый слепок в архив: ${err.message}`,
      })
      return
    }

    buildId = nextId
    form.fingerprint_id = buildId
  }

  buildBusy.value = true
  buildJob.value = null

  try {
    // С компьютера менеджера: сначала отправляем папку, потом собираем по её
    // билету. Путь по серверу не ходит — его строит сервер из билета.
    const uploadId = fromLocal ? await uploadLocalFolder() : null

    const started = await buildFingerprint({
      fingerprint_id: buildId,
      ...(uploadId ? { upload_id: uploadId } : { folder: form.folder.trim() }),
      max_photos: form.max_photos || null,
      // Существующий слепок не перезаписываем: UI архивирует его и
      // собирает новую итерацию ID.
      replace: false,
      version: form.version,
    })

    buildJob.value = started.skipped
      ? null
      : { id: started.job_id, status: 'PENDING' }

    Notify.create({
      type: started.skipped ? 'warning' : 'positive',
      message: started.skipped
        ? 'Сборка этого слепка уже в очереди'
        : `Задание сборки №${started.job_id} (фото в папке: ${started.photos})`,
    })

    if (!started.skipped) {
      await pollBuild(started.job_id)

      // Адрес выбран при сборке — привязываем его после успешной сборки:
      // до неё строки реестра ещё нет, и привязывать не к чему.
      if (form.address_id) {
        try {
          await setFingerprintAddress(buildId, form.address_id)
          await load()
        } catch (err) {
          Notify.create({
            type: 'warning',
            message: `Слепок собран, но адрес не привязан: ${err.message}`,
          })
        }
      }
    }
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    buildBusy.value = false
  }
}

// ---- pause / resume / cancel of a running build --------------------------

async function pauseBuild() {
  if (!buildJob.value?.id) return

  try {
    await pauseJob(buildJob.value.id)
    Notify.create({ type: 'info', message: 'Сборка поставлена на паузу' })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  }
}

async function resumeBuild() {
  if (!buildJob.value?.id) return

  try {
    await resumeJob(buildJob.value.id)
    Notify.create({ type: 'info', message: 'Сборка продолжена' })
    await pollBuild(buildJob.value.id)
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  }
}

async function cancelBuild() {
  if (!buildJob.value?.id) return

  try {
    await cancelJob(buildJob.value.id)
    Notify.create({ type: 'info', message: 'Сборка отменена' })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  }
}

// ---- batch: many fingerprints over several workers -----------------------

const batchOpen = ref(false)
const batchBusy = ref(false)
const batchParent = ref('')
const batchParentPath = ref('') // родитель текущего списка, для кнопки «вверх»
const batchDirs = ref([])
const batchSelected = ref([])
// ID на папку. Заполняется транслитом имени папки при загрузке списка и дальше
// правится руками; совпадения с существующими слепками разводятся суффиксом
// `_1`, потому что сборка идёт с `replace` и молча перезаписала бы чужой слепок.
const batchIds = ref({})
// 0 — «все фото в папке», как и в одиночной сборке (задание, п. 5б).
const batchMaxPhotos = ref(0)
const batchVersion = ref('3.3')
const batchState = ref(null) // агрегат от /v1/fingerprints/batch/{id}

function openBatch() {
  const last = display.lastFolders.batch || ''
  batchParent.value = last
  batchParentPath.value = ''
  batchDirs.value = []
  batchSelected.value = []
  batchIds.value = {}
  batchState.value = null
  batchOpen.value = true
  if (last) void loadBatchDirs(last)
}

function batchIdFor(path) {
  const name = String(path ?? '').split('/').filter(Boolean).pop() || ''
  return batchIds.value[path] ?? slugifyName(name, { suffix: VERSION_SUFFIX })
}

function setBatchId(path, value) {
  batchIds.value = { ...batchIds.value, [path]: String(value ?? '') }
}

async function loadBatchDirs(path) {
  batchBusy.value = true

  try {
    const result = await browseFolders(path || null)
    batchParent.value = result.path || ''
    if (result.path) display.rememberFolder('batch', result.path)
    batchParentPath.value = result.parent || ''
    // Every sub-folder is listed: folders without photos in them must stay
    // visible, otherwise there is no way down to data/samples/78.
    batchDirs.value = result.dirs || []
    // Готовые ID сразу видны в полях: транслит имени папки, без совпадений между
    // папками списка и с уже существующими слепками.
    batchIds.value = assignBatchIds(
      batchDirs.value,
      (items.value || []).map((item) => item.fingerprint_id),
    )
    batchSelected.value = []
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    batchBusy.value = false
  }
}

// Folders with photos are the ones worth ticking; the rest are the path.
function selectDirsWithPhotos() {
  batchSelected.value = batchDirs.value
    .filter((dir) => dir.photos > 0)
    .map((dir) => dir.path)
}

async function pickBatchParent() {
  try {
    const result = await pickFolderNative()
    await loadBatchDirs(result.path)
  } catch (err) {
    if (pickerUnavailable(err.message)) {
      nativePicker.available = false
      Notify.create({
        type: 'info',
        message:
          'Системный диалог недоступен — укажите папку в поле и нажмите '
          + '«Показать подпапки» (встроенный браузер).',
      })
    } else {
      Notify.create({ type: 'negative', message: err.message })
    }
  }
}

function toggleBatchDir(path) {
  const index = batchSelected.value.indexOf(path)

  if (index === -1) batchSelected.value.push(path)
  else batchSelected.value.splice(index, 1)
}

async function startBatch() {
  if (!batchSelected.value.length) {
    Notify.create({ type: 'warning', message: 'Отметьте папки' })
    return
  }

  // Существующие ID не перезаписываем: при совпадении добавляем итерацию.
  const taken = new Set(items.value.map((row) => row.fingerprint_id))
  const payloadItems = batchSelected.value.map((path) => {
    const base = batchIdFor(path).trim()
    const fingerprintId = uniqueId(base, taken)
    taken.add(fingerprintId)
    if (fingerprintId !== base) setBatchId(path, fingerprintId)
    return { fingerprint_id: fingerprintId, folder: path }
  })
  const ids = payloadItems.map((item) => item.fingerprint_id)

  if (ids.some((id) => !FINGERPRINT_ID_RE.test(id))) {
    Notify.create({
      type: 'warning',
      message:
        'ID слепка: 1–64 символа, только латиница, цифры, точка, дефис и ' +
        'подчёркивание. Кириллицу заменяет транслит — нажмите «Показать подпапки», ' +
        'чтобы вернуть автоподстановку',
    })
    return
  }

  if (new Set(ids).size !== ids.length) {
    Notify.create({ type: 'warning', message: 'ID слепков не должны повторяться' })
    return
  }

  batchBusy.value = true

  try {
    const started = await buildFingerprintBatch({
      items: payloadItems,
      max_photos: batchMaxPhotos.value || null,
      replace: false,
      version: batchVersion.value,
    })

    Notify.create({
      type: started.errors.length ? 'warning' : 'positive',
      message:
        `Заданий поставлено: ${started.jobs.length}` +
        (started.errors.length ? `, отклонено: ${started.errors.length}` : ''),
    })

    await pollBatch(started.batch_id)
    await load()
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    batchBusy.value = false
  }
}

async function pollBatch(batchId) {
  const my = poll.bump()
  const outcome = await pollUntil(
    async () => {
      batchState.value = await fetchFingerprintBatch(batchId)
      return batchState.value
    },
    (state) =>
      !(
        (state.counts.PENDING || 0) +
        (state.counts.RUNNING || 0) +
        (state.counts.PAUSED || 0)
      ),
    { tries: 600, isCancelled: () => poll.isCancelled(my) },
  )

  if (outcome.cancelled) return

  await load()
}

async function cancelBatch() {
  if (!batchState.value) return

  for (const job of batchState.value.jobs) {
    if (['PENDING', 'RUNNING', 'PAUSED'].includes(job.status)) {
      try {
        await cancelJob(job.job_id)
      } catch {
        // задание могло уже завершиться — это не ошибка для «отменить все»
      }
    }
  }

  Notify.create({ type: 'info', message: 'Пакетная сборка отменена' })
}

async function pollBuild(jobId) {
  // DINO по 20-40 фото идёт минутами: ждём до четырёх минут.
  const my = poll.bump()
  const outcome = await pollUntil(
    async () => {
      const job = await fetchJob(jobId)

      buildJob.value = {
        id: jobId,
        status: job.status,
        progress: job.progress || 0,
      }

      if (job.status === 'DONE') buildJob.value.result = job.result

      return job
    },
    (job) => ['DONE', 'FAILED', 'CANCELLED'].includes(job.status),
    { tries: 120, isCancelled: () => poll.isCancelled(my) },
  )

  if (outcome.cancelled) return

  if (outcome.error || outcome.timeout) {
    const reason = outcome.error ? outcome.error.message : 'дольше ожидаемого'
    buildJob.value = { id: jobId, status: 'UNKNOWN', error: `Опрос прерван: ${reason}` }
    return
  }

  const job = outcome.data

  if (job.status === 'DONE') {
    const skipped = job.result?.skipped_images || []

    Notify.create({
      type: skipped.length ? 'warning' : 'positive',
      message: skipped.length
        ? `Слепок собран: ${job.result?.images} фото, пропущено битых файлов: ${skipped.length}`
        : `Слепок собран: ${job.result?.images} фото`,
    })

    await load()
    return
  }

  buildJob.value.error = job.error_message || job.status
  Notify.create({ type: 'negative', message: `Сборка: ${buildJob.value.error}` })
}

onMounted(async () => {
  loadColumnLayout()
  await load()
  await loadNativePicker()
  await loadPca()
})

async function sync() {
  syncing.value = true
  try {
    const result = await syncFingerprints()
    Notify.create({
      type: 'positive',
      message:
        `Синхронизировано: ${result.on_disk} на диске, ` +
        `новых ${result.created.length}, версий +${result.versions_added.length}`,
    })
    await load()
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    syncing.value = false
  }
}

// Адреса для выпадающего списка: берутся из справочника (вкладка «Адреса»).
const addressOptions = ref([])
const editAddressId = ref(null)
const editAddressFilter = ref('')

const filteredEditAddressOptions = computed(() => {
  const needle = editAddressFilter.value.trim().toLowerCase()
  if (!needle) return addressOptions.value

  return addressOptions.value.filter(
    (item) =>
      item.label.toLowerCase().includes(needle)
      || String(item.caption || '').toLowerCase().includes(needle),
  )
})

function filterEditAddresses(value, update) {
  update(() => {
    editAddressFilter.value = value || ''
  })
}

// Справочник перечитывается при каждом открытии окна: раньше кэш был вечным,
// и адрес, заведённый на вкладке «Адреса», не появлялся в списке до F5.
// Справочник небольшой (десятки записей), лишний запрос дешевле путаницы.
async function loadAddressOptions() {
  try {
    const items = (await fetchAddressDirectory()).items || []
    addressOptions.value = items
      .filter((item) => item.active && item.legal_address)
      .map((item) => ({
        label: item.legal_address,
        value: item.address_id,
        caption: item.simple_address || '',
      }))
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  }
}

async function openEdit(item) {
  editTarget.value = { ...item }
  editAddressId.value = item.address?.address_id ?? null
  editAddressFilter.value = ''
  editOpen.value = true
  await loadAddressOptions()
}

async function saveEdit() {
  await editRun(async () => {
    const target = editTarget.value

    try {
      const updated = await updateFingerprint(target.fingerprint_id, {
        display_name: target.display_name,
        description: target.description,
        source_folder: target.source_folder,
        active: target.active,
      })

      // Привязка к юридическому адресу из справочника (можно и снять).
      const current = target.address?.address_id ?? null

      if (editAddressId.value !== current) {
        await setFingerprintAddress(target.fingerprint_id, editAddressId.value ?? null)
      }

      editOpen.value = false
      Notify.create({ type: 'positive', message: 'Слепок сохранён' })

      await load()
    } catch (err) {
      Notify.create({ type: 'negative', message: err.message })
    }
  })
}

// Пока запрос идёт, тумблер заблокирован: повторный клик отправлял бы
// противоположное значение и пересчёт запускался бы дважды.
const togglingIds = ref(new Set())

function isToggling(item) {
  return togglingIds.value.has(item.fingerprint_id)
}

async function toggleActive(item, value) {
  if (isToggling(item)) return

  togglingIds.value = new Set([...togglingIds.value, item.fingerprint_id])

  try {
    await updateFingerprint(item.fingerprint_id, { active: value })
    await load()
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
    await load()
  } finally {
    const next = new Set(togglingIds.value)
    next.delete(item.fingerprint_id)
    togglingIds.value = next
  }
}

// Номер запроса версий: ответ по слепку A не должен попасть в открытый диалог
// слепка B (пользователь успевает переключиться, пока идёт запрос).
let versionsRequest = 0

async function openVersions(item) {
  const request = ++versionsRequest

  versionsTarget.value = item
  versions.value = []
  versionsOpen.value = true
  versionsLoading.value = true

  try {
    const data = await fetchFingerprintVersions(item.fingerprint_id)

    if (request !== versionsRequest) return

    versions.value = data.items
  } catch (err) {
    if (request === versionsRequest) {
      Notify.create({ type: 'negative', message: err.message })
    }
  } finally {
    if (request === versionsRequest) versionsLoading.value = false
  }
}

// The window shows the legal address (the alias is the fingerprint's name).
function addressLabel(item) {
  const address = item.address
  if (!address) return '—'
  return address.legal_address || address.simple_address || '—'
}

// Previews are written by the builder; a fingerprint built before that has none
// and the request fails, so it is remembered per fingerprint. The set is
// cleared on every reload, so a rebuild picks the new picture up.
const previewFailed = reactive(new Set())

function previewSrc(row) {
  if (!row) return ''

  const version =
    (row.current_version && row.current_version.created_at) || row.updated_at || ''

  return fingerprintPreviewUrl(row.fingerprint_id, version)
}

function markPreviewFailed(fingerprintId) {
  previewFailed.add(fingerprintId)
}

function day(value) {
  return value ? String(value).slice(0, 10) : '—'
}
</script>

<template>
  <div>
    <div class="row items-center q-mb-sm">
      <div class="text-subtitle1 col">
        Слепки ({{ items.length }})
      </div>
      <q-btn v-if="isAdmin" dense color="primary" icon="add" label="Создать слепок"
        @click="openBuild()">
        <q-tooltip>
          Выбрать папку с фотографиями и собрать (или пересобрать) слепок
        </q-tooltip>
      </q-btn>
      <q-btn v-if="isAdmin" dense flat icon="library_add" label="Пакет"
        @click="openBatch">
        <q-tooltip>
          Собрать слепки по всем папкам адреса за раз — задания разберут
          параллельные воркеры сборки
        </q-tooltip>
      </q-btn>
      <q-btn v-if="isAdmin" dense flat icon="sync" label="Синхронизировать с диском"
        :loading="syncing" @click="sync">
        <q-tooltip>
          Прочитать data/fingerprints/*/metadata.json и обновить реестр
        </q-tooltip>
      </q-btn>
      <q-btn dense flat icon="refresh" :loading="loading" @click="load">
        <q-tooltip>Обновить</q-tooltip>
      </q-btn>
    </div>

    <div v-if="error" class="q-mb-md">
      <q-banner class="bg-red-1 text-negative">{{ error }}</q-banner>
    </div>

    <!-- PCA-отбеливание эмбеддингов (коллапс, админ). -->
    <q-card v-if="isAdmin" flat bordered class="q-mb-md">
      <q-card-section class="row items-center q-gutter-sm q-py-sm">
        <div class="col text-caption">
          <span class="text-weight-medium">PCA-отбеливание</span>
          <span v-if="pca" class="text-grey-7 q-ml-sm">
            · v{{ pca.version }}
            · {{ pca.updated_at ? pca.updated_at.slice(0, 10) : 'не рассчитано' }}
            · <q-badge :color="pca.active ? 'positive' : 'grey'" outline>
                {{ pca.active ? 'включено' : 'выключено' }}
              </q-badge>
            · слепков в PCA: {{ pca.fingerprint_count }}
          </span>
        </div>
        <q-btn
          dense
          outline
          no-caps
          size="sm"
          :color="pca?.stale ? 'orange' : 'primary'"
          icon="calculate"
          :label="pca?.stale ? 'Слепки изменились — пересчитать PCA' : 'Пересчитать PCA'"
          :loading="pcaBusy"
          @click="computePca"
        />
        <q-toggle
          :model-value="pca?.active || false"
          :disable="!pca || !pca.version"
          size="sm"
          label="Включить"
          @update:model-value="togglePca"
        />
      </q-card-section>
    </q-card>

    <!-- Закладки — фильтр по общей таблице (задание, п. 5в). -->
    <q-tabs
      v-model="tab"
      dense
      align="left"
      class="text-primary q-mb-sm sticky-tabs"
      active-color="primary"
      indicator-color="primary"
    >
      <q-tab
        v-for="option in tabsWithCounts"
        :key="option.value"
        :name="option.value"
        :label="`${option.label} (${option.count})`"
      />
    </q-tabs>

    <div class="text-caption text-grey q-mb-xs">
      Колонки можно перетаскивать за заголовок и растягивать за правый край.
    </div>

    <div class="table-scroll">
    <q-table
      :rows="visibleItems"
      :loading="loading"
      row-key="fingerprint_id"
      flat
      bordered
      dense
      :pagination="{ rowsPerPage: 0 }"
      :columns="columns"
      no-data-label="Реестр пуст — нажмите «Синхронизировать с диском»"
    >
      <template #header="props">
        <q-tr :props="props">
          <q-th
            v-for="col in props.cols"
            :key="col.name"
            :props="props"
            :col-name="col.name"
            class="column-header"
            :class="{ 'column-dragging': draggedColumn === col.name }"
            draggable="true"
            @dragstart="startColumnDrag($event, col.name)"
            @dragover.prevent
            @drop.prevent="dropColumn($event, col.name)"
            @dragend="endColumnDrag"
          >
            {{ col.label }}
            <span
              class="column-resizer"
              draggable="false"
              aria-hidden="true"
              @mousedown.stop.prevent="startColumnResize($event, col.name)"
              @click.stop
            />
          </q-th>
        </q-tr>
      </template>
      <template #body-cell-preview="props">
        <q-td :props="props">
          <q-btn dense flat icon="photo_library" size="sm">
            <q-tooltip :delay="200" max-width="600px" class="bg-white text-dark shadow-4">
              <div class="text-caption q-mb-xs">Фото, из которых собран слепок</div>
              <AuthImage
                v-if="!previewFailed.has(props.row.fingerprint_id)"
                :url="previewSrc(props.row)"
                :ratio="16 / 3"
                style="width: 560px; border-radius: 4px"
                @error="markPreviewFailed(props.row.fingerprint_id)"
              />
              <div v-else class="text-caption text-grey-7">
                Превью нет: слепок собран до появления превью, пересоберите его
                из папки — картинка появится.
              </div>
            </q-tooltip>
          </q-btn>
        </q-td>
      </template>

      <template #body-cell-dino="props">
        <q-td :props="props">
          <q-badge
            :color="dinoVersionColor(props.row)"
            :label="dinoVersionLabel(props.row)"
          />
          <q-tooltip>
            algorithm_version: {{ props.row.algorithm_version || '—' }}
          </q-tooltip>
        </q-td>
      </template>

      <template #body-cell-comment="props">
        <q-td :props="props">
          <div v-if="props.row.description" class="comment-cell">
            {{ props.row.description }}
            <q-tooltip max-width="400px">{{ props.row.description }}</q-tooltip>
          </div>
          <span v-else class="text-grey">—</span>
        </q-td>
      </template>

      <template #body-cell-images="props">
        <q-td :props="props" class="text-right">
          <span :class="isSmallFingerprint(props.row) ? 'text-warning text-weight-medium' : ''">
            {{ props.row.images_count }}
          </span>
          <q-icon
            v-if="isSmallFingerprint(props.row)"
            name="warning"
            color="warning"
            size="15px"
            class="q-ml-xs"
          >
            <q-tooltip>
              Рекомендуется не меньше {{ recommendedImages(props.row) }} фото в слепке.
              Сейчас {{ props.row.images_count }}: такой слепок хуже различает соседние адреса.
            </q-tooltip>
          </q-icon>
        </q-td>
      </template>

      <template #body-cell-disk="props">
        <q-td :props="props">
          <q-icon
            :name="props.row.on_disk ? 'check_circle' : 'error'"
            :color="props.row.on_disk ? 'positive' : 'negative'"
            size="18px"
          >
            <q-tooltip>
              {{ props.row.on_disk ? 'Векторы найдены' : 'Векторов нет на диске' }}
            </q-tooltip>
          </q-icon>
        </q-td>
      </template>

      <template #body-cell-active="props">
        <q-td :props="props">
          <q-toggle
            :model-value="props.row.active"
            dense
            :disable="!isAdmin || isToggling(props.row)"
            :loading="isToggling(props.row)"
            @update:model-value="(value) => toggleActive(props.row, value)"
          />
        </q-td>
      </template>

      <template #body-cell-actions="props">
        <q-td :props="props">
          <q-btn dense flat icon="history" @click="openVersions(props.row)">
            <q-tooltip>Версии ({{ props.row.images_count }} фото в текущей)</q-tooltip>
          </q-btn>
          <q-btn dense flat icon="edit" :disable="!isAdmin" @click="openEdit(props.row)">
            <q-tooltip>Имя, описание, папка-источник</q-tooltip>
          </q-btn>
          <q-btn v-if="isAdmin" dense flat icon="refresh" @click="openBuild(props.row)">
            <q-tooltip>Пересобрать из папки</q-tooltip>
          </q-btn>
          <q-btn
            v-if="isAdmin"
            dense
            flat
            color="negative"
            icon="delete"
            @click="openDelete(props.row)"
          >
            <q-tooltip>Удалить слепок, версии и файлы</q-tooltip>
          </q-btn>
        </q-td>
      </template>
    </q-table>
    </div>

    <div class="text-caption text-grey q-mt-sm">
      Векторы слепков лежат в <code>data/fingerprints/&lt;id&gt;</code>; реестр
      только описывает их. Адрес сопоставляется во вкладке «Адреса».
    </div>

    <!-- delete: registry + versions + address link + vector files -->
    <q-dialog v-model="deleteOpen">
      <q-card style="min-width: 420px; max-width: 92vw">
        <q-card-section class="text-subtitle1">
          Удалить слепок {{ deleteTarget?.fingerprint_id }}?
        </q-card-section>
        <q-separator />
        <q-card-section class="q-gutter-sm">
          <q-banner class="bg-red-1 text-negative text-caption" rounded>
            Будут удалены запись реестра, все версии, привязка к адресу и файлы
            в <code>data/fingerprints/&lt;id&gt;</code>. Восстановить нельзя —
            слепок можно только собрать заново. Прошлые результаты DINO/HYBRID
            останутся в истории и будут ссылаться на удалённый id.
          </q-banner>
          <div v-if="deleteError" class="text-negative text-caption">
            {{ deleteError }}
          </div>
        </q-card-section>
        <q-card-actions align="right">
          <q-btn flat label="Отмена" v-close-popup :disable="deleteBusy" />
          <q-btn
            color="negative"
            label="Удалить"
            :loading="deleteBusy"
            @click="doDelete"
          />
        </q-card-actions>
      </q-card>
    </q-dialog>

    <!-- edit -->
    <q-dialog v-model="editOpen">
      <q-card style="min-width: 420px; max-width: 92vw">
        <q-card-section class="text-subtitle1">
          Слепок {{ editTarget?.fingerprint_id }}
        </q-card-section>
        <q-separator />
        <q-card-section class="q-gutter-sm">
          <q-input
            v-model="editTarget.display_name"
            dense
            outlined
            label="Имя слепка"
            hint="Пусто — слепок называется по алиасу своего адреса (или по своему ID, если адрес не назначен)"
          />
          <q-select
            v-model="editAddressId"
            :options="filteredEditAddressOptions"
            dense
            outlined
            clearable
            emit-value
            map-options
            option-label="label"
            option-value="value"
            label="Юридический адрес (из справочника)"
            hint="Начните вводить адрес — список отфильтруется. Список ведётся во вкладке «Адреса»; можно очистить, чтобы снять привязку"
            use-input
            input-debounce="0"
            @filter="filterEditAddresses"
          >
            <template #option="scope">
              <q-item v-bind="scope.itemProps">
                <q-item-section>
                  <q-item-label>{{ scope.opt.label }}</q-item-label>
                  <q-item-label v-if="scope.opt.caption" caption>
                    {{ scope.opt.caption }}
                  </q-item-label>
                </q-item-section>
              </q-item>
            </template>
          </q-select>

          <q-input
            v-model="editTarget.description"
            dense
            outlined
            type="textarea"
            autogrow
            label="Комментарий"
          />
          <q-input
            v-model="editTarget.source_folder"
            dense
            outlined
            label="Папка-источник эталонных фото"
            hint="например data/samples/78"
          />

          <div>
            <div class="text-caption text-grey-7 q-mb-xs">
              Фото, из которых собран слепок (сохранены вместе со слепком)
            </div>
            <AuthImage
              v-if="editTarget && !previewFailed.has(editTarget.fingerprint_id)"
              :url="previewSrc(editTarget)"
              :ratio="16 / 3"
              style="border-radius: 4px"
              @error="markPreviewFailed(editTarget.fingerprint_id)"
            />
            <div v-else class="text-caption text-grey-7">
              Превью нет: слепок собран до появления превью. Пересоберите его из
              папки — картинка появится.
            </div>
          </div>

          <div class="row items-center">
            <q-toggle v-model="editTarget.active" dense label="Активен" />
            <q-space />
            <span class="text-caption text-grey">
              Фото: {{ editTarget?.images_count }} · версия
              {{ editTarget?.algorithm_version }}
            </span>
          </div>
          <div class="text-caption text-grey">
            Рекомендуемый минимум — {{ RECOMMENDED_IMAGES }} фото. Меньше — только
            если адрес хорошо отличается от соседних; больше полезно прежде всего
            для адресов, которые уже путаются.
          </div>
        </q-card-section>
        <q-card-actions align="right">
          <q-btn flat label="Отмена" v-close-popup />
          <q-btn color="primary" label="Сохранить" :loading="editBusy" @click="saveEdit" />
        </q-card-actions>
      </q-card>
    </q-dialog>

    <!-- versions -->
    <q-dialog v-model="versionsOpen">
      <q-card style="min-width: 560px; max-width: 94vw; max-height: 88vh">
        <q-card-section class="text-subtitle1">
          Версии {{ versionsTarget?.fingerprint_id }}
        </q-card-section>
        <q-separator />
        <q-card-section style="max-height: 65vh; overflow: auto">
          <div v-if="versionsLoading">
            <q-spinner-dots color="primary" size="28px" />
          </div>

          <q-list v-else separator>
            <q-item v-for="version in versions" :key="version.version_id">
              <q-item-section>
                <q-item-label>
                  {{ version.images_count }} фото · версия
                  {{ version.algorithm_version || '—' }}
                  <q-badge v-if="version.is_current" color="positive" class="q-ml-xs">
                    текущая
                  </q-badge>
                </q-item-label>
                <q-item-label caption>
                  Создана: {{ day(version.created_at) }}
                  <template v-if="version.source_folder">
                    · источник: {{ version.source_folder }}
                  </template>
                </q-item-label>
              </q-item-section>
              <q-item-section side>
                <q-expansion-item
                  dense
                  :label="`имена файлов (${version.image_names.length})`"
                  style="max-width: 220px"
                >
                  <div class="text-caption" style="max-height: 200px; overflow: auto">
                    <div v-for="name in version.image_names" :key="name">
                      {{ name }}
                    </div>
                  </div>
                </q-expansion-item>
              </q-item-section>
            </q-item>
            <q-item v-if="!versions.length">
              <q-item-section class="text-caption text-grey">
                Версий нет
              </q-item-section>
            </q-item>
          </q-list>
        </q-card-section>
        <q-card-actions align="right">
          <q-btn flat label="Закрыть" v-close-popup />
        </q-card-actions>
      </q-card>
    </q-dialog>

    <!-- build / rebuild -->
    <q-dialog v-model="buildOpen">
      <q-card style="min-width: 560px; max-width: 94vw">
        <q-card-section class="text-subtitle1">Создать / пересобрать слепок</q-card-section>
        <q-separator />
        <q-card-section class="q-gutter-sm">
          <!-- ID, юридический адрес и формат — одной строкой (задание, п. 5а). -->
          <div class="row items-center q-gutter-sm">
            <q-input
              v-model="buildForm.fingerprint_id"
              dense
              outlined
              label="ID слепка"
              style="width: 190px"
            />
            <q-select
              v-model="buildForm.address_id"
              :options="buildAddressOptions"
              dense
              outlined
              emit-value
              map-options
              option-label="label"
              option-value="value"
              label="Юридический адрес"
              class="col"
              use-input
              input-debounce="0"
              @filter="filterAddresses"
            >
              <template #option="scope">
                <q-item v-bind="scope.itemProps">
                  <q-item-section>
                    <q-item-label>{{ scope.opt.label }}</q-item-label>
                    <q-item-label v-if="scope.opt.caption" caption>
                      Формат: {{ scope.opt.caption }}
                    </q-item-label>
                  </q-item-section>
                </q-item>
              </template>
            </q-select>
            <q-input
              :model-value="buildFormat || '—'"
              dense
              outlined
              readonly
              label="Формат"
              style="width: 150px"
            />
          </div>
          <div class="text-caption text-grey-7">
            ID подставляется транслитом имени папки; адреса — из открытой
            закладки («Экраны» — свой список, остальные — из загруженного XLS).
          </div>

          <!-- Откуда брать фотографии: папка на сервере или папка на этом
               компьютере (удалённая загрузка, задание п. 5а/5б). -->
          <q-btn-toggle
            v-model="buildSource"
            dense
            outline
            no-caps
            class="q-mt-xs"
            :options="[
              { label: 'Папка на сервере', value: 'server' },
              { label: 'Папка на моём компьютере', value: 'local' },
            ]"
          />

          <div v-if="buildSource === 'server'" class="row items-center q-gutter-sm">
            <q-input
              v-model="buildForm.folder"
              dense
              outlined
              class="col"
              label="Папка с фотографиями"
            />
            <q-btn dense color="secondary" icon="folder_open" label="Выбрать папку"
              @click="openBrowser" />
          </div>

          <div v-else class="row items-center q-gutter-sm">
            <input
              ref="localInput"
              type="file"
              webkitdirectory
              multiple
              accept="image/*"
              class="hidden-input"
              @change="onLocalFiles"
            />
            <q-btn
              dense
              color="secondary"
              icon="folder_open"
              label="Выбрать папку"
              @click="pickLocalFolder"
            />
            <div v-if="localFiles.length" class="text-caption">
              {{ localSummary.files }} файлов, {{ localSummary.megabytes }} МБ
            </div>
            <div v-else-if="localError" class="text-caption text-negative">
              {{ localError }}
            </div>
          </div>

          <!-- Подсказка вне строки: внутри она поднимала кнопку над полем. -->
          <div class="text-caption text-grey-7 q-mt-xs q-mb-sm">
            <template v-if="buildSource === 'server'">
              Папки по умолчанию нет — берутся файлы из выбранной; исходники
              только читаются
            </template>
            <template v-else>
              Фотографии отправятся на сервер во временную папку и будут удалены
              после сборки. Не больше 150 файлов и 1 ГБ на один слепок.
            </template>
          </div>

          <div class="row items-center q-gutter-sm">
            <q-select
              v-model="buildForm.max_photos"
              :options="PHOTO_CHOICES"
              dense
              outlined
              emit-value
              map-options
              option-label="label"
              option-value="value"
              label="Сколько фото взять"
              style="min-width: 230px"
            />
            <q-select
              v-model="buildForm.version"
              :options="[
                { label: '3.3 — базовый', value: '3.3' },
                { label: '3.5 — контекст сцены', value: '3.5' },
              ]"
              dense
              outlined
              emit-value
              map-options
              option-label="label"
              option-value="value"
              label="Версия профиля"
              style="min-width: 210px"
            >
              <q-tooltip>
                3.5 сохраняет те же 768-мерные DINO-эмбеддинги и добавляет
                whole-scene контекст: green_top, sky_top, gray_building.
              </q-tooltip>
            </q-select>
            <span class="text-caption text-grey-7">
              Существующий слепок не перезаписывается: он уходит в архив,
              новый получает следующий ID.
            </span>
          </div>

          <div class="text-caption text-grey">
            Рекомендуемый минимум — {{ RECOMMENDED_IMAGES }} фото: на корпусе
            2026-11 доля ошибок заметно падает до ~50–60 эталонов, дальше почти
            не меняется. 20–30 фото оставлены для совместимости, но это ниже
            рекомендуемого. По умолчанию берутся все фото из папки.
          </div>

          <!-- Ход отправки папки: файлы идут по одному, чтобы прогресс был
               настоящим, а не «загружается». -->
          <div v-if="uploadProgress" class="q-mt-sm">
            <div class="text-caption">
              Отправка: {{ uploadProgress.done }} из {{ uploadProgress.total }}
              <span v-if="uploadProgress.file" class="text-grey-7">
                · {{ uploadProgress.file }}
              </span>
            </div>
            <q-linear-progress
              :value="uploadProgress.total ? uploadProgress.done / uploadProgress.total : 0"
              class="q-mt-xs"
            />
            <q-btn
              dense
              flat
              color="negative"
              label="Отменить отправку"
              class="q-mt-xs"
              @click="cancelLocalUpload"
            />
          </div>

          <div v-if="buildJob" class="q-mt-md">
            <div class="row items-center q-gutter-sm">
              <div class="text-caption col">
                Задание №{{ buildJob.id }}: {{ buildJob.status }}
                <template v-if="buildJob.progress">
                  · {{ buildJob.progress.stage }}
                  {{ buildJob.progress.done }}/{{ buildJob.progress.total }}
                </template>
              </div>
              <div class="text-caption text-grey">
                {{ buildJob.progress?.percent ?? 0 }} %
              </div>
            </div>

            <q-linear-progress
              :value="(buildJob.progress?.percent ?? 0) / 100"
              :color="buildJob.error ? 'negative' : 'primary'"
              track-color="grey-3"
              size="18px"
              rounded
              class="q-mt-xs"
            />

            <q-banner
              v-if="buildJob.error"
              class="bg-red-1 text-negative q-mt-sm"
            >
              {{ buildJob.error }}
            </q-banner>

            <div
              v-else-if="buildJob.status === 'DONE' && buildJob.result"
              class="q-mt-xs"
            >
              <div class="text-caption text-grey">
                Собрано из {{ buildJob.result.images }} фото
              </div>

              <q-banner
                v-if="buildJob.result.replaced_existing"
                dense
                rounded
                class="bg-blue-1 text-primary q-mt-sm"
              >
                Слепок заменён. Распознавание автоматически не пересчитывается:
                запустите сортировку вручную, когда будете готовы.
              </q-banner>

              <q-banner
                v-if="buildJob.result.skipped_images?.length"
                dense
                rounded
                class="bg-orange-1 text-dark q-mt-sm"
              >
                <div class="text-weight-medium">
                  Пропущено битых файлов:
                  {{ buildJob.result.skipped_images.length }}
                </div>
                <div class="text-caption">
                  Эти файлы не включены в слепок:
                </div>
                <ul class="skipped-files">
                  <li
                    v-for="item in buildJob.result.skipped_images"
                    :key="item.name"
                  >
                    {{ item.name }} — {{ item.error }}
                  </li>
                </ul>
              </q-banner>
            </div>
          </div>
        </q-card-section>
        <q-card-actions align="right">
          <template v-if="runningBuild">
            <q-btn
              v-if="buildJob.status === 'PAUSED'"
              flat
              icon="play_arrow"
              label="Продолжить"
              @click="resumeBuild"
            />
            <q-btn
              v-else
              flat
              icon="pause"
              label="Пауза"
              @click="pauseBuild"
            />
            <q-btn flat color="negative" icon="stop" label="Отменить" @click="cancelBuild" />
          </template>
          <q-btn flat label="Закрыть" v-close-popup />
          <q-btn
            color="primary"
            label="Собрать"
            :loading="buildBusy"
            :disable="
              runningBuild
              || !buildForm.fingerprint_id.trim()
              || (buildSource === 'server' && !buildForm.folder.trim())
            "
            @click="startBuild"
          />
        </q-card-actions>
      </q-card>
    </q-dialog>

    <!-- folder browser (server side) -->
    <q-dialog v-model="browseOpen">
      <q-card style="min-width: 620px; max-width: 94vw; max-height: 88vh">
        <q-card-section class="row items-center">
          <div class="text-subtitle1 col">
            Выбор папки на сервере
          </div>
          <q-btn v-if="nativePicker.available" dense flat icon="desktop_windows" label="Системный диалог"
            :loading="browseBusy" @click="pickNative">
            <q-tooltip>
              Открыть окно выбора папки на машине сервера
              (нужен включённый SCENE_NATIVE_PICKER)
            </q-tooltip>
          </q-btn>
        </q-card-section>
        <q-separator />
        <q-card-section style="max-height: 60vh; overflow: auto">
          <div
            v-if="!nativePicker.available"
            class="text-caption text-grey-7 q-mb-sm"
          >
            Системный диалог недоступен — выберите папку встроенным браузером.
          </div>
          <div v-if="browseError" class="text-negative text-caption q-mb-sm">
            {{ browseError }}
          </div>

          <div class="row items-center q-gutter-sm q-mb-sm">
            <q-btn dense flat icon="arrow_upward" :disable="!browsed.parent"
              @click="loadBrowse(browsed.parent)">
              <q-tooltip>Наверх</q-tooltip>
            </q-btn>
            <span class="text-caption ellipsis">{{ browsed.path || 'разрешённые корни' }}</span>
            <q-badge color="grey-7">фото здесь: {{ browsed.photos }}</q-badge>
            <q-space />
            <q-btn v-if="browsed.path" dense color="primary" label="Взять эту папку"
              @click="chooseFolder(browsed.path)" />
          </div>

          <q-list dense separator>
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
                <div class="ellipsis">{{ dir.name }}</div>
              </q-item-section>
              <q-item-section side>
                <span class="text-caption text-grey">{{ dir.photos }} фото</span>
                <q-btn dense flat icon="check" @click.stop="chooseFolder(dir.path)">
                  <q-tooltip>Взять эту папку</q-tooltip>
                </q-btn>
              </q-item-section>
            </q-item>
            <q-item v-if="!browsed.dirs.length">
              <q-item-section class="text-caption text-grey">
                Подпапок нет
              </q-item-section>
            </q-item>
          </q-list>
        </q-card-section>
        <q-card-actions align="right">
          <q-btn flat label="Отмена" v-close-popup />
        </q-card-actions>
      </q-card>
    </q-dialog>
  

    <!-- пакетная сборка: папки -> задания, их разбирают воркеры -->
    <q-dialog v-model="batchOpen">
      <q-card style="min-width: 620px; max-width: 94vw; max-height: 90vh">
        <q-card-section class="row items-center">
          <div class="text-subtitle1 col">Пакетная сборка слепков</div>
          <q-btn dense color="secondary" icon="folder_open" label="Выбрать папку"
            @click="openBrowser('batch')" />
          <q-btn v-if="nativePicker.available" dense flat icon="desktop_windows" label="Системный диалог"
            :loading="batchBusy" @click="pickBatchParent" />
        </q-card-section>
        <q-separator />
        <div
          v-if="!nativePicker.available"
          class="text-caption text-grey-7 q-px-md q-pt-sm"
        >
          Системный диалог недоступен: у службы API нет графической сессии.
          Укажите папку в поле ниже и нажмите «Показать подпапки».
        </div>

        <q-card-section style="max-height: 60vh; overflow: auto">
          <div class="row items-center q-gutter-sm">
            <q-input
              v-model="batchParent"
              dense
              outlined
              class="col"
              label="Папка с подпапками адресов"
              @keyup.enter="loadBatchDirs(batchParent)"
            />
            <q-btn dense label="Показать подпапки" :loading="batchBusy"
              @click="loadBatchDirs(batchParent)" />
            <q-btn
              v-if="batchParentPath"
              dense
              flat
              icon="arrow_upward"
              label="Вверх"
              @click="loadBatchDirs(batchParentPath)"
            />
          </div>
          <!-- Подсказка вне строки: внутри она поднимала кнопки над полем. -->
          <div class="text-caption text-grey-7 q-mt-xs">
            например data/samples — вложенные папки станут слепками
          </div>

          <div class="row items-center q-gutter-sm q-mt-sm">
            <q-select
              v-model="batchMaxPhotos"
              :options="PHOTO_CHOICES"
              dense
              outlined
              emit-value
              map-options
              option-label="label"
              option-value="value"
              label="Фото на слепок"
              style="min-width: 220px"
            />
            <q-select
              v-model="batchVersion"
              :options="[
                { label: '3.3 — базовый', value: '3.3' },
                { label: '3.5 — контекст сцены', value: '3.5' },
              ]"
              dense
              outlined
              emit-value
              map-options
              option-label="label"
              option-value="value"
              label="Версия"
              style="min-width: 170px"
            />
            <q-badge color="grey-7">
              отмечено: {{ batchSelected.length }} из {{ batchDirs.length }}
            </q-badge>
            <q-space />
            <q-btn dense flat label="Отметить все с фото" @click="selectDirsWithPhotos" />
            <q-btn dense flat label="Снять" @click="batchSelected = []" />
          </div>

          <q-list dense separator class="q-mt-sm">
            <q-item
              v-for="dir in batchDirs"
              :key="dir.path"
              clickable
              @click="toggleBatchDir(dir.path)"
            >
              <q-item-section side>
                <q-checkbox
                  :model-value="batchSelected.includes(dir.path)"
                  dense
                  @click.stop
                  @update:model-value="toggleBatchDir(dir.path)"
                />
              </q-item-section>
              <q-item-section>
                <q-item-label class="row items-center q-gutter-sm">
                  <span>{{ dir.name }}</span>
                  <q-input
                    :model-value="batchIdFor(dir.path)"
                    dense
                    outlined
                    label="ID слепка"
                    class="batch-id-input"
                    @click.stop
                    @update:model-value="(value) => setBatchId(dir.path, value)"
                  />
                </q-item-label>
                <q-item-label caption>{{ dir.path }}</q-item-label>
              </q-item-section>
              <q-item-section side>
                <div class="row items-center q-gutter-xs">
                  <q-badge :color="dir.photos ? 'primary' : 'grey-5'">
                    {{ dir.photos }} фото
                  </q-badge>
                  <q-btn
                    dense
                    flat
                    icon="subdirectory_arrow_right"
                    @click.stop="loadBatchDirs(dir.path)"
                  >
                    <q-tooltip>Войти в папку</q-tooltip>
                  </q-btn>
                </div>
              </q-item-section>
            </q-item>
            <q-item v-if="!batchDirs.length">
              <q-item-section class="text-caption text-grey">
                Пусто. Укажите папку с подпапками адресов (например data/samples)
                и нажмите «Показать подпапки», либо откройте системный диалог.
              </q-item-section>
            </q-item>
          </q-list>

          <div v-if="batchState" class="q-mt-md">
            <div class="row items-center q-gutter-sm">
              <div class="text-caption col">
                Итог: {{ batchState.counts.DONE || 0 }}/{{ batchState.total }} готово
                <template v-if="batchState.counts.FAILED">
                  · ошибок {{ batchState.counts.FAILED }}
                </template>
                <template v-if="batchState.counts.PAUSED">
                  · на паузе {{ batchState.counts.PAUSED }}
                </template>
              </div>
              <div class="text-caption text-grey">{{ batchState.percent }} %</div>
            </div>
            <q-linear-progress
              :value="batchState.percent / 100"
              color="primary"
              track-color="grey-3"
              size="18px"
              rounded
              class="q-mt-xs"
            />
            <q-list dense class="q-mt-sm">
              <q-item v-for="job in batchState.jobs" :key="job.job_id">
                <q-item-section>
                  <q-item-label>{{ job.fingerprint_id }}</q-item-label>
                </q-item-section>
                <q-item-section side>
                  <q-badge
                    :color="job.status === 'DONE' ? 'positive' : (job.status === 'FAILED' ? 'negative' : 'grey-7')"
                  >
                    {{ job.status }}
                    <template v-if="job.progress">· {{ job.progress.percent }} %</template>
                  </q-badge>
                </q-item-section>
              </q-item>
            </q-list>
          </div>
        </q-card-section>

        <q-card-actions align="right">
          <q-btn v-if="batchState" flat color="negative" icon="stop" label="Отменить все"
            @click="cancelBatch" />
          <q-btn flat label="Закрыть" v-close-popup />
          <q-btn
            color="primary"
            label="Запустить пакет"
            :loading="batchBusy"
            :disable="!batchSelected.length"
            @click="startBatch"
          />
        </q-card-actions>
      </q-card>
    </q-dialog>
  </div>
</template>

<style scoped>
/* Скрытый выбор папки: системный диалог открывает кнопка «Выбрать папку». */
.hidden-input {
  display: none;
}

.skipped-files {
  margin: 4px 0 0 18px;
  padding: 0;
  max-height: 160px;
  overflow-y: auto;
  font-size: 12px;
}

/* ID слепка в строке папки: не растягивает список и не перехватывает клик. */
.batch-id-input {
  max-width: 240px;
  min-width: 180px;
}

/* Закладки слепков остаются на месте; прокручивается только таблица. */
.sticky-tabs {
  position: sticky;
  top: 0;
  z-index: 30;
  background: #ffffff;
}

:global(body.body--dark) .sticky-tabs {
  background: #121212;
}

.sticky-tabs :deep(.q-tab) {
  color: rgba(25, 118, 210, 0.55);
  border: 1px solid transparent;
  border-radius: 6px;
  margin-right: 2px;
}

.sticky-tabs :deep(.q-tab--active) {
  color: var(--q-primary);
  border-color: currentColor;
  background: rgba(25, 118, 210, 0.07);
}

.table-scroll {
  max-height: 65vh;
  overflow: auto;
}

/* У Quasar .q-table__middle сам создаёт scroll-контейнер; при внешней
   прокрутке он должен быть прозрачным, иначе sticky-заголовок не работает. */
.table-scroll :deep(.q-table__middle) {
  overflow: visible;
}

.table-scroll :deep(thead tr:first-child th) {
  position: sticky;
  top: 0;
  z-index: 2;
  background: #ffffff;
}

:global(body.body--dark) .table-scroll :deep(thead tr:first-child th) {
  background: #1d1d1f;
}

/* Перетаскивание колонок и изменение ширины. */
.column-header {
  cursor: grab;
  user-select: none;
}

.column-header:active {
  cursor: grabbing;
}

.column-dragging {
  opacity: 0.55;
}

.column-resizer {
  position: absolute;
  top: 0;
  right: -3px;
  width: 6px;
  height: 100%;
  z-index: 3;
  cursor: col-resize;
}

.column-resizer:hover {
  background: var(--q-primary);
  opacity: 0.3;
}

/* Комментарий в строке: полный текст — в подсказке. */
.comment-cell {
  max-width: 260px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
