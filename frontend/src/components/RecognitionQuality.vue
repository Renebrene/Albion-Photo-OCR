<script setup>
// «Качество» — сводка сортировки DINO/HYBRID за все периоды (владелец, 28.11.2026).
// Вверху: сколько фото всего, сколько подписанных и общий процент совпадений.
// В таблице по адресам: фото в слепке, распознанные фото, совпадение с учётом
// нормализации названий и ручных корректировок, путаница и рекомендации.
import { computed, onMounted, ref } from 'vue'

import { fetchRecognitionQualityAll } from '../api/client'

const data = ref(null)
const loading = ref(false)
const error = ref('')
const addressFilter = ref('')

const columns = [
  { name: 'index', label: '№', field: 'address_id', align: 'right' },
  { name: 'name', label: 'Адрес', field: 'name', align: 'left', sortable: true },
  {
    name: 'fingerprint',
    label: 'Фото в слепке',
    field: 'fingerprint_photos',
    align: 'right',
    sortable: true,
  },
  {
    name: 'photos',
    label: 'Распознанных фото',
    field: 'photos',
    align: 'right',
    sortable: true,
  },
  { name: 'accuracy', label: 'Совпадение', field: 'accuracy', align: 'right', sortable: true },
  { name: 'confusion', label: 'Путаница', field: 'confusion', align: 'left' },
  { name: 'recommendation', label: 'Рекомендация', field: 'recommendation', align: 'left' },
]

const RECOMMENDATION_LABELS = {
  no_labels: 'Нет подписей',
  unstable_sample: 'Мало подписей',
  no_fingerprint: 'Нет слепка',
  small_fingerprint: 'Малый слепок',
  low_accuracy: 'Низкое совпадение',
  variant_mismatch: 'Варианты названий',
  dominant_confusion: 'Путаница с адресом',
  neighbor_dominance: 'Решили соседи',
  no_dino: 'DINO не отвечает',
  review_share: 'Много на проверке',
  label_conflict: 'Ручные правки',
  duplicate_directory: 'Дубль справочника',
}

const rows = computed(() => {
  const query = addressFilter.value.trim().toLocaleLowerCase('ru')

  return (data.value?.addresses || []).filter(
    (item) => !query || String(item.name || '').toLocaleLowerCase('ru').includes(query),
  )
})

const totals = computed(() => data.value?.totals || null)
const settings = computed(() => data.value?.settings || null)

function formatPercent(value) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return '—'
  return `${(Number(value) * 100).toLocaleString('ru-RU', { maximumFractionDigits: 1 })}%`
}

function formatCount(value) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return '—'
  return Number(value).toLocaleString('ru-RU')
}

function accuracyColor(value) {
  if (value === null || value === undefined) return 'grey-7'
  if (value >= 0.9) return 'positive'
  if (value >= 0.5) return 'orange-9'
  return 'negative'
}

function severityColor(severity) {
  if (severity === 'critical') return 'negative'
  if (severity === 'warning') return 'warning'
  return 'grey-7'
}

function influenceLabel(item) {
  if (!item?.kind) return '—'
  const names = { dino: 'DINO', neighbors: 'соседи', no_dino: 'без DINO' }
  return `${names[item.kind] || item.kind} · ${Math.round(Number(item.share || 0) * 100)}%`
}

async function load() {
  loading.value = true
  error.value = ''

  try {
    data.value = await fetchRecognitionQualityAll()
  } catch (err) {
    error.value = err.message || 'Не удалось загрузить сводку'
  } finally {
    loading.value = false
  }
}

onMounted(load)
</script>

