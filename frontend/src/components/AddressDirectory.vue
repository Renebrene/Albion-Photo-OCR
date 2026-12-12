<script setup>
// Address directory (schema/022): the human-readable names behind a
// recognition id. The grid shows the same names as soon as an id is mapped
// here, and downloads can use them as file names (see the display settings).
import { computed, onMounted, ref } from 'vue'
import { Notify } from 'quasar'

import {
  createAddress,
  deleteAddress,
  fetchAddressDirectory,
  fetchAddressSides,
  fetchUnassignedFingerprints,
  importAddresses,
  setAddressFingerprints,
  updateAddress,
} from '../api/client'
import { useAsyncAction } from '../composables/useAsyncAction'
import { confirmDialog } from '../composables/confirmDialog'

// Закладки справочника (задание, п. 6а): «Экраны» и «Остальное». У каждой своя
// таблица и своя загрузка XLS; адрес попадает в закладку при создании и
// сохраняет её при последующих импортах.
const scope = ref('screens')

// Поверхности A(1), A(2), A(3) показываются одной строкой — стороной (правило
// «Сайта»: у щита и видеоэкрана A1/A2 остаются разными сторонами). Если у
// стороны несколько поверхностей, действия спрашивают, к какой применить.
const sideByScope = ref({ screens: [], other: [] })
// Порядковый номер строки: колонка «Сторона» убрана, сторону видно в самой
// строке адреса, а по номеру удобно называть строку в разговоре и в отчёте
// (задание, 28.10.2026).
const sideItems = computed(() =>
  (sideByScope.value[scope.value] || []).map((row, index) => ({
    ...row,
    row_number: index + 1,
  })),
)

// В закладках считаем стороны — таблица показывает их же, а не поверхности.
const scopeCounts = computed(() => ({
  screens: (sideByScope.value.screens || []).length,
  other: (sideByScope.value.other || []).length,
}))

const surfacePickerOpen = ref(false)
const surfacePicker = ref({ surfaces: [], action: null, label: '' })

/** Выполнить действие над стороной: над поверхностью или через выбор. */
function runOnSurface(row, action, label) {
  const surfaces = (row.surfaces || []).map((item) => ({
    ...item,
    simple_address: item.simple_address || row.simple || '',
    number: item.number || row.number || '',
    format: row.format,
    city: row.city,
    scope: row.scope,
  }))

  if (!surfaces.length) return

  if (surfaces.length === 1) {
    action(surfaces[0])
    return
  }

  surfacePicker.value = { surfaces, action, label }
  surfacePickerOpen.value = true
}

function pickSurface(item) {
  const pending = surfacePicker.value
  surfacePickerOpen.value = false

  if (pending && typeof pending.action === 'function') pending.action(item)
}
const unassigned = ref([])
const loading = ref(false)

// "new address" form
const newLegal = ref('')
const newSimple = ref('')
const newNumber = ref('')

// number edit dialog (schema/064) — номер таблички «Разр. № …»
const numberOpen = ref(false)
const numberTarget = ref(null)
const numberDraft = ref('')
const numberBusy = ref(false)

// edit dialog
const editOpen = ref(false)
const editTarget = ref(null)

// fingerprint mapping dialog
const mapOpen = ref(false)
const mapTarget = ref(null)
const mapSelected = ref([])

const busy = computed(() => loading.value)

// import from a spreadsheet
const importInput = ref(null)
const importing = ref(false)
// Выбранный файл можно сначала «примерить»: выгрузка каталога на 1500 строк
// иначе сразу меняет сотни совпавших адресов. Ничего нового не создаётся.
const importDryRun = ref(false)
// Диалог поиска/загрузки: выбор файла, предпросмотр и импорт номеров.
const importOpen = ref(false)
const importResult = ref(null)
const importFileName = ref('')
const importNumbersOnly = ref(false)

function openImportDialog() {
  importResult.value = null
  importFileName.value = ''
  importOpen.value = true
}

function pickImportFile() {
  importDryRun.value = false
  importInput.value?.click()
}

function pickPreviewFile() {
  importDryRun.value = true
  importInput.value?.click()
}

