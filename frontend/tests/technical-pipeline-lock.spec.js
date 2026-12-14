// Блокировка закладок процессов в Техническом разделе на время
// «Обновления базы».
// @vitest-environment happy-dom

import { beforeEach, describe, expect, it } from 'vitest'
import { nextTick } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { Quasar } from 'quasar'
import { createPinia, setActivePinia } from 'pinia'

import Technical from '../src/pages/Technical.vue'
import { usePipelineStore } from '../src/stores/pipeline'

const STUBS = {
  Processing: true,
  RefineStage: true,
  OcrNumberStage: true,
  ArbitrationStage: true,
  Settings: true,
  BaseSettings: true,
  UsersAdmin: true,
  SystemMonitor: true,
  FingerprintsList: true,
  RecognitionQuality: true,
  LastRun: true,
  MediaStatistics: true,
  BackupModule: true,
  LogsModule: true,
  StorageMaintenance: true,
  Automation: true,
  DisplaySettings: true,
  AddressDirectory: true,
  ClientNormalization: true,
  VisitsAdmin: true,
  IngestFolder: true,
}

let pinia = null

// QPage без QLayout ничего не рендерит — в тесте заменяем его обычным div.
function mountTechnical() {
  return mount(Technical, {
    global: {
      plugins: [Quasar, pinia],
      stubs: { ...STUBS, QPage: { template: '<div class="q-page"><slot /></div>' } },
    },
    attachTo: document.body,
  })
}

beforeEach(() => {
  window.localStorage.clear()
  document.body.innerHTML = ''
  pinia = createPinia()
  setActivePinia(pinia)
})

function tabDisabled(wrapper, label) {
  const tab = wrapper
    .findAll('.q-tab')
    .find((item) => item.text().includes(label))
  if (!tab) throw new Error(`tab not found: ${label}; text=${wrapper.text().slice(0,300)}; html=${wrapper.html().slice(0,400)}`)
  return (
    tab.classes().includes('q-tab--disable') ||
    tab.attributes('aria-disabled') === 'true'
  )
}

describe('Технический раздел: блокировка во время обновления базы', () => {
  it('делает процессные закладки неактивными, пока прогон идёт', async () => {
    window.localStorage.setItem('scene.technical.tab.v1.user', 'statistics')
    const wrapper = mountTechnical()
    await flushPromises()

    const store = usePipelineStore()
    store.active = true
    store.kind = 'pipeline'
    store.runStatus = 'RUNNING'
    await nextTick()

    expect(tabDisabled(wrapper, 'Нумерация')).toBe(true)
    expect(tabDisabled(wrapper, 'Сортировка')).toBe(true)
    expect(tabDisabled(wrapper, 'Инспекция')).toBe(true)
    expect(tabDisabled(wrapper, 'Автоматизация')).toBe(true)
    // Настройки, статистика и логи остаются доступными.
    expect(tabDisabled(wrapper, 'Настройки')).toBe(false)
    expect(tabDisabled(wrapper, 'Статистика')).toBe(false)
    expect(wrapper.text()).toContain('Идёт обновление базы')

    wrapper.unmount()
  })

  it('разблокирует закладки на паузе и после завершения', async () => {
    window.localStorage.setItem('scene.technical.tab.v1.user', 'statistics')
    const wrapper = mountTechnical()
    await flushPromises()

    const store = usePipelineStore()
    store.active = true
    store.kind = 'pipeline'
    store.runStatus = 'PAUSED'
    await nextTick()

    expect(tabDisabled(wrapper, 'Нумерация')).toBe(false)

    store.runStatus = 'DONE'
    store.active = false
    await nextTick()

    expect(tabDisabled(wrapper, 'Сортировка')).toBe(false)

    // Ручная сортировка/OCR — не обновление базы: закладки не блокируются.
    store.active = true
    store.kind = 'sort'
    await nextTick()
    expect(tabDisabled(wrapper, 'Нумерация')).toBe(false)

    wrapper.unmount()
  })

  it('уводит с процессной закладки при старте прогона', async () => {
    window.localStorage.setItem('scene.technical.tab.v1.user', 'processing')
    const wrapper = mountTechnical()
    await flushPromises()

    const store = usePipelineStore()
    store.active = true
    store.kind = 'pipeline'
    store.runStatus = 'RUNNING'
    await nextTick()

    expect(window.localStorage.getItem('scene.technical.tab.v1.user')).toBe('statistics')
    wrapper.unmount()
  })
})
