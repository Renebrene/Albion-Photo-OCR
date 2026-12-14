<script setup>
import { computed, provide, ref, watch } from 'vue'

import { usePipelineStore } from '../stores/pipeline'
import { useSessionStore } from '../stores/session'
import {
  TECHNICAL_TAB,
  TECHNICAL_TOGGLE_PERSISTENCE,
} from '../technical-toggle-persistence'
import Processing from './Processing.vue'
import RefineStage from '../components/RefineStage.vue'
import OcrNumberStage from '../components/OcrNumberStage.vue'
import ArbitrationStage from '../components/ArbitrationStage.vue'
import Settings from './Settings.vue'
import BaseSettings from '../components/BaseSettings.vue'
import UsersAdmin from '../components/UsersAdmin.vue'
import SystemMonitor from '../components/SystemMonitor.vue'
import FingerprintsList from '../components/FingerprintsList.vue'
import RecognitionQuality from '../components/RecognitionQuality.vue'
import LastRun from '../components/LastRun.vue'
import MediaStatistics from '../components/MediaStatistics.vue'
import BackupModule from '../components/BackupModule.vue'
import LogsModule from '../components/LogsModule.vue'
import Automation from '../components/Automation.vue'
import DisplaySettings from '../components/DisplaySettings.vue'
import AddressDirectory from '../components/AddressDirectory.vue'
import ClientNormalization from '../components/ClientNormalization.vue'
import VisitsAdmin from '../components/VisitsAdmin.vue'
import IngestFolder from '../components/IngestFolder.vue'

// Mirrors the legacy NiceGUI "технический раздел" (components/technical.py)
// with its modules: photo_processing, qwen, automation, users, data.
const session = useSessionStore()

const userKey = session.authEnabled
  ? String(session.user?.user_id || session.user?.name || 'user')
  : 'local'
const storageScope = session.user?.role === 'Гость' ? 'guest' : userKey
const tabStorageKey = `scene.technical.tab.v1.${storageScope}`
const toggleStorageKey = `scene.technical-toggles.v1.${storageScope}`

function readInitialTab() {
  try {
    const saved = window.localStorage.getItem(tabStorageKey)
    return saved || 'ingest'
  } catch {
    return 'ingest'
  }
}

const tab = ref(readInitialTab())

// Пока идёт «Обновление базы», закладки, которые запускают/настраивают
// процессы, недоступны: параллельный запуск сортировки или OCR из середины
// прогона ломает его порядок. Настройки, статистика, логи и справочники
// остаются доступными.
const pipeline = usePipelineStore()
const PROCESS_TABS = [
  'automation',
  'ingest',
  'ocr_number',
  'processing',
  'arbitration',
  'qwen',
  'refine',
]
const processLocked = computed(() => pipeline.pipelineRunning)

function isProcessTab(name) {
  return PROCESS_TABS.includes(name)
}

// Если прогон начался, а пользователь смотрел процессную закладку — уводим
// его на «Статистику», чтобы страница не выглядела доступной для правок.
watch(processLocked, (locked) => {
  if (locked && isProcessTab(tab.value)) tab.value = 'statistics'
})

watch(tab, (value) => {
  try {
    window.localStorage.setItem(tabStorageKey, String(value || 'ingest'))
  } catch {
    // Disabled localStorage must not break navigation.
  }
})

// Переключатели внутри закладок и сама закладка сохраняются за пользователем.
provide(TECHNICAL_TOGGLE_PERSISTENCE, toggleStorageKey)
provide(TECHNICAL_TAB, tab)

// The user directory is administrator-only; open demo mode has no roles.
const isAdmin = computed(
  () => !session.authEnabled || session.user?.role === 'Администратор',
)

// Editing client aliases needs the collections:write scope, which Администратор
// and Менеджер have; Гость would only get 403s, so the block is hidden for it.
const canEditClients = computed(() =>
  ['Администратор', 'Менеджер'].includes(session.user?.role),
)
</script>

