<script setup>
import { computed, onActivated, onMounted, ref } from 'vue'

import { fetchMediaStatistics } from '../api/client'

function humanBytes(value) {
  const num = Number(value) || 0
  if (num < 1024) return `${num} Б`
  if (num < 1024 ** 2) return `${(num / 1024).toFixed(1)} КБ`
  if (num < 1024 ** 3) return `${(num / 1024 ** 2).toFixed(1)} МБ`
  return `${(num / 1024 ** 3).toFixed(2)} ГБ`
}

const stats = ref(null)
const error = ref(null)
const loading = ref(false)

async function load() {
  loading.value = true

  try {
    stats.value = await fetchMediaStatistics()
    error.value = null
  } catch (err) {
    error.value = err.message
  } finally {
    loading.value = false
  }
}

onMounted(load)
// Вкладки Технического раздела живут в keep-alive: при возврате на
// «Статистику» после инспекции данные должны перечитаться, а не показывать
// снимок, сделанный при первом открытии.
onActivated(load)

function part(value, index) {
  const date = String(value).split('T')[0]
  return date.split('-')[index]
}

function day(value) {
  if (!value) return '—'
  return `${part(value, 2)}.${part(value, 1)}.${part(value, 0)}`
}

function stamp(value) {
  if (!value) return '—'
  const [date, time = ''] = String(value).split('T')
  const [y, m, d] = date.split('-')
  const clock = time.slice(0, 5)

  return clock ? `${d}.${m}.${y} ${clock}` : `${d}.${m}.${y}`
}

function captureDateLabel(value) {
  if (!value) return 'без даты съёмки'
  const [year, month, day] = String(value).split('-')
  return `${day}.${month}.${year}`
}

function periodLabel() {
  if (!stats.value) return '—'
  const start = stats.value.period_start
  const end = stats.value.period_end

  if (!start || !end) return '—'
  return `${day(start)} — ${day(end)}`
}

// Данные по дате съёмки (taken_at из базы), свежайшие сверху.
const captureRows = computed(() => stats.value?.by_capture_date || [])
</script>

<template>
  <div>
    <div class="row items-center q-mb-sm">
      <div class="text-subtitle1 col">Статистика</div>
      <q-btn dense flat icon="refresh" :loading="loading" @click="load">
        <q-tooltip>Обновить</q-tooltip>
      </q-btn>
    </div>

    <div v-if="error" class="q-mb-md">
      <q-banner class="bg-red-1 text-negative">{{ error }}</q-banner>
    </div>

    <div v-if="!stats && loading" class="row justify-center q-my-lg">
      <q-spinner-dots color="primary" size="40px" />
    </div>

    <template v-if="stats">
      <div class="row q-col-gutter-md q-mb-md">
        <div class="col-12 col-sm-6 col-md-3">
          <q-card flat bordered class="fit">
            <q-card-section>
              <div class="text-caption text-grey">Последняя загрузка фото</div>
              <div class="text-subtitle1">{{ stamp(stats.last_photo_at) }}</div>
            </q-card-section>
          </q-card>
        </div>

        <div class="col-12 col-sm-6 col-md-3">
          <q-card flat bordered class="fit">
            <q-card-section>
              <div class="text-caption text-grey">Последняя загрузка видео</div>
              <div class="text-subtitle1">{{ stamp(stats.last_video_at) }}</div>
            </q-card-section>
          </q-card>
        </div>

        <div class="col-12 col-sm-6 col-md-3">
          <q-card flat bordered class="fit">
            <q-card-section>
              <div class="text-caption text-grey">Всего файлов</div>
              <div class="text-subtitle1">
                {{ stats.photos }} фото · {{ stats.videos }} видео
              </div>
            </q-card-section>
          </q-card>
        </div>

        <div class="col-12 col-sm-6 col-md-3">
          <q-card flat bordered class="fit">
            <q-card-section>
              <div class="text-caption text-grey">Период базы</div>
              <div class="text-subtitle1">{{ periodLabel() }}</div>
            </q-card-section>
          </q-card>
        </div>
      </div>

      <q-card flat bordered>
        <q-card-section>
          <div class="text-subtitle2 q-mb-sm">
            По дате съёмки ({{ captureRows.length }} дн.)
          </div>
          <div class="text-caption text-grey q-mb-sm">
            Адреса — distinct адресов по арбитражу в этот день; ошибки — фото,
            чей последний DINO-прогон FAILED, и записи без даты съёмки.
          </div>
          <q-table
            :rows="captureRows"
            :columns="[
              {
                name: 'date',
                label: 'Дата съёмки',
                field: (row) => captureDateLabel(row.date),
                align: 'left',
                sortable: false,
              },
              { name: 'photos', label: 'Фото', field: 'photos', align: 'right' },
              { name: 'videos', label: 'Видео', field: 'videos', align: 'right' },
              {
                name: 'bytes',
                label: 'Общий объём',
                field: (row) => humanBytes(row.bytes),
                align: 'right',
              },
              { name: 'addresses', label: 'Адреса', field: 'addresses', align: 'right' },
              {
                name: 'errors',
                label: 'Ошибки файлов',
                field: 'errors',
                align: 'right',
              },
            ]"
            row-key="date"
            dense
            flat
            hide-bottom
            :pagination="{ rowsPerPage: 0 }"
          >
            <template #body-cell-errors="props">
              <q-td :props="props">
                <span :class="props.row.errors ? 'text-negative text-weight-medium' : ''">
                  {{ props.row.errors }}
                </span>
              </q-td>
            </template>
          </q-table>
          <div v-if="!captureRows.length" class="text-caption text-grey q-mt-sm">
            Данных по дате съёмки нет.
          </div>
        </q-card-section>
      </q-card>
    </template>
  </div>
</template>