function chooseImport(dryRun) {
  importDryRun.value = dryRun
  importOpen.value = true
  importInput.value?.click()
}

async function onImportFileChosen(event) {
  const [file] = Array.from(event.target.files || [])
  event.target.value = ''

  if (!file) return

  const dryRun = importDryRun.value
  importFileName.value = file.name

  importing.value = true

  try {
    const result = await importAddresses(file, {
      dryRun,
      scope: scope.value,
      numbersOnly: scope.value === 'other' && importNumbersOnly.value,
    })
    importResult.value = result
    Notify.create({
      type: dryRun ? 'info' : 'positive',
      message:
        `${dryRun ? 'Предпросмотр (база не изменена)' : 'Импорт'}: ` +
        `строк ${result.rows}, ` +
        `обновлено ${result.updated}, без изменений ${result.skipped}` +
        (result.renamed ? `, переименовано слепков ${result.renamed}` : '') +
        (result.errors?.length ? `, ошибок ${result.errors.length}` : ''),
    })

    // Предпросмотр ничего не меняет — перечитывать справочник незачем.
    if (!dryRun) {
      importOpen.value = false
      await load()
    }
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    importing.value = false
  }
}

// Колонки объявлены один раз: литерал в шаблоне создавался заново на каждой
// отрисовке, а q-table по нему пересобирает строки.
// Сведённый вид: одна строка — одна сторона со счётчиком поверхностей.
/**
 * Адрес строки со стороной: «Комарова 13, A».
 *
 * Так же подписаны адреса в списке выбора слепка (`FingerprintsList`), поэтому
 * сторона ушла из отдельной колонки в строку адреса.
 */
function addressLine(row) {
  return row.side ? `${row.base}, ${row.side}` : row.base
}

/** Идентификаторы всех поверхностей стороны — без повторов. */
function sideFingerprints(row) {
  return [...new Set((row.surfaces || []).flatMap((item) => item.fingerprints || []))]
}

/** Архивные слепки стороны: показываются серым, в выборе не участвуют. */
function sideInactiveFingerprints(row) {
  return [
    ...new Set((row.surfaces || []).flatMap((item) => item.inactive_fingerprints || [])),
  ]
}

const columns = [
  { name: 'num', label: '№', field: 'row_number', align: 'left' },
  { name: 'base', label: 'Адрес', field: 'base', align: 'left' },
  // Номер конструкции с таблички «Разр. № …» (schema/064). Редактируется в
  // ячейке; по нему OCR/Нумерация присваивает адрес напрямую.
  { name: 'number', label: 'Номер', field: 'number', align: 'left' },
  // Приходит из XLS (колонка «Формат»); на «Экранах» — всегда «Видеоэкран».
  { name: 'format', label: 'Формат', field: 'format', align: 'left' },
  { name: 'city', label: 'Город', field: 'city', align: 'left' },
  { name: 'fp', label: 'Идентификаторы', field: 'surfaces', align: 'left' },
  { name: 'count', label: 'Поверхностей', field: 'count', align: 'right' },
  { name: 'actions', label: '', field: 'base', align: 'right' },
]

async function load() {
  loading.value = true
  try {
    const [screenSides, otherSides, free] = await Promise.all([
      fetchAddressSides('screens'),
      fetchAddressSides('other'),
      fetchUnassignedFingerprints(),
    ])
    sideByScope.value = {
      screens: screenSides.items || [],
      other: otherSides.items || [],
    }
    unassigned.value = free.items || []
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    loading.value = false
  }
}

// Удаление адреса необратимо (на него ссылаются слепки, он даёт юридическое
// имя при скачивании), поэтому спрашиваем подтверждение и блокируем кнопку.
const { busy: editBusy, run: editRun } = useAsyncAction()
const { busy: mapBusy, run: mapRun } = useAsyncAction()
const { busy: removeBusy, run: removeRun } = useAsyncAction()

onMounted(load)

