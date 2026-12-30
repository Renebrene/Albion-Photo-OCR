<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import { Notify, copyToClipboard } from 'quasar'
import { useRoute, useRouter } from 'vue-router'

import {
  authImageUrl,
  cancelJob,
  enqueueQwen,
  fetchJob,
  describeMediaSearch,
  downloadArchive,
  downloadAuthenticated,
  fetchMediaSearchJob,
  fetchPhotoDetails,
  fetchPhotos,
  searchVisualByPhoto,
  fetchAllSimilarPhotoIds,
  createCollection,
  addCollectionMembers,
  fetchSearchSuggestions,
  fetchSearchMatches,
  fetchRunActivity,
  fetchSortStatus,
  savePhotoQwenText,
  fetchAddressDirectory,
  clearPhotoAddressOverride,
  setPhotoAddressOverride,
  fetchQwenHistory,
  fetchQwenSettings,
  fetchOriginalStatus,
  originalUrl,
  previewUrl,
  searchByMedia,
  searchByQuery,
  enqueueAssistantReport,
  enqueueAssistantReportMedia,
  fetchAssistantReport,
} from '../api/client'
import AuthImage from '../components/AuthImage.vue'
import PhotoFieldsForm from '../components/PhotoFieldsForm.vue'
import CloudLinkButton from '../components/CloudLinkButton.vue'
import ClientNormalization from '../components/ClientNormalization.vue'
import CollectionsPanel from '../components/CollectionsPanel.vue'
import ResizeHandle from '../components/ResizeHandle.vue'
import DisplaySettings from '../components/DisplaySettings.vue'
import {
  AUTO_TILE_MIN_WIDTH,
  LIST_FIELDS,
  downloadFileName,
  fieldText,
  useDisplayStore,
} from '../stores/display'
import { usePhotosStore } from '../stores/photos'
import { useAsyncAction } from '../composables/useAsyncAction'
import {
  forbiddenFieldHits,
  loadForbiddenWords,
} from '../composables/forbiddenWords'
import { confirmDialog } from '../composables/confirmDialog'
import { usePipelineStore } from '../stores/pipeline'
import { useSessionStore } from '../stores/session'
import { addressEntryForPhoto as findAddressEntry } from '../utils/addressForPhoto'
import { PERIODS, periodRange } from '../utils/periodRange'

const store = usePhotosStore()
const display = useDisplayStore()
const session = useSessionStore()
const pipeline = usePipelineStore()

// Фильтры хранятся и в адресе страницы: обновление (F5) и чужая ссылка
// сохраняют выбранное. Страница может рендериться и без роутера (изолированные
// тесты) — тогда фильтры просто не попадают в адрес.
let route = null
let router = null

try {
  route = useRoute()
  router = useRouter()
} catch {
  route = null
  router = null
}

const FILTER_QUERY_KEYS = [
  'q', 'address', 'client', 'brand', 'tag', 'category',
  'period', 'from', 'to', 'dates', 'sort', 'order', 'mode',
]

/** Есть ли в адресе хоть один фильтр: от этого зависит, восстанавливать ли. */
function queryHasFilters(query) {
  return Boolean(query) && FILTER_QUERY_KEYS.some((key) => query[key] !== undefined)
}

function manyValues(value) {
  return [].concat(value ?? []).map((item) => String(item)).filter(Boolean)
}

/**
 * Фильтры из адреса страницы.
 *
 * Возвращает только те значения, которые восстановимы: неизвестный период или
 * режим игнорируется, а не превращается в «ничего не найдено».
 */
function readFiltersFromQuery(query) {
  const periodValue = String(query.period || '')
  const dateModeValue = String(query.dates || '')
  const combineValue = String(query.mode || '')
  const sortValue = String(query.sort || '')
  const orderValue = String(query.order || '')

  return {
    q: String(query.q || ''),
    addresses: manyValues(query.address),
    clients: manyValues(query.client),
    brand: query.brand ? String(query.brand) : null,
    tag: query.tag ? String(query.tag) : null,
    category: query.category ? String(query.category) : null,
    period: PERIODS.some((item) => item.value === periodValue) ? periodValue : null,
    from: query.from ? String(query.from) : null,
    to: query.to ? String(query.to) : null,
    dateMode: ['capture', 'upload'].includes(dateModeValue) ? dateModeValue : null,
    combine: ['union', 'address', 'client'].includes(combineValue)
      ? combineValue
      : null,
    // Ключ сортировки проверяем по списку полей: неизвестный сервер отклонит
    // (422), и страница открылась бы пустой.
    sort: sortOptions.value.some((item) => item.value === sortValue) ? sortValue : null,
    order: ['asc', 'desc'].includes(orderValue) ? orderValue : null,
  }
}

/** Записать текущие фильтры в адрес (без записи в историю браузера). */
function writeFiltersToQuery() {
  if (!router) return

  const query = {}

  if (q.value) query.q = q.value
  if (store.selectedAddresses.length) query.address = [...store.selectedAddresses]
  if (store.selectedClients.length) query.client = [...store.selectedClients]
  if (selectedBrand.value) query.brand = selectedBrand.value
  if (selectedTag.value) query.tag = selectedTag.value
  if (selectedCategory.value) query.category = selectedCategory.value
  if (period.value && period.value !== 'week') query.period = period.value
  if (customFrom.value) query.from = customFrom.value
  if (customTo.value) query.to = customTo.value
  if (dateMode.value && dateMode.value !== 'capture') query.dates = dateMode.value
  if (store.sortKey !== 'date') query.sort = store.sortKey
  if (store.sortDirection !== 'desc') query.order = store.sortDirection
  if (combineMode.value !== 'union') query.mode = combineMode.value

  const current = route?.query || {}

  if (JSON.stringify(current) === JSON.stringify(query)) return

  router.replace({ query }).catch(() => {
    // Навигация в никуда (например, дубль) — не повод ломать фильтры.
  })
}

// Гость (read-only) не работает с подборками и «Избранным»: это писательские
// функции (scopes searches:write / collections:write). В открытом локальном
// режиме ограничивать нечего.
const canUseCollective = computed(() => {
  if (!session.authEnabled) return true
  return ['Администратор', 'Менеджер'].includes(session.user?.role)
})

// Полномасштабный просмотрщик (строки «рядом:», score в «Похожих», история
// описаний и photo_id) — только для администратора; менеджер и гость видят
// упрощённую карточку (владелец, 18.11.2026).
const isAdmin = computed(() => {
  if (!session.authEnabled) return true
  return session.user?.role === 'Администратор'
})

const canSeeScores = isAdmin

// Менеджеру в карточке «Похожих» оставляем только юридический адрес и дату
// съёмки: бренд/клиент и дата загрузки — лишняя текстовая информация
// (владелец, 28.12.2026).
const similarManagerTextOnly = computed(
  () => session.authEnabled && session.user?.role === 'Менеджер',
)

// Режим «Избранные фото»: панели адресов и клиентов скрываются и недоступны,
// пока режим не снят (повторный пункт меню, «Обновить», перезагрузка).
const favoritesActive = computed(() => Boolean(store.favoritesCollectionId))

// Поиск по загруженному фото/видео требует searches:write — у Гостя его нет.
const canSearchMedia = canUseCollective

// Действия, которые нельзя запускать дважды: выгрузка, сохранение подборки.
const { busy: downloadBusy, run: downloadRun } = useAsyncAction()
const { busy: bucketBusy, run: bucketRun } = useAsyncAction()

const { items, error, loading, addresses, clients } =
  storeToRefs(store)

const q = ref('')
// Источник даты живёт в настройках отображения (шестерёнка), а не в панели
// фильтров: сюда его выносить не нужно, но запросы по-прежнему читают его.
const dateMode = computed({
  get: () => display.dateFilterMode,
  set: (value) => {
    display.dateFilterMode = value === 'upload' ? 'upload' : 'capture'
  },
})

// Пока страница восстанавливает фильтры из адреса, watcher молчит: иначе
// восстановление сбивало бы себя лишним запросом.
let filtersHydrated = false

// Источник даты меняют в «Отображении» (шестерёнка), а на выдачу он влияет:
// без этого переключатель выглядел сломанным — грид не перезапрашивался вовсе
// (второй аудит, п. 4). Значение при этом попадает в адрес, как остальные
// фильтры, поэтому F5 его сохраняет.
watch(dateMode, (value, previous) => {
  if (!filtersHydrated || value === previous) return

  writeFiltersToQuery()
  apply()
})
// Точные фильтры, выбранные из подсказок поиска.
const selectedBrand = ref(null)
const selectedTag = ref(null)
const selectedCategory = ref(null)

// ---- smart search by an uploaded photo (item 2; photos only for now) ----
const mediaInput = ref(null)
const mediaFile = ref(null) // the chosen File, kept in memory until ПОИСК
const mediaJobId = ref(null)
const mediaHashMatches = ref([])
const hashMatchesOpen = ref(false)
// Визуальный поиск (CLIP по кропам щитов): совпадения в умном поиске и
// диалог «Похожие» от карточки фото (docs/clip_search.txt).
const mediaVisualMatches = ref([])
const mediaVisualError = ref('')
const visualMatchesOpen = ref(false)
const similarOpen = ref(false)
const similarLoading = ref(false)
const similarItems = ref([])
const similarPhotoId = ref('')
// Номер текущего запроса выдачи «Похожих». При смене периода/режима
// ранжирования или фото старый ответ (или догрузка старой страницы) не
// должен перетирать уже выбранный период: иначе ранжирование смешивается
// между диапазонами.
let similarRequestSeq = 0
// Ленивая подгрузка: сначала страница, остальное — по скроллу в сетке.
const SIMILAR_PAGE = 60
const similarHasMore = ref(true)
// Полное число найденных за период (серверный total): в заголовке —
// «найдено», рядом с числом уже загруженных («показано»).
const similarTotal = ref(null)
const similarSelectAllBusy = ref(false)
const similarLoadingMore = ref(false)
// Диапазон дат съёмки для «Похожих»: цикл переключателем в шапке диалога
// (владелец, 18.11.2026). days=0 — всё время.
const SIMILAR_RANGES = [
  { label: 'Неделя', days: 7 },
  { label: 'Месяц', days: 30 },
  { label: '3 месяца', days: 90 },
  { label: 'Полгода', days: 182 },
  { label: 'Год', days: 365 },
  { label: 'Всё время', days: 0 },
]
const similarRangeIndex = ref(SIMILAR_RANGES.length - 1)
const similarRange = computed(() => SIMILAR_RANGES[similarRangeIndex.value])
// Отмеченные фото: photo_id -> true. С ними уходят в «Избранное» грида.
const similarChecked = ref({})
// Лупа: фото, чьё превью увеличено, пока зажата мышь над снимком карточки.
const similarZoom = ref(null)
// «Избранное» из диалога: отмеченные фото уходят в именованное избранное
// панели фильтров грида (фото-подборка); название вводится тут же в карточке.
const similarFavNaming = ref(false)
const similarFavName = ref('')
const similarFavoritesBusy = ref(false)
const mediaStage = ref('')
const mediaBusy = ref(false)
const qwenElapsedSeconds = ref(0)
const manualQwenRunning = ref(false)
let qwenTimer = null

// ИИ-отчёт по фразе («Собери фотоотчет …»): dry-run, статус живёт в строке
// поиска, стоп отменяет задачу воркера.
const REPORT_MEDIA_PHRASE = 'собери фотоотчет за'
const REPORT_TRIGGER_PHRASE = 'Собери фотоотчет'
const REPORT_PREFIX = 'Собери фотоотчет по '
// Фраза в строке поиска нередактируемая: поле принимает только уточнение
// после неё (клиент/бренд/тег), сама фраза показана фиксированным префиксом.
const reportLocked = ref(false)
const assistantActive = ref(false)
const assistantStatus = ref('')
const assistantCaption = ref('')
let assistantJobId = null
let assistantRun = 0
let assistantSavedQuery = ''

// Номера запусков ИИ-поиска. Закрытие/очистка/сброс увеличивают номер, и
// поздний ответ старого запуска уже не трогает грид и состояние кнопок.
let mediaRun = 0
let manualRun = 0

const mediaName = computed(() => (mediaFile.value ? mediaFile.value.name : ''))

// Отчёт по фразе: поле показывает только хвост после фиксированного префикса.
const reportMode = computed(() => reportLocked.value && !mediaFile.value)
const reportSuffix = computed(() => {
  const text = String(q.value || '')

  return reportMode.value && text.startsWith(REPORT_PREFIX)
    ? text.slice(REPORT_PREFIX.length)
    : text
})

/** Текст, по которому строятся подсказки (без служебного префикса). */
function suggestionTerm() {
  return (reportMode.value ? reportSuffix.value : String(q.value || '')).trim()
}

function startQwenElapsed() {
  if (qwenTimer !== null) return
  qwenElapsedSeconds.value = 0
  qwenTimer = window.setInterval(() => {
    qwenElapsedSeconds.value += 1
  }, 1000)
}

function stopQwenElapsed() {
  if (qwenTimer !== null) window.clearInterval(qwenTimer)
  qwenTimer = null
  manualQwenRunning.value = false
}

const mediaStageText = computed(() => {
  if (mediaStage.value === 'qwen') {
    return `Распознаётся… ${qwenElapsedSeconds.value} с`
  }
  return ({
    queued: 'в очереди…',
    search: 'поиск по базе…',
  })[mediaStage.value] || 'обработка…'
})

const manualQwenText = computed(() => {
  if (manualStage.value !== 'describing') return ''
  if (manualQwenRunning.value) return `Распознаётся… ${qwenElapsedSeconds.value} с`
  if (qwenElapsedSeconds.value > 0) return `Описание готово за ${qwenElapsedSeconds.value} с`
  return 'В очереди на описание…'
})
// По умолчанию — дата съёмки за последнюю неделю (решение владельца):
// свежие съёмки видны сразу, а переключатель «Дата загрузки / съёмки»
// по-прежнему меняет выдачу.
const period = ref('week')
const customFrom = ref(null)
const customTo = ref(null)

// ○/△/□ заменены чекбоксами в заголовках панелей (владелец, 20.11.2026):
// «Адреса» ↔ △, «Клиент/бренд» ↔ □, оба отмечены ↔ ○ объединение.
// Снять оба нельзя: снятый чекбокс включает второй (владелец, 20.11.2026).
const combineMode = computed(() => display.addressClientMode)

const addressPriorityEnabled = computed({
  get: () => combineMode.value === 'union' || combineMode.value === 'address',
  set: (value) => {
    if (value) {
      // Включили «Адреса»: вместе с «Клиентами» — объединение, иначе △.
      display.addressClientMode =
        combineMode.value === 'union' || combineMode.value === 'client'
          ? 'union'
          : 'address'
      return
    }

    // Сняли «Адреса» — «Клиенты» должны остаться включёнными (□).
    display.addressClientMode = 'client'
  },
})

const clientPriorityEnabled = computed({
  get: () => combineMode.value === 'union' || combineMode.value === 'client',
  set: (value) => {
    if (value) {
      // Включили «Клиенты»: вместе с «Адресами» — объединение, иначе □.
      display.addressClientMode =
        combineMode.value === 'union' || combineMode.value === 'address'
          ? 'union'
          : 'client'
      return
    }

    // Сняли «Клиенты» — «Адреса» должны остаться включёнными (△).
    display.addressClientMode = 'address'
  },
})

watch(
  () => display.addressClientMode,
  async () => {
    // Смена режима меняет только то, как складываются адреса и клиенты.
    // Сам выбор не сбрасываем: выбранные клиенты (их может быть несколько)
    // остаются и в приоритете по клиентам, и при возврате к объединению.
    // Отменяем лишь поздние ответы выбора, чтобы старый applyCollection не
    // переписал набор после переключения.
    store.cancelPendingSelections()
    addressSearch.value = ''
    clientSearch.value = ''

    // Новый режим меняет и выдачу, и счётчики обеих панелей.
    await store.loadFacets()
    await apply()
  },
)

// Grid presentation (mirrors the legacy list/tile toggle + sorting).
// Вид грида — личная настройка (задание, п. 2б): живёт в store, поэтому
// переживает F5 и вход с другой машины. Раньше это был ref страницы.
const viewMode = computed({
  get: () => display.viewMode,
  set: (value) => display.setViewMode(value),
})
// Сортировка задаётся на сервере (`sort`/`order` в /v1/photos): страницы
// приходят уже в нужном порядке, и догруженная страница больше не встаёт в
// середину списка. Клиентская пересортировка убрана.
const sortKey = computed({
  get: () => store.sortKey,
  set: (value) => {
    if (store.sortKey === value) return

    store.sortKey = value
    // Сортировка — часть привычного среза: запоминаем её за пользователем.
    display.setFilters({ sortKey: value })
    store.refresh()
    writeFiltersToQuery()
  },
})

const sortDirection = computed({
  get: () => store.sortDirection,
  set: (value) => {
    if (store.sortDirection === value) return

    store.sortDirection = value
    display.setFilters({ sortDirection: value })
    store.refresh()
    // Направление сортировки — часть выдачи, как и сам ключ: без записи в адрес
    // F5 и чужая ссылка восстанавливали прежнее направление (второй аудит, п. 1).
    writeFiltersToQuery()
  },
})

/**
 * Пользователь сменил период или его границы: запомнить это как свой срез.
 *
 * Отдельно от `apply()`: тот вызывается и при восстановлении фильтров из
 * адреса, и при первом рендере — сохранять оттуда чужие значения нельзя.
 */
function onPeriodChange() {
  display.setFilters({
    period: period.value,
    from: customFrom.value,
    to: customTo.value,
  })
  apply()
}

// «По схожести со слепком» — тестовый режим администратора, остальным
// вариант в списке сортировки не показывается.
const sortOptions = computed(() => [
  { label: 'По имени файла', value: 'filename' },
  { label: 'По адресу', value: 'address' },
  { label: 'По клиенту', value: 'client' },
  { label: 'По дате съёмки', value: 'date' },
  ...(isAdmin.value
    ? [{ label: 'По схожести со слепком (тест)', value: 'similarity' }]
    : []),
])

// Временный тестовый режим в панели адресов: выбран ровно один настоящий
// адрес, и грид можно упорядочить по DINO-сходству с его слепком.
const similarityAddress = computed(() => {
  if (store.selectedAddresses.length !== 1) return null

  const value = String(store.selectedAddresses[0] || '')
  const match = /^addr:(\d+)$/.exec(value)

  return match ? value : null
})

// Тестовый режим администратора: строка «Нераспознанные» в панели адресов.
const unresolvedToggle = computed({
  get: () => Boolean(store.includeUnresolved),
  set: (value) => {
    store.includeUnresolved = Boolean(value)
    store.loadFacets()
  },
})

// Админ-фильтры: только фото без номера OCR / без billboard-кропа.
const noNumberToggle = computed({
  get: () => Boolean(store.noNumber),
  set: (value) => {
    store.noNumber = Boolean(value)
    store.refresh()
  },
})

const noCropToggle = computed({
  get: () => Boolean(store.noCrop),
  set: (value) => {
    store.noCrop = Boolean(value)
    store.refresh()
  },
})

// Общий фильтр: фото без QWEN-описания (пустое или отсутствующее).
const noDescriptionToggle = computed({
  get: () => Boolean(store.noDescription),
  set: (value) => {
    store.noDescription = Boolean(value)
    store.refresh()
  },
})

const previousSimilaritySort = ref('date')
const previousSimilarityDirection = ref('desc')

const similaritySort = computed({
  get: () => store.sortKey === 'similarity',
  set: (enabled) => {
    if (enabled) {
      if (store.sortKey !== 'similarity') {
        previousSimilaritySort.value = store.sortKey || 'date'
        previousSimilarityDirection.value = store.sortDirection || 'desc'
      }

      store.sortKey = 'similarity'
      store.sortDirection = 'desc'
    } else {
      store.sortKey = previousSimilaritySort.value || 'date'
      store.sortDirection = previousSimilarityDirection.value || 'desc'
    }

    display.setFilters({
      sortKey: store.sortKey,
      sortDirection: store.sortDirection,
    })
    store.refresh()
    writeFiltersToQuery()
  },
})

// Сменили адрес или сняли выбор — тестовый порядок больше не имеет смысла.
watch(similarityAddress, (value) => {
  if (value || store.sortKey !== 'similarity') return

  store.sortKey = previousSimilaritySort.value || 'date'
  store.sortDirection = previousSimilarityDirection.value || 'desc'
  display.setFilters({
    sortKey: store.sortKey,
    sortDirection: store.sortDirection,
  })
  store.refresh()
  writeFiltersToQuery()
})

// Порядок строк уже серверный: этот computed оставлен, чтобы не менять
// шаблон и навигацию по просмотрщику.
// Фото, у которых исчез оригинал, в гриде не появляются вообще — ни превью,
// ни заглушки. Лечится перевесом путей или очисткой осиротевших превью:
// после этого сервер перестаёт ставить original_missing и строка возвращается.
const sortedItems = computed(() =>
  (items.value || []).filter((photo) => !photo.original_missing),
)

// Копирование цифрового photo_id из карточки просмотра.
async function copyPhotoId(photoId) {
  const value = String(photoId || '').trim()

  if (!value) return

  try {
    await copyToClipboard(value)
    Notify.create({ type: 'positive', message: 'ID скопирован' })
  } catch {
    Notify.create({ type: 'negative', message: 'Не удалось скопировать ID' })
  }
}

/** Уверенность распознавания строкой: 0.87. Пусто, если вердикта нет. */
function confidenceText(value) {
  return typeof value === 'number' ? value.toFixed(2) : ''
}

/** Сходство с выбранным слепком: три знака, чтобы был виден отрыв. */
function similarityText(value) {
  return typeof value === 'number' ? value.toFixed(3) : ''
}

function toggleSortDirection() {
  sortDirection.value = sortDirection.value === 'asc' ? 'desc' : 'asc'
}

const viewerOpen = ref(false)
const current = ref(null)
const details = ref(null)
const detailsLoading = ref(false)
// Доступен ли оригинал открытого фото. Проверяется сразу при открытии, до
// нажатия «посмотреть/скачать»: если тома с исходниками нет, вместо ошибки
// загрузки показываем «оригинал недоступен, используйте превью».
const originalStatus = ref(null)
const originalStatusLoading = ref(false)
let originalStatusRequest = 0
// Прежние результаты описания: что перезаписала новая модель.
const qwenHistory = ref([])

// Разовая пересборка описания одного фото (локально или в облаке).
const rescanBusy = ref(false)
const qwenModels = ref({})

// Пересборка — рабочая задача распознавания (scope jobs:write).
const canRunQwen = computed(() => {
  if (!session.authEnabled) return true
  return ['Администратор', 'Менеджер'].includes(session.user?.role)
})

async function loadQwenModels() {
  try {
    const data = await fetchQwenSettings()
    qwenModels.value = data.models || {}
  } catch {
    qwenModels.value = {}
  }
}

// Ждём завершения задания: воркер берёт его со очереди.
async function waitForQwenJob(jobId, attempts = 60) {
  for (let i = 0; i < attempts; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 1500))
    const job = await fetchJob(jobId)
    if (['DONE', 'FAILED', 'CANCELLED'].includes(job.status)) return job
  }
  return null
}

async function rescanPhoto(provider) {
  if (!current.value || rescanBusy.value) return

  rescanBusy.value = true
  const photoId = current.value.photo_id

  try {
    const result = await enqueueQwen([photoId], false, {
      full_frame: true,
      ...(provider ? { provider } : {}),
    })

    if (!result.first_job_id) {
      Notify.create({
        type: 'info',
        message: 'Это фото уже стоит в очереди описаний',
      })
      return
    }

    Notify.create({
      type: 'info',
      message:
        provider === 'openai'
          ? 'Распознаётся в облаке…'
          : 'Распознаётся локально…',
    })

    const job = await waitForQwenJob(result.first_job_id)

    if (!job) {
      Notify.create({ type: 'warning', message: 'Задание всё ещё выполняется' })
      return
    }

    if (job.status === 'DONE') {
      Notify.create({ type: 'positive', message: 'Описание обновлено' })
    } else {
      Notify.create({
        type: 'negative',
        message: `Описание: ${job.status}${job.error_message ? ` — ${job.error_message}` : ''}`,
      })
    }

    // Строка грида обновляется всегда, даже если пользователь успел
    // перелистнуть на другое фото. Детали и историю читаем только для
    // открытого фото; панели пересчитываем из-за client/brand/category.
    if (current.value?.photo_id === photoId) {
      await loadDetails(current.value)

      if (details.value?.photo) {
        store.updateLoadedPhoto(details.value.photo)
      }
    } else {
      const data = await fetchPhotoDetails(photoId).catch(() => null)

      if (data?.photo) store.updateLoadedPhoto(data.photo)
    }

    await store.loadClients()
    await store.loadAddresses()
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    rescanBusy.value = false
  }
}

function historyLine(item) {
  const when = item.replaced_at
    ? String(item.replaced_at).replace('T', ' ').slice(0, 16)
    : '—'

  return `${item.qwen_model || 'модель неизвестна'} · ${when}`
}

const qwenHistoryText = computed(() =>
  qwenHistory.value
    .map((item) => {
      const tags = Array.isArray(item.tags)
        ? item.tags.join(', ')
        : (item.tags || '')
      return [
        `${historyLine(item)} · ${item.status || '—'}`,
        `клиент: ${item.client || '—'}, бренд: ${item.brand || '—'}, категория: ${item.category || '—'}`,
        `теги: ${tags || '—'}`,
        item.description || '—',
      ].join('\n')
    })
    .join('\n\n'),
)

// Display settings (tile count / list fields); the same panel also lives in
// the technical section (component DisplaySettings).
const settingsOpen = ref(false)
const gridScrollEl = ref(null)

// Ширина контейнера грида: нужна, чтобы в режиме «Авто» посчитать колонки
// заново при перетаскивании границ панелей.
const gridWidth = ref(0)
let gridObserver = null

const effectiveColumns = computed(() => {
  if (display.tileColumns !== 'auto') return display.tileColumns

  const width = gridWidth.value || 0

  if (!width) return 4

  return Math.max(1, Math.min(8, Math.floor(width / AUTO_TILE_MIN_WIDTH)))
})

const gridStyle = computed(() => ({
  gridTemplateColumns: `repeat(${effectiveColumns.value}, minmax(0, 1fr))`,
}))

// Цикл количества ячеек кнопкой в панели фильтров. Значение «auto» (или
// отсутствующее в цикле) считает стартом цикла: первый клик ставит 3.
const CELLS_CYCLE = [3, 4, 5, 6, 8, 10]

const cellsValue = computed(() => {
  const value = display.tileColumns
  return CELLS_CYCLE.includes(value) ? value : 'auto'
})

function cycleCells() {
  const current = display.tileColumns
  const position = CELLS_CYCLE.indexOf(current)
  display.tileColumns =
    position === -1 ? CELLS_CYCLE[0] : CELLS_CYCLE[(position + 1) % CELLS_CYCLE.length]
}

/**
 * Избранные грида — именованные фото-подборки (scope photos). Список для
 * меню «Избранное»: после пункта добавления и разделителя.
 */