<template>
  <q-page class="q-pa-md">
    <div class="text-h6 q-mb-md">Технический раздел</div>

    <!-- Порядок задан владельцем: сначала работа с фотографиями, затем службы,
         затем слепки и адреса, в конце — пользователи и вид. -->
    <q-banner
      v-if="processLocked"
      dense
      class="bg-orange-1 text-orange-10 q-mb-sm"
    >
      <template #avatar>
        <q-spinner-dots color="orange-9" size="22px" />
      </template>
      Идёт обновление базы: закладки процессов временно недоступны. Дождитесь
      завершения, паузы или прерывания прогона.
    </q-banner>

    <q-tabs
      v-model="tab"
      dense
      align="left"
      class="text-primary q-mb-sm technical-tabs"
    >
      <span class="tab-sep" />
      <q-tab name="automation" icon="schedule" label="Автоматизация" :disable="processLocked" />
      <q-tab name="ingest" icon="folder_open" label="Инспекция" :disable="processLocked" />
      <q-tab name="ocr_number" icon="qr_code" label="Нумерация" :disable="processLocked" />
      <q-tab name="processing" icon="play_circle" label="Сортировка" :disable="processLocked" />
      <q-tab name="arbitration" icon="gavel" label="Арбитраж" :disable="processLocked" />
      <q-tab name="recognition_quality" icon="query_stats" label="Качество" />
      <q-tab name="qwen" icon="auto_awesome" label="Описание" :disable="processLocked" />
      <q-tab name="refine" icon="tune" label="Уточнение" :disable="processLocked" />
      <span class="tab-sep" />
      <q-tab name="last_run" icon="history" label="Последний запуск" />
      <q-tab name="statistics" icon="insights" label="Статистика" />
      <q-tab name="system" icon="monitor_heart" label="Система" />
      <q-tab name="base" icon="tune" label="Настройки" />
      <span class="tab-sep" />
      <q-tab name="fingerprints" icon="fingerprint" label="Слепки" />
      <q-tab name="addresses" icon="place" label="Адреса" />
      <span class="tab-sep" />
      <q-tab v-if="isAdmin" name="users" icon="group" label="Пользователи" />
      <q-tab v-if="isAdmin" name="visits" icon="history_toggle_off" label="Посещения" />
      <q-tab name="display" icon="grid_view" label="Отображение" />
      <span class="tab-sep" />
    </q-tabs>

    <q-tab-panels v-model="tab" animated keep-alive>
      <q-tab-panel name="processing">
        <Processing />
      </q-tab-panel>

      <q-tab-panel name="ocr_number">
        <OcrNumberStage />
      </q-tab-panel>

      <q-tab-panel name="arbitration">
        <ArbitrationStage />
      </q-tab-panel>

      <q-tab-panel name="last_run">
        <LastRun />
      </q-tab-panel>

      <q-tab-panel name="statistics">
        <MediaStatistics />
      </q-tab-panel>

      <q-tab-panel name="refine">
        <RefineStage />
      </q-tab-panel>

      <q-tab-panel name="qwen">
        <Settings />
      </q-tab-panel>

      <q-tab-panel name="system">
        <SystemMonitor />
      </q-tab-panel>

      <q-tab-panel name="base">
        <div class="column q-gutter-md">
          <BaseSettings />
          <q-card flat bordered>
            <q-card-section>
              <BackupModule />
            </q-card-section>
          </q-card>
          <q-card flat bordered>
            <q-card-section>
              <LogsModule />
            </q-card-section>
          </q-card>
        </div>
      </q-tab-panel>

      <q-tab-panel name="fingerprints">
        <FingerprintsList />
      </q-tab-panel>

      <q-tab-panel name="recognition_quality">
        <RecognitionQuality />
      </q-tab-panel>

      <q-tab-panel name="addresses">
        <AddressDirectory />
      </q-tab-panel>

      <q-tab-panel name="automation">
        <Automation />
      </q-tab-panel>

      <q-tab-panel name="ingest">
        <IngestFolder />
      </q-tab-panel>

      <q-tab-panel name="display">
        <div class="row q-col-gutter-md">
          <div class="col-12 col-md-6">
            <q-card flat bordered>
              <q-card-section>
                <div class="text-subtitle2 q-mb-sm">
                  Настройки отображения грида
                </div>
                <DisplaySettings />
                <div class="text-caption text-grey q-mt-sm">
                  То же окно открывается шестерёнкой рядом с переключателем
                  «Плитка/Список» на странице фото.
                </div>
              </q-card-section>
            </q-card>
          </div>

          <div v-if="canEditClients" class="col-12 col-md-6">
            <q-card flat bordered>
              <q-card-section>
                <ClientNormalization />
                <div class="text-caption text-grey q-mt-sm">
                  Раньше этот блок стоял на странице фото в правой колонке.
                </div>
              </q-card-section>
            </q-card>
          </div>
        </div>
      </q-tab-panel>

      <q-tab-panel v-if="isAdmin" name="users">
        <UsersAdmin />
      </q-tab-panel>

      <q-tab-panel v-if="isAdmin" name="visits">
        <VisitsAdmin />
      </q-tab-panel>

    </q-tab-panels>
  </q-page>
</template>

<style scoped>
/* Разделители групп вкладок технического раздела. */
.tab-sep {
  width: 1px;
  height: 20px;
  align-self: center;
  margin: 0 10px;
  background: rgba(0, 0, 0, 0.16);
}

body.body--dark .tab-sep {
  background: rgba(255, 255, 255, 0.24);
}

/* Меню технического раздела не уезжает при прокрутке содержимого. */
.technical-tabs {
  position: sticky;
  top: 0;
  z-index: 50;
  background: #ffffff;
  padding: 4px 0;
  border-bottom: 1px solid rgba(0, 0, 0, 0.08);
}

:global(body.body--dark) .technical-tabs {
  background: #121212;
  border-bottom-color: rgba(255, 255, 255, 0.12);
}

/* Рамки всех модулей технического раздела — чёрные и толще (владелец). */
:deep(.q-card--bordered) {
  border: 2px solid #000;
}

:global(body.body--dark) :deep(.q-card--bordered) {
  border-color: rgba(255, 255, 255, 0.85);
}

/* Активная закладка — рамкой, остальные — на полтона светлее. */
.technical-tabs :deep(.q-tab) {
  color: rgba(25, 118, 210, 0.55);
  border: 1px solid transparent;
  border-radius: 6px;
  margin-right: 2px;
}

.technical-tabs :deep(.q-tab--active) {
  color: var(--q-primary);
  border-color: currentColor;
  background: rgba(25, 118, 210, 0.07);
}
</style>
