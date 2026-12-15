<script setup>
import { computed, onMounted, ref } from 'vue'
import { Notify } from 'quasar'

import {
  addAutomationTimer,
  deleteAutomationTimer,
  fetchAutomation,
  fetchPipelineProfile,
  fetchRunLog,
  runAutomation,
  updateAutomation,
  updateAutomationTimer,
  updatePipelineProfile,
} from '../api/client'
import { useSessionStore } from '../stores/session'

const settings = ref(null)
// Поля «Интервал» и «Время запуска» правятся локально и сохраняются по blur или
// Enter: раньше каждое нажатие клавиши отправляло запрос, а поле на время
// запроса само себя блокировало — ввод «120» превращался в сохранённое «1».
const intervalDraft = ref(null)
const newTimerTime = ref('09:00')
const timersBusy = ref(false)
// Номер последнего сохранения: ответ на старый запрос не должен перетирать
// значение, которое ввели позже.
let saveToken = 0
const error = ref(null)
const busy = ref(false)

const logOpen = ref(false)
const logText = ref('')
const logLoading = ref(false)
const logError = ref(null)

const STATUS_LABELS = {
  DONE: 'успешно',
  STOPPED: 'прервано',
  FAILED: 'ошибка',
  PARTIAL: 'частично',
  RUNNING: 'выполняется',
  PENDING: 'ожидает',
}

const STATUS_COLORS = {
  DONE: 'positive',
  STOPPED: 'orange',
  FAILED: 'negative',
  PARTIAL: 'orange',
  RUNNING: 'primary',
  PENDING: 'grey',
}

// Профиль пайплайна: gpu — текущий; cpu в разработке и не включается.
const pipelineProfile = ref('gpu')
const profileBusy = ref(false)

const session = useSessionStore()
// Поля правит Администратор; на установке без аутентификации — любой.
const canConfigure = computed(
  () => !session.authEnabled || session.user?.role === 'Администратор',
)

const lastRun = computed(() => settings.value?.last_run || null)

function statusLabel(status) {
  return STATUS_LABELS[status] || status || '—'
}

function statusColor(status) {
  return STATUS_COLORS[status] || 'grey'
}

function fmtDate(value) {
  return value ? String(value).replace('T', ' ').slice(0, 16) : '—'
}

function runSummary(run) {
  const counts = run?.counts || {}
  const pieces = []

  if (Number(counts.jobs_done || counts.done || 0)) {
    pieces.push(`заданий ${counts.jobs_done ?? counts.done}`)
  }
  if (Number(counts.jobs_failed || counts.failed || 0)) {
    pieces.push(`ошибок ${counts.jobs_failed ?? counts.failed}`)
  }
  if (Number(counts.skipped || 0)) pieces.push(`пропущено ${counts.skipped}`)

  return pieces.join(' · ')
}

async function load() {
  try {
    settings.value = await fetchAutomation()
    error.value = null
  } catch (err) {
    error.value = err.message
  }

  try {
    const data = await fetchPipelineProfile()
    if (data?.profile) pipelineProfile.value = data.profile
  } catch {
    // Профиль — вспомогательная настройка; без ответа остаётся gpu.
  }
}

async function saveProfile(profile) {
  if (profile !== 'gpu' || profileBusy.value) return
  profileBusy.value = true
  try {
    const updated = await updatePipelineProfile(profile)
    pipelineProfile.value = updated?.profile || profile
    Notify.create({ type: 'positive', message: 'Профиль: GPU' })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    profileBusy.value = false
  }
}

async function save(patch) {
  const my = ++saveToken

  busy.value = true

  try {
    const updated = await updateAutomation(patch)

    // Устаревший ответ (пользователь успел изменить поле ещё раз) не
    // перетирает более новый.
    if (my === saveToken) settings.value = updated

    Notify.create({ type: 'positive', message: 'Настройки сохранены' })
  } catch (err) {
    if (my === saveToken) Notify.create({ type: 'negative', message: err.message })
  } finally {
    if (my === saveToken) busy.value = false
  }
}

function commitInterval() {
  const value = Number(intervalDraft.value)

  intervalDraft.value = null

  if (!Number.isFinite(value) || value <= 0) return
  if (Number(settings.value?.interval_minutes) === value) return

  save({ interval_minutes: value })
}

async function applyTimers(response) {
  if (response?.timers && settings.value) {
    settings.value = { ...settings.value, timers: response.timers }
  }
}

