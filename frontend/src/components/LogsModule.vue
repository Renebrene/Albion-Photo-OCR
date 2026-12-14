<script setup>
// Логи процессов проекта: список с фильтрами (процесс, даты), просмотр
// любого файла — включая сжатые .gz — и сжатие старых логов.
// Данные: GET /v1/logs, /v1/logs/content, POST /v1/logs/compress.
import { computed, onMounted, ref } from 'vue'
import { Notify } from 'quasar'

import {
  compressLogs,
  fetchLogContent,
  fetchLogs,
} from '../api/client'
import { useSessionStore } from '../stores/session'

const session = useSessionStore()
const canManage = computed(
  () => !session.authEnabled || session.user?.role === 'Администратор',
)

const data = ref(null)
const error = ref(null)
const loading = ref(false)

const processFilter = ref('')
const dateFrom = ref('')
const dateTo = ref('')

const files = computed(() => data.value?.files || [])
const processes = computed(() => data.value?.processes || [])

const contentOpen = ref(false)
const contentName = ref('')
const contentLines = ref([])
const contentLoading = ref(false)
const contentError = ref(null)

const compressing = ref(false)
const compressDays = ref(7)

function humanBytes(value) {
  if (value == null) return '—'
  const units = ['Б', 'КБ', 'МБ', 'ГБ', 'ТБ']
  let size = value
  let i = 0
  while (size >= 1024 && i < units.length - 1) {
    size /= 1024
    i += 1
  }
  return `${size.toFixed(i === 0 ? 0 : 1)} ${units[i]}`
}

function humanDate(value) {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString()
}

async function load() {
  if (loading.value) return
  loading.value = true

  try {
    data.value = await fetchLogs({
      process: processFilter.value,
      dateFrom: dateFrom.value,
      dateTo: dateTo.value,
    })
    error.value = null
  } catch (err) {
    error.value = err.message
  } finally {
    loading.value = false
  }
}

function resetFilters() {
  processFilter.value = ''
  dateFrom.value = ''
  dateTo.value = ''
  load()
}

async function openContent(file) {
  contentOpen.value = true
  contentName.value = file.name
  contentLines.value = []
  contentError.value = null
  contentLoading.value = true

  try {
    const content = await fetchLogContent(file.name, 2000)
    contentLines.value = content.lines || []
  } catch (err) {
    contentError.value = err.message
  } finally {
    contentLoading.value = false
  }
}

async function compressOld() {
  if (compressing.value) return

  compressing.value = true
  try {
    const result = await compressLogs(Number(compressDays.value) || 7)
    Notify.create({
      type: 'positive',
      message:
        `Сжато файлов: ${(result.compressed || []).length}, ` +
        `освобождено ${humanBytes(result.freed_bytes)}`,
    })
    await load()
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    compressing.value = false
  }
}

onMounted(load)
</script>

<template>
  <div>
    <div class="row items-center q-mb-sm">
      <div class="text-subtitle2 col">Логи</div>
      <q-btn dense flat icon="refresh" :loading="loading" @click="load" />
    </div>

    <div v-if="error" class="q-mb-md">
      <q-banner class="bg-red-1 text-negative">{{ error }}</q-banner>
    </div>

    <div class="row q-col-gutter-sm items-end q-mb-sm">
      <q-select
        v-model="processFilter"
        :options="[
          { label: 'Все процессы', value: '' },
          ...processes.map((name) => ({ label: name, value: name })),
        ]"
        dense
        outlined
        emit-value
        map-options
        label="Процесс"
        style="min-width: 180px"
        @update:model-value="load"
      />
      <q-input
        v-model="dateFrom"
        type="date"
        dense
        outlined
        label="С даты"
        @update:model-value="load"
      />
      <q-input
        v-model="dateTo"
        type="date"
        dense
        outlined
        label="По дату"
        @update:model-value="load"
      />
      <q-btn
        dense
        outline
        color="primary"
        label="Сбросить фильтры"
        @click="resetFilters"
      />
    </div>

    <div v-if="data" class="q-mb-sm text-caption text-grey-8">
      Каталог: <code>{{ data.directory }}</code> · файлов по фильтру:
      {{ files.length }} · {{ humanBytes(data.total_bytes) }}
    </div>

    <div v-if="files.length" class="logs-list-scroll">
    <q-markup-table dense flat bordered>
      <thead>
        <tr>
          <th class="text-left">Файл</th>
          <th class="text-left">Процесс</th>
          <th class="text-right">Размер</th>
          <th class="text-left">Изменён</th>
          <th />
        </tr>
      </thead>
      <tbody>
        <tr v-for="file in files" :key="file.name">
          <td class="ellipsis" style="max-width: 320px">{{ file.name }}</td>
          <td>{{ file.process }}</td>
          <td class="text-right">{{ humanBytes(file.size) }}</td>
          <td class="text-grey">{{ humanDate(file.modified) }}</td>
          <td class="text-right">
            <q-btn
              dense
              flat
              size="sm"
              color="primary"
              icon="visibility"
              label="Просмотр"
              @click="openContent(file)"
            />
          </td>
        </tr>
      </tbody>
    </q-markup-table>
    </div>
    <div v-else-if="data" class="text-caption text-grey">
      Под фильтр ничего не попало.
    </div>

    <div v-if="canManage" class="row items-center q-gutter-sm q-mt-md">
      <q-input
        v-model.number="compressDays"
        type="number"
        dense
        outlined
        label="Сжимать старше, дней"
        style="max-width: 200px"
      />
      <q-btn
        dense
        outline
        color="primary"
        icon="compress"
        label="Сжать старые логи"
        :loading="compressing"
        @click="compressOld"
      />
      <span class="text-caption text-grey">
        Старые .log/.jsonl журналы архивируются в .gz на месте, оригинал
        удаляется после успешной проверки.
      </span>
    </div>

    <div class="text-caption text-grey q-mt-sm">
      Пишутся все процессы проекта: прогоны пайплайна, сортировки, ingest, QWEN
      и др. — по одному логу на запуск в этом каталоге (путь задаётся
      <code>SCENE_RUN_LOG_ROOT</code>, по умолчанию <code>data/logs</code>).
      Журнал служб — отдельно в systemd:
      <code>journalctl --user -u scene-api -n 100</code>.
    </div>

    <q-dialog v-model="contentOpen">
      <q-card style="min-width: 720px; max-width: 94vw">
        <q-card-section class="text-subtitle2">
          {{ contentName }}
          <div class="text-caption text-grey">последние строки файла</div>
        </q-card-section>
        <q-separator />
        <q-card-section style="max-height: 65vh; overflow: auto">
          <div v-if="contentLoading" class="row justify-center">
            <q-spinner-dots color="primary" size="32px" />
          </div>
          <q-banner v-else-if="contentError" dense class="bg-red-1 text-negative">
            {{ contentError }}
          </q-banner>
          <pre v-else class="log-content">{{ contentLines.join('\n') || 'Файл пуст' }}</pre>
        </q-card-section>
        <q-card-actions align="right">
          <q-btn flat label="Закрыть" v-close-popup />
        </q-card-actions>
      </q-card>
    </q-dialog>
  </div>
</template>

<style scoped>
/* Список логов — окно на 5–6 строк с вертикальным скроллом. */
.logs-list-scroll {
  max-height: 212px;
  overflow-y: auto;
}

.logs-list-scroll thead th {
  position: sticky;
  top: 0;
  z-index: 1;
  background: #ffffff;
}

:global(body.body--dark) .logs-list-scroll thead th {
  background: #1d1d1d;
}

.log-content {
  margin: 0;
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-word;
}
</style>
