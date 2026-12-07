<script setup>
// Этап «Арбитраж»: после HYBRID посмотреть номер таблички и соседей,
// проверить, что серия адресов сходится, и выдать финальный вердикт.
import { ref } from 'vue'
import { Notify } from 'quasar'

import { runArbitration } from '../api/client'

const running = ref(false)
const result = ref(null)
const error = ref('')
const hybridRunId = ref(null)

const seriesChecks = [
  { key: 'series_checked', label: 'серия по адресу есть' },
  { key: 'series_match', label: 'финальный вердикт совпадает с серией' },
  { key: 'series_conflicts', label: 'финальный вердикт противоречит серии' },
  { key: 'hybrid_series_match', label: 'вердикт Гибрида совпадает с серией' },
  { key: 'hybrid_series_conflicts', label: 'вердикт Гибрида расходится с серией' },
  { key: 'series_clean', label: 'серия без сбоев' },
  { key: 'plate_series_checked', label: 'устойчивая серия по номерам' },
  { key: 'plate_series_fit', label: 'номер + соседи в серии без сбоев' },
  { key: 'plate_series_conflicts', label: 'номер противоречит серии соседей' },
]

async function run() {
  running.value = true
  error.value = ''
  try {
    const payload = hybridRunId.value ? { hybrid_run_id: Number(hybridRunId.value) } : {}
    result.value = await runArbitration(payload)
    Notify.create({ type: 'positive', message: 'Арбитраж завершён' })
  } catch (err) {
    error.value = err.message || String(err)
    Notify.create({ type: 'negative', message: error.value })
  } finally {
    running.value = false
  }
}
</script>

<template>
  <q-card flat bordered>
    <q-card-section>
      <div class="text-subtitle2 q-mb-xs">Арбитраж</div>
      <div class="text-caption text-grey-8 q-mb-md">
        Финальный этап конвейера после «Гибрида» и перед «Описанием».
        Он собирает вердикт Гибрида + номер таблички (Нумерация) + серии и
        выдаёт окончательный адрес фото. Порядок проверки: сначала номер
        таблички и соседи — если номер и кадры укладываются в устойчивую
        серию без сбоев, это плюс; отдельно проверяется, что серия адресов по
        Гибриду совпадает с консенсусом серии. Номер закрепляет адрес за
        владельцем номера; без номера вердикт Гибрида остаётся, серия может
        только заполнить пропуск или подтвердить.
      </div>

      <div class="row items-center q-gutter-md q-mb-md">
        <q-input
          v-model.number="hybridRunId"
          type="number"
          dense
          outlined
          clearable
          label="HYBRID run id (пусто — последний завершённый)"
          style="max-width: 320px"
        />
        <q-btn
          color="secondary"
          no-caps
          label="Запустить арбитраж"
          :loading="running"
          @click="run"
        />
      </div>

      <div v-if="result" class="q-mt-md">
        <div class="row items-center q-gutter-md q-mb-sm">
          <div class="text-subtitle2">HYBRID run {{ result.hybrid_run_id }}</div>
        </div>
        <div class="row q-gutter-md q-mb-md">
          <q-chip dense color="grey-3" :label="`решено: ${result.decided}`" />
          <q-chip dense color="grey-3" :label="`изменено: ${result.changed}`" />
        </div>

        <div class="text-caption text-grey-8 q-mb-xs">Источники вердикта</div>
        <div class="row q-gutter-sm q-mb-md">
          <q-chip
            v-for="(count, source) in (result.sources || {})"
            :key="source"
            dense
            color="grey-3"
            :label="`${source}: ${count}`"
          />
        </div>

        <div class="text-caption text-grey-8 q-mb-xs">Проверки серий</div>
        <table class="q-table full-width">
          <tbody>
            <tr v-for="check in seriesChecks" :key="check.key">
              <td>{{ check.label }}</td>
              <td class="text-right">{{ result[check.key] ?? '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="error" class="text-caption text-negative q-mt-sm">Ошибка: {{ error }}</div>
    </q-card-section>
  </q-card>
</template>
