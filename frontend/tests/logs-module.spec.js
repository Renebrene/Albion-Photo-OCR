// Логи: список с фильтрами по процессу/датам и просмотр любого файла.
// @vitest-environment happy-dom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import { Notify, Quasar } from 'quasar'

import LogsModule from '../src/components/LogsModule.vue'
import { useSessionStore } from '../src/stores/session'

Notify.create = vi.fn()

function json(body, status = 200) {
  return { ok: status < 400, status, json: async () => body }
}

beforeEach(() => vi.restoreAllMocks())
afterEach(() => {
  document.body.innerHTML = ''
  delete global.fetch
})

function installFetch() {
  const calls = []

  global.fetch = vi.fn(async (url) => {
    const path = String(url)
    calls.push(path)

    if (path.includes('/v1/logs/content')) {
      return json({
        name: '20-pipeline.log',
        process: 'pipeline',
        lines: ['первая строка', 'вторая строка'],
      })
    }
    if (path.includes('/v1/logs')) {
      return json({
        directory: '/data/logs',
        processes: ['pipeline', 'sort'],
        total_bytes: 4096,
        files: [
          {
            name: '20-pipeline.log', process: 'pipeline', size: 2048,
            modified: '2026-12-13T10:00:00+00:00',
          },
          {
            name: '11-sort.log.gz', process: 'sort', size: 2048,
            modified: '2026-12-12T10:00:00+00:00',
          },
        ],
      })
    }
    return json({})
  })

  return calls
}

describe('Логи: список, фильтры, просмотр', () => {
  it('показывает файлы, процессы и открывает содержимое', async () => {
    installFetch()
    setActivePinia(createPinia())
    useSessionStore().authEnabled = false

    const wrapper = mount(LogsModule, {
      attachTo: document.body,
      global: { plugins: [Quasar] },
    })
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('20-pipeline.log')
    expect(text).toContain('11-sort.log.gz')
    expect(text).toContain('pipeline')
    expect(text).toContain('Процесс')
    expect(text).toContain('Сжать старые логи')

    const view = wrapper
      .findAll('button')
      .find((item) => item.text().includes('Просмотр'))
    await view.trigger('click')
    await flushPromises()

    expect(document.body.textContent).toContain('первая строка')
    expect(document.body.textContent).toContain('вторая строка')

    wrapper.unmount()
  })
})