const favoriteCollections = computed(() =>
  (store.collections || []).filter((item) => item.scope === 'photos'),
)

/**
 * Имя по умолчанию для избранного, когда пользователь не ввёл название.
 * Номер в формате xxxx (0001, 0002, ...), первый свободный.
 */
function defaultFavoriteName() {
  const used = new Set(
    favoriteCollections.value
      .map((item) => String(item?.name || '').trim())
      .filter((name) => /^\d{4}$/.test(name)),
  )

  for (let index = 1; index <= 9999; index += 1) {
    const name = String(index).padStart(4, '0')
    if (!used.has(name)) return name
  }

  return String(Date.now()).slice(-4)
}

/**
 * Клик по избранному из списка: включает фильтр грида по этой подборке
 * (панели адресов/клиентов при этом скрыты). Повторный клик по открытому
 * избранному снимает режим. Период сбрасывается на «Все даты»: избранное
 * должно показываться целиком, без сужения текущим периодом
 * (владелец, 20.11.2026).
 */
async function toggleFavoriteInGrid(collection) {
  if (store.favoritesCollectionId === collection.collection_id) {
    store.clearFavoritesMode()
    await store.refresh()
    return
  }

  period.value = 'all'
  customFrom.value = null
  customTo.value = null
  // apply() синхронизирует даты стора с панелью: refresh внутри
  // showFavorites уйдёт уже без диапазона.
  await apply()
  await store.showFavorites(collection.collection_id)
}

/**
 * Удалить избранное. Сами фото в базе не затрагиваются: исчезает только
 * именованная подборка. Если удалённое было открыто в гриде — режим
 * снимается, грид возвращается к обычной выдаче.
 */
async function removeFavorite(collection) {
  const confirmed = await confirmDialog({
    title: 'Удалить избранное?',
    message: `«${collection.name}» исчезнет из «Избранного». Сами фото в базе останутся.`,
  })

  if (!confirmed) return

  favoritesRemoveBusy.value = true

  try {
    const wasActive = store.favoritesCollectionId === collection.collection_id
    await store.deleteCollectionById(collection.collection_id)

    if (wasActive) {
      store.clearFavoritesMode()
      await store.refresh()
    }

    Notify.create({
      type: 'positive',
      message: `Избранное «${collection.name}» удалено`,
    })
  } catch (err) {
    Notify.create({ type: 'negative', message: `Избранное: ${err.message}` })
  } finally {
    favoritesRemoveBusy.value = false
  }
}

/** Диалог названия нового избранного: в него уходят отмеченные чекбоксами фото. */
const addFavoritesOpen = ref(false)
const addFavoritesName = ref('')
const favoritesAddBusy = ref(false)
const favoritesRemoveBusy = ref(false)

function openAddFavorites() {
  if (!store.selected.length) return
  addFavoritesName.value = defaultFavoriteName()
  addFavoritesOpen.value = true
}

/**
 * «Добавить фото в избранное»: в подборку идут только фото, отмеченные
 * чекбоксами в гриде — не текущий поиск (владелец, 20.11.2026). Каждое
 * избранное — отдельная именованная фото-подборка.
 */
async function addSelectionToFavorites() {
  let name = String(addFavoritesName.value || '').trim()

  if (!name) {
    name = defaultFavoriteName()
    addFavoritesName.value = name
  }

  const ids = [...store.selected]

  if (!ids.length) return

  favoritesAddBusy.value = true

  try {
    const created = await createCollection({
      name,
      kind: 'Моя',
      scope: 'photos',
    })
    await addCollectionMembers(created.collection_id, {
      member_type: 'photo',
      values: ids,
    })
    // Пункт появляется в списке избранных сразу после создания.
    await store.loadCollections()
    Notify.create({
      type: 'positive',
      message: `В избранном «${name}»: ${ids.length} фото`,
    })
    addFavoritesOpen.value = false
  } catch (err) {
    Notify.create({ type: 'negative', message: `Избранное: ${err.message}` })
  } finally {
    favoritesAddBusy.value = false
  }
}

function stopGridObserver() {
  if (gridObserver) {
    gridObserver.disconnect()
    gridObserver = null
  }
}

function scrollToTop() {
  if (gridScrollEl.value) gridScrollEl.value.scrollTop = 0
}

// "В подборку" dialog: подборка хранит выбор адресов или клиентов.
const bucketOpen = ref(false)
const bucketId = ref(null)
// Какие подборки показывает диалог: адресные или клиентские.
const bucketScope = ref('addresses')
const newName = ref('')
// Существующие подборки того же вида, что и сохраняемый выбор.
const bucketOptions = computed(() =>
  store.collectionsFor(bucketScope.value).map((collection) => ({
    label: collection.name,
    value: collection.collection_id,
  })),
)
// Имена отмеченных значений для диалога: у адресов в выборе лежит
// технический id (79_v33), а показывать нужно понятное имя.
const bucketValues = computed(() => {
  const values =
    bucketScope.value === 'clients'
      ? store.selectedClients
      : store.selectedAddresses

  if (bucketScope.value === 'clients') return values

  return values.map((value) => {
    const found = addresses.value.find((item) => item.address === value)
    const name = found && (found.name || found.address)

    return name && name !== value ? `${name} (${value})` : value
  })
})

const dateModes = [
  { label: 'Дата загрузки', value: 'upload' },
  { label: 'Дата съёмки', value: 'capture' },
]

const periods = PERIODS

// «За период N фото»: размер всего отфильтрованного набора, а не загруженной
// страницы. `total` приходит с первой страницей; для «Все даты» подпись иная.
const hasFilterSelection = computed(
  () =>
    Boolean(store.query)
    || store.selectedAddresses.length > 0
    || store.selectedClients.length > 0
    || Boolean(store.brand || store.tag || store.category)
    || Boolean(store.collectionId)
    || store.nlIds.length > 0
    || Boolean(store.noDescription),
)

const periodLabel = computed(() => {
  const count = store.total

  // «Период…» без дат не фильтрует ничего: так и говорим, иначе подпись
  // «За период N фото» обещает фильтр, которого нет.
  if (
    period.value === 'custom'
    && !customFrom.value
    && !customTo.value
    && !hasFilterSelection.value
  ) {
    return 'Укажите даты'
  }

  if (hasFilterSelection.value) {
    return count === null || count === undefined
      ? 'В выборке …'
      : `В выборке ${count} фото`
  }

  if (count === null || count === undefined) {
    return period.value === 'all' ? 'Всего фото' : 'За период …'
  }

  return period.value === 'all'
    ? `Всего ${count} фото`
    : `За период ${count} фото`
})

// «Адреса»: сколько адресов реально получили вердикт HYBRID (всего) и
// сколько из них имеют фото в выбранном периоде. Зелёный `*xx` — период.
const recognizedAddressCount = computed(
  () => addresses.value.filter((item) => (item.count || 0) > 0).length,
)
// ---- быстрый поиск по панелям «Адреса» и «Клиент/бренд» ----
// Выпадающего списка нет: ввод фильтрует сам список (автодополнение по
// имеющимся названиям). Enter выбирает первый подходящий адрес/клиента.
const addressSearch = ref('')
const clientSearch = ref('')

const filteredAddresses = computed(() => {
  const term = addressSearch.value.trim().toLowerCase()
  if (!term) return addresses.value

  return addresses.value.filter((item) =>
    [item.name, item.address, item.simple_address, item.legal_address]
      .filter(Boolean)
      .some((value) => String(value).toLowerCase().includes(term)),
  )
})

// Поиск в панели идёт по всей базе, а не по показанным 100 клиентам:
// подсказки приходят из /v1/search/suggestions и включают бренды.
const remoteClientItems = ref([])
let clientSuggestTimer = null

watch(clientSearch, (value) => {
  if (clientSuggestTimer !== null) window.clearTimeout(clientSuggestTimer)

  const term = String(value || '').trim()

  if (term.length < 2) {
    remoteClientItems.value = []
    return
  }

  // Старые результаты не должны показываться под новым запросом.
  remoteClientItems.value = []

  clientSuggestTimer = window.setTimeout(async () => {
    try {
      const data = await fetchSearchSuggestions(term, 20)
      const items = (data.items || [])
        .filter((item) => item.kind === 'client' || item.kind === 'brand')
        .map((item) => ({
          value: item.value,
          kind: item.kind,
          count: item.uses,
        }))

      // Пока шёл запрос, текст мог измениться — применяем только актуальный.
      if (String(clientSearch.value || '').trim() === term) {
        remoteClientItems.value = items
      }
    } catch {
      remoteClientItems.value = []
    }
  }, 250)
})

// Правый список подгружается при прокрутке: сервер отдаёт страницу и курсор.
// Порог срабатывания — заранее, чтобы следующая страница успела прийти до
// того, как пользователь упрётся в конец.
const CLIENTS_SCROLL_THRESHOLD = 0.75

function onClientsScroll(info) {
  if (!info || typeof info.verticalPercentage !== 'number') return
  if (info.verticalPercentage < CLIENTS_SCROLL_THRESHOLD) return

  void store.loadMoreClients()
}

function loadMoreClients() {
  return store.loadMoreClients()
}

const clientsLoadingMore = computed(() => store.clientsLoadingMore)

const filteredClients = computed(() => {
  const term = clientSearch.value.trim().toLowerCase()

  const local = clients.value
    .filter((item) => !term || String(item.name).toLowerCase().includes(term))
    .map((item) => ({
      value: item.name,
      // Вид приходит с сервера: список листается страницами и содержит
      // и клиентов, и бренды.
      kind: item.kind || 'client',
      count: item.count,
    }))

  if (!term) {
    // Выбранный клиент мог не попасть в топ-100, а также прийти из старого
    // сохранённого поиска/подсказки в другом написании (алиас). Панель должна
    // показывать текущий выбор всегда — иначе заголовок «(1)» противоречит
    // пустому списку.
    const known = new Set(
      local.map((item) => String(item.value).toLowerCase()),
    )
    const selectedExtra = store.selectedClients
      .filter((value) => !known.has(String(value).toLowerCase()))
      .map((value) => ({
        value,
        kind: 'client',
        count: null,
        selectedOnly: true,
      }))

    return [...selectedExtra, ...local]
  }

  const seen = new Set(
    local.map((item) => `client:${String(item.value).toLowerCase()}`),
  )
  const remote = []

  for (const item of remoteClientItems.value) {
    const key = `${item.kind}:${String(item.value).toLowerCase()}`
    if (seen.has(key)) continue
    seen.add(key)
    remote.push(item)
  }

  return [...local, ...remote]
})

// Подсказка-автодополнение: первый подходящий вариант под полем. Enter
// выбирает его, клик по списку — тоже.
const addressHint = computed(() => {
  const term = addressSearch.value.trim()
  if (!term) return ''
  const first = filteredAddresses.value[0]
  return first ? `→ ${first.name}` : 'нет совпадений'
})

const clientHint = computed(() => {
  const term = clientSearch.value.trim()
  if (!term) return ''
  const first = filteredClients.value[0]
  return first ? `→ ${first.value}` : 'нет совпадений'
})

async function pickFirstAddress() {
  // Пустой Enter не должен выбирать первый адрес из полного списка.
  if (!addressSearch.value.trim()) return

  const first = filteredAddresses.value[0]
  if (first) await pickAddress(first.address)
}

async function pickFirstClient() {
  if (!clientSearch.value.trim()) return

  const first = filteredClients.value[0]
  if (first) await pickClientEntry(first)
}

async function pickClientEntry(item) {
  if (item.kind === 'brand') await pickBrand(item.value)
  else await pickClient(item.value)
}

// ---- строка тегов: адреса, клиенты, бренд, тег, категория ----------------
// Одна строка между поиском и фильтрами: выбранное в панелях видно целиком,
// а при переполнении она прокручивается колесом по горизонтали.
const tagsRowEl = ref(null)

const activeAddressCollections = computed(() =>
  store.addressCollectionIds
    .map((id) => store.collections.find((item) => item.collection_id === id))
    .filter(Boolean),
)

const activeClientCollections = computed(() =>
  store.clientCollectionIds
    .map((id) => store.collections.find((item) => item.collection_id === id))
    .filter(Boolean),
)

/**
 * Подпись адреса в теге — название, как в списке.
 *
 * Букву стороны не дописываем: в каталоге она уже входит в название
 * («Космонавтов 42 А на Северный», «Курчатова / Хасанская Б»), и добавление
 * давало дубль вроде «…, A2» (владелец, 28.10.2026).
 */
function addressTagLabel(item) {
  return item.name || item.simple_address || item.address
}

const addressTags = computed(() => {
  if (activeAddressCollections.value.length) {
    return activeAddressCollections.value.map((collection) => ({
      key: `address-collection:${collection.collection_id}`,
      label: collection.name,
      type: 'address-collection',
      collectionId: collection.collection_id,
      icon: 'bookmark',
    }))
  }

  const tags = []
  const seen = new Set()

  for (const value of store.selectedAddresses) {
    // Строка панели — сторона: клик отмечает все её поверхности
    // (`addr:<id>`), а тег должен быть один и называться стороной. Раньше на
    // каждую поверхность рисовался свой тег, и лишние показывали «addr:157».
    const found = addresses.value.find(
      (item) =>
        item.address === value
        || (item.ids || []).some((id) => `addr:${id}` === value),
    )

    if (!found) {
      tags.push({
        key: `address:${value}`,
        label: value,
        type: 'address',
        value,
        values: [value],
      })
      continue
    }

    if (seen.has(found.address)) continue
    seen.add(found.address)

    tags.push({
      key: `address:${found.address}`,
      label: addressTagLabel(found),
      type: 'address',
      value: found.address,
      // Снятие тега снимает всю сторону, а не одну поверхность.
      values: addressValues(found),
    })
  }

  return tags
})

const clientTags = computed(() => {
  if (activeClientCollections.value.length) {
    return activeClientCollections.value.map((collection) => ({
      key: `client-collection:${collection.collection_id}`,
      label: collection.name,
      type: 'client-collection',
      collectionId: collection.collection_id,
      icon: 'bookmark',
    }))
  }

  return store.selectedClients.map((value) => ({
    key: `client:${value}`,
    label: value,
    type: 'client',
    value,
  }))
})

/** Ключ схлопывания: один и тот же текст в client/brand/tag — один тег. */
function tagMergeKey(value) {
  return String(value ?? '')
    .toLocaleLowerCase('ru')
    .replace(/ё/g, 'е')
    .replace(/\s+/g, ' ')
    .trim()
}

function mergeValueTags(items) {
  const result = []
  const merged = new Map()

  for (const item of items) {
    if (!['client', 'brand', 'tag'].includes(item.type)) {
      result.push(item)
      continue
    }

    const key = tagMergeKey(item.value)
    const existing = merged.get(key)

    if (existing) {
      existing.parts.push({ type: item.type, value: item.value })
      continue
    }

    const tag = {
      ...item,
      key: `value:${key}`,
      label: item.value,
      parts: [{ type: item.type, value: item.value }],
    }
    merged.set(key, tag)
    result.push(tag)
  }

  return result
}

const activeTags = computed(() =>
  mergeValueTags([
    ...addressTags.value,
    ...clientTags.value,
    ...(selectedBrand.value
      ? [{ key: 'brand', label: selectedBrand.value, type: 'brand', value: selectedBrand.value }]
      : []),
    ...(selectedTag.value
      ? [{ key: 'tag', label: selectedTag.value, type: 'tag', value: selectedTag.value }]
      : []),
    ...(selectedCategory.value
      ? [
          {
            key: 'category',
            label: `Категория: ${selectedCategory.value}`,
            type: 'category',
          },
        ]
      : []),
  ]),
)

// В заголовке панели клиентов: выбранные в списке + бренд из тега.
const clientSelectionCount = computed(
  () => store.selectedClients.length + (selectedBrand.value ? 1 : 0),
)

function tagColor(type) {
  if (type === 'address' || type === 'address-collection') return 'primary'
  return 'secondary'
}

async function removeTag(tag) {
  // Схлопнутый тег может обозначать сразу client, brand и tag: снимаем все.
  if (tag.parts?.length) {
    for (const part of tag.parts) {
      if (part.type === 'client') {
        toggleValue(store.selectedClients, part.value)
      } else if (
        part.type === 'brand'
        && tagMergeKey(selectedBrand.value) === tagMergeKey(part.value)
      ) {
        selectedBrand.value = null
      } else if (
        part.type === 'tag'
        && tagMergeKey(selectedTag.value) === tagMergeKey(part.value)
      ) {
        selectedTag.value = null
      }
    }

    await apply()
    return
  }

  switch (tag.type) {
    case 'address': {
      // Тег — сторона: снимаем все её поверхности, иначе от выбора остался бы
      // след из значений, которых в панели уже не видно.
      const values = tag.values || [tag.value]
      store.selectedAddresses = store.selectedAddresses.filter(
        (value) => !values.includes(value),
      )
      break
    }
    case 'client':
      toggleValue(store.selectedClients, tag.value)
      break
    case 'brand':
      selectedBrand.value = null
      break
    case 'tag':
      selectedTag.value = null
      break
    case 'category':
      selectedCategory.value = null
      break
    case 'address-collection': {
      const collection = store.collections.find(
        (item) => item.collection_id === tag.collectionId,
      )

      if (collection) {
        await store.applyCollection(collection)
        return
      }

      break
    }
    case 'client-collection': {
      const collection = store.collections.find(
        (item) => item.collection_id === tag.collectionId,
      )

      if (collection) {
        await store.applyCollection(collection)
        return
      }

      break
    }
    default:
      return
  }

  await apply()
}

// Строка тегов: колесо и перетаскивание листают её по горизонтали.
const tagsScrollable = ref(false)
let tagsDrag = null

function measureTags() {
  const el = tagsRowEl.value
  tagsScrollable.value = Boolean(
    el && el.scrollWidth > el.clientWidth + 1,
  )
}

watch(activeTags, () => nextTick(measureTags), { deep: true })

function onWindowResize() {
  measureTags()
  display.fitPanels()
}

function onTagsWheel(event) {
  const el = tagsRowEl.value

  if (!el || el.scrollWidth <= el.clientWidth) return

  // Обычное колесо листает строку влево/вправо; shift+колесо и тачпад
  // присылают deltaX — он тоже учитывается.
  event.preventDefault()
  el.scrollLeft += (event.deltaX || 0) + (event.deltaY || 0)
}

function onTagsPointerDown(event) {
  const el = tagsRowEl.value

  if (!el || event.button !== 0 || el.scrollWidth <= el.clientWidth) return

  // Клик по тегу (и по крестику) — не перетаскивание.
  if (event.target instanceof Element && event.target.closest('.q-chip')) return

  tagsDrag = { x: event.clientX, left: el.scrollLeft }
  el.classList.add('is-dragging')
}

function onTagsPointerMove(event) {
  if (!tagsDrag) return

  const el = tagsRowEl.value
  if (!el) return

  el.scrollLeft = tagsDrag.left - (event.clientX - tagsDrag.x)
}

function onTagsPointerUp() {
  const el = tagsRowEl.value
  if (el) el.classList.remove('is-dragging')
  tagsDrag = null
}

// Диапазоны дат считает общий модуль (локальный календарь, см. его шапку).
function currentDates() {
  return periodRange(period.value, {
    customFrom: customFrom.value,
    customTo: customTo.value,
  })
}

// Пока идёт пайплайн, число распознанных фото растёт: грид показывает фото
// только после HYBRID, поэтому одних обновлённых строк мало — нужен полный
// перечит, когда меняется размер выборки. Саму стадию и число совпадений
// опрашивает шапка (stores/pipeline.js): здесь только реакция на её тики.
let pipelineSyncTick = 0
let pipelineWasActive = false

async function syncDuringPipeline() {
  // Не трогаем грид, пока он занят загрузкой или открыт просмотрщик:
  // refresh() заменил бы лениво загруженные страницы первой и сломал бы
  // навигацию по открытому фото. Следующий тик повторит попытку.
  if (store.loading || viewerOpen.value) return

  try {
    const active = pipeline.active

    if (!active) {
      // Пайплайн только что закончился: перечитываем грид один раз, чтобы
      // последние сработавшие HYBRID-совпадения попали на экран.
      if (pipelineWasActive) {
        pipelineWasActive = false
        await store.refresh()
        await store.loadFacets()
        Notify.create({
          type: 'positive',
          message: 'Обновление базы завершено — галерея обновлена',
        })
      }
      return
    }

    pipelineWasActive = true

    const known = store.total
    const total = await store.countFiltered()

    // Пока шёл запрос, пользователь мог сменить фильтр — тогда разница
    // относится к фильтру, а не к пайплайну: следующий тик всё увидит сам.
    if (total === null || store.total !== known) return

    if (total !== known) {
      await store.refresh()

      if (known !== null && total > known) {
        Notify.create({
          type: 'info',
          message: `Распознано новых фото: +${total - known}`,
        })
      }
    } else {
      // Размер набора не изменился — обновляем QWEN-поля на месте, не
      // сбрасывая прокрутку.
      await store.syncLoaded()
    }

    pipelineSyncTick += 1

    if (pipelineSyncTick % 3 === 0) await store.loadAddresses()
  } catch {
    // Фоновое обновление не должно влиять на работу грида.
  }
}

onMounted(async () => {
  window.addEventListener('keydown', onKeydown)
  window.addEventListener('resize', onWindowResize)

  // Обычный вход на главную начинает с текущего месяца. Но если в адресе
  // страницы есть фильтры (обновление F5, ссылка коллеге) — восстанавливаем
  // именно их, иначе ссылка открывала бы не то, что в ней записано.
  //
  // Корзина выделенных фото при входе на страницу пуста: она не сохраняется
  // ни на сервере, ни между переходами (решение владельца, 2026-10-24).
  store.clearSelection()
  store.selectedAddresses = []
  store.selectedClients = []
  store.collectionId = null
  store.addressCollectionIds = []
  store.clientCollectionIds = []
  store.addressCollectionId = null
  store.clientCollectionId = null
  store.addressCollectionMembers = {}
  store.clientCollectionMembers = {}
  store.addressCollectionValues = []
  store.clientCollectionValues = []
  store.nlIds = []
  q.value = ''
  period.value = 'week'
  customFrom.value = null
  customTo.value = null
  clearStructuredFilters()
  addressSearch.value = ''
  clientSearch.value = ''

  if (queryHasFilters(route?.query)) {
    const filters = readFiltersFromQuery(route.query)

    q.value = filters.q
    hadSearchTerm = Boolean(filters.q)
    store.selectedAddresses = filters.addresses
    store.selectedClients = filters.clients
    selectedBrand.value = filters.brand
    selectedTag.value = filters.tag
    selectedCategory.value = filters.category
    period.value = filters.period || 'all'
    customFrom.value = filters.from
    customTo.value = filters.to
    // Источник даты восстанавливаем, только когда он есть в адресе: раньше
    // строка ниже затирала пользовательскую настройку из «Отображения» на
    // каждом открытии страницы (второй аудит, п. 3).
    if (filters.dateMode) dateMode.value = filters.dateMode

    if (filters.combine) display.addressClientMode = filters.combine
    if (filters.sort) store.sortKey = filters.sort
    if (filters.order) store.sortDirection = filters.order

    // Ссылка с поиском восстанавливает и подсветку панелей.
    if (filters.q) {
      const [from, to] = currentDates()
      void refreshSearchMatches(filters.q, from, to)
    }
  } else {
    // Адрес фильтров не задаёт (обычный вход в базу) — берём привычный срез
    // пользователя: период и сортировку, сохранённые его прошлым действием.
    const saved = display.filters || {}

    if (PERIODS.some((item) => item.value === saved.period)) {
      period.value = saved.period
    }

    customFrom.value = saved.from || null
    customTo.value = saved.to || null

    if (sortOptions.value.some((option) => option.value === saved.sortKey)) {
      store.sortKey = saved.sortKey
    }

    if (['asc', 'desc'].includes(saved.sortDirection)) {
      store.sortDirection = saved.sortDirection
    }
  }

  await store.loadFacets()
  display.fitPanels()
  loadQwenModels()
  filtersHydrated = true
  apply()

  // Первый тик store уже прошёл (или пройдёт вот-вот) — синхронизируемся
  // сразу, не дожидаясь десяти секунд.
  void syncDuringPipeline()

  if (gridScrollEl.value) gridScrollEl.value.scrollTop = 0
  await nextTick()

  if (gridScrollEl.value && typeof ResizeObserver !== 'undefined') {
    gridObserver = new ResizeObserver((entries) => {
      const entry = entries[0]
      if (entry) {
        gridWidth.value = entry.contentRect.width
        // Height-only resizes can turn a previously scrollable grid into an
        // underfilled one; width changes also alter the number of columns.
        if (store.hasMore) void fillGridUntilScrollable()
      }
    })
    gridObserver.observe(gridScrollEl.value)
  }
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
  window.removeEventListener('resize', onWindowResize)
  stopGridObserver()
  stopQwenElapsed()

  // Опросы заданий (умный поиск по фото и ручное описание) иначе продолжали бы
  // ходить в API и трогать состояние уже удалённого компонента: их ответы
  // приходят через несколько секунд после ухода со страницы.
  mediaRun += 1
  manualRun += 1
  mediaJobId.value = null

  // Видео/картинка предпросмотра — blob: не отпустив его, держим память до
  // перезагрузки страницы.
  if (manualPreviewUrl.value) URL.revokeObjectURL(manualPreviewUrl.value)
  manualPreviewUrl.value = null
  manualFile.value = null

  if (suggestTimer !== null) window.clearTimeout(suggestTimer)
  if (clientSuggestTimer !== null) window.clearTimeout(clientSuggestTimer)
  stopOcrLiveSync()
})

// Каждый тик опроса в шапке — повод синхронизировать грид. Запросы к
// /v1/runs/activity и /v1/sort/status делает только store, поэтому сеть не
// нагружается дважды.
watch(() => pipeline.tick, () => void syncDuringPipeline())

// Нумерация (OCR) пишет результат в БД сразу. Пока она идёт, подхватываем
// номера в гриде чаще, чем общий тик пайплайна, чтобы результат был виден
// сразу после записи.
const OCR_LIVE_SYNC_MS = 3000
let ocrLiveTimer = null

function stopOcrLiveSync() {
  if (ocrLiveTimer !== null) {
    window.clearInterval(ocrLiveTimer)
    ocrLiveTimer = null
  }
}

async function syncOcrLive() {
  if (store.loading || viewerOpen.value) return
  try {
    await store.syncLoaded()
  } catch {
    // Фоновый live-sync не должен мешать гриду.
  }
}

function startOcrLiveSync() {
  if (ocrLiveTimer !== null) return
  void syncOcrLive()
  ocrLiveTimer = window.setInterval(() => {
    void syncOcrLive()
  }, OCR_LIVE_SYNC_MS)
}

watch(
  () => pipeline.active && (pipeline.kind === 'ocr' || pipeline.stage === 'OCR'),
  (active) => {
    if (active) startOcrLiveSync()
    else {
      stopOcrLiveSync()
      // Финальный проход: забираем последний записанный номер.
      void syncOcrLive()
    }
  },
  { immediate: true },
)