async function addAddress() {
  const legal = newLegal.value.trim()
  const simple = newSimple.value.trim()

  if (!legal && !simple) {
    Notify.create({
      type: 'warning',
      message: 'Заполните юридическое или упрощённое название',
    })
    return
  }

  try {
    await createAddress({
      legal_address: legal || null,
      simple_address: simple || null,
      number: newNumber.value.trim() || null,
      // Новый адрес попадает в открытую закладку.
      scope: scope.value,
    })
    newLegal.value = ''
    newSimple.value = ''
    newNumber.value = ''
    Notify.create({ type: 'positive', message: 'Адрес добавлен' })
    await load()
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  }
}

function openEdit(item) {
  editTarget.value = { ...item }
  editOpen.value = true
}

// Номер таблички: у стороны может быть несколько поверхностей — сначала
// выбираем поверхность (runOnSurface), затем правим её номер.
function editNumber(row) {
  runOnSurface(row, (item) => {
    numberTarget.value = item
    numberDraft.value = item.number || ''
    numberOpen.value = true
  }, 'Изменить номер')
}

async function saveNumber() {
  if (!numberTarget.value || numberBusy.value) return

  numberBusy.value = true
  try {
    await updateAddress(numberTarget.value.address_id, {
      number: numberDraft.value.trim(),
    })
    numberOpen.value = false
    Notify.create({ type: 'positive', message: 'Номер сохранён' })
    await load()
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    numberBusy.value = false
  }
}

async function saveEdit() {
  const target = editTarget.value

  await editRun(async () => {
  try {
    await updateAddress(target.address_id, {
      legal_address: target.legal_address,
      simple_address: target.simple_address,
      number: target.number,
      active: target.active,
    })
    editOpen.value = false
    Notify.create({ type: 'positive', message: 'Адрес сохранён' })
    await load()
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  }
  })
}
async function removeAddress(item) {
  const confirmed = await confirmDialog({
    title: 'Удалить адрес?',
    message: `«${item.simple_address || item.legal_address}» · привязано слепков: ${(item.fingerprints || []).length}`
      + ' — привязка будет снята, а имена файлов вернутся к исходным.',
  })

  if (!confirmed) return

  await removeRun(async () => {
  try {
    await deleteAddress(item.address_id)
    Notify.create({ type: 'positive', message: 'Адрес удалён' })
    await load()
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  }
  })
}
function openMap(item) {
  mapTarget.value = item
  mapSelected.value = [...item.fingerprints]
  mapOpen.value = true
}

// Every id that can be assigned: the ones already here plus the free ones.
const mapOptions = computed(() => {
  const options = new Set([...(mapTarget.value?.fingerprints || []), ...unassigned.value])
  return [...options].sort()
})

async function saveMap() {
  await mapRun(async () => {
    try {
    // Сохраняем НАМЕРЕНИЕ пользователя, а не снимок списка: пока окно было
    // открыто, к адресу могли привязать ещё слепки (вкладка «Слепки»,
    // другой пользователь). Отвязываем только те, что сняли здесь, а
    // появившиеся за это время сохраняем — иначе у слепка пропадал адрес.
    const data = await fetchAddressDirectory()
    const fresh = (data.items || []).find(
      (row) => row.address_id === mapTarget.value.address_id,
    )
    const freshIds = fresh?.fingerprints || []
    const opened = new Set(mapTarget.value.fingerprints || [])
    const selected = new Set(mapSelected.value)
    const unchecked = [...opened].filter((id) => !selected.has(id))
    const merged = [
      ...new Set([
        ...freshIds.filter((id) => !unchecked.includes(id)),
        ...selected,
      ]),
    ].sort()

    await setAddressFingerprints(mapTarget.value.address_id, merged)
    mapOpen.value = false

    if (freshIds.some((id) => !opened.has(id))) {
      Notify.create({
        type: 'info',
        message: 'К адресу добавились новые идентификаторы — список обновлён',
      })
    } else {
      Notify.create({ type: 'positive', message: 'Идентификаторы сохранены' })
    }

    await load()
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  }
  })
}</script>