async function addTimer() {
  if (timersBusy.value || !newTimerTime.value) return

  timersBusy.value = true
  try {
    applyTimers(await addAutomationTimer(newTimerTime.value, true))
    Notify.create({ type: 'positive', message: `Таймер ${newTimerTime.value} добавлен` })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    timersBusy.value = false
  }
}

async function toggleTimer(timer, enabled) {
  if (timersBusy.value) return

  timersBusy.value = true
  try {
    applyTimers(await updateAutomationTimer(timer.timer_id, enabled))
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
    await load()
  } finally {
    timersBusy.value = false
  }
}

async function removeTimer(timer) {
  if (timersBusy.value) return

  timersBusy.value = true
  try {
    applyTimers(await deleteAutomationTimer(timer.timer_id))
    Notify.create({ type: 'info', message: `Таймер ${timer.time} удалён` })
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    timersBusy.value = false
  }
}

/** Тик — имитация кнопки «Обновление базы»: прогон пайплайна целиком. */
async function runNow() {
  busy.value = true
  try {
    const result = await runAutomation(true)

    if (result.skipped) {
      Notify.create({
        type: 'warning',
        message: `Тик пропущен: ${result.skipped}`,
      })
    } else {
      Notify.create({
        type: 'positive',
        message: `Тик запущен: прогон «Обновление базы» №${result.pipeline_run_id ?? '—'}`,
      })
    }
    await load()
  } catch (err) {
    Notify.create({ type: 'negative', message: err.message })
  } finally {
    busy.value = false
  }
}

async function openLog() {
  if (!lastRun.value?.run_id) return

  logOpen.value = true
  logLoading.value = true
  logText.value = ''
  logError.value = null

  try {
    logText.value = await fetchRunLog(lastRun.value.run_id)
  } catch (err) {
    logError.value = err.message
  } finally {
    logLoading.value = false
  }
}

onMounted(load)
</script>