// Arrow keys page through the gallery in the order it is displayed.
function onKeydown(event) {
  if (!viewerOpen.value) return
  if (event.defaultPrevented) return

  // Поверх просмотра могут быть открыты редактор описания/адреса или
  // подборка: стрелки не должны листать фото за диалогом.
  if (
    addressEditOpen.value
    || qwenEditOpen.value
    || bucketOpen.value
    || manualOpen.value
  ) {
    return
  }

  // В поле описания стрелки двигают курсор, а не листают фото. Без этой
  // проверки preventDefault() ниже съедал ArrowLeft/ArrowRight в textarea.
  const target = event.target

  if (
    target instanceof HTMLElement
    && (
      target.isContentEditable
      || target.tagName === 'INPUT'
      || target.tagName === 'TEXTAREA'
      || target.tagName === 'SELECT'
    )
  ) {
    return
  }

  if (event.key === 'ArrowLeft') {
    event.preventDefault()
    stepPhoto(-1)
  } else if (event.key === 'ArrowRight') {
    event.preventDefault()
    stepPhoto(1)
  }
}

async function apply(overrideQuery = undefined) {
  // Кнопка очистки Quasar присылает update:modelValue(null) раньше, чем
  // v-model записывает значение в q, поэтому пустой запрос передаётся явно.
  const query = overrideQuery === undefined
    ? String(q.value || '').trim()
    : String(overrideQuery || '').trim()

  const [dateFrom, dateTo] = currentDates()

  if (assistantActive.value) return

  if (mediaFile.value) {
    // С файлом строка принимает только фразу отчёта: период — из фильтра.
    if (isReportPhrase(query)) {
      await startAssistantReport({ media: true })
    } else {
      Notify.create({
        type: 'info',
        message: `С файлом доступна только фраза «${REPORT_MEDIA_PHRASE}»`,
      })
    }
    return
  }

  if (isReportPhrase(query)) {
    // Уточнение (клиент/бренд/тег) набрано прямо в строке после фразы:
    // план разбирает его из текста, пустое уточнение = все фото периода.
    await startAssistantReport({ query, dateFrom, dateTo })
    return
  }

  await store.applyFilters({
    q: query,
    addresses: [...store.selectedAddresses],
    clients: [...store.selectedClients],
    brand: selectedBrand.value,
    tag: selectedTag.value,
    category: selectedCategory.value,
    dateFrom,
    dateTo,
    dateMode: dateMode.value,
    combine: combineMode.value,
    collectionId: store.collectionId,
  })

  // Адрес страницы повторяет фильтры: F5 и ссылка коллеге дают то же самое.
  writeFiltersToQuery()

  // Подсветка панелей — отдельным запросом: он тяжелее страницы (счёт по
  // корпусу), поэтому грид его не ждёт.
  // Структурные подсказки очищают свободную строку, но подсветка адресов
  // должна следовать за выбранным тегом/брендом.
  void refreshSearchMatches(
    query || selectedTag.value || selectedBrand.value || selectedCategory.value,
    dateFrom,
    dateTo,
  )
}

// ---- подсветка панелей по текущему поиску (владелец, 29.10.2026) ----------
// Списки адресов и клиентов/брендов остаются полными, но строки, у которых
// есть фото по запросу, подсвечиваются. Тот же поиск считает сервер
// (`/v1/search/matches`), поэтому подсветка не расходится с гридом.
const matchNames = ref(new Set())
const matchAddresses = ref(new Set())
let matchRequest = 0

async function refreshSearchMatches(term, from, to) {
  const request = ++matchRequest
  const value = String(term || '').trim()

  if (value.length < 2) {
    matchNames.value = new Set()
    matchAddresses.value = new Set()
    return
  }

  try {
    const data = await fetchSearchMatches(value, {
      from,
      to,
      dateMode: dateMode.value,
      group: store.group || null,
    })

    // Пока шёл запрос, поиск уже сменился — старый ответ не применяем.
    if (request !== matchRequest) return

    // По теговому запросу подсвечиваем адреса, но не клиент/бренд: они не
    // являются результатом фильтра по тегу. Для запросов клиента/бренда
    // подсветка остаётся полезной и совпадает с типом выбранного фильтра.
    matchNames.value = selectedTag.value
      ? new Set()
      : new Set(
          (data.names || []).map((name) => String(name).trim().toLowerCase()),
        )
    matchAddresses.value = new Set(data.addresses || [])
  } catch {
    if (request !== matchRequest) return

    matchNames.value = new Set()
    matchAddresses.value = new Set()
  }
}

function isClientMatched(item) {
  return matchNames.value.has(String(item?.value || '').trim().toLowerCase())
}

function isAddressMatched(item) {
  return (item?.fingerprints || []).some((fingerprint) =>
    matchAddresses.value.has(String(fingerprint)),
  )
}

// ---- очистка строки поиска ------------------------------------------------
// Обрабатывается событиями самого поля (не watcher'ом): кнопка × присылает
// @clear, а удаление текста — обычный @update:model-value. Оба пути ведут к
// одному применению фильтра, повторный запрос не отправляется.

let hadSearchTerm = false

function onSearchInput(value) {
  if (assistantActive.value) return

  if (mediaFile.value) {
    // С приложенным файлом строка остаётся активной, но вводится только
    // фраза отчёта: период выбирается в фильтре дат. Недописанная фраза
    // остаётся префиксом, всё остальное заменяется полной фразой.
    const text = String(value || '')
    q.value = REPORT_MEDIA_PHRASE.startsWith(text.trim().toLowerCase())
      ? text
      : REPORT_MEDIA_PHRASE
    suggestItems.value = [{ kind: 'assistant', value: REPORT_MEDIA_PHRASE }]
    suggestLayout.value = null
    suggestOpen.value = true
    return
  }

  if (reportMode.value) {
    // Фраза зафиксирована, меняется только хвост после неё.
    const suffix = String(value || '')
    q.value = REPORT_PREFIX + suffix
    scheduleSuggestions(suffix)
    return
  }

  const term = String(value || '').trim()

  // v-model больше нет (строка может показывать статус отчёта), поэтому
  // обычный ввод пишем в q сами.
  q.value = value

  scheduleSuggestions(value)

  if (term !== '') {
    hadSearchTerm = true
    return
  }

  if (hadSearchTerm) {
    hadSearchTerm = false
    apply('')
  }
}

function onSearchFocus() {
  if (assistantActive.value) return

  if (reportMode.value) {
    scheduleSuggestions(reportSuffix.value)
    return
  }

  if (mediaFile.value) {
    suggestItems.value = [{ kind: 'assistant', value: REPORT_MEDIA_PHRASE }]
    suggestLayout.value = null
    suggestOpen.value = true
    return
  }

  const hint = reportHintFor(q.value)

  if (hint) {
    suggestItems.value = [hint]
    suggestLayout.value = null
    suggestOpen.value = true
  }
}

function onSearchClear() {
  if (reportMode.value) {
    reportLocked.value = false
    q.value = ''
    suggestItems.value = []
    suggestLayout.value = null
    suggestOpen.value = false
    return
  }

  if (mediaFile.value) {
    q.value = ''
    suggestItems.value = [{ kind: 'assistant', value: REPORT_MEDIA_PHRASE }]
    suggestLayout.value = null
    suggestOpen.value = true
    return
  }

  // Некоторые версии Quasar присылают @clear без @update:model-value —
  // на этот случай грид обновляется здесь. Флаг делает вызов идемпотентным.
  if (!hadSearchTerm) return

  hadSearchTerm = false
  apply('')
}

// ---- подсказки строки поиска и проверка раскладки -------------------------

const suggestItems = ref([])
const suggestLayout = ref(null)
const suggestOpen = ref(false)
let suggestTimer = null
let suggestMuted = false

const SUGGESTION_KINDS = {
  tag: 'тег',
  client: 'клиент',
  brand: 'бренд',
  category: 'категория',
  address: 'адрес',
  assistant: 'ключевая фраза',
}

const SUGGESTION_ICONS = {
  tag: 'sell',
  client: 'business',
  brand: 'storefront',
  category: 'category',
  address: 'place',
  assistant: 'auto_awesome',
}

function suggestionKind(kind) {
  return SUGGESTION_KINDS[kind] || kind
}

/** Сколько фото у значения (сервер присылает uses; null — неизвестно). */
function suggestionCount(item) {
  if (!item) return null

  const raw = item.uses !== undefined && item.uses !== null
    ? item.uses
    : item.count

  if (raw === null || raw === undefined) return null

  const value = Number(raw)

  return Number.isFinite(value) ? value : null
}

/** Подпись подсказки: у склеенной строки — все типы («бренд · клиент · тег»). */
function suggestionKinds(item) {
  return (item.kinds || [item.kind]).map(suggestionKind).join(' · ')
}

// Артикли и союзы в названиях не различают бренд: «Вкусно и точка» =
// «Вкусно точка» = «The Vkusno point» для склейки подсказок.
const SUGGESTION_STOP_TOKENS = new Set([
  'и', 'а', 'но', 'или', 'and', 'or', 'the', 'a', 'an', 'of', '&',
])

/**
 * Ключ склейки написаний: регистр, ё, пунктуация, артикли/союзы, одиночные
 * буквы-слова и лишние пробелы не различаются
 * («Вкусно-и Точка» = «Вкусно – и точка» = «Вкусно точка»).
 *
 * Одиночная буква отбрасывается только как отдельное слово: «Мегафон-М» и
 * «Мегафон» остаются разными (буква в дефисном составе значима), а
 * «Мегафон M» сливается с «Мегафон».
 */
function suggestionMergeKey(value) {
  const text = String(value || '').toLowerCase().replace(/ё/g, 'е')
  const kept = []

  // Слова режем по пробелам ДО чистки пунктуации: дефис внутри слова
  // («Мегафон-М») отличает его от одиночной буквы-слова («Мегафон М»).
  for (const word of text.split(/\s+/).filter(Boolean)) {
    const tokens = word
      .replace(/[^\p{L}\p{N}]+/gu, ' ')
      .trim()
      .split(/\s+/)
      .filter(Boolean)

    const hasInnerDash = /[-\u2013\u2014]/.test(word)
    const loneLetter = tokens.length === 1 && /^\p{L}$/u.test(tokens[0])

    // Одиночная буква-слово («и», «в», «м») — шум в названии.
    if (loneLetter && !hasInnerDash) continue

    for (const token of tokens) {
      if (SUGGESTION_STOP_TOKENS.has(token)) continue
      kept.push(token)
    }
  }

  const normalized = text
    .replace(/[^\p{L}\p{N}]+/gu, ' ')
    .trim()
    .replace(/\s+/g, ' ')

  // Название из одних союзов/букв не должно склеиваться со всем подряд.
  return kept.join(' ') || normalized
}

/**
 * Одна подсказка на значение: разные написания одного названия склеиваются,
 * как и разные категории (клиент/бренд/тег) одного значения. Показывается
 * самое частое написание, счётчик фото суммируется. Адрес — отдельная
 * подсказка: у него свой смысл и своё действие (владелец, 29.10.2026).
 */
function mergeSuggestions(items) {
  const merged = new Map()
  const addresses = []

  for (const item of items) {
    if (item.kind === 'address') {
      addresses.push({ ...item, kinds: ['address'] })
      continue
    }

    // Каноническое имя из справочника алиасов сильнее нормализации:
    // «Союз машиностроителей России» и его написания склеиваются вместе.
    // Сам канон тоже нормализуем: если у части вариантов алиаса ещё нет
    // («Вкусно - и точка», «Полет»), они всё равно попадают в ту же строку,
    // а «Мегафон-М» остаётся отдельным от «Мегафон».
    const canonical = suggestionMergeKey(item.canonical)
    const key = canonical || suggestionMergeKey(item.value)
    const hasUses = item.uses !== undefined && item.uses !== null
    const uses = hasUses ? Number(item.uses) || 0 : 0
    const existing = merged.get(key)

    if (existing) {
      if (!existing.kinds.includes(item.kind)) existing.kinds.push(item.kind)

      if (hasUses) {
        existing.uses = (existing.uses || 0) + uses

        // В строке остаётся самое частое написание: по нему и ищем.
        if (uses > existing.primaryUses) {
          existing.primaryUses = uses
          existing.value = item.value
        }
      }
      continue
    }

    merged.set(key, {
      ...item,
      kinds: [item.kind],
      uses: hasUses ? uses : null,
      primaryUses: uses,
    })
  }

  // Адреса — в конец: сначала то, что относится к текстовым полям.
  return [...merged.values(), ...addresses]
}

function suggestionIcon(kind) {
  return SUGGESTION_ICONS[kind] || 'search'
}

/** Пока набирают ключевую фразу отчёта, показываем одну подсказку. */
function reportHintFor(value) {
  const normalize = (text) =>
    String(text || '').trim().toLowerCase().replace(/ё/g, 'е')
  const text = normalize(value)
  const trigger = normalize(REPORT_TRIGGER_PHRASE)

  if (text.length < 2 || !trigger.startsWith(text)) return null

  return { kind: 'assistant', value: REPORT_PREFIX }
}

function scheduleSuggestions(value) {
  if (suggestTimer !== null) window.clearTimeout(suggestTimer)

  if (mediaFile.value) {
    // Единственная подсказка: фраза отчёта по похожим фото.
    suggestItems.value = [{ kind: 'assistant', value: REPORT_MEDIA_PHRASE }]
    suggestLayout.value = null
    suggestOpen.value = true
    return
  }

  const hint = reportHintFor(value)

  // Ключевая фраза — отдельная категория рядом с тегами, клиентами и
  // брендами: она не должна прятать обычные подсказки («Со» → «Солнышко»).
  if (hint) {
    suggestItems.value = [hint]
    suggestLayout.value = null
    suggestOpen.value = true
  }

  // Выбор подсказки программно меняет q. Флаг снимаем, но НЕ выходим:
  // иначе он «съедал» первый символ, набранный после выбора подсказки.
  if (suggestMuted) suggestMuted = false

  const term = String(value || '').trim()

  if (term.length < 2) {
    suggestItems.value = hint ? [hint] : []
    suggestLayout.value = null
    suggestOpen.value = Boolean(hint)
    return
  }

  suggestTimer = window.setTimeout(() => loadSuggestions(term), 250)
}

/** Уже выбранный тег не должен повторяться в подсказках. */
function suggestionAlreadySelected(item) {
  const value = String(item.value || '').trim().toLowerCase()

  if (item.kind === 'client') {
    return store.selectedClients.some(
      (client) => String(client).trim().toLowerCase() === value,
    )
  }

  if (item.kind === 'brand') {
    return Boolean(
      selectedBrand.value
      && String(selectedBrand.value).trim().toLowerCase() === value,
    )
  }

  if (item.kind === 'tag') {
    return Boolean(
      selectedTag.value
      && String(selectedTag.value).trim().toLowerCase() === value,
    )
  }

  if (item.kind === 'category') {
    return Boolean(
      selectedCategory.value
      && String(selectedCategory.value).trim().toLowerCase() === value,
    )
  }

  if (item.kind === 'address') {
    const row = addresses.value.find((entry) =>
      [entry.name, entry.simple_address, entry.legal_address]
        .filter(Boolean)
        .some((name) => String(name).trim().toLowerCase() === value),
    )

    return Boolean(row && store.selectedAddresses.includes(row.address))
  }

  return false
}

async function loadSuggestions(term) {
  if (mediaFile.value) return

  try {
    const data = await fetchSearchSuggestions(term)

    // Пока шёл запрос, строку уже изменили (или приложили файл) — старые
    // подсказки не показываем.
    if (mediaFile.value) return
    if (suggestionTerm() !== term) return

    const direct = (data.items || []).filter(
      (item) => !suggestionAlreadySelected(item),
    )

    // Конвертация раскладки работает ПАРАЛЛЕЛЬНО набору (владелец,
    // 20.11.2026): теги, найденные по перевёрнутому запросу, показываются
    // в общем списке рядом с прямыми, с пометкой «через раскладку».
    // Дубликаты прямых находок не повторяются.
    const layout = data.layout || null
    const layoutItems = ((layout && layout.items) || [])
      .filter((item) => !suggestionAlreadySelected(item))
      .filter(
        (item) =>
          !direct.some(
            (candidate) =>
              candidate.kind === item.kind
              && String(candidate.value).toLowerCase()
                === String(item.value).toLowerCase(),
          ),
      )
      .map((item) => ({ ...item, viaLayout: true }))

    const hint = reportHintFor(q.value)
    const merged = mergeSuggestions([...direct, ...layoutItems])

    suggestItems.value = hint ? [hint, ...merged] : merged
    suggestLayout.value = layout
    suggestOpen.value = Boolean(suggestItems.value.length || suggestLayout.value)
  } catch {
    const hint = reportHintFor(q.value)

    suggestItems.value = hint ? [hint] : []
    suggestLayout.value = null
    suggestOpen.value = Boolean(hint)
  }
}

function clearStructuredFilters() {
  selectedBrand.value = null
  selectedTag.value = null
  selectedCategory.value = null
}

async function clearStructuredAndApply() {
  clearStructuredFilters()
  await apply()
}

async function clearStructured(kind) {
  if (kind === 'brand') selectedBrand.value = null
  if (kind === 'tag') selectedTag.value = null
  if (kind === 'category') selectedCategory.value = null
  await apply()
}

async function pickSuggestion(item) {
  if (!item) return

  const kind = item.kind
  const value = item.value

  suggestOpen.value = false
  suggestItems.value = []
  suggestLayout.value = null
  suggestMuted = true

  if (kind === 'assistant') {
    q.value = value
    reportLocked.value = !mediaFile.value && String(value).startsWith(REPORT_PREFIX)
    return
  }

  if (reportMode.value) {
    // В режиме отчёта подсказка дописывается после фразы как уточнение,
    // а не превращается в структурный фильтр грида.
    q.value = REPORT_PREFIX + value
    return
  }

  // Подсказка — структурный выбор: свободный текст убираем, иначе «СТС»
  // найдёт ещё и «Ростсельмаш» подстрокой. Прежние теги при этом сохраняются:
  // новый выбор дополняет строку тегов, а не стирает её.
  q.value = ''

  if (kind === 'layout') {
    // The converted layout is still a text search.
    q.value = value
    await apply(value)
    return
  }

  // Подсказка склеена по значению (п. 4): «Байков» может быть клиентом,
  // брендом и тегом одновременно. Применяем ВСЕ роли, а не только первую —
  // иначе строка «тег · бренд» на деле фильтровала по тегу, и часть фото
  // пропадала (владелец, 29.10.2026).
  const kinds = Array.isArray(item.kinds) && item.kinds.length
    ? item.kinds
    : [kind]

  if (kinds.includes('client')) {
    if (!store.selectedClients.includes(value)) {
      store.selectedClients = [...store.selectedClients, value]
    }
  }

  if (kinds.includes('brand')) {
    selectedBrand.value = value
  }

  if (kinds.includes('tag')) {
    selectedTag.value = value
  }

  if (kinds.includes('category')) {
    selectedCategory.value = value
  }

  if (kinds.includes('address')) {
    const wanted = String(value || '').trim().toLowerCase()
    const found = addresses.value.find((entry) =>
      [entry.name, entry.address, entry.simple_address, entry.legal_address]
        .filter(Boolean)
        .some((candidate) => String(candidate).trim().toLowerCase() === wanted),
    )

    if (found) {
      // Адрес из поиска — одиночный выбор со сбросом прежнего состояния:
      // выбранный адрес подсвечивается в списке, грид показывает именно его.
      store.selectedAddresses = [found.address]
      store.selectedClients = []
      clearStructuredFilters()
    } else {
      // The panel keeps its own names (aliases/display names); if the exact
      // suggestion is not there, fall back to the text search rather than
      // leaving an empty grid.
      q.value = value
      await apply(value)
      return
    }
  } else if (
    !kinds.some((entry) =>
      ['client', 'brand', 'tag', 'category'].includes(entry),
    )
  ) {
    // Unknown kind: keep the old substring behaviour.
    q.value = value
    await apply(value)
    return
  }

  await apply()
}

function toggleValue(list, value) {
  const index = list.indexOf(value)
  if (index === -1) list.push(value)
  else list.splice(index, 1)
}

/**
 * Значения фильтра для строки панели.
 *
 * Строка — сторона: у неё может быть несколько поверхностей (`addr:<id>`),
 * и выбор должен отметить их все, иначе грид покажет только часть стороны.
 */
function addressValues(item) {
  const ids = Array.isArray(item?.ids) ? item.ids : []

  if (ids.length) return ids.map((value) => `addr:${value}`)

  return item?.address ? [item.address] : []
}

function isAddressItemActive(item) {
  const values = addressValues(item)

  return (
    values.length > 0
    && values.every((value) => store.selectedAddresses.includes(value))
  )
}

/** Клик по стороне в панели: отметить/снять все её поверхности. */
async function toggleAddressItem(item) {
  const values = addressValues(item)

  if (!values.length) return

  if (isAddressItemActive(item)) {
    store.selectedAddresses = store.selectedAddresses.filter(
      (value) => !values.includes(value),
    )
  } else {
    store.selectedAddresses = [...new Set([...store.selectedAddresses, ...values])]
  }

  await apply()
}

async function pickAddress(address) {
  // Выбор из отфильтрованного поиска заменяет только выбор АДРЕСОВ: клиенты,
  // бренд и тег должны остаться (фильтры складываются по OR).
  if (addressSearch.value.trim()) {
    store.selectedAddresses = [address]
    store.addressCollectionIds = []
    store.addressCollectionMembers = {}
    store.addressCollectionId = null
    store.addressCollectionValues = []
    store._syncCollectionId()
    addressSearch.value = ''
    await apply()
    return
  }

  toggleValue(store.selectedAddresses, address)
  await apply()
}

async function pickClient(client) {
  // Симметрично адресам: выбор клиента не стирает адреса/бренд/тег.
  if (clientSearch.value.trim()) {
    store.selectedClients = [client]
    store.clientCollectionIds = []
    store.clientCollectionMembers = {}
    store.clientCollectionId = null
    store.clientCollectionValues = []
    store._syncCollectionId()
    clientSearch.value = ''
    await apply()
    return
  }

  toggleValue(store.selectedClients, client)
  await apply()
}

// Бренд из панели — точный фильтр (как и подсказка главного поиска), но
// выбранные клиенты он не сбрасывает: в строке тегов видно оба фильтра.
async function pickBrand(brand) {
  const searching = Boolean(clientSearch.value.trim())
  const same = selectedBrand.value
    && String(selectedBrand.value).toLowerCase() === String(brand).toLowerCase()

  if (searching) {
    // Бренд дополняет выбранных клиентов (OR), а не заменяет их.
    selectedBrand.value = brand
    clientSearch.value = ''
    q.value = ''
  } else if (same) {
    selectedBrand.value = null
  } else {
    selectedBrand.value = brand
  }

  await apply()
}

// Подсветка в правом списке: клиенты — по выбору, бренды — по тегу «Бренд».
function isClientActive(item) {
  if (item.kind === 'brand') {
    return (
      Boolean(selectedBrand.value)
      && String(selectedBrand.value).toLowerCase()
        === String(item.value).toLowerCase()
    )
  }

  return store.selectedClients.includes(item.value)
}

async function resetAddressSelection() {
  // Пустой выбор = все адреса: фильтр по адресу просто не отправляется.
  store.selectedAddresses = []
  store.addressCollectionIds = []
  store.addressCollectionId = null
  store.addressCollectionValues = []
  store.addressCollectionMembers = {}
  store._syncCollectionId()
  await apply()
}

async function resetClientSelection() {
  // Пустой выбор = «все клиенты и бренды базы»: фильтр по клиенту/бренду
  // просто не отправляется. Поэтому отдельная кнопка «Все» не нужна.
  store.selectedClients = []
  selectedBrand.value = null
  store.clientCollectionIds = []
  store.clientCollectionId = null
  store.clientCollectionMembers = {}
  store.clientCollectionValues = []
  store._syncCollectionId()
  await apply()
}

async function reset(periodValue = 'week') {
  // Защита от bare @click="reset": Vue передаёт объектом события первым
  // аргументом, и без проверки в period попадал PointerEvent — выпадающий
  // список периода показывал «[object PointerEvent]» (владелец, 16.12.2026).
  if (
    typeof periodValue !== 'string'
    || !PERIODS.some((item) => item.value === periodValue)
  ) {
    periodValue = 'week'
  }

  const mediaJob = mediaJobId.value
  const manualJob = manualJobId.value

  // Сброс отменяет и незавершённые ИИ-поиски: их поздние результаты не
  // должны снова отфильтровать грид.
  mediaRun += 1
  manualRun += 1
  mediaJobId.value = null
  manualJobId.value = null
  mediaBusy.value = false
  mediaStage.value = ''
  stopQwenElapsed()

  if (mediaJob) cancelJob(mediaJob).catch(() => {})
  if (manualJob) cancelJob(manualJob).catch(() => {})
  if (manualOpen.value) await closeManual({ cancel: false })

  q.value = ''
  reportLocked.value = false
  // Кнопка «Сбросить фильтры» возвращает период «За неделю»; переход в
  // «Избранное» передаёт 'all' — даты за всё время (владелец, 20.11.2026).
  period.value = periodValue
  dateMode.value = 'capture'
  customFrom.value = null
  customTo.value = null
  store.resetSelectionFilters()
  store.clearFavoritesMode()
  clearStructuredFilters()
  addressSearch.value = ''
  clientSearch.value = ''
  suggestOpen.value = false
  suggestItems.value = []
  suggestLayout.value = null
  suggestMuted = false
  hadSearchTerm = false
  mediaFile.value = null
  mediaHashMatches.value = []
  mediaVisualMatches.value = []
  // Сам reset корзину выделенных фото не трогает: она живёт отдельно
  // от фильтров. Снять выделение — объединённая кнопка «Обновить» ниже.
  await apply()
}

async function refreshGrid() {
  if (assistantActive.value) return

  // Одна кнопка вместо прежних двух («Обновить» + «Сбросить фильтры»,
  // владелец, 16.12.2026): сброс фильтров/периода и поиска, снятие
  // выделения фото и обновление списка в одно нажатие.
  store.clearSelection()
  await reset('week')
  // Список мог остаться прокрученным глубоко вниз: после обновления он
  // открывался «в середине», хотя данные уже другие.
  scrollToTop()
}

// ---- smart search by an uploaded photo ----

function pickMedia() {
  // Гость не имеет searches:write — поиск по файлу ему недоступен.
  if (!canSearchMedia.value || mediaBusy.value || assistantActive.value) return

  mediaInput.value?.click()
}

// ---- ручной режим: модалка с превью, метаданными и правкой полей QWEN ----
const autoMode = ref(true) // галочка «Авто» активна по умолчанию
const manualOpen = ref(false)
const manualStage = ref('idle') // idle | describing | ready | searching
const manualJobId = ref(null)
const manualFile = ref(null)
const manualMeta = ref(null)
const manualPreviewUrl = ref(null)
const manualModel = ref('')
const manualFields = ref({ description: '', client: '', brand: '', category: '', tags: '' })
const manualIsVideo = ref(false)
const manualVideoRef = ref(null)
const manualDuration = ref(0)
const manualResolution = ref('')
const manualCodec = ref('')
const manualFrameSec = ref(0)