<template>
  <div class="column q-gutter-md" style="max-width: 900px">
    <!-- Две закладки справочника (задание, п. 6а): у каждой своя таблица и своя
         загрузка XLS. Новый адрес и импорт попадают в открытую закладку. -->
    <q-tabs
      v-model="scope"
      dense
      align="left"
      class="text-primary sticky-tabs"
      active-color="primary"
      indicator-color="primary"
    >
      <q-tab name="screens" :label="`Экраны (${scopeCounts.screens})`" />
      <q-tab name="other" :label="`Остальное (${scopeCounts.other})`" />
    </q-tabs>

    <q-card flat bordered>
      <q-card-section>
        <div class="text-subtitle2 q-mb-sm">Новый адрес</div>
        <div class="row q-col-gutter-sm">
          <div class="col-12 col-sm-4">
            <q-input
              v-model="newLegal"
              dense
              outlined
              label="Юридическое название"
              @keyup.enter="addAddress"
            />
          </div>
          <div class="col-12 col-sm-3">
            <q-input
              v-model="newSimple"
              dense
              outlined
              label="Упрощённое (alias)"
              @keyup.enter="addAddress"
            />
          </div>
          <div class="col-12 col-sm-2">
            <q-input
              v-model="newNumber"
              dense
              outlined
              label="Номер"
              hint="Разр. №"
              @keyup.enter="addAddress"
            />
          </div>
          <div class="col-12 col-sm-3">
            <q-btn
              color="primary"
              icon="add"
              label="Добавить"
              :disable="busy"
              @click="addAddress"
            />
          </div>
        </div>
        <div class="text-caption text-grey q-mt-sm">
          Хотя бы одно из названий обязательно; юридическое — уникально.
          «Номер» — цифры с таблички «Разр. № …»: по ним этап «Нумерация»
          сопоставляет фото с адресом. Существующий адрес можно загрузить
          файлом .xls/.xlsx/.csv — сопоставление идёт по юридическому названию,
          alias или номеру, id адреса сохраняется.
        </div>

        <div class="row q-mt-sm">
          <q-btn
            dense
            flat
            icon="search"
            label="Найти файл с адресами и номерами…"
            :loading="importing"
            @click="openImportDialog"
          />
          <input
            ref="importInput"
            type="file"
            accept=".xls,.xlsx,.xlsm,.csv,.tsv"
            class="hidden-input"
            @change="onImportFileChosen"
          />
        </div>
      </q-card-section>
    </q-card>

    <q-card flat bordered>
      <q-card-section class="row items-center q-pb-xs">
        <div class="panel-title col">Адреса ({{ sideItems.length }})</div>
        <q-btn dense flat icon="refresh" :loading="busy" @click="load">
          <q-tooltip>Обновить</q-tooltip>
        </q-btn>
      </q-card-section>
      <q-separator />

      <!-- Одна строка — одна сторона: A(1), A(2), A(3) сведены в A (правило
           «Сайта»); у щита и видеоэкрана A1/A2 остаются разными сторонами. -->
      <div class="table-scroll">
      <q-table
        :rows="sideItems"
        :columns="columns"
        :row-key="(row) => `${row.base}|${row.format}|${row.side}`"
        dense
        flat
        :pagination="{ rowsPerPage: 0 }"
        :loading="busy"
        no-data-label="Сторон нет"
      >
        <!-- На закладке «Экраны» формат всегда «Видеоэкран» (задание, п. 6б);
             на «Остальном» — тот, что пришёл из XLS по юридическому адресу. -->
        <template #body-cell-format="props">
          <q-td :props="props">
            {{ scope === 'screens' ? 'Видеоэкран' : (props.row.format || '—') }}
          </q-td>
        </template>
        <!-- Сторона — в самой строке адреса: отдельной колонки «Сторона» нет
             (задание, 28.10.2026). -->
        <template #body-cell-base="props">
          <q-td :props="props">
            {{ addressLine(props.row) }}
            <div v-if="props.row.simple" class="text-caption text-grey">
              {{ props.row.simple }}
            </div>
          </q-td>
        </template>
        <template #body-cell-number="props">
          <q-td :props="props">
            <div class="row items-center no-wrap">
              <span>{{ props.row.number || '—' }}</span>
              <q-btn
                dense
                flat
                size="sm"
                icon="edit"
                @click="editNumber(props.row)"
              >
                <q-tooltip>Изменить номер конструкции</q-tooltip>
              </q-btn>
            </div>
          </q-td>
        </template>
        <template #body-cell-fp="props">
          <q-td :props="props">
            <q-chip
              v-for="id in sideFingerprints(props.row)"
              :key="id"
              dense
              size="sm"
              color="primary"
              text-color="white"
            >
              {{ id }}
            </q-chip>
            <!-- Архивный слепок остаётся видимым, но серым: у адреса был
                 идентификатор, и его не нужно искать в другом месте. -->
            <q-chip
              v-for="id in sideInactiveFingerprints(props.row)"
              :key="`off:${id}`"
              dense
              size="sm"
              color="grey-4"
              text-color="grey-8"
            >
              {{ id }}
              <q-tooltip>Слепок в архиве — в выборе идентификаторов не участвует</q-tooltip>
            </q-chip>
            <span
              v-if="!sideFingerprints(props.row).length && !sideInactiveFingerprints(props.row).length"
              class="text-caption text-grey"
            >
              не сопоставлено
            </span>
          </q-td>
        </template>
        <template #body-cell-count="props">
          <q-td :props="props">
            {{ props.row.count }}
            <q-tooltip>
              поверхности: {{ props.row.surfaces.map((item) => item.side).join(', ') }}
            </q-tooltip>
          </q-td>
        </template>
        <template #body-cell-actions="props">
          <q-td :props="props">
            <q-btn dense flat icon="link" @click="runOnSurface(props.row, openMap, 'Идентификаторы')">
              <q-tooltip>Идентификаторы распознавания</q-tooltip>
            </q-btn>
            <q-btn dense flat icon="edit" @click="runOnSurface(props.row, openEdit, 'Изменить названия')">
              <q-tooltip>Изменить названия</q-tooltip>
            </q-btn>
            <q-btn
              dense
              flat
              icon="delete"
              :loading="removeBusy"
              @click="runOnSurface(props.row, removeAddress, 'Удалить адрес')"
            >
              <q-tooltip>Удалить адрес</q-tooltip>
            </q-btn>
          </q-td>
        </template>
      </q-table>
      </div>
    </q-card>

    <!-- У стороны несколько поверхностей — спрашиваем, к какой применить действие. -->
    <q-dialog v-model="surfacePickerOpen">
      <q-card style="min-width: 420px">
        <q-card-section class="text-subtitle1">
          {{ surfacePicker.label }} — выберите поверхность
        </q-card-section>
        <q-separator />
        <q-list dense separator>
          <q-item
            v-for="surface in surfacePicker.surfaces"
            :key="surface.address_id"
            clickable
            @click="pickSurface(surface)"
          >
            <q-item-section>
              <q-item-label>{{ surface.legal_address }}</q-item-label>
              <q-item-label caption>
                сторона {{ surface.side || '—' }}
              </q-item-label>
            </q-item-section>
          </q-item>
        </q-list>
      </q-card>
    </q-dialog>

    <!-- edit names -->
    <q-dialog v-model="editOpen">
      <q-card style="min-width: 380px">
        <q-card-section class="text-subtitle1">Адрес</q-card-section>
        <q-separator />
        <q-card-section class="q-gutter-sm">
          <q-input
            v-model="editTarget.legal_address"
            dense
            outlined
            label="Юридическое название"
          />
          <q-input
            v-model="editTarget.simple_address"
            dense
            outlined
            label="Упрощённое (alias)"
          />
          <q-input
            v-model="editTarget.number"
            dense
            outlined
            label="Номер (Разр. №)"
          />
        </q-card-section>
        <q-card-actions align="right">
          <q-btn flat label="Отмена" v-close-popup />
          <q-btn color="primary" label="Сохранить" :loading="editBusy" @click="saveEdit" />
        </q-card-actions>
      </q-card>
    </q-dialog>

    <!-- file search/upload: адреса и номера из XLSX/CSV -->
    <q-dialog v-model="importOpen">
      <q-card style="min-width: 480px; max-width: 720px">
        <q-card-section class="text-subtitle1">
          Файл справочника: адреса и номера
        </q-card-section>
        <q-separator />
        <q-card-section class="q-gutter-sm">
          <div class="text-body2">
            Поддерживаются .xls, .xlsx, .xlsm, .csv, .tsv. Колонки распознаются по
            шапке: юридическое название, alias/упрощённое, «Номер» / «Разр. №»,
            формат, город. Строка сопоставляется по точному названию, alias или
            номеру; при уверенном сходстве названий обновляется существующий
            адрес. Ничего нового не добавляется: строки без совпадения
            пропускаются; юридическое название не меняется.
          </div>
          <div class="text-caption text-grey-7">
            Пустая ячейка номера уже сохранённый номер не стирает.
          </div>
          <q-checkbox
            v-if="scope === 'other'"
            v-model="importNumbersOnly"
            class="numbers-only-toggle"
            label="Только номера: не менять названия"
          />
          <div class="text-caption text-grey-7" v-if="importNumbersOnly">
            Обновляется только поле «Номер». Юридическое и упрощённое название,
            формат, город, закладка и слепки не трогаются; новые адреса не создаются.
          </div>
          <div v-if="importFileName" class="text-caption">
            Файл: <b>{{ importFileName }}</b>
          </div>
          <div v-if="importResult" class="import-result q-pa-sm">
            <div>
              {{ importResult.dry_run ? 'Предпросмотр (ничего не записано)' : 'Импорт выполнен' }}:
              строк {{ importResult.rows }},
              обновлено {{ importResult.updated }},
              без изменений {{ importResult.skipped }}
              <template v-if="importResult.renamed">
                , переименовано слепков {{ importResult.renamed }}
              </template>
              <template v-if="importResult.numbers_only">
                , не найдено {{ importResult.unmatched || 0 }},
                неоднозначно {{ importResult.ambiguous || 0 }},
                конфликтов {{ importResult.conflicts || 0 }},
                без номера {{ importResult.no_number || 0 }}
              </template>
            </div>
            <template v-if="importResult.numbers_only">
              <div class="text-subtitle2 q-mt-sm">Сверка совпадений</div>
              <div class="import-preview q-mt-xs">
                <div
                  v-for="row in (importResult.preview || []).slice(0, 30)"
                  :key="row.address_id"
                  class="import-preview-row"
                >
                  <span class="import-preview-address">{{ row.legal_address }}</span>
                  <span class="import-preview-number">
                    {{ row.number_before || 'пусто' }} → <b>{{ row.number_after }}</b>
                  </span>
                </div>
                <div v-if="!(importResult.preview || []).length" class="text-caption">
                  Нет строк для записи.
                </div>
              </div>
              <div
                v-if="(importResult.unmatched_sample || []).length"
                class="q-mt-sm"
              >
                <div class="text-caption text-negative">Без совпадения (примеры)</div>
                <div
                  v-for="(row, index) in importResult.unmatched_sample.slice(0, 10)"
                  :key="'unmatched-' + index"
                  class="text-caption"
                >
                  {{ row.source_address }} — {{ row.number }}
                </div>
              </div>
              <div
                v-if="(importResult.ambiguous_sample || []).length"
                class="q-mt-sm"
              >
                <div class="text-caption text-warning">Неоднозначно (примеры)</div>
                <div
                  v-for="(row, index) in importResult.ambiguous_sample.slice(0, 10)"
                  :key="'ambiguous-' + index"
                  class="text-caption"
                >
                  {{ row.source_address }} — {{ row.number }}
                  <template v-if="(row.candidates || []).length">
                    ({{ row.candidates.slice(0, 2).join('; ') }})
                  </template>
                </div>
              </div>
              <div
                v-if="(importResult.conflict_sample || []).length"
                class="q-mt-sm"
              >
                <div class="text-caption text-negative">Конфликты номеров (примеры)</div>
                <div
                  v-for="(row, index) in importResult.conflict_sample.slice(0, 10)"
                  :key="'conflict-' + index"
                  class="text-caption"
                >
                  {{ row.address }} — {{ row.numbers.join(', ') }}
                </div>
              </div>
            </template>
            <div v-if="importResult.errors?.length" class="text-negative q-mt-xs">
              Ошибки ({{ importResult.errors.length }}):
              {{ importResult.errors.slice(0, 5).join('; ') }}
            </div>
          </div>
        </q-card-section>
        <q-card-actions align="right">
          <q-btn flat label="Закрыть" v-close-popup />
          <q-btn
            flat
            color="primary"
            label="Проверить без записи"
            :loading="importing"
            @click="chooseImport(true)"
          />
          <q-btn
            color="primary"
            label="Импортировать"
            :loading="importing"
            @click="chooseImport(false)"
          />
        </q-card-actions>
      </q-card>
    </q-dialog>

    <!-- number edit (schema/064) -->
    <q-dialog v-model="numberOpen">
      <q-card style="min-width: 360px">
        <q-card-section class="text-subtitle1">
          Номер конструкции
        </q-card-section>
        <q-separator />
        <q-card-section class="q-gutter-sm">
          <div class="text-caption text-grey">
            {{ numberTarget?.legal_address }}
          </div>
          <q-input
            v-model="numberDraft"
            dense
            outlined
            autofocus
            label="Номер (только цифры)"
            hint="Например, «Разр. № 2683 М» → 2683"
            @keyup.enter="saveNumber"
          />
        </q-card-section>
        <q-card-actions align="right">
          <q-btn flat label="Отмена" v-close-popup />
          <q-btn
            color="primary"
            label="Сохранить"
            :loading="numberBusy"
            @click="saveNumber"
          />
        </q-card-actions>
      </q-card>
    </q-dialog>

    <!-- fingerprint mapping -->
    <q-dialog v-model="mapOpen">
      <q-card style="min-width: 420px; max-width: 90vw">
        <q-card-section class="text-subtitle1">
          Идентификаторы: {{ mapTarget?.simple_address || mapTarget?.legal_address }}
        </q-card-section>
        <q-separator />
        <q-card-section style="max-height: 55vh; overflow: auto">
          <q-option-group
            v-model="mapSelected"
            :options="mapOptions.map((id) => ({ label: id, value: id }))"
            type="checkbox"
            dense
          />
          <div v-if="!mapOptions.length" class="text-caption text-grey">
            Свободных идентификаторов нет — все уже сопоставлены.
          </div>
          <div class="text-caption text-grey q-mt-sm">
            Идентификатор принадлежит одному адресу: отмеченный здесь будет
            перенесён с прежнего.
          </div>
        </q-card-section>
        <q-card-actions align="right">
          <q-btn flat label="Отмена" v-close-popup />
          <q-btn color="primary" label="Сохранить" :loading="mapBusy" @click="saveMap" />
        </q-card-actions>
      </q-card>
    </q-dialog>
  </div>
</template>

<style scoped>
.hidden-input {
  display: none;
}

.import-result {
  background: #f5f5f5;
  border-radius: 6px;
  font-size: 0.85rem;
}

:global(body.body--dark) .import-result {
  background: #1e1e1e;
}

.import-preview {
  max-height: 220px;
  overflow: auto;
  border: 1px solid #d7d7d7;
  border-radius: 4px;
  padding: 6px;
}

.import-preview-row {
  display: flex;
  gap: 8px;
  justify-content: space-between;
  padding: 3px 0;
  border-bottom: 1px solid #eeeeee;
}

.import-preview-address {
  min-width: 0;
  overflow-wrap: anywhere;
}

.import-preview-number {
  white-space: nowrap;
}

:global(body.body--dark) .import-preview {
  border-color: #444444;
}

:global(body.body--dark) .import-preview-row {
  border-color: #333333;
}

/* Закладки справочника остаются на месте при прокрутке таблицы. */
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

/* Прокручивается только таблица, её заголовок приклеен. */
.table-scroll {
  max-height: 65vh;
  overflow: auto;
}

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
</style>
