// @vitest-environment happy-dom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { Notify, Quasar } from 'quasar'

import Processing from '../src/pages/Processing.vue'

Notify.create = vi.fn()

const confirmDialogMock = vi.fn(async () => true)

vi.mock('../src/composables/confirmDialog', () => ({
  confirmDialog: (...args) => confirmDialogMock(...args),
}))

function json(body) {
  return { ok: true, status: 200, json: async () => body }
}

beforeEach(() => {
  vi.restoreAllMocks()
  confirmDialogMock.mockClear()
  confirmDialogMock.mockResolvedValue(true)
})

afterEach(() => {
  document.body.innerHTML = ''
  delete global.fetch
})

describe('полный пересчёт', () => {
  it('одной кнопкой запускает FULL_RECHECK без изменения сохранённых переключателей', async () => {
    const storageBefore = { ...window.localStorage }
    const calls = []

    global.fetch = vi.fn(async (url, options = {}) => {
      const path = String(url)
      calls.push({ path, options })

      if (path.includes('/v1/pipeline/start')) {
        return json({ run_id: 123, status: 'RUNNING', stage: 'INGEST', stages: [] })
      }
      if (path.includes('/v1/runs/activity')) {
        return json({ active: null, message: null })
      }
      return json({ items: [], next_cursor: null })
    })

    const wrapper = mount(Processing, {
      attachTo: document.body,
      global: { plugins: [Quasar] },
    })
    await flushPromises()

    const button = wrapper
      .findAll('button')
      .find((item) => item.text().includes('Полный пересчёт всей базы'))

    expect(button).toBeTruthy()
    await button.trigger('click')
    await flushPromises()

    expect(confirmDialogMock).toHaveBeenCalledOnce()
    const startCall = calls.find((call) => call.path.includes('/v1/pipeline/start'))
    expect(startCall).toBeTruthy()

    const payload = JSON.parse(startCall.options.body)
    expect(payload).toMatchObject({
      full_recheck: true,
      scan_days: null,
      skip_qwen: false,
      skip_refine: false,
    })
    expect(payload.numbering_only_enabled).toBeUndefined()
    expect(payload.scan_only_new).toBeUndefined()
    expect(window.localStorage).toEqual(storageBefore)

    wrapper.unmount()
  })
})