function onMediaChosen(event) {
  const [file] = Array.from(event.target.files || [])
  event.target.value = '' // allow re-picking the same file

  if (assistantActive.value) return

  if (suggestTimer !== null) {
    window.clearTimeout(suggestTimer)
    suggestTimer = null
  }

  if (file) {
    // A media query and a text query are mutually exclusive: убираем и уже
    // применённый текстовый фильтр, иначе поиск по файлу молча сузится им.
    q.value = ''
    apply('')
  }

  if (autoMode.value) {
    mediaFile.value = file || null
    reportLocked.value = false

    if (mediaFile.value) {
      // Единственная допустимая фраза при приложенном файле.
      suggestItems.value = [{ kind: 'assistant', value: REPORT_MEDIA_PHRASE }]
      suggestLayout.value = null
      suggestOpen.value = true
    }
  } else if (file) {
    openManual(file)
  }
}

function openManual(file) {
  manualFile.value = file
  manualStage.value = 'idle'
  manualFields.value = { description: '', client: '', brand: '', category: '', tags: '' }
  manualMeta.value = { sizeMb: (file.size / 1048576).toFixed(1), date: new Date(file.lastModified).toLocaleString() }
  manualIsVideo.value = file.type.startsWith('video/')
  manualDuration.value = 0
  manualResolution.value = ''
  manualCodec.value = ''
  manualFrameSec.value = 0
  // И фото, и видео показываются из локального файла (без сервера).
  manualPreviewUrl.value = manualIsVideo.value || file.type.startsWith('image/')
    ? URL.createObjectURL(file)
    : null
  manualOpen.value = true

  fetchQwenSettings()
    .then((data) => { manualModel.value = data?.model || '' })
    .catch(() => { manualModel.value = '' })
}

// Длительность и разрешение берём из локального <video> сразу.
function onVideoMeta(event) {
  manualDuration.value = Math.round(event.target.duration || 0)
  manualResolution.value = `${event.target.videoWidth}×${event.target.videoHeight}`
}

function onVideoSeek(event) {
  // Слайдер двигает сам плеер, чтобы кадр было видно.
  if (manualDuration.value) event.target.currentTime = manualFrameSec.value
}

function seekToFrame() {
  const el = manualVideoRef.value
  if (el) el.currentTime = manualFrameSec.value
}

async function closeManual({ cancel = true } = {}) {
  // @hide срабатывает и после программного закрытия — второй раз не работаем.
  if (!manualOpen.value && !manualJobId.value && !manualPreviewUrl.value) {
    return
  }

  // Закрытие во время описания ИЛИ поиска отменяет job и делает
  // поздний ответ недействительным.
  const jobId = manualJobId.value
  manualRun += 1

  if (cancel && jobId) {
    try { await cancelJob(jobId) } catch { /* best-effort */ }
  }

  stopQwenElapsed()
  manualJobId.value = null
  manualStage.value = 'idle'
  manualOpen.value = false
  if (manualPreviewUrl.value) URL.revokeObjectURL(manualPreviewUrl.value)
  manualPreviewUrl.value = null
  manualFile.value = null
}

function onPreviewLoad(event) {
  if (!manualMeta.value) return
  manualMeta.value = { ...manualMeta.value, width: event.target.naturalWidth, height: event.target.naturalHeight }
}

async function runDescribe() {
  if (!manualFile.value || manualStage.value === 'describing') return
  const run = ++manualRun
  stopQwenElapsed()
  qwenElapsedSeconds.value = 0
  manualStage.value = 'describing'

  try {
    const frameSeconds = manualIsVideo.value ? manualFrameSec.value : null
    const upload = await describeMediaSearch(manualFile.value, frameSeconds)

    if (run !== manualRun) {
      if (upload?.job_id) cancelJob(upload.job_id).catch(() => {})
      return
    }

    const { job_id: jobId } = upload
    manualJobId.value = jobId
    if (upload?.media?.codec) manualCodec.value = upload.media.codec
    let job = null
    for (let i = 0; i < 60; i += 1) {
      await new Promise((resolve) => setTimeout(resolve, 1500))
      if (run !== manualRun) return
      job = await fetchMediaSearchJob(jobId)
      if (run !== manualRun) return

      if (job.status === 'RUNNING') {
        if (job.progress?.stage === 'готово') {
          stopQwenElapsed()
        } else {
          manualQwenRunning.value = true
          startQwenElapsed()
        }
      }
      if (['DONE', 'FAILED', 'CANCELLED'].includes(job.status)) break
    }
    if (run !== manualRun) return
    stopQwenElapsed()
    manualJobId.value = null
    if (!job || job.status !== 'DONE') {
      manualStage.value = 'idle'
      Notify.create({ type: 'negative', message: `Описание: ${job ? job.status : 'таймаут'}` })
      return
    }
    const qwen = (job.result && job.result.qwen) || {}
    manualFields.value = {
      description: qwen.description || '',
      client: qwen.client || '',
      brand: qwen.brand || '',
      category: qwen.category || '',
      tags: Array.isArray(qwen.tags) ? qwen.tags.join(', ') : '',
    }
    manualStage.value = 'ready'
  } catch (err) {
    if (run !== manualRun) return
    stopQwenElapsed()
    manualStage.value = 'idle'
    Notify.create({ type: 'negative', message: err.message })
  }
}

// Теги вводятся строкой через запятую; пустые/дубли отбрасываются.
const manualTags = computed(() =>
  String(manualFields.value.tags || '')
    .split(',')
    .map((tag) => tag.trim())
    .filter((tag, index, all) => tag && all.indexOf(tag) === index),
)

// Пустой запрос сервер отвергает (422) — не даём нажать «Поиск» зря.
const manualHasTerms = computed(() => Boolean(
  manualFields.value.description?.trim()
  || manualFields.value.client?.trim()
  || manualFields.value.brand?.trim()
  || manualFields.value.category?.trim()
  || manualTags.value.length,
))

async function runManualSearch() {
  if (manualStage.value === 'searching') return
  const run = ++manualRun
  manualStage.value = 'searching'

  try {
    const fields = manualFields.value
    const tags = manualTags.value
    const { job_id: jobId } = await searchByQuery({
      q: fields.description || null,
      client: fields.client || null,
      brand: fields.brand || null,
      category: fields.category || null,
      tags: tags.length ? tags : null,
    })
    manualJobId.value = jobId

    if (run !== manualRun) {
      cancelJob(jobId).catch(() => {})
      manualJobId.value = null
      return
    }

    let job = null
    for (let i = 0; i < 40; i += 1) {
      await new Promise((resolve) => setTimeout(resolve, 1000))
      if (run !== manualRun) return
      job = await fetchMediaSearchJob(jobId)
      if (run !== manualRun) return
      if (['DONE', 'FAILED', 'CANCELLED'].includes(job.status)) break
    }

    if (!job || job.status !== 'DONE') {
      if (run !== manualRun) return
      manualStage.value = 'ready'
      Notify.create({ type: 'negative', message: `Поиск: ${job ? job.status : 'таймаут'}` })
      return
    }

    if (run !== manualRun) return
    const ids = (job.result && job.result.photo_ids) || []
    Notify.create({
      type: 'info',
      message: `ИИ-поиск: найдено ${ids.length}`,
    })
    await store.applyNlResults(ids, jobId)
    closeManual({ cancel: false })
  } catch (err) {
    if (run !== manualRun) return
    manualStage.value = 'ready'
    Notify.create({ type: 'negative', message: err.message })
  }
}


async function clearMedia() {
  if (assistantActive.value) return

  const jobId = mediaJobId.value

  // Убираем файл вместе с его поиском: поздний ответ не должен вернуть ids.
  mediaRun += 1
  mediaJobId.value = null
  mediaBusy.value = false
  mediaStage.value = ''
  mediaFile.value = null
  mediaHashMatches.value = []
  mediaVisualMatches.value = []
  suggestOpen.value = false
  suggestItems.value = []
  suggestLayout.value = null
  stopQwenElapsed()

  if (jobId) {
    try { await cancelJob(jobId) } catch { /* best-effort */ }
  }

  await store.applyNlResults([])
}

async function runMediaSearch() {
  if (!mediaFile.value || mediaBusy.value) return

  // С фразой отчёта кнопка запускает отчёт (похожие + период из фильтра),
  // без неё — обычный ИИ-поиск по файлу.
  if (isReportPhrase(q.value)) {
    await startAssistantReport({ media: true })
    return
  }

  const run = ++mediaRun

  stopQwenElapsed()
  mediaBusy.value = true
  mediaStage.value = 'queued'

  try {
    const { job_id: jobId } = await searchByMedia(mediaFile.value)

    if (run !== mediaRun) {
      cancelJob(jobId).catch(() => {})
      return
    }

    mediaJobId.value = jobId

    let job = null

    // QWEN needs a few seconds per image; poll until the worker publishes it.
    for (let i = 0; i < 60; i += 1) {
      await new Promise((resolve) => setTimeout(resolve, 1500))
      if (run !== mediaRun) return
      job = await fetchMediaSearchJob(jobId)
      if (run !== mediaRun) return

      if (job.status === 'RUNNING') {
        if (job.progress?.stage === 'готово') {
          mediaStage.value = 'search'
          stopQwenElapsed()
        } else {
          mediaStage.value = 'qwen'
          startQwenElapsed()
        }
      }
      if (['DONE', 'FAILED', 'CANCELLED'].includes(job.status)) break
    }

    if (run !== mediaRun) return

    if (!job || job.status === 'CANCELLED') {
      Notify.create({ type: 'info', message: 'Поиск остановлен' })
      return
    }

    if (job.status !== 'DONE') {
      Notify.create({
        type: 'negative',
        message: `ИИ-поиск: ${job ? job.status : 'таймаут'}`,
      })
      return
    }

    const result = job.result || {}
    const ids = result.photo_ids || []
    const truncated = result.truncated
    const described = result.qwen && result.qwen.description
    mediaHashMatches.value = result.hash_matches || []
    mediaVisualMatches.value = result.visual_matches || []
    mediaVisualError.value = result.visual_error || ''

    Notify.create({
      type: truncated ? 'warning' : 'info',
      message:
        truncated
          ? `ИИ-поиск: найдено ${ids.length} (достигнут защитный предел)`
          : `ИИ-поиск: найдено ${ids.length}${
              described ? ` — «${described}»` : ''
            }`,
    })

    await store.applyNlResults(ids, jobId)
  } catch (err) {
    if (run === mediaRun) {
      Notify.create({ type: 'negative', message: err.message })
    }
  } finally {
    // Новый запуск/очистка уже сменили состояние — не трогаем его.
    if (run === mediaRun) {
      stopQwenElapsed()
      mediaBusy.value = false
      mediaJobId.value = null
      mediaStage.value = ''
    }
  }
}

async function stopMediaSearch() {
  const jobId = mediaJobId.value

  // Останавливаем и текущий опрос сразу, не дожидаясь статуса CANCELLED.
  mediaRun += 1
  stopQwenElapsed()
  mediaBusy.value = false
  mediaJobId.value = null
  mediaStage.value = ''

  if (!jobId) return

  try {
    await cancelJob(jobId)
    Notify.create({ type: 'info', message: 'Поиск остановлен' })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  }
}

// ---- ИИ-отчёт по фразе (dry-run) -------------------------------------

const REPORT_PHRASE_RE = /собери[\s\S]*фотоотч[её]т/i

function isReportPhrase(text) {
  return REPORT_PHRASE_RE.test(String(text || ''))
}

function assistantStageText(job) {
  const stage = job && job.progress ? job.progress.stage : ''

  if (!job) return 'Собираю отчёт…'
  if (job.status === 'PENDING') return 'Собираю отчёт: в очереди…'
  if (job.status === 'RUNNING') {
    return stage ? `Собираю отчёт: ${stage}…` : 'Собираю отчёт…'
  }
  return ''
}

function onAssistantCopy(event) {
  if (assistantActive.value) event.preventDefault()
}

function finishAssistant() {
  assistantActive.value = false
  assistantJobId = null
  assistantStatus.value = ''
  q.value = assistantSavedQuery
}

async function startAssistantReport({
  query = '',
  media = false,
  client = null,
  brand = null,
  tag = null,
  dateFrom = null,
  dateTo = null,
} = {}) {
  if (assistantActive.value) return

  const run = ++assistantRun
  assistantSavedQuery = q.value
  assistantCaption.value = ''
  assistantActive.value = true
  assistantStatus.value = media
    ? 'Собираю отчёт по этому файлу…'
    : 'Собираю отчёт: разбираю запрос…'

  try {
    let jobId

    if (media) {
      const [mediaFrom, mediaTo] = currentDates()
      const data = await enqueueAssistantReportMedia(mediaFile.value, {
        dateFrom: mediaFrom,
        dateTo: mediaTo,
      })
      jobId = data.job_id
    } else {
      const data = await enqueueAssistantReport(query, {
        client,
        brand,
        tag,
        dateFrom,
        dateTo,
      })
      jobId = data.job_id
    }

    if (run !== assistantRun) {
      cancelJob(jobId).catch(() => {})
      return
    }

    assistantJobId = jobId

    let job = null

    for (let i = 0; i < 600; i += 1) {
      await new Promise((resolve) => setTimeout(resolve, 800))
      if (run !== assistantRun) return
      job = await fetchAssistantReport(jobId)
      if (run !== assistantRun) return

      const text = assistantStageText(job)
      if (text) assistantStatus.value = text
      if (['DONE', 'FAILED', 'CANCELLED'].includes(job.status)) break
    }

    if (run !== assistantRun) return

    if (!job || ['PENDING', 'RUNNING'].includes(job.status)) {
      cancelJob(jobId).catch(() => {})
      assistantCaption.value = 'Ошибка: превышено время ожидания'
      return
    }

    if (job.status === 'CANCELLED') {
      assistantCaption.value = 'Остановлено'
      return
    }

    if (job.status !== 'DONE') {
      assistantCaption.value = `Ошибка: ${
        (job && job.error_message) || (job && job.status) || 'таймаут'
      }`
      return
    }

    const result = job.result || {}
    assistantCaption.value = `Найдено ${result.count || 0} фото (dry-run)`
    await store.applyNlResults(result.photo_ids || [], jobId)
  } catch (err) {
    if (run === assistantRun) {
      assistantCaption.value = `Ошибка: ${err.message}`
      Notify.create({ type: 'negative', message: err.message })
    }
  } finally {
    if (run === assistantRun) finishAssistant()
  }
}

async function stopAssistantReport() {
  const jobId = assistantJobId

  assistantRun += 1
  assistantCaption.value = 'Остановлено'
  finishAssistant()

  if (!jobId) return

  try {
    await cancelJob(jobId)
  } catch {
    // Задача уже завершилась сама.
  }
}

async function openBucketDialog(scope = 'addresses') {
  const values =
    scope === 'clients' ? store.selectedClients : store.selectedAddresses

  if (!values.length) {
    Notify.create({
      type: 'info',
      message:
        scope === 'clients'
          ? 'Сначала отметьте клиентов в правой панели'
          : 'Сначала отметьте адреса в левой панели',
    })
    return
  }

  bucketScope.value = scope
  await store.loadCollections()
  bucketId.value = null
  newName.value = ''
  bucketOpen.value = true
}

async function saveToBucket() {
  const name = newName.value.trim()

  if (!bucketId.value && !name) {
    Notify.create({ type: 'warning', message: 'Введите название подборки' })
    return
  }

  await bucketRun(async () => {
    try {
      await store.saveSelectionAsCollection({
        name,
        scope: bucketScope.value,
        collectionId: bucketId.value || null,
      })

      Notify.create({ type: 'positive', message: 'Подборка сохранена' })
      bucketOpen.value = false
    } catch (err) {
      Notify.create({ type: 'negative', message: err.message })
    }  })
}

// ---- подпись плитки ----

/** Дата съёмки как «17.07.2025» (пустая строка, если её нет). */
function tileDate(photo) {
  const value = photo && photo.taken_at

  if (!value) return ''

  const [date] = String(value).split(/[T ]/)
  const [year, month, day] = date.split('-')

  return year && month && day ? `${day}.${month}.${year}` : date
}

/** Вес файла в мегабайтах, одна цифра после запятой. */
function tileSize(photo) {
  const bytes = Number(photo && photo.size_bytes)

  if (!bytes) return ''

  return `${(bytes / 1024 / 1024).toFixed(1)} МБ`
}

/** «дата · вес» одной строкой; пусто, когда нет ни того, ни другого. */
/** Время съёмки ЧЧ:ММ:СС для плитки. */
function tileTime(photo) {
  const value = photo && photo.taken_at

  if (!value) return ''

  const [, time = ''] = String(value).split(/[T ]/)

  return time.slice(0, 8)
}

function tileMeta(photo) {
  return [tileDate(photo), tileTime(photo)].filter(Boolean).join(' · ')
}

/** «клиент · бренд» для карточки; пусто, когда описания ещё нет. */
/**
 * Клиент и бренд для подписи.
 *
 * Категория подставляется только когда не распознаны ОБА: если известен
 * клиент или бренд, прочерк на месте второго честнее подмены.
 */
function clientBrandDuplicates(photo) {
  const client = String(photo?.client || '').trim()
  const brand = String(photo?.brand || '').trim()
  return Boolean(client && brand && client.toLocaleLowerCase() === brand.toLocaleLowerCase())
}

function clientBrand(photo) {
  if (photo?.client || photo?.brand) {
    const client = String(photo?.client || '').trim()
    const brand = String(photo?.brand || '').trim()
    if (client && brand && client.toLocaleLowerCase() === brand.toLocaleLowerCase()) {
      return client
    }
    return [client, brand].filter(Boolean).join(', ')
  }

  return photo?.category || ''
}

// Подписи плитки считаются один раз на список, а не по два-три раза на
// карточку в шаблоне: на длинном списке это заметная работа на каждой
// отрисовке. Карта пересобирается только когда меняется сам список.
const tileCaptions = computed(() => {
  const captions = new Map()

  for (const photo of sortedItems.value) {
    captions.set(photo.photo_id, {
      meta: tileMeta(photo),
      clientBrand: clientBrand(photo),
    })
  }

  return captions
})

function tileCaption(photo) {
  return tileCaptions.value.get(photo.photo_id) || { meta: '', clientBrand: '' }
}

// Адрес на плитке — тот же определившийся адрес, что виден в превью:
// распознанный (address), ручной override (legal/simple_address без
// address) или определившийся по DINO-гибриду (suggested_address).
// «Требует проверки» в гриде не пишем; если адреса нет вовсе — строки нет.
function tileAddress(photo) {
  const legal = photo?.legal_address || ''
  const simple = photo?.simple_address || ''
  if (display.tileShowAddressName) {
    return simple || legal || photo?.address || photo?.suggested_address || ''
  }
  return legal || simple || photo?.address || photo?.suggested_address || ''
}

function tileAddressTooltip(photo) {
  if (!photo) return ''
  const legal = photo.legal_address || ''
  const simple = photo.simple_address || ''
  if (legal && simple && legal !== simple) {
    return display.tileShowAddressName ? legal : simple
  }
  if (simple && photo.address && simple !== photo.address) {
    return photo.address
  }
  if (
    !photo.address
    && !legal
    && !simple
    && photo.suggested_address
  ) {
    return 'Определился по DINO-гибриду (ниже порога уверенности)'
  }
  return ''
}

/** Подпись собрана из категории: не распознаны ни клиент, ни бренд. */
function clientBrandFromCategory(photo) {
  return Boolean(photo?.category) && !photo?.client && !photo?.brand
}

/** Категория вместо пустых клиента и бренда (для карточки фото). */
function categoryInsteadOfClientBrand(qwen) {
  return Boolean(qwen?.category) && !qwen?.client && !qwen?.brand
}

// Значок QWEN на плитке/в списке: зелёный — описание есть, оранжевый —
// в очереди/процессе, красный — ошибка, серый — описания ещё нет.
// Значок QWEN внизу плитки: цвет говорит и о состоянии, и об источнике
// описания (владелец, 21.11.2026): красный — ошибка, оранжевый — в процессе,
// серый — описания нет, зелёный — читали кропы щита, голубой — полный кадр.
function qwenColor(photo) {
  if (photo?.qwen_status === 'FAILED') return 'negative'
  if (photo?.qwen_status === 'PENDING' || photo?.qwen_status === 'RUNNING') {
    return 'orange'
  }
  if (!photo?.qwen_described) return 'grey'

  // Источник описания приходит из API (`qwen_source`): 'crop' — модель
  // разбирала вырезанный щит, 'full' — полный кадр (щита не было или кроп
  // оказался пустым).
  return photo.qwen_source === 'crop' ? 'positive' : 'light-blue'
}

function plateHint(photo) {
  const number = photo?.plate_number || '—'
  if (!number || number === '—') return 'Номер таблички не прочитан'
  const address = photo?.plate_address_name
  return address
    ? `Номер таблички ${number} → ${address}`
    : `Номер таблички ${number} — адрес не найден`
}

function qwenHint(photo) {
  if (photo?.qwen_status === 'FAILED') return 'QWEN: ошибка'
  if (photo?.qwen_status === 'PENDING') return 'QWEN: в очереди'
  if (photo?.qwen_status === 'RUNNING') return 'QWEN: распознаётся'

  if (photo?.qwen_described) {
    return photo.qwen_source === 'crop'
      ? 'QWEN: описание по кропам щита'
      : 'QWEN: описание по полному кадру'
  }

  return 'QWEN: описания нет'
}

// ZIP: one server-built archive instead of a file per photo.
const zipBusy = ref(false)

// Сколько идентификаторов спрашивать за раз. Сервер ограничивает `limit`
// сотней (`Query(50, ge=1, le=100)` в /v1/photos), поэтому запрос с двумя
// сотнями отвечал 422 — ошибка глушилась, и незагруженные выбранные фото
// сохранялись как photo.jpg. `max_length=200` в том же обработчике относится
// к числу идентификаторов, а не к странице, — отсюда и путаница.
const IDS_CHUNK = 100

/**
 * Карточки выделенных фото, включая те, что не загружены в грид.
 *
 * Имя файла берётся из карточки, а у незагруженных её нет — получался
 * `photo.jpg` для всех. Спрашиваем имена у сервера по идентификаторам.
 * Неудача не ломает скачивание (архив всё равно соберётся), но и не молчит:
 * молчание как раз и скрывало ответ 422.
 */
async function photosForSelection(ids) {
  const known = new Map(items.value.map((photo) => [photo.photo_id, photo]))
  const missing = ids.filter((id) => !known.has(id))
  let failed = 0

  for (let start = 0; start < missing.length; start += IDS_CHUNK) {
    const chunk = missing.slice(start, start + IDS_CHUNK)

    try {
      const data = await fetchPhotos({ ids: chunk, limit: chunk.length })

      for (const photo of data.items || []) known.set(photo.photo_id, photo)
    } catch {
      failed += chunk.length
    }
  }

  if (failed) {
    Notify.create({
      type: 'warning',
      message:
        `Не удалось получить имена для ${failed} фото — они сохранятся как photo.jpg. ` +
        'Обновите страницу и повторите.',
    })
  }

  return known
}

/** Выделить все загруженные фото текущего фильтра. */
function selectAllLoaded() {
  const next = new Set(store.selected)
  for (const item of store.items) {
    if (item?.photo_id) next.add(item.photo_id)
  }
  store.selected = [...next]
}

async function downloadZip() {
  if (!store.selectedCount) return

  zipBusy.value = true

  try {
    // Do not name this local `items`: it would shadow the loaded photo list
    // (`items.value`) used in the initializer and hit its temporal dead zone.
    const selectedIds = [...store.selected]
    const known = await photosForSelection(selectedIds)

    const archiveItems = selectedIds.map((photoId, index) => ({
      photo_id: photoId,
      // The same name the single-file download would use; the position in
      // the batch is the iteration for files whose name carries none.
      name: downloadFileName(
        known.get(photoId) || { photo_id: photoId },
        display.downloadNameMode,
        index + 1,
      ),
    }))

    await downloadArchive(archiveItems)

    Notify.create({
      type: 'positive',
      message: `Архив собран: ${archiveItems.length} фото`,
    })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    zipBusy.value = false
  }
}

async function downloadSelected() {
  if (!store.selectedCount) {
    Notify.create({ type: 'info', message: 'Сначала выберите фото' })
    return
  }

  await downloadRun(async () => {
    // Одно недоступное фото не должно останавливать выгрузку остальных:
    // пропускаем его, считаем и сообщаем в конце.
    const skipped = []

    // Имена берём у сервера одной пачкой: у карточек, не загруженных в грид,
    // их иначе нет, и файл сохранялся как photo.jpg.
    const known = await photosForSelection([...store.selected])

    for (const [index, photoId] of [...store.selected].entries()) {
      // Use the real file name, not the PH_… id (item 11 of the UI backlog);
      // the name follows the display settings (item 11b).
      const photo = known.get(photoId)
      try {
        await downloadAuthenticated(
          originalUrl(photoId),
          downloadFileName(
            photo || { photo_id: photoId },
            display.downloadNameMode,
            index + 1,
          ),
        )
      } catch {
        skipped.push(photo?.filename || photoId)
      }
    }

    if (skipped.length) {
      Notify.create({
        type: 'warning',
        message:
          `Пропущено фото без доступного оригинала: ${skipped.length} ` +
          `(${skipped.slice(0, 3).join(', ')}${skipped.length > 3 ? '…' : ''}). ` +
          'Их записи и превью сохранены.',
      })
    }  })
}

// Постепенная подгрузка: следующий лист запрашивается при прокрутке, а если
// текущие карточки не создали полосу прокрутки — автоматически добираем страницы.
let pageLoadPromise = null
let gridFillPromise = null

async function loadNextPhotoPage() {
  if (pageLoadPromise) return pageLoadPromise
  if (!store.hasMore || store.loading) return false

  const previousCount = items.value.length
  const previousCursor = store.nextCursor

  pageLoadPromise = (async () => {
    await store.loadPage()
    await nextTick()

    return (
      items.value.length > previousCount
      && store.nextCursor !== previousCursor
    )
  })()

  try {
    return await pageLoadPromise
  } finally {
    pageLoadPromise = null
  }
}

async function fillGridUntilScrollable() {
  if (gridFillPromise) return gridFillPromise

  gridFillPromise = (async () => {
    await nextTick()

    while (store.hasMore && !store.loading && !error.value) {
      const el = gridScrollEl.value
      // Hidden/not-yet-laid-out containers have no measurable viewport. Do not
      // drain every page just because both scroll metrics are zero.
      if (!el || el.clientHeight <= 0 || el.scrollHeight > el.clientHeight + 1) break

      const advanced = await loadNextPhotoPage()
      if (!advanced) break
    }
  })().finally(() => {
    gridFillPromise = null
  })

  return gridFillPromise
}

// Появление самого элемента грида: первый watch ниже мог сработать, пока
// контейнера ещё не было в DOM, и автодобор молча останавливался.
watch(gridScrollEl, (el) => {
  if (el && store.hasMore) void fillGridUntilScrollable()
})