<template>
  <div>
    <div class="row items-center q-mb-sm">
      <div class="text-subtitle1 col">Планировщик</div>
      <q-btn dense flat icon="refresh" @click="load" />
    </div>

    <div v-if="error" class="q-mb-md">
      <q-banner class="bg-red-1 text-negative">{{ error }}</q-banner>
    </div>

    <template v-if="settings">
      <q-card flat bordered class="q-mb-md">
        <q-card-section>
          <q-toggle
            :model-value="settings.enabled"
            label="Планировщик включён"
            :disable="busy"
            @update:model-value="(v) => save({ enabled: v })"
          />
          <div class="text-caption text-grey q-mt-xs">
            Один тик — один прогон «Обновление базы»: этапы идут последовательно,
            QWEN — последним; выключенные в своих вкладках этапы пропускаются.
          </div>
        </q-card-section>
      </q-card>

      <q-card flat bordered class="q-mb-md">
        <q-card-section class="q-gutter-sm">
          <div class="text-subtitle2">Когда запускать</div>

          <q-btn-toggle
            :model-value="settings.mode || 'interval'"
            :options="[
              { label: 'По интервалу', value: 'interval' },
              { label: 'В определённое время', value: 'daily' },
            ]"
            dense
            unelevated
            no-caps
            toggle-color="primary"
            :disable="busy"
            @update:model-value="(v) => save({ mode: v })"
          />

          <q-input
            v-if="(settings.mode || 'interval') === 'interval'"
            :model-value="intervalDraft ?? settings.interval_minutes"
            type="number"
            dense
            outlined
            label="Интервал, минут"
            style="max-width: 220px"
            :disable="!canConfigure"
            @update:model-value="(v) => (intervalDraft = v)"
            @blur="commitInterval"
            @keyup.enter="commitInterval"
          />

          <div v-else>
            <div class="text-caption text-grey-8 q-mb-xs">
              Таймеры запуска в определённое время суток — можно несколько:
            </div>
            <div v-if="(settings.timers || []).length" class="column q-gutter-xs q-mb-sm">
              <div
                v-for="timer in settings.timers"
                :key="timer.timer_id"
                class="row items-center q-gutter-sm"
              >
                <q-toggle
                  :model-value="timer.enabled"
                  :label="timer.time"
                  :disable="!canConfigure || timersBusy"
                  @update:model-value="(v) => toggleTimer(timer, v)"
                />
                <q-btn
                  dense
                  flat
                  size="sm"
                  color="negative"
                  icon="delete"
                  label="Удалить"
                  :disable="!canConfigure || timersBusy"
                  @click="removeTimer(timer)"
                />
              </div>
            </div>
            <div v-else class="text-caption text-grey q-mb-sm">
              Таймеров пока нет — запуск по времени не сработает, пока не добавите.
            </div>
            <div class="row q-gutter-sm items-center">
              <q-input
                v-model="newTimerTime"
                type="time"
                dense
                outlined
                label="Новый таймер"
                style="max-width: 180px"
                :disable="!canConfigure"
                @keyup.enter="addTimer"
              />
              <q-btn
                dense
                outline
                color="primary"
                icon="add"
                label="Добавить таймер"
                :loading="timersBusy"
                :disable="!canConfigure || !newTimerTime"
                @click="addTimer"
              />
            </div>
          </div>

          <div class="text-caption text-grey">
            Тик (по расписанию или кнопкой ниже) имитирует «Обновление базы»:
            все этапы идут последовательно — Инспекция → Превью → Нумерация →
            DINO → Гибрид → Арбитраж → QWEN самым последним. Этап, выключенный
            в своей вкладке, пропускается.
          </div>

          <div class="text-caption text-grey">
            Последний тик: {{ fmtDate(settings.last_tick) }}
          </div>
        </q-card-section>
      </q-card>

      <q-card v-if="lastRun" flat bordered class="q-mb-md">
        <q-card-section>
          <div class="row items-center q-gutter-sm">
            <div class="text-subtitle2 col">Последний запуск</div>
            <q-badge
              :color="statusColor(lastRun.status)"
              :label="statusLabel(lastRun.status)"
            />
            <q-btn
              v-if="lastRun.has_log"
              dense
              flat
              size="sm"
              icon="receipt_long"
              label="Лог"
              @click="openLog"
            />
          </div>
          <div class="text-caption text-grey-8 q-mt-xs">
            {{ fmtDate(lastRun.started_at) }} — {{ fmtDate(lastRun.finished_at) }}
            <template v-if="runSummary(lastRun)"> · {{ runSummary(lastRun) }}</template>
          </div>
          <div v-if="lastRun.message" class="text-caption text-grey-8 q-mt-xs">
            {{ lastRun.message }}
          </div>
        </q-card-section>
      </q-card>

      <div class="row q-gutter-sm">
        <q-btn
          color="primary"
          icon="play_arrow"
          label="Запустить тик сейчас"
          :loading="busy"
          @click="runNow"
        />
      </div>

      <!-- Профиль пайплайна: GPU — рабочий; CPU готовится и пока неактивен. -->
      <q-card flat bordered class="q-mt-md">
        <q-card-section>
          <div class="text-subtitle2 q-mb-xs">Профиль пайплайна</div>
          <q-btn-toggle
            :model-value="pipelineProfile"
            :options="[
              { label: 'GPU', value: 'gpu' },
              { label: 'CPU (в разработке)', value: 'cpu', disable: true },
            ]"
            dense
            unelevated
            no-caps
            toggle-color="primary"
            :disable="!canConfigure || profileBusy"
            @update:model-value="saveProfile"
          />
          <div class="text-caption text-grey-8 q-mt-xs">
            Сейчас активен GPU-профиль (~10 мин на 100 фото). CPU-профиль
            пока недоступен — см. `docs/cpu_pipeline_proposal.md`.
          </div>
        </q-card-section>
      </q-card>
    </template>

    <q-dialog v-model="logOpen">
      <q-card style="min-width: 640px; max-width: 94vw">
        <q-card-section class="text-subtitle1">Лог планировщика</q-card-section>
        <q-separator />
        <q-card-section style="max-height: 60vh; overflow: auto">
          <div v-if="logLoading" class="row justify-center">
            <q-spinner-dots color="primary" size="32px" />
          </div>
          <q-banner v-else-if="logError" dense class="bg-red-1 text-negative">
            {{ logError }}
          </q-banner>
          <pre v-else class="automation-log">{{ logText || 'Лог пуст' }}</pre>
        </q-card-section>
        <q-card-actions align="right">
          <q-btn flat label="Закрыть" v-close-popup />
        </q-card-actions>
      </q-card>
    </q-dialog>
  </div>
</template>

<style scoped>
.automation-log {
  margin: 0;
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-word;
}
</style>
