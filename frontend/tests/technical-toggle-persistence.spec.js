// @vitest-environment happy-dom

import { describe, expect, it, beforeEach } from 'vitest'
import { defineComponent, provide, ref } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { Quasar } from 'quasar'

import {
  installTechnicalTogglePersistence,
  TECHNICAL_TAB,
  TECHNICAL_TOGGLE_PERSISTENCE,
} from '../src/technical-toggle-persistence'

const STORAGE_KEY = 'scene.technical-toggles.v1.test'

const Harness = defineComponent({
  setup() {
    const value = ref(false)
    provide(TECHNICAL_TOGGLE_PERSISTENCE, STORAGE_KEY)
    provide(TECHNICAL_TAB, ref('ingest'))

    return { value }
  },
  template: `
    <div class="q-tab-panel">
      <q-toggle v-model="value" label="Тестовый переключатель" />
      <span class="value">{{ value }}</span>
    </div>
  `,
})

function mountHarness() {
  return mount(Harness, {
    global: {
      plugins: [Quasar, (app) => installTechnicalTogglePersistence(app)],
    },
    attachTo: document.body,
  })
}

beforeEach(() => {
  window.localStorage.clear()
  document.body.innerHTML = ''
})

describe('technical toggle persistence', () => {
  it('сохраняет положение и восстанавливает его после повторного открытия', async () => {
    const first = mountHarness()
    await flushPromises()

    const input = first.find('input[type="checkbox"]')
    await input.trigger('click')
    await flushPromises()

    expect(first.vm.value).toBe(true)
    const saved = JSON.parse(window.localStorage.getItem(STORAGE_KEY) || '{}')
    expect(Object.values(saved)).toContain(true)

    first.unmount()

    const second = mountHarness()
    await flushPromises()
    await flushPromises()

    expect(second.vm.value).toBe(true)
    second.unmount()
  })
})