// Pinia exposes page completion as items/cursor plus loading=false. Run after
// DOM patch so scrollHeight reflects the newly rendered cards. This also covers
// initial load and every filter/collection refresh without depending on scroll.
watch(
  () => [items.value.length, store.nextCursor, loading.value],
  ([, , isLoading]) => {
    if (!isLoading && store.hasMore) void fillGridUntilScrollable()
  },
  { flush: 'post' },
)

async function onGridScroll(event) {
  const el = event.target
  if (!(el instanceof HTMLElement)) return

  // When the user reaches the end, keep loading until there is meaningful
  // scroll room; a single appended page may still leave the viewport at bottom.
  while (
    store.hasMore
    && el.scrollTop + el.clientHeight >= el.scrollHeight - 600
  ) {
    const advanced = await loadNextPhotoPage()
    if (!advanced) break
  }
}

async function loadMorePhotos() {
  await loadNextPhotoPage()
  await fillGridUntilScrollable()
}

// ---- ручное исправление юридического адреса -------------------------------

const addressEditOpen = ref(false)
const addressOptions = ref([])
const addressChoice = ref(null)
const addressSaving = ref(false)

function addressLabel(item) {
  const legal = item.legal_address || ''
  const simple = item.simple_address || ''

  if (legal && simple && simple !== legal) return `${legal} · ${simple}`

  return legal || simple || item.address
}

async function openAddressEditor() {
  addressChoice.value = details.value?.address_override?.address_id || null
  addressEditOpen.value = true

  try {
    const data = await fetchAddressDirectory()
    addressOptions.value = (data.items || [])
      .filter((item) => item.active)
      .map((item) => ({ address_id: item.address_id, label: addressLabel(item) }))
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  }
}

/**
 * Bring the grid row and both facets up to date after an address change.
 *
 * A full refresh is needed only when the address is part of the active
 * filter (the photo may leave/enter the filtered set). Otherwise the loaded
 * row is updated in place, so lazily loaded pages and scroll survive.
 */
async function applyAddressChange(photoId) {
  if (current.value?.photo_id === photoId) {
    await loadDetails(current.value)

    if (details.value?.photo) {
      store.updateLoadedPhoto(details.value.photo)
    }
  } else {
    const data = await fetchPhotoDetails(photoId).catch(() => null)

    if (data?.photo) store.updateLoadedPhoto(data.photo)
  }

  // Утверждённое совпадение должно сразу изменить и панель адресов, и
  // текущую выдачу: фото не остаётся в старой корзине/адресе до перезагрузки.
  await store.loadAddresses()
  await store.loadClients()
  await store.refresh()
  await store.loadAddresses()
}

async function saveAddressOverride() {
  if (!current.value || !addressChoice.value || addressSaving.value) return

  addressSaving.value = true
  const photoId = current.value.photo_id

  try {
    await setPhotoAddressOverride(photoId, addressChoice.value)
    Notify.create({ type: 'positive', message: 'Юридический адрес обновлён' })
    addressEditOpen.value = false
    await applyAddressChange(photoId)
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    addressSaving.value = false
  }
}

async function resetAddressOverride() {
  if (!current.value || addressSaving.value) return

  addressSaving.value = true
  const photoId = current.value.photo_id

  try {
    await clearPhotoAddressOverride(photoId)
    Notify.create({ type: 'info', message: 'Исправление снято' })
    addressEditOpen.value = false
    await applyAddressChange(photoId)
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    addressSaving.value = false
  }
}

// ---- ручная правка текстового описания QWEN -------------------------------

const qwenEditOpen = ref(false)
const qwenEditSaving = ref(false)
const qwenEditFields = ref({
  description: '',
  client: '',
  brand: '',
  category: '',
  tags: '',
})

function openQwenEditor() {
  const meta = qwen.value || {}

  qwenEditFields.value = {
    description: meta.description || '',
    client: meta.client || '',
    brand: meta.brand || '',
    category: meta.category || '',
    tags: Array.isArray(meta.tags) ? meta.tags.join(', ') : '',
  }

  qwenEditOpen.value = true
}

const QWEN_FIELD_LABELS = {
  description: 'Описание',
  client: 'Клиент',
  brand: 'Бренд',
  tags: 'Теги',
}

async function saveQwenEditor() {
  if (!current.value || qwenEditSaving.value) return

  // Список запрещённых слов читаем перед сохранением: ручная правка идёт
  // мимо обработки QWEN, и такие слова не должны попасть в карточку.
  const forbidden = await loadForbiddenWords()
  const hits = forbiddenFieldHits(qwenEditFields.value, forbidden)

  if (hits.length) {
    Notify.create({
      type: 'warning',
      message:
        `Запрещённое к выдаче слово «${hits[0].word}» в поле ` +
        `«${QWEN_FIELD_LABELS[hits[0].field] || hits[0].field}» — уберите его`,
    })
    return
  }

  qwenEditSaving.value = true

  try {
    const fields = qwenEditFields.value
    const tags = fields.tags
      .split(',')
      .map((tag) => tag.trim())
      .filter(Boolean)

    await savePhotoQwenText(current.value.photo_id, {
      description: fields.description || null,
      client: fields.client || null,
      brand: fields.brand || null,
      category: fields.category || null,
      tags,
    })

    Notify.create({ type: 'positive', message: 'Описание сохранено' })
    qwenEditOpen.value = false
    await loadDetails(current.value)
    await store.syncLoaded()
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    qwenEditSaving.value = false
  }
}

// Каждый open() получает номер: поздний ответ от предыдущего фото не должен
// перезаписать details уже открытого (иначе редактор сохранит чужие поля).
let detailsRequest = 0

async function loadDetails(photo) {
  const request = ++detailsRequest
  const photoId = photo.photo_id

  try {
    const data = await fetchPhotoDetails(photoId)

    if (request !== detailsRequest || current.value?.photo_id !== photoId) return
    details.value = data
  } catch (err) {
    if (request === detailsRequest && current.value?.photo_id === photoId) {
      Notify.create({ type: 'negative', message: err.message })
    }
  }

  // История — вспомогательный блок: её отсутствие не должно ломать карточку.
  try {
    const items = (await fetchQwenHistory(photoId, 10)).items || []

    if (request !== detailsRequest || current.value?.photo_id !== photoId) return
    qwenHistory.value = items
  } catch {
    if (request === detailsRequest && current.value?.photo_id === photoId) {
      qwenHistory.value = []
    }
  }
}

async function open(photo) {
  current.value = photo
  details.value = null
  qwenHistory.value = []
  originalStatus.value = null
  viewerOpen.value = true
  detailsLoading.value = true
  loadOriginalStatus(photo)

  try {
    await loadDetails(photo)
  } finally {
    if (current.value?.photo_id === photo.photo_id) detailsLoading.value = false
  }
}

/**
 * Похожие фото (CLIP по кропам щитов): берём первый кроп фото,
 * показываем сетку совпадений. Диапазон дат съёмки переключается в шапке;
 * отмеченные чекбоксами фото уходят в «Избранное» грида.
 */
async function openSimilar(photo) {
  // Индекс «Похожих» строится по кропам щитов. Без кропа сервер ответит 404,
  // поэтому кнопки погашены, а здесь — та же защита для меню и просмотрщика:
  // лучше подсказка, чем красная ошибка (владелец, 21.11.2026).
  if (!photo?.has_billboard_crop) {
    Notify.create({
      type: 'info',
      message: 'Щит на фото не найден — искать похожие не по чему',
    })
    return
  }

  similarPhotoId.value = photo.photo_id
  similarItems.value = []
  similarChecked.value = {}
  similarZoom.value = null
  similarFavNaming.value = false
  similarFavName.value = defaultFavoriteName()
  similarHasMore.value = true
  similarTotal.value = null
  similarLoadingMore.value = false
  similarOpen.value = true
  await loadSimilar()
}

async function loadSimilar() {
  const requestSeq = ++similarRequestSeq
  similarLoading.value = true
  similarLoadingMore.value = false
  similarHasMore.value = true
  similarTotal.value = null
  similarItems.value = []

  try {
    // Первая страница; остальные догружаются по скроллу. Предел выдачи
    // настраивается сервером (SCENE_VISUAL_TOP_K / SCENE_VISUAL_MAX_TOP_K).
    const result = await searchVisualByPhoto(
      similarPhotoId.value,
      null,
      similarRange.value.days,
      0,
      SIMILAR_PAGE,
      display.similarRankMode,
    )
    if (requestSeq !== similarRequestSeq) return
    similarItems.value = result.matches || []
    similarTotal.value =
      typeof result.total === 'number' ? result.total : null
    similarHasMore.value = Boolean(result.has_more)
  } catch (err) {
    if (requestSeq !== similarRequestSeq) return
    Notify.create({ type: 'negative', message: `Похожие: ${err.message}` })
    similarOpen.value = false
  } finally {
    if (requestSeq === similarRequestSeq) similarLoading.value = false
  }
}

async function loadMoreSimilar() {
  if (
    similarLoading.value ||
    similarLoadingMore.value ||
    !similarHasMore.value ||
    !similarPhotoId.value
  ) {
    return
  }

  const requestSeq = similarRequestSeq
  similarLoadingMore.value = true

  try {
    const result = await searchVisualByPhoto(
      similarPhotoId.value,
      null,
      similarRange.value.days,
      similarItems.value.length,
      SIMILAR_PAGE,
      display.similarRankMode,
    )
    // Пока догружалась страница, пользователь мог переключить период или
    // режим ранжирования — старые результаты уже не относятся к выбору.
    if (requestSeq !== similarRequestSeq) return
    const seen = new Set(similarItems.value.map((item) => item.region_id))
    for (const item of result.matches || []) {
      if (seen.has(item.region_id)) continue
      similarItems.value.push(item)
      seen.add(item.region_id)
    }
    if (typeof result.total === 'number') similarTotal.value = result.total
    similarHasMore.value =
      Boolean(result.has_more) && Boolean((result.matches || []).length)
  } catch (err) {
    if (requestSeq !== similarRequestSeq) return
    Notify.create({ type: 'negative', message: `Похожие: ${err.message}` })
    similarHasMore.value = false
  } finally {
    if (requestSeq === similarRequestSeq) similarLoadingMore.value = false
  }
}

function onSimilarScroll(event) {
  const el = event.target
  if (el.scrollTop + el.clientHeight >= el.scrollHeight - 240) {
    loadMoreSimilar()
  }
}

function cycleSimilarRange() {
  similarRangeIndex.value =
    (similarRangeIndex.value + 1) % SIMILAR_RANGES.length
  similarChecked.value = {}
  if (similarOpen.value) loadSimilar()
}

watch(
  () => display.similarRankMode,
  () => {
    similarChecked.value = {}
    if (similarOpen.value) loadSimilar()
  },
)

function toggleSimilarCheck(item) {
  const next = { ...similarChecked.value }
  if (next[item.photo_id]) delete next[item.photo_id]
  else next[item.photo_id] = true
  similarChecked.value = next
}

const similarCheckedCount = computed(
  () => Object.values(similarChecked.value).filter(Boolean).length,
)

function clearSimilarChecked() {
  similarChecked.value = {}
}

/**
 * «Выбрать все» — серверно, но только по показанным в сетке карточкам
 * (владелец, 17.12.2026): передаём limit = число уже загруженных
 * совпадений, бэкенд возвращает photo_id только из этого префикса.
 * Невидимые (не догруженные) страницы не отмечаются.
 */
async function selectAllSimilar() {
  if (
    !similarPhotoId.value
    || similarSelectAllBusy.value
    || similarLoading.value
    || !similarItems.value.length
  ) {
    return
  }

  similarSelectAllBusy.value = true

  try {
    const result = await fetchAllSimilarPhotoIds(
      similarPhotoId.value,
      similarRange.value.days,
      similarItems.value.length,
      display.similarRankMode,
    )
    const next = {}

    for (const photoId of result.photo_ids || []) {
      next[photoId] = true
    }

    similarChecked.value = next
    if (typeof result.total === 'number') similarTotal.value = result.total
    Notify.create({
      type: 'positive',
      message: `Отмечено ${Object.keys(next).length} фото`,
    })
  } catch (err) {
    Notify.create({
      type: 'negative',
      message: `Выбрать все: ${err.message}`,
    })
  } finally {
    similarSelectAllBusy.value = false
  }
}

function closeSimilar() {
  // «Закрыть» снимает отметки: повторное открытие начинается с чистого.
  clearSimilarChecked()
  similarZoom.value = null
  similarFavNaming.value = false
  similarFavName.value = ''
  similarHasMore.value = true
  similarTotal.value = null
  similarLoadingMore.value = false
  similarOpen.value = false
}

/**
 * «Избранное» в диалоге «Похожие» попадает в то же избранное, что и в
 * панели фильтров грида, — именованные фото-подборки, а не в адресные
 * подборки (владелец, 20.11.2026). Название вводится тут же в карточке:
 * первое нажатие кнопки показывает поле, повторное (или Enter) сохраняет.
 */
function openSimilarFavNaming() {
  similarFavName.value = defaultFavoriteName()
  similarFavNaming.value = true
}

async function saveSimilarFavorites() {
  let name = String(similarFavName.value || '').trim()

  if (!name) {
    name = defaultFavoriteName()
    similarFavName.value = name
  }

  const ids = Object.keys(similarChecked.value).filter(
    (key) => similarChecked.value[key],
  )

  if (!ids.length) return

  similarFavoritesBusy.value = true

  try {
    const created = await createCollection({
      name,
      kind: 'Моя',
      scope: 'photos',
    })
    await addCollectionMembers(created.collection_id, {
      member_type: 'photo',
      values: ids,
    })
    // Пункт появится в меню «Избранное» грида после обновления списка.
    await store.loadCollections()
    Notify.create({
      type: 'positive',
      message: `В избранном «${name}»: ${ids.length} фото`,
    })
    clearSimilarChecked()
    similarFavNaming.value = false
    similarFavName.value = ''
    similarOpen.value = false
    // Показать созданное избранное в гриде: полный сброс фильтров с датами
    // «за всё время», панели адресов/клиентов скрываются до снятия режима.
    await reset('all')
    await store.showFavorites(created.collection_id)
  } catch (err) {
    Notify.create({ type: 'negative', message: `Избранное: ${err.message}` })
  } finally {
    similarFavoritesBusy.value = false
  }
}

/**
 * Проверка доступности оригинала при открытии фото.
 *
 * Только чтение и только признак: сервер не отдаёт путь. Ответ приходит
 * асинхронно и применяется, лишь если фото всё ещё открыто (иначе быстрые
 * перелистывания перезаписывали бы состояние чужого снимка).
 */
async function loadOriginalStatus(photo) {
  const request = ++originalStatusRequest
  originalStatusLoading.value = true

  try {
    const status = await fetchOriginalStatus(photo.photo_id)

    if (request === originalStatusRequest && current.value?.photo_id === photo.photo_id) {
      originalStatus.value = status
    }
  } catch {
    // Не смогли проверить — не блокируем кнопки: отказ покажет сама загрузка.
    if (request === originalStatusRequest) originalStatus.value = null
  } finally {
    if (request === originalStatusRequest) originalStatusLoading.value = false
  }
}

const originalUnavailable = computed(
  () => originalStatus.value?.available === false,
)

const ORIGINAL_REASONS = {
  missing: 'файл не найден',
  outside_roots: 'путь вне разрешённых корней',
  not_configured: 'хранилище оригиналов не подключено',
  // Не «файл не найден»: путь ведёт в корень, которого нет на машине —
  // том отмонтирован или записи остались от прежнего расположения.
  root_unavailable: 'том с оригиналами не подключён',
}

function originalReasonText(reason) {
  return ORIGINAL_REASONS[reason] || 'файл недоступен'
}

const originalUnavailableReason = computed(() =>
  originalReasonText(originalStatus.value?.reason),
)

/** Том с оригиналами не подключён — помечаем это рядом с каталогом в карточке. */
const originalRootMissing = computed(
  () => originalStatus.value?.reason === 'root_unavailable',
)

/** Статус для произвольного фото: у открытого он уже загружен. */
async function originalStatusFor(photo) {
  if (current.value?.photo_id === photo.photo_id && originalStatus.value) {
    return originalStatus.value
  }
  try {
    return await fetchOriginalStatus(photo.photo_id)
  } catch {
    return null
  }
}

function viewerUrl() {
  return current.value ? previewUrl(current.value.photo_id, 'middle') : ''
}

// ---- viewer gallery navigation (arrows + left/right keys) ----

const viewerIndex = computed(() =>
  current.value
    ? sortedItems.value.findIndex(
        (photo) => photo.photo_id === current.value.photo_id,
      )
    : -1,
)

const canPrev = computed(() => viewerIndex.value > 0)
const canNext = computed(
  () => viewerIndex.value >= 0 && viewerIndex.value < sortedItems.value.length - 1,
)

async function stepPhoto(delta) {
  // После фонового обновления текущего фото может не быть в загруженной
  // странице (индекс −1): стрелка не должна открывать первое фото.
  if (viewerIndex.value < 0) return

  const target = sortedItems.value[viewerIndex.value + delta]

  if (target) await open(target)
}

function fieldLabel(key) {
  const option = LIST_FIELDS.find((item) => item.value === key)
  return option ? option.label : key
}

// Настройка «поля в списке» реально управляет списком: основные поля идут
// первой строкой, текстовые — второй, остальные (дата загрузки и т.п.) —
// третьей.
const LIST_MAIN_FIELDS = ['address', 'taken_at', 'size']
const LIST_SECOND_FIELDS = ['filename', 'client', 'brand', 'category']

const listFieldSet = computed(() => new Set(display.listFields))

function listMainParts(photo) {
  const parts = []

  if (listFieldSet.value.has('address')) {
    const address = photo?.simple_address || photo?.address
    if (address) parts.push({ key: 'address', text: address, bold: true })
  }

  if (listFieldSet.value.has('taken_at') && tileDate(photo)) {
    parts.push({ key: 'taken_at', text: tileDate(photo), bold: false })
  }

  if (listFieldSet.value.has('size') && tileSize(photo)) {
    parts.push({ key: 'size', text: tileSize(photo), bold: false })
  }

  return parts
}

function listSecondParts(photo) {
  const parts = []

  if (listFieldSet.value.has('filename') && photo?.filename) {
    parts.push({ key: 'filename', text: photo.filename })
  }
  if (listFieldSet.value.has('client') && photo?.client) {
    parts.push({ key: 'client', text: photo.client })
  }
  if (listFieldSet.value.has('brand') && photo?.brand) {
    parts.push({ key: 'brand', text: photo.brand })
  }
  if (listFieldSet.value.has('category') && photo?.category) {
    parts.push({ key: 'category', text: photo.category })
  }

  return parts
}

function listExtraFields(photo) {
  return display.listFields
    .filter(
      (field) =>
        !LIST_MAIN_FIELDS.includes(field)
        && !LIST_SECOND_FIELDS.includes(field),
    )
    .map((field) => `${fieldLabel(field)}: ${fieldText(photo, field)}`)
}


/**
 * Общая проверка перед «посмотреть/скачать»: запись фото не удаляется, но
 * если оригинала нет, пользователь получает понятное сообщение и остаётся с
 * превью, а не с ошибкой загрузки.
 */
async function originalUnavailableNotice(photo) {
  const status = await originalStatusFor(photo)

  if (status && status.available === false) {
    Notify.create({
      type: 'warning',
      message:
        `Оригинал недоступен (${originalReasonText(status.reason)}). ` +
        'Доступно превью — фото и его данные не удалены.',
    })
    return true
  }

  return false
}

async function openOriginal(photo) {
  try {
    if (await originalUnavailableNotice(photo)) return

    const objectUrl = await authImageUrl(originalUrl(photo.photo_id))
    window.open(objectUrl, '_blank')
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  }
}

async function saveOriginal(photo) {
  try {
    if (await originalUnavailableNotice(photo)) return

    await downloadAuthenticated(
      originalUrl(photo.photo_id),
      downloadFileName(photo, display.downloadNameMode),
    )
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  }
}

/**
 * Юридический адрес фото: ручное исправление важнее распознанного слепка.
 *
 * `photo.legal_address`/`simple_address` уже собраны сервером через
 * COALESCE(override, directory), поэтому по ним находится именно тот адрес,
 * под которым фото показано в панели. Слепок — только запасной путь.
 */
function addressEntryForPhoto(photo) {
  return findAddressEntry(addresses.value, photo)
}

/** Из меню снимка: сохранить его адрес в подборку адресов. */
async function addOneToBucket(photo) {
  const entry = addressEntryForPhoto(photo)

  if (!entry) {
    Notify.create({
      type: 'info',
      message: 'У снимка нет распознанного адреса',
    })
    return
  }

  const value = entry.address

  if (!store.selectedAddresses.includes(value)) {
    store.selectedAddresses = [...store.selectedAddresses, value]
    // Через apply(), чтобы активная подборка снялась и счётчики обновились.
    await apply()
  }

  await openBucketDialog('addresses')
}

// QWEN metadata for the open photo (may be null when it has not run).
const qwen = computed(() => (details.value ? details.value.qwen : null))


// The open photo: the freshly fetched copy, falling back to the grid row
// (which already carries the same fields, minus the QWEN metadata).
const info = computed(
  () => (details.value && details.value.photo) || current.value || null,
)

// QWEN status shown in the viewer: grey "НЕТ" (no result), red "!!!" (error),
// orange "..." (queued or running) and green "ЕСТЬ" (done).
const QWEN_STATUS = {
  DONE: { label: 'ЕСТЬ', color: 'positive' },
  FAILED: { label: '!!!', color: 'negative' },
  PENDING: { label: '...', color: 'orange' },
  RUNNING: { label: '...', color: 'orange' },
}

function qwenStatus(meta) {
  if (!meta || !meta.status) return { label: 'НЕТ', color: 'grey' }
  return QWEN_STATUS[meta.status] || { label: '...', color: 'orange' }
}

function day(value) {
  return value ? String(value).slice(0, 10) : '—'
}

function addressOverrideLabel(override) {
  if (override?.source === 'manual') return 'исправлено вручную'
  if (override?.source === 'numbering') return 'назначено автоматически по номеру'
  if (override?.source === 'legacy') return 'исправление сохранено ранее'
  return 'адрес изменён отдельно'
}

function addressOverrideTimestamp(value) {
  return value ? String(value).replace('T', ' ').slice(0, 19) : '—'
}

function pixels(photo) {
  return photo?.width && photo?.height ? `${photo.width}×${photo.height}` : '—'
}

function megabytes(bytes) {
  if (bytes === null || bytes === undefined) return '—'
  return `${(bytes / 1024 / 1024).toFixed(1)} МБ`
}

function tagList(meta) {
  const tags = meta?.tags
  return Array.isArray(tags) ? tags : []
}
</script>