<template>
  <div class="recognition-quality">
    <div class="row items-center q-mb-sm">
      <div class="text-subtitle1 col">Качество распознавания адресов</div>
      <q-btn flat dense round icon="refresh" :loading="loading" @click="load">
        <q-tooltip>Обновить сводку</q-tooltip>
      </q-btn>
    </div>

    <div v-if="error" class="q-mb-md">
      <q-banner class="bg-red-1 text-negative">{{ error }}</q-banner>
    </div>

    <div class="row q-col-gutter-md q-mb-md">
      <!-- Общее число фото за все периоды и доля подписанных. -->
      <div class="col-12 col-md-5">
        <q-card flat bordered class="fit">
          <q-card-section>
            <div class="text-caption text-grey">Фото за все периоды</div>
            <div class="text-h4">{{ formatCount(totals?.photos) }}</div>
            <div class="text-caption text-grey-8">
              из них подписанных: <b>{{ formatCount(totals?.labelled) }}</b><br />
              без адреса в имени: {{ formatCount(totals?.no_label) }}
            </div>
          </q-card-section>
        </q-card>
      </div>

      <!-- Общий процент совпадений с подписанными файлами. -->
      <div class="col-12 col-md-7">
        <q-card flat bordered class="fit">
          <q-card-section>
            <div class="text-caption text-grey">Совпадение с подписанными файлами</div>
            <div class="row items-end no-wrap">
              <div class="col">
                <div
                  class="text-h4"
                  :class="`text-${accuracyColor(totals?.accuracy)}`"
                >
                  {{ formatPercent(totals?.accuracy) }}
                </div>
                <div class="text-caption text-grey-8">
                  Верно {{ formatCount(totals?.correct) }} из
                  {{ formatCount(totals?.labelled) }} подписанных
                  <template v-if="totals?.wrong">
                    · ошибок {{ formatCount(totals.wrong) }}
                  </template>
                  <template v-if="totals?.review">
                    · на проверке {{ formatCount(totals.review) }}
                  </template>
                </div>
              </div>
            </div>
            <div class="text-caption text-grey-7 q-mt-sm">
              С учётом нормализации названий, вариантов адреса и ручных
              корректировок. Пороги: сходство ≥
              {{ formatPercent(settings?.low_score) }}, отрыв ≥
              {{ formatPercent(settings?.min_margin) }}.
            </div>
          </q-card-section>
        </q-card>
      </div>
    </div>

    <q-card flat bordered>
      <q-card-section>
        <div class="row items-center q-mb-sm">
          <div class="text-subtitle2 col">
            По адресам
            <span class="text-caption text-grey-7">
              — совпадение считается по подписанным фото с учётом
              нормализации и корректировок
            </span>
          </div>
          <q-input
            v-model="addressFilter"
            dense
            outlined
            clearable
            debounce="200"
            label="Поиск адреса"
            style="max-width: 260px"
          />
        </div>

        <div class="quality-table-scroll">
          <q-table
            :rows="rows"
            :columns="columns"
            :loading="loading"
            row-key="address_id"
            :pagination="{ rowsPerPage: 0 }"
            hide-bottom
            flat
            dense
            no-data-label="Нет данных по адресам"
          >
            <template #body-cell-index="props">
              <q-td :props="props" class="text-grey-7">{{ props.rowIndex + 1 }}</q-td>
            </template>

            <template #body-cell-name="props">
              <q-td :props="props">
                <span class="address-name">{{ props.row.name }}</span>
                <q-tooltip>{{ props.row.name }}</q-tooltip>
              </q-td>
            </template>

            <template #body-cell-fingerprint="props">
              <q-td :props="props">
                {{ formatCount(props.row.fingerprint_photos) }}
                <q-tooltip>Эталонных фото в активных слепках адреса</q-tooltip>
              </q-td>
            </template>

            <template #body-cell-photos="props">
              <q-td :props="props">
                {{ formatCount(props.row.photos) }}
                <q-tooltip>Фото, отнесённых к адресу после распознавания</q-tooltip>
              </q-td>
            </template>

            <template #body-cell-accuracy="props">
              <q-td :props="props">
                <span :class="`text-${accuracyColor(props.row.accuracy)}`">
                  {{ formatPercent(props.row.accuracy) }}
                </span>
                <q-chip
                  v-if="props.row.labelled && props.row.accuracy === 1"
                  dense
                  size="sm"
                  color="positive"
                  text-color="white"
                  class="q-ml-xs"
                >
                  100%
                </q-chip>
                <q-chip
                  v-else-if="
                    props.row.labelled &&
                    props.row.accuracy !== null &&
                    props.row.accuracy !== undefined &&
                    props.row.accuracy < 0.5
                  "
                  dense
                  size="sm"
                  color="negative"
                  text-color="white"
                  class="q-ml-xs"
                >
                  ниже 50%
                </q-chip>
                <q-tooltip v-if="props.row.labelled">
                  Верно {{ props.row.correct }} из {{ props.row.labelled }}
                  подписанных · ошибок {{ props.row.wrong }} · на проверке
                  {{ props.row.review }}
                  <template v-if="props.row.strict_accuracy !== null">
                    <br />Без нормализации: {{ formatPercent(props.row.strict_accuracy) }}
                  </template>
                  <br />Решил адрес: {{ influenceLabel(props.row.influence) }}
                </q-tooltip>
              </q-td>
            </template>

            <template #body-cell-confusion="props">
              <q-td :props="props">
                <template v-if="props.row.confused_with?.length">
                  <div v-for="item in props.row.confused_with" :key="item.address_id">
                    {{ item.name }} · {{ formatPercent(item.pct_of_labelled) }}
                  </div>
                </template>
                <span v-else class="text-grey-6">—</span>
                <q-tooltip v-if="props.row.confused_with?.length">
                  <template v-for="item in props.row.confused_with" :key="item.address_id">
                    {{ item.name }}: {{ item.count }} кадров —
                    {{ formatPercent(item.pct_of_labelled) }} подписанных,
                    {{ formatPercent(item.pct_of_errors) }} ошибок адреса<br />
                  </template>
                </q-tooltip>
              </q-td>
            </template>

            <template #body-cell-recommendation="props">
              <q-td :props="props">
                <div
                  v-for="item in props.row.recommendations || []"
                  :key="item.code"
                  class="recommendation-line"
                >
                  <q-chip
                    dense
                    size="sm"
                    :color="severityColor(item.severity)"
                    text-color="white"
                  >
                    {{ RECOMMENDATION_LABELS[item.code] || item.code }}
                  </q-chip>
                  <span class="text-caption">{{ item.text }}</span>
                  <q-tooltip>{{ item.text }}</q-tooltip>
                </div>
                <span
                  v-if="!(props.row.recommendations || []).length"
                  class="text-positive"
                >
                  Замечаний нет
                </span>
              </q-td>
            </template>
          </q-table>
        </div>
      </q-card-section>
    </q-card>
  </div>
</template>

<style scoped>
.quality-table-scroll {
  max-height: min(70vh, 640px);
  overflow-y: auto;
  overscroll-behavior: contain;
}

.recommendation-line {
  display: flex;
  align-items: flex-start;
  gap: 4px;
  margin-bottom: 2px;
  max-width: 420px;
}

.recommendation-line .text-caption {
  line-height: 1.3;
}

/* Сокращённое и полное название (и варианты A/B) — одна строка, целиком
   видно в подсказке. */
.address-name {
  display: block;
  max-width: 340px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