<template>
  <q-page class="photos-page q-pa-md">
    <div class="row no-wrap full-height">
      <!-- LEFT: адреса + подборки; складывается кнопкой у края.
           В режиме «Избранные фото» панель скрыта и недоступна
           (владелец, 20.11.2026) — фильтры адресов к избранному не применяются. -->
      <div
        v-if="display.leftPanelOpen && !favoritesActive"
        class="left-panel q-pr-xs"
        :style="{ width: display.leftPanelWidthEffective + 'px', flex: '0 0 auto' }"
      >
        <q-card
          flat bordered
          class="column"
          :style="{ height: display.sideListHeight + 'px' }"
        >
          <q-card-section class="panel-head q-pb-xs row items-center">
            <div class="panel-title col row items-center no-wrap">
              <!-- Чекбокс вместо △: отмечен — выбранные адреса задают набор
                   выдачи; вместе с «Клиентами» — объединение (○); снять
                   его можно только вместе с «Клиентами» — тот включится
                   (владелец, 20.11.2026). -->
              <q-checkbox
                v-model="addressPriorityEnabled"
                dense
                class="mode-check"
              >
                <q-tooltip>
                  Отмечено — выбранные адреса задают набор выдачи (△).
                  Оба чекбокса отмечены — объединение адресов и клиентов (○).
                  Снять «Адреса» можно только вместе с «Клиентами»: снятый
                  чекбокс включает второй.
                </q-tooltip>
              </q-checkbox>
              <span class="mode-label">Адреса</span>
              <span class="address-summary">
                <span class="period-count">({{ store.selectedAddresses.length || '' }})</span>
                {{ recognizedAddressCount }}
              </span>
            </div>
            <!-- Пустой выбор = все адреса; кнопка только снимает выделение. -->
            <q-btn
              class="address-reset"
              dense
              flat
              no-caps
              size="sm"
              label="Снять адреса"
              :disable="!store.selectedAddresses.length"
              @click="resetAddressSelection()"
            >
              <q-tooltip>
                {{
                  store.selectedAddresses.length
                    ? 'Очистить выбор адресов — будут учтены все'
                    : 'Ничего не выбрано: учитываются все адреса'
                }}
              </q-tooltip>
            </q-btn>
          </q-card-section>
          <q-card-section class="q-pt-none q-pb-xs">
            <q-input
              v-model="addressSearch"
              dense
              outlined
              clearable
              placeholder="Поиск адреса"
              class="panel-search"
              @keyup.enter="pickFirstAddress"
            >
              <template #prepend>
                <q-icon name="search" />
              </template>
            </q-input>
            <div v-if="addressHint" class="text-caption text-grey-7 q-mt-xs">
              {{ addressHint }}
            </div>
            <!-- Временный тестовый режим: порядок по DINO-сходству с одним
                 выбранным адресом. Виден только когда выбран ровно один
                 настоящий адрес. -->
            <!-- Тестовый порядок по сходству со слепком — только
                 администратору (владелец, 07.12.2026). -->
            <div v-if="similarityAddress && isAdmin" class="q-mt-sm">
              <q-toggle
                v-model="similaritySort"
                dense
                color="primary"
                label="По схожести со слепком"
              >
                <q-tooltip>
                  Тестовый режим: фото сортируются по максимальному DINO-score
                  выбранного слепка в последнем вердикте. Само число показано
                  на плитке.
                </q-tooltip>
              </q-toggle>
            </div>
            <div v-if="isAdmin" class="q-mt-sm">
              <q-toggle
                v-model="noDescriptionToggle"
                dense
                color="primary"
                label="Без описания"
              >
                <q-tooltip>
                  Показать все фото выборки (включая нераспознанные), у которых
                  нет QWEN-описания: описание отсутствует или пустое.
                </q-tooltip>
              </q-toggle>
            </div>
            <!-- Тестовый режим администратора: корзина «Нераспознанные» в
                 списке адресов. Рядом с «По схожести со слепком». -->
            <div v-if="isAdmin" class="q-mt-sm">
              <q-toggle
                v-model="unresolvedToggle"
                dense
                color="primary"
                label="Нераспознанные (тест)"
              >
                <q-tooltip>
                  Фото с низкой уверенностью, где номер таблички не помог:
                  номера нет, номера нет в пуле, номер не сходится с
                  вердиктом или номер есть, а адрес не назначен.
                </q-tooltip>
              </q-toggle>
            </div>
            <div v-if="isAdmin" class="q-mt-sm">
              <q-toggle
                v-model="noNumberToggle"
                dense
                color="primary"
                label="Без номера (OCR)"
              >
                <q-tooltip>
                  Показать все фото выборки (включая нераспознанные), у которых
                  при нумерации не получен номер таблички (нет DONE-номера).
                </q-tooltip>
              </q-toggle>
            </div>
            <div v-if="isAdmin" class="q-mt-sm">
              <q-toggle
                v-model="noCropToggle"
                dense
                color="primary"
                label="Без кропа"
              >
                <q-tooltip>
                  Показать все фото выборки (включая нераспознанные), у которых
                  не найден billboard-кроп (нет региона щита; synthetic-регион
                  deep-scan кропом не считается).
                </q-tooltip>
              </q-toggle>
            </div>
          </q-card-section>
          <q-separator />
          <q-scroll-area class="col">
            <q-list dense>
              <q-item
                v-for="item in filteredAddresses"
                :key="item.address"
                clickable
                :active="isAddressItemActive(item)"
                :class="{
                  'panel-match': isAddressMatched(item),
                  'unresolved-sub': item.unresolved_reason,
                }"
                active-class="bg-primary text-white"
                @click="toggleAddressItem(item)"
              >
                <q-item-section v-if="item.review" avatar>
                  <q-icon name="help_outline" color="orange-9" size="18px">
                    <q-tooltip>
                      Фото, которые не разошлись по адресам: слабое совпадение
                      или совпадения нет. Назначьте адрес вручную — фото уйдёт
                      из этой корзины.
                    </q-tooltip>
                  </q-icon>
                </q-item-section>
                <q-item-section v-else-if="item.unresolved" avatar>
                  <q-icon
                    :name="item.unresolved_reason ? 'subdirectory_arrow_right' : 'report_gmailerrorred'"
                    color="deep-orange-9"
                    :size="item.unresolved_reason ? '16px' : '18px'"
                  >
                    <q-tooltip v-if="!item.unresolved_reason">
                      Фото с низкой уверенностью, где номер таблички не помог.
                      Ниже — подкорзины по причинам.
                    </q-tooltip>
                  </q-icon>
                </q-item-section>
                <q-item-section>
                  <div class="address-line">
                    <span
                      class="address-name"
                      :class="{
                        'text-orange-9': item.review,
                        'text-deep-orange-9': item.unresolved,
                      }"
                    >
                      {{ item.name }}
                      <q-tooltip v-if="item.name !== item.address">
                        {{ item.address }}
                      </q-tooltip>
                    </span>
                    <span class="address-count">
                      <span class="period-count">({{ item.period_count || '' }})</span>
                      {{ item.count || '' }}
                    </span>
                  </div>
                </q-item-section>
              </q-item>
              <q-item v-if="store.addressesPanelError">
                <q-item-section class="text-caption text-orange-9">
                  Панель не обновилась
                  <q-tooltip>{{ store.addressesPanelError }}</q-tooltip>
                  <q-btn
                    dense
                    flat
                    no-caps
                    size="sm"
                    label="Повторить"
                    @click="store.loadFacets()"
                  />
                </q-item-section>
              </q-item>
              <q-item v-if="!filteredAddresses.length">
                <q-item-section class="text-caption text-grey">
                  Нет адресов
                </q-item-section>
              </q-item>
            </q-list>
          </q-scroll-area>
        </q-card>

        <ResizeHandle
          direction="horizontal"
          title="Потяните, чтобы изменить высоту списка адресов"
          @resize="(delta) => display.resizeSideList(delta)"
        />

        <CollectionsPanel
          scope="addresses"
          @create="openBucketDialog"
        />
      </div>

      <ResizeHandle
        v-if="display.leftPanelOpen"
        direction="vertical"
        title="Потяните, чтобы изменить ширину левой панели"
        @resize="(delta) => display.resizePanel('left', delta)"
      />

      <!-- RIGHT: toolbar + grid with its own vertical scroll -->
      <div class="col column full-height q-px-xs grid-main relative-position">
        <!-- unified search bar: Enter = Поиск, camera = search by a photo -->
        <div class="row items-center q-gutter-sm q-mb-sm">
          <div class="col relative-position">
            <q-input
              :model-value="
                assistantActive
                  ? assistantStatus
                  : reportMode
                    ? reportSuffix
                    : q
              "
              dense
              outlined
              :clearable="!assistantActive"
              :readonly="assistantActive"
              :class="{ 'assistant-status': assistantActive }"
              :placeholder="
                reportMode
                  ? 'клиент, бренд или тег'
                  : mediaFile
                    ? 'Собери фотоотчет за период из фильтра'
                    : 'Название файла, клиент, бренд, адрес'
              "
              @keyup.enter="apply()"
              @update:model-value="onSearchInput"
              @focus="onSearchFocus"
              @clear="onSearchClear"
              @copy="onAssistantCopy"
            >
              <template #prepend>
                <q-icon :name="mediaFile ? 'image' : 'search'" />
              </template>
              <template v-if="reportMode && !assistantActive" #before>
                <span class="report-prefix">{{ REPORT_PREFIX.trim() }}</span>
              </template>
            </q-input>

            <!-- Подсказки по существующим значениям + проверка раскладки -->
            <q-menu
              v-model="suggestOpen"
              anchor="bottom left"
              self="top left"
              :offset="[0, 4]"
              no-focus
            >
              <q-list dense style="min-width: 320px; max-width: 520px">
                <q-item
                  v-if="suggestLayout"
                  clickable
                  @click="pickSuggestion({ kind: 'layout', value: suggestLayout.query })"
                >
                  <q-item-section avatar>
                    <q-icon name="keyboard" />
                  </q-item-section>
                  <q-item-section>
                    <q-item-label>
                      Похоже, набрано в другой раскладке
                    </q-item-label>
                    <q-item-label caption>
                      {{ suggestLayout.query }}
                    </q-item-label>
                  </q-item-section>
                </q-item>

                <q-item
                  v-for="item in suggestItems"
                  :key="`${item.kind}:${item.value}`"
                  clickable
                  @click="pickSuggestion(item)"
                >
                  <q-item-section avatar>
                    <q-icon
                      :name="item.viaLayout ? 'keyboard' : suggestionIcon(item.kind)"
                    />
                  </q-item-section>
                  <q-item-section>
                    <q-item-label>
                      {{ item.value }}
                      <span
                        v-if="suggestionCount(item) !== null"
                        class="text-caption text-grey-6"
                      >
                        · {{ suggestionCount(item) }} фото
                      </span>
                    </q-item-label>
                    <q-item-label caption>
                      {{
                        item.viaLayout
                          ? `через раскладку · ${suggestionKinds(item)}`
                          : suggestionKinds(item)
                      }}
                    </q-item-label>
                  </q-item-section>
                </q-item>
              </q-list>
            </q-menu>
          </div>

          <!-- the chosen image is named right in the search row -->
          <q-chip
            v-if="canSearchMedia && mediaFile"
            dense
            :removable="!assistantActive"
            color="teal"
            text-color="white"
            icon="photo_camera"
            @remove="clearMedia"
          >
            {{ mediaName }} (фото)
          </q-chip>

          <q-checkbox
            v-if="canSearchMedia"
            v-model="autoMode"
            dense
            size="sm"
            label="Авто"
            :disable="mediaBusy || assistantActive"
          >
            <q-tooltip>
              Авто: выбранный файл сразу распознаётся и ищется. Выкл.: откроется
              окно с превью, метаданными и правкой полей QWEN.
            </q-tooltip>
          </q-checkbox>

          <q-btn
            v-if="canSearchMedia"
            dense
            flat
            icon="photo_camera"
            :disable="mediaBusy || assistantActive"
            @click="pickMedia"
          >
            <q-tooltip>Умный поиск по фото или видео</q-tooltip>
          </q-btn>
          <input
            ref="mediaInput"
            type="file"
            accept="image/jpeg,image/png,video/mp4,video/quicktime,.jpg,.jpeg,.png,.mp4,.m4v,.mov,.mpeg,.mpg"
            class="hidden-input"
            @change="onMediaChosen"
          />

          <!-- ПОИСК turns into ИИ-поиск for an image, and into СТОП while it runs -->
          <q-btn
            v-if="mediaHashMatches.length"
            dense
            flat
            color="teal"
            icon="grid_on"
            :label="`Кропы: ${mediaHashMatches.length}`"
            @click="hashMatchesOpen = true"
          >
            <q-tooltip>
              Совпадения по dHash: расстояние, фото, кроп и адрес.
            </q-tooltip>
          </q-btn>
          <q-btn
            v-if="mediaVisualMatches.length"
            dense
            flat
            color="teal"
            icon="insights"
            :label="`Визуально: ${mediaVisualMatches.length}`"
            @click="visualMatchesOpen = true"
          >
            <q-tooltip>
              Совпадения по CLIP: косинусное сходство кропа запроса с кропами
              щитов (находит ту же кампанию в другом ракурсе).
            </q-tooltip>
          </q-btn>
          <q-btn
            v-if="assistantActive"
            dense
            color="negative"
            icon="stop"
            label="Стоп"
            @click="stopAssistantReport"
          />
          <q-btn
            v-else-if="mediaBusy"
            dense
            color="negative"
            icon="stop"
            label="Стоп"
            @click="stopMediaSearch"
          />
          <q-btn
            v-else-if="mediaFile"
            dense
            color="teal"
            icon="auto_awesome"
            label="ИИ-поиск"
            @click="runMediaSearch"
          />
          <q-btn
            v-else
            class="apply-search"
            dense
            color="primary"
            icon="search"
            label="Поиск"
            @click="apply()"
          />

          <q-spinner-dots v-if="mediaBusy" color="teal" size="24px" />
          <span v-if="mediaBusy" class="text-caption text-grey">
            {{ mediaStageText }}
          </span>
          <q-spinner-dots v-if="assistantActive" color="primary" size="24px" />
          <span v-if="assistantCaption" class="text-caption text-grey">
            {{ assistantCaption }}
          </span>

          <q-btn class="grid-refresh" dense flat icon="refresh" :disable="mediaBusy || assistantActive" @click="refreshGrid()">
            <q-tooltip>Обновить: сбросить фильтры и снять выделение фото</q-tooltip>
          </q-btn>
        </div>

        <!-- Строка тегов: выбранные адреса, клиенты, бренд, тег, категория.
             Одна строка между поиском и фильтрами; при переполнении
             прокручивается колесом, полоса прокрутки скрыта. -->
        <div
          v-if="activeTags.length"
          ref="tagsRowEl"
          class="tags-row q-mb-sm"
          :class="{ 'is-scrollable': tagsScrollable }"
          @wheel="onTagsWheel"
          @pointerdown="onTagsPointerDown"
          @pointermove="onTagsPointerMove"
          @pointerup="onTagsPointerUp"
          @pointerleave="onTagsPointerUp"
          @pointercancel="onTagsPointerUp"
        >
          <q-chip
            v-for="tag in activeTags"
            :key="tag.key"
            dense
            removable
            :icon="tag.icon"
            :color="tagColor(tag.type)"
            text-color="white"
            class="tag-chip"
            @remove="removeTag(tag)"
          >
            {{ tag.label }}
          </q-chip>
        </div>

        <!-- Действия над выбором, сортировка, вид и настройки — одной строкой.
             Выбранные адреса и клиенты здесь не повторяются: их подсвечивают
             боковые панели. -->
        <div class="row items-center q-gutter-xs q-mb-sm">
          <span class="text-caption text-grey-8">{{ periodLabel }}</span>
          <!-- Выделение — «корзина»: оно может содержать фото не из текущего
               фильтра. Клик по счётчику снимает выделение целиком. -->
          <q-badge
            v-if="store.selectedCount"
            color="primary"
            class="selection-badge"
            @click="store.clearSelection()"
          >
            выбрано: {{ store.selectedCount }}
            <q-tooltip>Снять выделение</q-tooltip>
          </q-badge>
          <!-- Выделить все загруженные фото текущего фильтра. -->
          <q-btn
            dense
            flat
            icon="select_all"
            :disable="!store.items.length"
            @click="selectAllLoaded"
          >
            <q-tooltip>Выделить все загруженные</q-tooltip>
          </q-btn>
          <!-- Скачивание по одному доступно и гостю; ZIP и облако —
               только менеджер/админ (владелец, 18.11.2026). -->
          <q-btn
            dense
            flat
            icon="download"
            label="Скачать"
            :disable="!store.selectedCount"
            :loading="downloadBusy"
            @click="downloadSelected"
          >
            <q-tooltip>Скачать выбранные фото по одному</q-tooltip>
          </q-btn>
          <q-btn
            dense
            color="secondary"
            icon="folder_zip"
            label="ZIP"
            :disable="!store.selectedCount || !canUseCollective"
            :loading="zipBusy"
            @click="downloadZip"
          >
            <q-tooltip>
              {{
                canUseCollective
                  ? 'Скачать выбранные фото одним архивом'
                  : 'Архив доступен только менеджеру и администратору'
              }}
            </q-tooltip>
          </q-btn>
          <CloudLinkButton
            :photo-ids="store.selected"
            :disabled="!store.selectedCount || !canUseCollective"
          />

          <q-space />

          <!-- Источник даты («съёмка / загрузка») перенесён в настройки
               отображения — шестерёнка над гридом. -->

          <!-- период: компактно, свой период — двумя полями в этой же строке -->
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
            @update:model-value="onPeriodChange"
          />
          <template v-if="period === 'custom'">
            <q-input
              v-model="customFrom"
              type="date"
              dense
              outlined
              label="С"
              style="width: 130px"
              @change="onPeriodChange"
              @blur="apply()"
            />
            <q-input
              v-model="customTo"
              type="date"
              dense
              outlined
              label="По"
              style="width: 130px"
              @change="onPeriodChange"
              @blur="apply()"
            />
          </template>

          <q-select
            v-model="sortKey"
            :options="sortOptions"
            dense
            outlined
            emit-value
            map-options
            option-label="label"
            option-value="value"
            label="Сортировка"
            style="min-width: 175px"
          />
          <q-btn dense flat @click="toggleSortDirection">
            <q-icon
              :name="sortDirection === 'asc' ? 'arrow_upward' : 'arrow_downward'"
            />
            <q-tooltip>
              {{ sortDirection === 'asc' ? 'По возрастанию' : 'По убыванию' }}
            </q-tooltip>
          </q-btn>

          <q-btn-toggle
            v-model="viewMode"
            dense
            toggle-color="primary"
            :options="[
              { value: 'tiles', slot: 'tiles' },
              { value: 'list', slot: 'list' },
            ]"
          >
            <template #tiles><q-icon name="grid_view" /></template>
            <template #list><q-icon name="view_list" /></template>
          </q-btn-toggle>

          <q-btn dense flat icon="settings" @click="settingsOpen = true">
            <q-tooltip>Настройки отображения</q-tooltip>
          </q-btn>

          <!-- Кол-во ячеек в строке плитки: мини-сетка (3 ряда, число
               колонок — фактическое effectiveColumns) рядом с цифрой,
               чтобы размерность читалась сразу, клик циклит 3→4→5→6→8→10.
               У менеджера и админа запоминается на сервере (настройки
               отображения), у гостя — только в браузере. -->
          <q-btn
            dense
            flat
            no-caps
            class="cells-btn"
            :aria-label="`Ячеек в строке: ${cellsValue}`"
            @click="cycleCells"
          >
            <span
              class="cells-preview"
              :style="{ '--cells-cols': effectiveColumns }"
              aria-hidden="true"
            >
              <span
                v-for="cell in effectiveColumns * 3"
                :key="cell"
                class="cells-preview__cell"
              />
            </span>
            <span class="cells-preview__value">{{ cellsValue }}</span>
            <q-tooltip>
              Ячеек в строке: {{ cellsValue }} (фактически
              {{ effectiveColumns }}). Клик — переключить (3, 4, 5, 6, 8, 10).
            </q-tooltip>
          </q-btn>

          <!-- Избранное: добавить отмеченные фото (с названием), затем
               список избранных. У гостя — неактивно (владелец, 18.11.2026). -->
          <q-btn
            dense
            flat
            no-caps
            icon="bookmarks"
            label="Избранное"
            :disable="!canUseCollective"
            @click="void store.loadCollections()"
          >
            <q-tooltip>
              {{ canUseCollective ? 'Избранное' : 'Избранное доступно только менеджеру и администратору' }}
            </q-tooltip>
            <q-menu>
              <q-list dense style="min-width: 240px">
                <!-- В избранное попадают только фото, отмеченные чекбоксами,
                     не результаты текущего поиска (владелец, 20.11.2026). -->
                <q-item
                  clickable
                  v-close-popup
                  :disable="!store.selected.length"
                  @click="openAddFavorites"
                >
                  <q-item-section avatar>
                    <q-icon name="star" />
                  </q-item-section>
                  <q-item-section>
                    Добавить фото в избранное
                    <span class="text-caption text-grey-7">
                      {{ store.selected.length
                        ? `отмечено чекбоксами: ${store.selected.length}`
                        : 'отметьте фото чекбоксами в гриде' }}
                    </span>
                  </q-item-section>
                </q-item>
                <!-- Список избранных: именованные фото-подборки. Клик —
                     показать в гриде, повторный по открытому снимает режим. -->
                <q-item
                  v-for="fav in favoriteCollections"
                  :key="fav.collection_id"
                  clickable
                  v-close-popup
                  @click="toggleFavoriteInGrid(fav)"
                >
                  <q-item-section avatar>
                    <q-icon
                      :name="
                        store.favoritesCollectionId === fav.collection_id
                          ? 'star'
                          : 'star_border'
                      "
                      :color="
                        store.favoritesCollectionId === fav.collection_id
                          ? 'primary'
                          : undefined
                      "
                    />
                  </q-item-section>
                  <q-item-section>
                    <div class="ellipsis">{{ fav.name }}</div>
                    <span
                      v-if="store.favoritesCollectionId === fav.collection_id"
                      class="text-caption text-grey-7"
                    >
                      открыто в гриде — клик снимет
                    </span>
                    <span v-else class="text-caption text-grey-7">
                      фото: {{ fav.members ?? '—' }}
                    </span>
                  </q-item-section>
                  <!-- Удалить избранное: сами фото в базе не затрагиваются,
                       исчезает только именованная подборка. -->
                  <q-item-section side>
                    <q-btn
                      dense
                      flat
                      size="sm"
                      icon="delete"
                      :loading="favoritesRemoveBusy"
                      @click.stop="removeFavorite(fav)"
                    />
                  </q-item-section>
                </q-item>
              </q-list>
            </q-menu>
          </q-btn>
        </div>

        <div v-if="error" class="q-mb-md">
          <q-banner class="bg-red-1 text-negative">Ошибка: {{ error }}</q-banner>
        </div>

        <!-- Полоса-разделитель: фильтры сверху, сетка фото под ней. -->
        <div class="grid-divider" />

        <div
          ref="gridScrollEl"
          class="col grid-scroll"
          @scroll.passive="onGridScroll"
        >
            <div v-if="viewMode === 'tiles'" class="photo-grid" :style="gridStyle">
              <q-card
                v-for="photo in sortedItems"
                :key="photo.photo_id"
                class="photo-card"
              >
                <q-checkbox
                  :model-value="store.isSelected(photo.photo_id)"
                  class="photo-check"
                  dense
                  color="primary"
                  @update:model-value="store.toggleSelected(photo.photo_id)"
                />
                <!-- Превью с оверлеем: обёртка нужна, чтобы «Похожие»
                     позиционировалось по нижнему краю ИЗОБРАЖЕНИЯ, а не
                     подписи под ним. -->
                <div class="relative-position">
                  <AuthImage
                    :url="previewUrl(photo.photo_id, 'small')"
                    :ratio="4 / 3"
                    lazy
                    class="cursor-pointer"
                    @click="open(photo)"
                  />
                  <!-- «Похожие» прямо на плитке (правый нижний угол):
                       виден при наведении на десктопе, постоянно на таче.
                       click.stop — чтобы не открыть просмотрщик. -->
                  <q-btn
                    class="photo-similar"
                    dense
                    round
                    size="sm"
                    icon="image_search"
                    :disable="!photo.has_billboard_crop"
                    @click.stop="openSimilar(photo)"
                  >
                    <q-tooltip>
                      {{
                        photo.has_billboard_crop
                          ? 'Похожие фото'
                          : 'Щит не найден — искать похожие не по чему'
                      }}
                    </q-tooltip>
                  </q-btn>
                </div>
                <q-card-section class="q-pa-xs">
                  <!-- Подпись плитки: алиас адреса жирным, имя файла обычным,
                       дата съёмки и вес — жирным курсивом, клиент и бренд —
                       курсивом (результат описания QWEN). -->
                  <div
                    v-if="tileAddress(photo)"
                    class="ellipsis text-caption text-weight-bold"
                  >
                    {{ tileAddress(photo) }}
                    <q-tooltip v-if="tileAddressTooltip(photo)">
                      {{ tileAddressTooltip(photo) }}
                    </q-tooltip>
                  </div>
                  <!-- Имя файла — отдельная настройка, не связано с выбором
                       короткого/юридического имени адреса. -->
                  <div
                    v-if="display.tileShowFilename"
                    class="ellipsis text-caption"
                  >
                    {{ photo.filename }}
                  </div>
                  <div
                    v-if="tileCaption(photo).meta"
                    class="ellipsis text-caption text-weight-bold font-italic"
                  >
                    {{ tileCaption(photo).meta }}
                  </div>
                  <div
                    v-if="similaritySort && similarityText(photo.similarity)"
                    class="ellipsis text-caption text-primary"
                  >
                    Сходство {{ similarityText(photo.similarity) }}
                  </div>
                  <!-- Значок QWEN — внизу, перед строкой клиента/бренда/тегов. -->
                  <div class="ellipsis text-caption font-italic row items-center no-wrap">
                    <q-icon
                      name="auto_awesome"
                      size="14px"
                      :color="qwenColor(photo)"
                      class="q-mr-xs"
                    >
                      <q-tooltip>{{ qwenHint(photo) }}</q-tooltip>
                    </q-icon>
                    <span v-if="tileCaption(photo).clientBrand" class="ellipsis">
                      {{ tileCaption(photo).clientBrand }}
                    </span>
                    <q-tooltip v-if="clientBrandFromCategory(photo)">
                      Клиент или бренд не определены — показана категория.
                    </q-tooltip>
                  </div>
                  <!-- Номер таблички + какому адресу он принадлежит (короткое
                       сохранённое имя). После QWEN, внизу карточки. -->
                  <div
                    v-if="isAdmin && photo.plate_number"
                    class="ellipsis text-caption row items-center no-wrap q-mt-xs"
                  >
                    <q-icon name="numbers" size="14px" color="primary" class="q-mr-xs">
                      <q-tooltip>{{ plateHint(photo) }}</q-tooltip>
                    </q-icon>
                    <span class="text-weight-medium">{{ photo.plate_number }}</span>
                    <span v-if="photo.plate_address_name" class="ellipsis">
                      ({{ photo.plate_address_name }})
                    </span>
                    <span v-else class="ellipsis text-grey-8">(адрес не найден)</span>
                  </div>
                </q-card-section>

                <!-- right-click context menu -->
                <q-menu context-menu touch-position>
                  <q-list dense style="min-width: 180px">
                    <q-item clickable v-close-popup @click="open(photo)">
                      <q-item-section avatar>
                        <q-icon name="visibility" />
                      </q-item-section>
                      <q-item-section>Открыть</q-item-section>
                    </q-item>
                    <!-- Оригинал и «Сохранить» доступны и гостю; «В подборку»
                         — только менеджер/админ (владелец, 18.11.2026). -->
                    <q-item clickable v-close-popup @click="openOriginal(photo)">
                      <q-item-section avatar>
                        <q-icon name="open_in_new" />
                      </q-item-section>
                      <q-item-section>Оригинал</q-item-section>
                    </q-item>
                    <q-item clickable v-close-popup @click="saveOriginal(photo)">
                      <q-item-section avatar>
                        <q-icon name="download" />
                      </q-item-section>
                      <q-item-section>Сохранить</q-item-section>
                    </q-item>
                    <q-item
                      v-if="canUseCollective"
                      clickable
                      v-close-popup
                      @click="addOneToBucket(photo)"
                    >
                      <q-item-section avatar>
                        <q-icon name="bookmark_add" />
                      </q-item-section>
                      <q-item-section>В подборку</q-item-section>
                    </q-item>
                  </q-list>
                </q-menu>
              </q-card>
            </div>

              <q-list v-else separator bordered class="rounded-borders">
              <q-item
                v-for="photo in sortedItems"
                :key="photo.photo_id"
                clickable
                @click="open(photo)"
              >
                <q-item-section side>
                  <q-checkbox
                    :model-value="store.isSelected(photo.photo_id)"
                    dense
                    color="primary"
                    @click.stop
                    @update:model-value="store.toggleSelected(photo.photo_id)"
                  />
                </q-item-section>
                <q-item-section side>
                  <AuthImage
                    :url="previewUrl(photo.photo_id, 'small')"
                    style="width: 64px; height: 48px"
                    class="rounded-borders"
                  />
                </q-item-section>
                <q-item-section>
                  <!-- Строка 1: поля, выбранные в настройках списка. -->
                  <q-item-label v-if="listMainParts(photo).length" class="ellipsis">
                    <template
                      v-for="(part, index) in listMainParts(photo)"
                      :key="part.key"
                    >
                      <span :class="part.bold ? 'text-weight-bold' : 'text-grey-8'">
                        {{ part.text }}
                      </span>
                      <span v-if="index < listMainParts(photo).length - 1"> · </span>
                    </template>
                  </q-item-label>

                  <!-- Строка 2: имя файла и результат описания. -->
                  <q-item-label
                    v-if="listSecondParts(photo).length"
                    caption
                    class="ellipsis"
                  >
                    <q-icon
                      name="auto_awesome"
                      size="14px"
                      :color="qwenColor(photo)"
                      class="q-mr-xs"
                    >
                      <q-tooltip>{{ qwenHint(photo) }}</q-tooltip>
                    </q-icon>
                    <template
                      v-for="(part, index) in listSecondParts(photo)"
                      :key="part.key"
                    >
                      <span>{{ part.text }}</span>
                      <span v-if="index < listSecondParts(photo).length - 1"> · </span>
                    </template>
                  </q-item-label>

                  <!-- Номер таблички — только администратору (как в плитке). -->
                  <q-item-label
                    v-if="isAdmin && photo.plate_number"
                    caption
                    class="ellipsis"
                  >
                    <q-icon name="numbers" size="14px" color="primary">
                      <q-tooltip>{{ plateHint(photo) }}</q-tooltip>
                    </q-icon>
                    <span class="text-weight-medium">{{ photo.plate_number }}</span>
                    <span v-if="photo.plate_address_name">
                      ({{ photo.plate_address_name }})
                    </span>
                    <span v-else class="text-grey-8">(адрес не найден)</span>
                  </q-item-label>

                  <!-- Остальные выбранные поля — третьей строкой. -->
                  <q-item-label
                    v-if="listExtraFields(photo).length || photo.source_directory"
                    caption
                    class="ellipsis text-grey-7"
                    :title="photo.source_directory"
                  >
                    <template v-if="listExtraFields(photo).length">{{ listExtraFields(photo).join(' · ') }}</template>
                    <template v-if="photo.source_directory">{{ listExtraFields(photo).length ? ' · ' : '' }}{{ photo.source_directory }}</template>
                  </q-item-label>
                </q-item-section>
                <q-item-section side>
                  <q-btn dense flat icon="more_vert" @click.stop>
                    <q-menu>
                      <q-list dense style="min-width: 180px">
                        <q-item
                          v-if="canUseCollective"
                          clickable
                          v-close-popup
                          @click="openOriginal(photo)"
                        >
                          <q-item-section avatar><q-icon name="open_in_new" /></q-item-section>
                          <q-item-section>Оригинал</q-item-section>
                        </q-item>
                        <q-item
                          v-if="canUseCollective"
                          clickable
                          v-close-popup
                          @click="saveOriginal(photo)"
                        >
                          <q-item-section avatar><q-icon name="download" /></q-item-section>
                          <q-item-section>Сохранить</q-item-section>
                        </q-item>
                        <q-item
                          v-if="canUseCollective"
                          clickable
                          v-close-popup
                          @click="addOneToBucket(photo)"
                        >
                          <q-item-section avatar><q-icon name="bookmark_add" /></q-item-section>
                          <q-item-section>В подборку</q-item-section>
                        </q-item>
                        <q-item
                          clickable
                          v-close-popup
                          :disable="!photo.has_billboard_crop"
                          @click="openSimilar(photo)"
                        >
                          <q-item-section avatar><q-icon name="image_search" /></q-item-section>
                          <q-item-section>
                            Похожие
                            <div
                              v-if="!photo.has_billboard_crop"
                              class="text-caption text-grey-6"
                            >
                              щит не найден
                            </div>
                          </q-item-section>
                        </q-item>
                      </q-list>
                    </q-menu>
                  </q-btn>
                </q-item-section>
              </q-item>
            </q-list>

            <div v-if="loading" class="row justify-center q-my-md">
              <q-spinner-dots color="primary" size="40px" />
            </div>
            <div
              v-else-if="store.hasMore"
              class="row items-center justify-center q-gutter-sm q-my-md text-caption text-grey-7"
            >
              <span>Показано {{ sortedItems.length }} фото; есть ещё</span>
              <q-btn
                dense
                flat
                color="primary"
                label="Загрузить ещё"
                :loading="loading"
                :disable="loading"
                @click="loadMorePhotos"
              />
            </div>
            <div
              v-else-if="sortedItems.length"
              class="text-center text-grey-6 q-my-md text-caption"
            >
              Показаны все фото
            </div>

          <div
            v-if="!loading && !error && sortedItems.length === 0"
            class="text-grey q-mt-lg"
          >
            <div>Ничего не найдено.</div>
            <div
              v-if="activeTags.length"
              class="text-caption text-grey-7 q-mt-xs"
            >
              Активные фильтры: {{ activeTags.map((tag) => tag.label).join(' · ') }}
            </div>
            <div class="row q-gutter-sm q-mt-sm">
              <q-btn
                v-if="selectedBrand || selectedTag || selectedCategory"
                dense
                flat
                color="primary"
                label="Снять бренд и тег"
                @click="clearStructuredAndApply"
              />
              <q-btn
                dense
                flat
                color="primary"
                label="Сбросить все фильтры"
                @click="reset('week')"
              />
            </div>
          </div>
        </div>
        <!-- «Наверх»: поверх грида, в правом нижнем углу. Полупрозрачная,
             чтобы не мешать просмотру; при наведении проявляется. -->
        <q-btn
          class="grid-to-top"
          round
          dense
          size="sm"
          icon="arrow_upward"
          aria-label="Наверх"
          @click="scrollToTop"
        >
          <q-tooltip>Наверх</q-tooltip>
        </q-btn>
      </div>

      <ResizeHandle
        v-if="display.rightPanelOpen"
        direction="vertical"
        title="Потяните, чтобы изменить ширину правой панели"
        @resize="(delta) => display.resizePanel('right', delta)"
      />

      <!-- RIGHT: клиенты + подборки; складывается кнопкой у края.
           В режиме «Избранные фото» панель скрыта и недоступна. -->
      <div
        v-if="display.rightPanelOpen && !favoritesActive"
        class="right-panel q-pl-xs"
        :style="{ width: display.rightPanelWidthEffective + 'px', flex: '0 0 auto' }"
      >
        <q-card
          flat
          bordered
          class="column"
          :style="{ height: display.sideListHeight + 'px' }"
        >
          <q-card-section class="panel-head q-pb-xs row items-center">
            <div class="panel-title col row items-center no-wrap">
              <!-- Чекбокс вместо □: отмечен — выбранные клиенты задают набор
                   выдачи; вместе с «Адресами» — объединение (○); снять
                   его можно только вместе с «Адресами» — тот включится
                   (владелец, 20.11.2026). -->
              <q-checkbox
                v-model="clientPriorityEnabled"
                dense
                class="mode-check"
              >
                <q-tooltip>
                  Отмечено — выбранные клиенты задают набор выдачи (□).
                  Оба чекбокса отмечены — объединение адресов и клиентов (○).
                  Снять «Клиент/бренд» можно только вместе с «Адресами»:
                  снятый чекбокс включает второй.
                </q-tooltip>
              </q-checkbox>
              <span class="mode-label">Клиент/бренд</span>
              <span class="client-summary">({{ clientSelectionCount || '' }})</span>
              <q-icon name="help_outline" size="16px" class="client-help q-ml-xs">
                <q-tooltip>
                  Отображается не более {{ store.clientsPageSize }} клиентов; выбранные показываются
                  всегда. Без выделения учитываются все клиенты и бренды базы.
                  Счётчик — за всё время. Полный список доступен в поиске
                </q-tooltip>
              </q-icon>
            </div>
            <!-- Пустой выбор означает «все клиенты и бренды»; кнопка только
                 снимает конкретное выделение. -->
            <q-btn
              class="client-reset"
              dense
              flat
              no-caps
              size="sm"
              label="Снять клиентов"
              :disable="!clientSelectionCount"
              @click="resetClientSelection()"
            >
              <q-tooltip>
                {{
                  clientSelectionCount
                    ? 'Очистить выбор клиентов и брендов — будут учтены все'
                    : 'Ничего не выбрано: учитываются все клиенты и бренды'
                }}
              </q-tooltip>
            </q-btn>
          </q-card-section>
          <q-card-section class="q-pt-none q-pb-xs">
            <q-input
              v-model="clientSearch"
              dense
              outlined
              clearable
              placeholder="Поиск клиента или бренда"
              class="panel-search"
              @keyup.enter="pickFirstClient"
            >
              <template #prepend>
                <q-icon name="search" />
              </template>
            </q-input>
            <div v-if="clientHint" class="text-caption text-grey-7 q-mt-xs">
              {{ clientHint }}
            </div>
          </q-card-section>
          <q-separator />
          <!-- Список листается страницами: в корпусе больше двухсот клиентов
               и брендов, первая страница — это ещё не весь список. -->
          <q-scroll-area class="col" @scroll="onClientsScroll">
            <q-list dense>
              <q-item
                v-for="item in filteredClients"
                :key="`${item.kind}:${item.value}`"
                clickable
                :active="isClientActive(item)"
                :class="{ 'panel-match': isClientMatched(item) }"
                active-class="bg-secondary text-white"
                @click="pickClientEntry(item)"
              >
                <q-item-section>
                  <!-- Только название: писать, клиент это или бренд, не нужно —
                       одно имя в списке встречается один раз. -->
                  <div class="ellipsis">{{ item.value }}</div>
                  <div
                    v-if="item.selectedOnly"
                    class="text-caption text-grey-7"
                  >
                    выбран
                  </div>
                </q-item-section>
                <q-item-section side>
                  {{ item.count === null ? '' : item.count }}
                </q-item-section>
              </q-item>
              <q-item v-if="store.clientsPanelError">
                <q-item-section class="text-caption text-orange-9">
                  Панель не обновилась
                  <q-tooltip>{{ store.clientsPanelError }}</q-tooltip>
                  <q-btn
                    dense
                    flat
                    no-caps
                    size="sm"
                    label="Повторить"
                    @click="store.loadFacets()"
                  />
                </q-item-section>
              </q-item>
              <q-item
                v-if="clientsLoadingMore"
                class="text-caption text-grey-7"
              >
                <q-item-section>Загрузка…</q-item-section>
              </q-item>
              <q-item
                v-else-if="store.clientsCursor && filteredClients.length"
                clickable
                class="text-caption text-grey-7"
                @click="loadMoreClients"
              >
                <q-item-section>Показать ещё</q-item-section>
              </q-item>
              <q-item v-if="!filteredClients.length">
                <q-item-section class="text-caption text-grey">
                  Нет клиентов
                </q-item-section>
              </q-item>
            </q-list>
          </q-scroll-area>
        </q-card>

        <ResizeHandle
          direction="horizontal"
          title="Потяните, чтобы изменить высоту списка клиентов"
          @resize="(delta) => display.resizeSideList(delta)"
        />

        <CollectionsPanel
          scope="clients"
          @create="openBucketDialog"
        />
      </div>
    </div>

    <!-- плавающие кнопки у краёв: складывают панели в край.
         В режиме «Избранные фото» недоступны: панели скрыты целиком. -->
    <q-btn
      class="edge-toggle edge-toggle--left"
      round
      dense
      size="sm"
      :disable="favoritesActive"
      :icon="display.leftPanelOpen ? 'chevron_left' : 'chevron_right'"
      :color="display.leftPanelOpen ? 'grey-7' : 'primary'"
      @click="display.leftPanelOpen = !display.leftPanelOpen"
    >
      <q-tooltip>
        {{ favoritesActive
          ? 'В режиме «Избранные фото» панели скрыты'
          : (display.leftPanelOpen ? 'Скрыть' : 'Показать') + ' адреса и подборки' }}
      </q-tooltip>
    </q-btn>

    <q-btn
      class="edge-toggle edge-toggle--right"
      round
      dense
      size="sm"
      :disable="favoritesActive"
      :icon="display.rightPanelOpen ? 'chevron_right' : 'chevron_left'"
      :color="display.rightPanelOpen ? 'grey-7' : 'primary'"
      @click="display.rightPanelOpen = !display.rightPanelOpen"
    >
      <q-tooltip>
        {{ favoritesActive
          ? 'В режиме «Избранные фото» панели скрыты'
          : (display.rightPanelOpen ? 'Скрыть' : 'Показать') + ' клиентов и подборки' }}
      </q-tooltip>
    </q-btn>

    <q-dialog v-model="viewerOpen">
      <q-card style="width: 1100px; max-width: 95vw; max-height: 92vh">
        <q-card-section class="row items-center q-pb-sm">
          <!-- Simplified recognition address, with the position in the gallery. -->
          <div class="col ellipsis">
            <div class="text-subtitle1 ellipsis">
              {{ current?.legal_address || current?.simple_address || current?.address || 'требует проверки' }}
            </div>
            <div class="text-caption text-grey-7 ellipsis">
              {{ current?.filename }}
            </div>
            <!-- Фото из «Требуют проверки»: показываем, что предложил
                 дино-гибрид по обычной схеме, без порога. Только админ:
                 менеджер и гость видят лишь адрес и имя файла
                 (владелец, 18.11.2026). -->
            <div
              v-if="isAdmin && current && !current.address && current.suggested_address"
              class="text-caption text-orange-9 ellipsis"
            >
              Дино-гибрид предлагал: {{ current.suggested_address }}
              <template v-if="confidenceText(current.confidence)">
                · уверенность {{ confidenceText(current.confidence) }}
              </template>
            </div>
            <!-- Ближайшая альтернатива: видно, куда ещё можно отнести фото и
                 насколько выбор был однозначным. Только админ. -->
            <div
              v-if="isAdmin && (current?.runner_up_address || current?.margin != null)"
              class="text-caption text-grey-7 ellipsis"
            >
              <template v-if="current?.runner_up_address">
                рядом: {{ current.runner_up_address }}
                <template v-if="typeof current.runner_up_score === 'number'">
                  ({{ current.runner_up_score.toFixed(3) }})
                </template>
              </template>
              <template v-if="typeof current?.margin === 'number'">
                · отрыв {{ current.margin.toFixed(3) }}
              </template>
            </div>
          </div>
          <!-- Кнопки просмотрщика: широкие, с подписями, для всех ролей
               (владелец, 18.11.2026: админу — как и остальным). -->
          <q-btn
            dense
            flat
            icon="open_in_new"
            :label="'Открыть'"
            :disable="originalUnavailable"
            @click="openOriginal(current)"
          >
            <q-tooltip>
              {{ originalUnavailable ? `Оригинал недоступен: ${originalUnavailableReason}` : 'Открыть оригинал' }}
            </q-tooltip>
          </q-btn>
          <q-btn
            dense
            flat
            icon="download"
            :label="'Сохранить'"
            :disable="originalUnavailable"
            @click="saveOriginal(current)"
          >
            <q-tooltip>
              {{ originalUnavailable ? `Оригинал недоступен: ${originalUnavailableReason}` : 'Сохранить оригинал' }}
            </q-tooltip>
          </q-btn>
          <q-btn
            dense
            flat
            icon="image_search"
            :label="'Похожие'"
            :disable="!current?.has_billboard_crop"
            @click="openSimilar(current)"
          >
            <q-tooltip>
              {{
                current?.has_billboard_crop
                  ? 'Похожие фото (визуальный поиск)'
                  : 'Щит не найден — искать похожие не по чему'
              }}
            </q-tooltip>
          </q-btn>
          <q-btn dense flat icon="close" v-close-popup />
        </q-card-section>
        <q-separator />

        <!-- Оригинал пропал (том отмонтирован, файл удалён): запись и превью
             остаются, меняется только доступность оригинала. -->
        <q-banner
          v-if="originalUnavailable"
          dense
          rounded
          class="bg-orange-1 text-orange-9 q-ma-sm"
        >
          <template #avatar>
            <q-icon name="link_off" />
          </template>
          Оригинал недоступен ({{ originalUnavailableReason }}). Используйте
          превью — запись фото и его данные не удалены. Если файлы переехали на
          другой том, пути в базе правит scripts/remap_source_root.py
          («Переезд корпуса», docs/deployment.md), а утраченный файл берётся из
          бэкапа.
        </q-banner>

        <div class="row no-wrap" style="max-height: 80vh">
          <div class="col-7 column items-center bg-grey-3 q-pa-sm relative-position">
            <q-btn
              class="viewer-nav viewer-nav--left"
              round
              dense
              icon="chevron_left"
              :disable="!canPrev"
              @click="stepPhoto(-1)"
            >
              <q-tooltip>Предыдущее фото (←)</q-tooltip>
            </q-btn>

            <AuthImage
              :url="viewerUrl()"
              :ratio="4 / 3"
              fit="contain"
              class="rounded-borders"
              style="max-width: 100%"
            />

            <q-btn
              class="viewer-nav viewer-nav--right"
              round
              dense
              icon="chevron_right"
              :disable="!canNext"
              @click="stepPhoto(1)"
            >
              <q-tooltip>Следующее фото (→)</q-tooltip>
            </q-btn>
          </div>

          <div class="col-5 column" style="overflow: auto">
            <q-card-section class="q-gutter-xs">
              <div v-if="detailsLoading">
                <q-spinner-dots color="primary" size="28px" />
              </div>

              <template v-else>
                <div class="q-mt-sm">
                  <div class="row items-center">
                    <div class="text-caption text-grey col">
                      Юридический адрес
                    </div>
                    <q-btn
                      v-if="canUseCollective"
                      dense
                      flat
                      size="sm"
                      icon="edit"
                      @click="openAddressEditor"
                    >
                      <q-tooltip>Исправить юридический адрес</q-tooltip>
                    </q-btn>
                  </div>
                  <div>{{ info?.legal_address || '—' }}</div>
                  <div
                    v-if="!info?.legal_address && !details?.address_override"
                    class="text-caption text-grey-6"
                  >
                    Справочник адресов ещё не подключён.
                  </div>
                </div>

                <div class="row q-col-gutter-xs q-mt-sm">
                  <div class="col-6">
                    <div class="text-caption text-grey">Дата съёмки</div>
                    <div>{{ day(info?.taken_at) }}</div>
                  </div>
                  <div class="col-6">
                    <div class="text-caption text-grey">Дата загрузки</div>
                    <div>{{ day(info?.created_at) }}</div>
                  </div>
                </div>

                <div class="row q-col-gutter-xs q-mt-sm">
                  <div class="col-6">
                    <div class="text-caption text-grey">Размер</div>
                    <div>{{ pixels(info) }}</div>
                  </div>
                  <div class="col-6">
                    <div class="text-caption text-grey">Вес</div>
                    <div>{{ megabytes(info?.size_bytes) }}</div>
                  </div>
                </div>

                <!-- QWEN status: grey НЕТ, red !!!, orange ..., green ЕСТЬ -->
                <div class="row items-center q-gutter-xs q-mt-sm">
                  <div class="text-caption text-grey">Описание</div>
                  <q-badge
                    :color="qwenStatus(qwen).color"
                    :label="qwenStatus(qwen).label"
                  />
                  <q-badge
                    v-if="qwen?.qwen_model === 'manual-edit'"
                    color="orange"
                    label="изменено вручную"
                  />
                  <q-btn
                    v-if="canUseCollective"
                    dense
                    flat
                    size="sm"
                    icon="edit"
                    label="Редактировать"
                    @click="openQwenEditor"
                  />
                  <q-btn
                    v-if="canRunQwen"
                    dense
                    flat
                    size="sm"
                    icon="refresh"
                    label="Пересканировать"
                    :loading="rescanBusy"
                  >
                    <q-menu>
                      <q-list dense style="min-width: 260px">
                        <q-item
                          clickable
                          v-close-popup
                          @click="rescanPhoto('ollama')"
                        >
                          <q-item-section>
                            Локально
                            <span v-if="isAdmin && qwenModels.ollama" class="text-grey-7">
                              ({{ qwenModels.ollama }})
                            </span>
                          </q-item-section>
                        </q-item>
                        <q-item
                          clickable
                          v-close-popup
                          @click="rescanPhoto('openai')"
                        >
                          <q-item-section>
                            В облаке
                            <span v-if="isAdmin && qwenModels.openai" class="text-grey-7">
                              ({{ qwenModels.openai }})
                            </span>
                          </q-item-section>
                        </q-item>
                        <q-separator />
                        <q-item>
                          <q-item-section class="text-caption text-grey-7">
                            Пересканируется только это фото целиком, без
                            кропов. Прежнее описание сохранится в истории.
                            Облако отправляет кадр на внешний сервис.
                          </q-item-section>
                        </q-item>
                      </q-list>
                    </q-menu>
                  </q-btn>
                  <span v-if="isAdmin && qwen?.qwen_model" class="text-caption text-grey">
                    {{ qwen.qwen_model }}
                    <template v-if="qwen.qwen_time_sec">
                      · {{ qwen.qwen_time_sec.toFixed(1) }} c
                    </template>
                  </span>
                </div>

                <div v-if="qwen?.category" class="q-mt-sm">
                  <div class="text-caption text-grey">Категория</div>
                  <div>{{ qwen.category }}</div>
                </div>

                <div class="row q-col-gutter-sm q-mt-sm">
                  <div class="col-12 col-sm-6">
                    <div class="text-caption text-grey">Клиент</div>
                    <div class="ellipsis" :title="qwen?.client || ''">
                      {{ qwen?.client || (categoryInsteadOfClientBrand(qwen) ? qwen.category : '') || '—' }}
                      <span v-if="categoryInsteadOfClientBrand(qwen)" class="text-grey-6">
                        · категория
                      </span>
                    </div>
                  </div>
                  <div v-if="!clientBrandDuplicates(qwen)" class="col-12 col-sm-6">
                    <div class="text-caption text-grey">Бренд</div>
                    <div class="ellipsis" :title="qwen?.brand || ''">
                      {{ qwen?.brand || (categoryInsteadOfClientBrand(qwen) ? qwen.category : '') || '—' }}
                      <span v-if="categoryInsteadOfClientBrand(qwen)" class="text-grey-6">
                        · категория
                      </span>
                    </div>
                  </div>
                </div>

                <div v-if="qwen?.description" class="q-mt-sm">
                  <div class="text-caption text-grey">Описание</div>
                  <div class="text-body2">{{ qwen.description }}</div>
                </div>

                <div v-if="qwen?.error_message" class="q-mt-sm">
                  <q-banner class="bg-red-1 text-negative text-caption">
                    {{ qwen.error_message }}
                  </q-banner>
                </div>

                <div v-if="tagList(qwen).length" class="q-mt-sm">
                  <div class="text-caption text-grey">Теги</div>
                  <div class="row q-gutter-xs q-mt-xs">
                    <q-chip v-for="tag in tagList(qwen)" :key="tag" dense>
                      {{ tag }}
                    </q-chip>
                  </div>
                </div>

                <!-- История описаний — только админ: менеджеру и гостю она
                     не показывается (владелец, 18.11.2026). -->
                <q-expansion-item
                  v-if="isAdmin && qwenHistory.length"
                  class="q-mt-md"
                  dense
                  switch-toggle-side
                  :label="`История описаний (${qwenHistory.length})`"
                >
                  <div
                    v-for="item in qwenHistory"
                    :key="item.history_id"
                    class="q-mb-sm"
                  >
                    <div class="text-caption text-grey">
                      {{ historyLine(item) }}
                      <template v-if="item.total_tokens">
                        · {{ item.total_tokens }} токенов
                      </template>
                    </div>
                    <div class="text-body2">
                      {{ item.description || '—' }}
                    </div>
                  </div>
                  <div class="text-caption text-grey q-mt-sm">Текстовый лог</div>
                  <pre class="qwen-history-text">{{ qwenHistoryText }}</pre>
                </q-expansion-item>

                <div v-if="!qwen" class="text-caption text-grey q-mt-md">
                  Описания нет.
                </div>

                <div v-if="current?.source_directory" class="q-mt-md text-caption text-grey-7 ellipsis" :title="current.source_directory">
                  Исходный каталог: {{ current.source_directory }}
                </div>
                <div v-if="current?.source_root" class="q-mt-xs text-caption text-grey-7">
                  Том: {{ current.source_root }}
                  <span v-if="originalRootMissing" class="text-orange"> — не подключён</span>
                </div>
                <!-- photo_id — только админ (владелец, 18.11.2026); номер
                     в выборке остаётся всем. -->
                <div class="q-mt-xs row items-center no-wrap text-caption">
                  <template v-if="isAdmin">
                    <span class="text-grey q-mr-xs">ID:</span>
                    <span class="ellipsis">{{ current?.photo_id }}</span>
                    <q-btn
                      v-if="current?.photo_id"
                      flat
                      dense
                      round
                      size="xs"
                      icon="content_copy"
                      class="q-ml-xs"
                      aria-label="Скопировать ID"
                      @click="copyPhotoId(current.photo_id)"
                    >
                      <q-tooltip>Скопировать ID</q-tooltip>
                    </q-btn>
                    <q-space />
                  </template>
                  <span v-if="viewerIndex >= 0" class="text-grey" :class="isAdmin ? 'q-ml-sm' : 'q-ml-auto'">№ {{ viewerIndex + 1 }}</span>
                </div>
              </template>
            </q-card-section>
          </div>
        </div>
      </q-card>
    </q-dialog>

    <!-- Ручная правка текстового описания QWEN. -->
    <q-dialog v-model="qwenEditOpen">
      <q-card style="min-width: 560px; max-width: 94vw">
        <q-card-section class="text-subtitle1">
          Редактирование описания
        </q-card-section>
        <q-card-section class="q-gutter-sm">
          <div class="text-caption text-grey-7">
            Файл: {{ info?.filename || '—' }}
          </div>
          <div class="text-caption text-grey-7 ellipsis" :title="info?.source_path">
            Путь: {{ info?.source_path || '—' }}
          </div>
          <PhotoFieldsForm :fields="qwenEditFields" columns />
          <div class="text-caption text-grey-7">
            Прежнее описание сохранится в истории; запись будет помечена как
            «изменено вручную».
          </div>
          <q-expansion-item
            v-if="qwenHistory.length"
            dense
            switch-toggle-side
            :label="`История описаний (${qwenHistory.length})`"
          >
            <pre class="qwen-history-text">{{ qwenHistoryText }}</pre>
          </q-expansion-item>
        </q-card-section>
        <q-card-actions align="right">
          <q-btn flat label="Отмена" v-close-popup />
          <q-btn
            color="primary"
            label="Сохранить"
            :loading="qwenEditSaving"
            @click="saveQwenEditor"
          />
        </q-card-actions>
      </q-card>
    </q-dialog>

    <!-- Ручное исправление юридического адреса (ошибка распознавания). -->
    <q-dialog v-model="addressEditOpen">
      <q-card style="min-width: 460px; max-width: 92vw">
        <q-card-section class="text-subtitle1">
          Юридический адрес
        </q-card-section>
        <q-card-section class="q-gutter-sm">
          <!-- К какому именно файлу относится правка: имя и полный путь. -->
          <div class="text-caption text-grey-7">
            Файл: {{ info?.filename || '—' }}
          </div>
          <div class="text-caption text-grey-7 ellipsis" :title="info?.source_path">
            Путь: {{ info?.source_path || '—' }}
          </div>
          <q-select
            v-model="addressChoice"
            :options="addressOptions"
            option-value="address_id"
            option-label="label"
            emit-value
            map-options
            dense
            outlined
            options-dense
            label="Выберите адрес из справочника"
          />
          <div class="text-caption text-grey-7">
            Текущее распознавание: {{ info?.legal_address || '—' }}
          </div>
          <div class="text-caption text-grey-7">
            Исправление хранится в базе отдельно от результатов распознавания;
            сброс возвращает распознанный адрес.
          </div>
        </q-card-section>
        <q-card-actions align="right">
          <q-btn
            v-if="details?.address_override"
            flat
            color="negative"
            label="Сбросить"
            :loading="addressSaving"
            @click="resetAddressOverride"
          />
          <q-btn flat label="Отмена" v-close-popup />
          <q-btn
            color="primary"
            label="Сохранить"
            :disable="!addressChoice"
            :loading="addressSaving"
            @click="saveAddressOverride"
          />
        </q-card-actions>
      </q-card>
    </q-dialog>

    <!-- Подборка хранит отмеченные адреса или клиентов и восстанавливает
         этот выбор по клику в списке. -->
    <q-dialog v-model="bucketOpen">
      <q-card style="min-width: 400px">
        <q-card-section class="text-subtitle1">
          {{
            bucketScope === 'clients'
              ? 'Подборка клиентов'
              : 'Подборка адресов'
          }}
        </q-card-section>
        <q-separator />
        <q-card-section class="q-gutter-sm">
          <div class="text-body2">
            В подборку войдут отмеченные
            {{ bucketScope === 'clients' ? 'клиенты' : 'адреса' }}:
            <b>{{ bucketValues.length }}</b>
          </div>
          <div class="text-caption text-grey-7">
            {{ bucketValues.join(', ') || '—' }}
          </div>

          <q-select
            v-model="bucketId"
            :options="bucketOptions"
            emit-value
            map-options
            dense
            outlined
            clearable
            label="Обновить существующую подборку"
            hint="или оставьте пустым и введите название новой"
          />
          <q-input
            v-model="newName"
            dense
            outlined
            label="Название новой подборки"
            :disable="!!bucketId"
            @keyup.enter="saveToBucket"
          />
        </q-card-section>
        <q-card-actions align="right">
          <q-btn flat label="Отмена" v-close-popup />
          <q-btn color="primary" label="Сохранить" :loading="bucketBusy" @click="saveToBucket" />
        </q-card-actions>
      </q-card>
    </q-dialog>

    <!-- Название нового избранного: в него уходят фото, отмеченные
         чекбоксами в гриде (владелец, 20.11.2026). -->
    <q-dialog v-model="addFavoritesOpen">
      <q-card style="min-width: 360px">
        <q-card-section class="text-subtitle1">Добавить фото в избранное</q-card-section>
        <q-separator />
        <q-card-section>
          <q-input
            v-model="addFavoritesName"
            dense
            outlined
            label="Название избранного"
            autofocus
            @keyup.enter="addSelectionToFavorites"
          />
          <div class="text-caption text-grey q-mt-sm">
            В избранное попадут отмеченные чекбоксами фото: {{ store.selected.length }}.
          </div>
        </q-card-section>
        <q-card-actions align="right">
          <q-btn flat label="Отмена" v-close-popup />
          <q-btn
            color="primary"
            label="Сохранить"
            :loading="favoritesAddBusy"
            @click="addSelectionToFavorites"
          />
        </q-card-actions>
      </q-card>
    </q-dialog>

    <!-- Display settings; the same panel is duplicated in the technical section -->
    <q-dialog v-model="settingsOpen">
      <q-card style="min-width: 380px; max-width: 92vw">
        <q-card-section class="text-subtitle1">
          Настройки отображения
        </q-card-section>
        <q-separator />
        <q-card-section class="row q-col-gutter-md">
          <div :class="canUseCollective ? 'col-12 col-md-6' : 'col-12'">
            <DisplaySettings />
          </div>
          <!-- Нормализация клиентов и брендов: справа, только форма и список
               имён, без журнала (он остался в техразделе). -->
          <div v-if="canUseCollective" class="col-12 col-md-6">
            <ClientNormalization compact />
          </div>
        </q-card-section>
        <q-card-actions align="right">
          <q-btn flat label="Закрыть" v-close-popup />
        </q-card-actions>
      </q-card>
    </q-dialog>

    <!-- Совпадения по dHash загруженного макета. -->
    <q-dialog v-model="hashMatchesOpen">
      <q-card style="width: min(920px, 95vw); max-height: 84vh">
        <q-card-section class="text-subtitle1">
          Совпадения кропов по dHash
        </q-card-section>
        <q-separator />
        <q-card-section style="max-height: 64vh; overflow: auto">
          <q-markup-table dense flat bordered>
            <thead>
              <tr>
                <th class="text-left">Фото</th>
                <th class="text-right">Кроп</th>
                <th class="text-right">dHash</th>
                <th class="text-right">pHash</th>
                <th class="text-right">Итог</th>
                <th class="text-left">Адрес</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in mediaHashMatches" :key="`${item.photo_id}:${item.region_id || item.crop_index}`">
                <td class="text-left">{{ item.photo_id }}</td>
                <td class="text-right">{{ Number(item.crop_index) + 1 }}</td>
                <td class="text-right">{{ item.dhash_distance ?? '—' }}</td>
                <td class="text-right">{{ item.phash_distance ?? '—' }}</td>
                <td class="text-right">
                  <q-badge :color="item.same_frame ? 'positive' : 'grey-7'">
                    {{ item.distance }}
                  </q-badge>
                </td>
                <td class="text-left">{{ item.address || '—' }}</td>
              </tr>
            </tbody>
          </q-markup-table>
        </q-card-section>
        <q-card-actions align="right">
          <q-btn flat label="Закрыть" v-close-popup />
        </q-card-actions>
      </q-card>
    </q-dialog>

    <!-- Совпадения по CLIP (визуальное сходство кропов). -->
    <q-dialog v-model="visualMatchesOpen">
      <q-card style="width: min(920px, 95vw); max-height: 84vh">
        <q-card-section class="text-subtitle1">
          Совпадения кропов по CLIP
        </q-card-section>
        <q-separator />
        <q-card-section style="max-height: 64vh; overflow: auto">
          <q-markup-table dense flat bordered>
            <thead>
              <tr>
                <th class="text-left">Фото</th>
                <th class="text-right">Кроп</th>
                <th class="text-right">CLIP</th>
                <th class="text-left">Бренд</th>
                <th class="text-left">Адрес</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in mediaVisualMatches" :key="`${item.photo_id}:${item.region_id}`">
                <td class="text-left">{{ item.photo_id }}</td>
                <td class="text-right">{{ Number(item.crop_index ?? 0) + 1 }}</td>
                <td class="text-right">
                  <q-badge :color="item.score >= 0.85 ? 'positive' : item.score >= 0.7 ? 'teal' : 'grey-7'">
                    {{ item.score.toFixed(2) }}
                  </q-badge>
                </td>
                <td class="text-left">{{ item.brand || '—' }}</td>
                <td class="text-left">{{ item.address || '—' }}</td>
              </tr>
            </tbody>
          </q-markup-table>
          <div v-if="mediaVisualError" class="text-caption text-orange-9 q-mt-sm">
            Визуальный источник недоступен: {{ mediaVisualError }}
          </div>
        </q-card-section>
        <q-card-actions align="right">
          <q-btn flat label="Закрыть" v-close-popup />
        </q-card-actions>
      </q-card>
    </q-dialog>

    <!-- Похожие фото (CLIP): сетка совпадений для открытого фото.
         Диапазон дат съёмки — циклом; отмеченные фото уходят в «Избранное».
         Score видит только администратор (владелец, 18.11.2026). -->
    <q-dialog v-model="similarOpen">
      <!-- no-wrap: у Quasar .column включает flex-wrap: wrap, и при малейшем
           переполнении дочерние секции уезжают вбок второй колонкой
           (появлялся горизонтальный скролл). max-width: диалог Quasar по
           умолчанию ограничивает карточку 560px. -->
      <q-card
        style="width: min(1120px, calc(100vw - 48px)); max-width: min(1120px, calc(100vw - 48px)); max-height: 88vh"
        class="column no-wrap similar-card"
      >
        <q-card-section class="row items-center similar-head">
          <div class="col">
            <div class="text-subtitle1">
              Похожие фото
              <span class="text-caption text-grey-7">
                (найдено {{ similarTotal ?? similarItems.length }} · показано
                {{ similarItems.length }} · отмечено {{ similarCheckedCount }})
              </span>
            </div>
            <div class="text-caption text-grey-7 ellipsis">
              запрос: {{ similarPhotoId }}
            </div>
          </div>
          <q-btn
            dense
            outline
            icon="date_range"
            :label="similarRange.label"
            @click="cycleSimilarRange"
          >
            <q-tooltip>
              Глубина поиска по дате съёмки — клик переключает: неделя, месяц,
              3 месяца, полгода, год, всё время.
            </q-tooltip>
          </q-btn>
        </q-card-section>
        <q-separator class="similar-fixed" />
        <!-- Тело прокручивается внутри карточки: кнопки внизу не уезжают
             за экран, когда в панели появляется поле названия избранного. -->
        <q-card-section
          class="similar-body"
          @scroll.passive="onSimilarScroll"
        >
          <div v-if="similarLoading" class="row justify-center q-my-lg">
            <q-spinner-dots color="primary" size="36px" />
          </div>
          <div v-else-if="!similarItems.length" class="text-caption text-grey-7">
            Ничего не найдено в диапазоне «{{ similarRange.label }}».
          </div>
          <div v-else class="similar-grid">
            <q-card
              v-for="item in similarItems"
              :key="item.region_id"
              flat
              bordered
              class="similar-tile"
              :class="{ 'similar-tile--picked': similarChecked[item.photo_id] }"
            >
              <!-- Фото — лупа: пока зажата мышь над снимком, превью увеличено.
                   Отметка чекбоксом — кликом по белому полю карточки (ниже). -->
              <div
                class="relative-position similar-tile__media"
                @mousedown.prevent="similarZoom = item"
                @mouseup="similarZoom = null"
              >
                <AuthImage
                  :url="previewUrl(item.photo_id, 'small')"
                  class="similar-tile__img"
                />
                <q-icon name="search" size="26px" class="similar-tile__zoom" />
                <q-checkbox
                  :model-value="Boolean(similarChecked[item.photo_id])"
                  dense
                  class="similar-tile__check"
                  @mousedown.stop
                  @update:model-value="toggleSimilarCheck(item)"
                  @click.stop
                />
              </div>
              <q-card-section
                class="q-pa-xs similar-tile__info"
                @click="toggleSimilarCheck(item)"
              >
                <div
                  class="text-caption ellipsis-2-lines"
                  :title="item.address || ''"
                >
                  {{ item.address || '—' }}
                </div>
                <div
                  v-if="!similarManagerTextOnly"
                  class="text-caption text-grey-7 ellipsis-2-lines"
                  :title="item.brand || item.client || ''"
                >
                  {{ item.brand || item.client || '—' }}
                </div>
                <div
                  class="text-caption text-grey-8"
                  :class="{ 'q-mt-xs': !similarManagerTextOnly }"
                >
                  съёмка {{ day(item.taken_at) || '—' }}
                </div>
                <div
                  v-if="!similarManagerTextOnly"
                  class="text-caption text-grey-8"
                >
                  загрузка {{ day(item.created_at) || '—' }}
                </div>
                <!-- Служебные данные кропа (номер вырезки и сходство) —
                     только администратору: менеджер и гость видят карточку
                     объявления без внутренней механики поиска
                     (владелец, 21.11.2026). -->
                <div
                  v-if="canSeeScores"
                  class="row items-center justify-between q-mt-xs"
                >
                  <q-badge color="teal" :label="item.score.toFixed(2)" />
                  <span class="text-caption text-grey-7">
                    кроп {{ (item.crop_index ?? 0) + 1 }}
                  </span>
                </div>
              </q-card-section>
            </q-card>
          </div>

          <!-- Догрузка по скроллу: первая страница уже в сетке, дальше —
               порциями по SIMILAR_PAGE, без тяжёлого ответа на все 42 тыс. -->
          <div v-if="similarHasMore" class="row justify-center q-py-md">
            <q-spinner-dots
              v-if="similarLoadingMore"
              color="primary"
              size="26px"
            />
            <q-btn
              v-else
              flat
              dense
              no-caps
              color="primary"
              label="Показать ещё"
              @click="loadMoreSimilar"
            />
          </div>
          <div
            v-else-if="similarItems.length"
            class="text-caption text-grey-7 text-center q-py-md"
          >
            Показаны все совпадения ({{ similarItems.length }})
          </div>
        </q-card-section>
        <!-- Лупа: увеличенное превью видно, пока мышь зажата; отпустили — пропало.
             Всплывает без рамки и кнопок, размером с снимок в просмотрщике
             (7/12 ширины его карточки ≈ 624px, 4:3); клики проходит насквозь. -->
        <div v-if="similarZoom" class="similar-zoom">
          <AuthImage
            :url="previewUrl(similarZoom.photo_id, 'middle')"
            :ratio="4 / 3"
            fit="contain"
            class="similar-zoom__img"
          />
        </div>
        <q-separator class="similar-fixed" />
        <q-card-actions class="row items-center justify-between q-px-md similar-actions">
          <div class="row items-center q-gutter-sm">
            <q-btn
              flat
              label="Выбрать все"
              :disable="!similarItems.length || similarSelectAllBusy"
              :loading="similarSelectAllBusy"
              @click="selectAllSimilar()"
            >
              <q-tooltip>
                Отметить все совпадения, показанные сейчас в сетке
              </q-tooltip>
            </q-btn>
            <q-btn
              flat
              label="Очистить"
              :disable="!similarCheckedCount"
              @click="clearSimilarChecked"
            />
          </div>
          <div class="row items-center q-gutter-sm">
            <q-btn flat label="Закрыть" @click="closeSimilar" />
            <!-- «Избранное» уходит в список избранных панели фильтров грида.
                 Имя по умолчанию — номер xxxx; можно заменить перед сохранением. -->
            <q-input
              v-if="canUseCollective && similarCheckedCount > 0"
              v-model="similarFavName"
              dense
              outlined
              clearable
              style="width: 220px"
              placeholder="Название избранного"
              :disable="similarFavoritesBusy"
              @keydown.enter.prevent="saveSimilarFavorites"
            />
            <q-btn
              v-if="canUseCollective"
              unelevated
              no-caps
              color="primary"
              icon="star"
              label="Избранное"
              :disable="!similarCheckedCount"
              :loading="similarFavoritesBusy"
              @click="saveSimilarFavorites()"
            />
          </div>
        </q-card-actions>
      </q-card>
    </q-dialog>

    <!-- Ручной режим умного поиска: превью, метаданные, правка полей QWEN. -->
    <q-dialog v-model="manualOpen" @hide="closeManual()">
      <q-card style="width: min(680px, 94vw)">
        <q-card-section class="panel-title">Поиск по медиа — ручной режим</q-card-section>
        <q-separator />
        <q-card-section class="row q-col-gutter-md">
          <div class="col-12 col-sm-5">
            <video
              v-if="manualIsVideo && manualPreviewUrl"
              ref="manualVideoRef"
              :src="manualPreviewUrl"
              class="manual-preview"
              controls
              @loadedmetadata="onVideoMeta"
              @seeked="onVideoSeek"
            />
            <img
              v-else-if="manualPreviewUrl"
              :src="manualPreviewUrl"
              class="manual-preview"
              @load="onPreviewLoad"
            />
            <div v-else class="manual-preview flex flex-center text-grey">
              (превью недоступно)
            </div>

            <div v-if="manualIsVideo" class="q-mt-sm">
              <q-slider
                v-model="manualFrameSec"
                :min="0"
                :max="Math.max(1, manualDuration)"
                :step="1"
                label
                label-always
                @update:model-value="seekToFrame"
              />
              <div class="text-caption text-grey-8">
                Кадр для описания: {{ manualFrameSec }} с
              </div>
            </div>

            <div class="text-caption text-grey-8 q-mt-sm">
              <div>Файл: {{ manualFile?.name }}</div>
              <div v-if="manualMeta">Вес: {{ manualMeta.sizeMb }} МБ</div>
              <div v-if="manualIsVideo && manualResolution">Разрешение: {{ manualResolution }}</div>
              <div v-else-if="manualMeta?.width">Размер: {{ manualMeta.width }}×{{ manualMeta.height }}</div>
              <div v-if="manualIsVideo && manualDuration">Длительность: {{ manualDuration }} с</div>
              <div v-if="manualIsVideo && manualCodec">Кодек: {{ manualCodec }}</div>
              <div v-if="manualMeta?.date">Изменён: {{ manualMeta.date }}</div>
              <div v-if="manualModel">Модель: {{ manualModel }}</div>
            </div>
          </div>

          <div class="col-12 col-sm-7">
            <div v-if="manualStage === 'idle'" class="text-caption text-grey-8">
              Нажмите «Описать» — QWEN опишет файл, поля ниже можно будет
              поправить перед поиском.
            </div>
            <template v-else>
              <PhotoFieldsForm
                :fields="manualFields"
                tags-hint="Теги тоже участвуют в поиске"
              />
            </template>
          </div>
        </q-card-section>

        <q-card-actions align="right">
          <q-btn flat label="Отмена" @click="closeManual()" />
          <q-btn
            v-if="manualStage === 'idle'"
            color="secondary"
            icon="auto_awesome"
            label="Описать (QWEN)"
            :loading="manualStage === 'describing'"
            @click="runDescribe"
          />
          <template v-else>
            <q-btn
              color="primary"
              icon="search"
              label="Поиск"
              :loading="manualStage === 'searching'"
              :disable="!manualHasTerms"
              @click="runManualSearch"
            />
            <q-btn flat label="Описать заново" @click="runDescribe" />
          </template>
        </q-card-actions>
        <div v-if="manualQwenText" class="text-caption text-grey-7 q-px-md q-pb-xs">
          {{ manualQwenText }}
        </div>
        <q-linear-progress v-if="manualStage === 'describing'" indeterminate color="secondary" />
        <q-linear-progress v-if="manualStage === 'searching'" indeterminate color="primary" />
      </q-card>
    </q-dialog>
  </q-page>
</template>

<style scoped>
/* Нередактируемая фраза отчёта внутри строки поиска. */
.report-prefix {
  white-space: nowrap;
  color: var(--q-primary);
}

/* Статус ИИ-отчёта в строке поиска: только информация, не текст для правки. */
.assistant-status :deep(.q-field__native),
.assistant-status :deep(input) {
  user-select: none;
  caret-color: transparent;
}
/* The page itself does not scroll: the filter column is sticky and the grid
   scrolls inside its own container, so the toolbars stay in place.
   --app-chrome — суммарная высота шапки и подвала, её измеряет App.vue: низ
   грида упирается ровно в подвал без зашитых значений. */
.photos-page {
  height: calc(100vh - var(--app-chrome, 85px));
  overflow: hidden;
}

/* Кнопка размерности грида: мини-сетка «крестики-нолики» (3 ряда,
   колонок — сколько фактически в гриде) рядом с цифрой настройки. */
.cells-preview {
  display: inline-grid;
  grid-template-columns: repeat(var(--cells-cols, 3), 6px);
  grid-auto-rows: 6px;
  gap: 1px;
  opacity: 0.75;
}

.cells-preview__cell {
  box-sizing: border-box;
  border: 1px solid currentColor;
}

.cells-preview__value {
  margin-left: 4px;
  font-weight: 600;
}

/* Похожие фото: карточка — flex-колонка фиксированной максимальной
   высоты. Шапка и нижняя панель с кнопками не сжимаются, прокручивается
   только тело, поэтому «Выбрать все» (после него в панели появляется поле
   названия избранного) не выдавливает кнопки за пределы диалога
   (владелец, 16.12.2026). */
.similar-card {
  overflow: hidden;
}

.similar-head {
  gap: 8px;
}

.similar-head,
.similar-actions,
.similar-fixed {
  flex: none;
}

.similar-body {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  overflow-x: hidden;
}

/* Ровные карточки в три колонки, чекбокс поверх превью
   (владелец, 18.11.2026). */
.similar-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
}

.similar-tile__img {
  display: block;
  width: 100%;
  aspect-ratio: 4 / 3;
  object-fit: cover;
}

.similar-tile__check {
  position: absolute;
  top: 2px;
  left: 2px;
  background: rgba(255, 255, 255, 0.75);
  border-radius: 4px;
}

.similar-tile--picked {
  outline: 2px solid var(--q-primary, #1976d2);
}

/* Лупа (владелец, 20.11.2026): снимок карточки — зажатие мыши показывает
   увеличенное превью; отметка — клик по белому полю под фото. */
.similar-tile__media {
  cursor: zoom-in;
}

.similar-tile__zoom {
  position: absolute;
  right: 6px;
  bottom: 6px;
  padding: 5px;
  color: #fff;
  background: rgba(0, 0, 0, 0.45);
  border-radius: 50%;
  opacity: 0;
  transition: opacity 0.15s;
  pointer-events: none;
}

.similar-tile__media:hover .similar-tile__zoom {
  opacity: 1;
}

.similar-tile__info {
  cursor: pointer;
}

/* Всплывающая лупа: плавающий снимок без рамки и кнопок по центру экрана,
   размером с фото в просмотрщике; клики проходят насквозь (mouseup
   ловит карточка, а не попап) — превью держится, пока мышь зажата. */
.similar-zoom {
  position: fixed;
  top: 50%;
  left: 50%;
  z-index: 6000;
  width: min(624px, 60vw);
  transform: translate(-50%, -50%);
  border-radius: 4px;
  overflow: hidden;
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.35);
  pointer-events: none;
}

/* Строка тегов: одна линия без рамки; полоса прокрутки скрыта, колесо
   мыши прокручивает её по горизонтали (см. onTagsWheel). */
/* Правая колонка — flex-элемент: без min-width: 0 она растягивается под
   содержимое (длинную строку тегов), и та не получает прокрутку. */
.grid-main {
  min-width: 0;
}

/* «Наверх» лежит поверх грида в правом нижнем углу и не мешает просмотру:
   полупрозрачная, при наведении и фокусе проявляется полностью. */
.grid-to-top {
  position: absolute;
  right: 12px;
  bottom: 12px;
  z-index: 5;
  opacity: 0.45;
  transition: opacity 0.15s ease;
}

.grid-to-top:hover,
.grid-to-top:focus-visible {
  opacity: 1;
}

.tags-row {
  display: flex;
  align-items: center;
  gap: 4px;
  border: 0;
  background: transparent;
  overflow-x: auto;
  overflow-y: hidden;
  white-space: nowrap;
  min-width: 0;
  max-width: 100%;
  scrollbar-width: none;      /* Firefox */
  -ms-overflow-style: none;   /* старый Edge */
}

/* Курсор-подсказка: строку можно листать колесом или потянуть мышью. */
.tags-row.is-scrollable {
  cursor: grab;
}

.tags-row.is-dragging {
  cursor: grabbing;
  user-select: none;
}

/* У тегов остаётся обычный курсор: крестик должен читаться как кнопка. */
.tags-row .q-chip {
  cursor: default;
}

.tags-row::-webkit-scrollbar {
  display: none;
  height: 0;
}

.tag-chip {
  flex: 0 0 auto;
}

.client-summary {
  margin-left: 6px;
  font-size: 12px;
  font-weight: 300;
  white-space: nowrap;
  color: #455a64;
}

body.body--dark .client-summary {
  color: #b0bec5;
}

.client-help {
  color: #78909c;
  cursor: help;
}

/* Живая строка о ходе DINO/HYBRID: не должна растягивать панель фильтров. */
.pipeline-live {
  max-width: 40vw;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* Счётчик выделения — кликабельный: снимает весь выбор. */
.selection-badge {
  cursor: pointer;
}

/* Чекбокс режима в заголовке панели: адреса ↔ клиенты (владелец,
   20.11.2026). Отступ, чтобы он не липнул к слову. */
.mode-check {
  margin-right: 2px;
}

/* Счётчик адресов за выбранный период: зелёный тонкий шрифт перед общим. */
.period-count {
  color: #2e7d32;
  font-weight: 300;
  font-size: 12px;
  margin-right: 10px;
}

body.body--dark .period-count {
  color: #81c784;
}

/* Строка адреса: имя и числа всегда на одной линии. */
.address-line {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  min-width: 0;
}

.unresolved-sub {
  padding-left: 40px;
}

.address-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.address-count {
  flex: 0 0 auto;
  white-space: nowrap;
}

.address-summary {
  margin-left: 8px;
  text-transform: none;
  letter-spacing: 0;
  white-space: nowrap;
  color: #455a64;
  font-weight: 500;
}

body.body--dark .address-summary {
  color: #cfd8dc;
}

/* Полоса-разделитель между блоком фильтров и сеткой фотографий. */
.grid-divider {
  height: 3px;
  margin-bottom: 10px;
  border-radius: 2px;
  background: linear-gradient(
    90deg,
    rgba(0, 0, 0, 0.12),
    rgba(0, 0, 0, 0.04)
  );
}

body.body--dark .grid-divider {
  background: linear-gradient(
    90deg,
    rgba(255, 255, 255, 0.18),
    rgba(255, 255, 255, 0.06)
  );
}

/* Боковая панель — колонка: список адресов/клиентов сверху и «Подборки» снизу.
   Раньше это был обычный блок с прокруткой всей колонки, и карточка подборок
   получала нулевую высоту: её список (`q-scroll-area.col`) требует определённой
   высоты, а `flex: 1` в блочном контейнере ничего не значит. Владелец видел
   только заголовок «Подборки» с плюсом, а сами подборки не отображались. */
.left-panel,
.right-panel {
  height: 100%;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

/* Список адресов/клиентов задан фиксированной высотой и уступает место
   подборкам, если окно ниже: иначе подборки уехали бы под нижний край. */
.left-panel > .q-card:first-child,
.right-panel > .q-card:first-child {
  flex: 0 1 auto;
  min-height: 120px;
}

/* Прокручиваются сами списки, а не панель целиком. */
.left-panel :deep(.q-scroll-area),
.right-panel :deep(.q-scroll-area) {
  min-height: 0;
}

/* Кнопки у краёв: панель складывается, кнопка остаётся на виду. */
.edge-toggle {
  position: fixed;
  top: 50%;
  transform: translateY(-50%);
  z-index: 10;
  opacity: 0.9;
}

.edge-toggle--left {
  left: 4px;
}

.edge-toggle--right {
  right: 4px;
}

.grid-scroll {
  min-height: 0;
  overflow-y: auto;
  /* Один тон с шапками боковых панелей: сетка отделяется от белой страницы. */
  background: #eef0f3;
  border-radius: 10px;
  padding: 10px;
}

body.body--dark .grid-scroll {
  background: rgba(255, 255, 255, 0.05);
}

.photo-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}

.photo-card {
  position: relative;
  overflow: hidden;
}

.hidden-input {
  display: none;
}

.photo-check {
  position: absolute;
  top: 4px;
  left: 4px;
  z-index: 2;
  background: rgba(255, 255, 255, 0.85);
  border-radius: 4px;
}

/* «Похожие» на плитке: в правом нижнем углу превью, проявляется при
   наведении; на тач-устройствах (нет hover) видна постоянно. */
.photo-similar {
  position: absolute;
  right: 6px;
  bottom: 6px;
  z-index: 2;
  background: rgba(255, 255, 255, 0.85);
  opacity: 0;
  transition: opacity 0.15s ease;
}

.photo-card:hover .photo-similar {
  opacity: 1;
}

@media (hover: none) {
  .photo-similar {
    opacity: 1;
  }
}

/* Превью выбранного файла в ручном режиме поиска. */
.manual-preview {
  width: 100%;
  max-height: 320px;
  object-fit: contain;
  background: #f4f5f7;
  border-radius: 8px;
  min-height: 120px;
}

/* Transparent arrows over the preview image. */
.viewer-nav {
  position: absolute;
  top: 50%;
  transform: translateY(-50%);
  z-index: 3;
  background: rgba(255, 255, 255, 0.25);
  color: #212121;
}

.viewer-nav--left {
  left: 6px;
}

.viewer-nav--right {
  right: 6px;
}

.qwen-history-text {
  margin: 6px 0 0;
  max-height: 260px;
  overflow: auto;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font: 0.76rem/1.4 ui-monospace, SFMono-Regular, Menlo, monospace;
  color: #455a64;
  background: #f5f6f8;
  border-radius: 6px;
  padding: 8px;
}

/* Строка панели, у которой есть фото по текущему поиску. Не фильтр, а
   подсветка: списки остаются полными (владелец, 29.10.2026). */
.panel-match {
  box-shadow: inset 3px 0 0 #ffb300;
  background: rgba(255, 179, 0, 0.14);
}
</style>
