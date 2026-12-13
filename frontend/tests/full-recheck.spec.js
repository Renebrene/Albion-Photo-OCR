// Вкладка «Сортировка»: осталась одна кнопка сброса — она архивирует
// текущее состояние DINO/HYBRID и запускает пересчёт по слепкам.
// Отдельной кнопки «Полный пересчёт всей базы» здесь больше нет.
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

describe('сортировка: сброс с архивом', () => {
  it('кнопки полного пересчёта нет; сброс подтверждает и архивирует состояние', async () => {
    const calls = []

    global.fetch = vi.fn(async (url, options = {}) => {
      const path = String(url)
      calls.push({ path, options })

      if (path.includes('/v1/sort/reset')) {
        return json({
          job_id: 5,
          batch_id: 28,
          total_count: 2,
          archived: { dino_runs: 10, hybrid_results: 12 },
          superseded_hybrid_results: 12,
          superseded_dino_runs: 10,
        })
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

    expect(
      wrapper
        .findAll('button')
        .some((item) => item.text().includes('Полный пересчёт всей базы')),
    ).toBe(false)

    const button = wrapper
      .findAll('button')
      .find((item) => item.text().includes('Сбросить сортировку и пересчитать'))

    expect(button).toBeTruthy()
    await button.trigger('click')
    await flushPromises()

    expect(confirmDialogMock).toHaveBeenCalledOnce()
    const dialogArgs = confirmDialogMock.mock.calls[0][0]
    expect(dialogArgs.message).toContain('архив базы данных')
    expect(dialogArgs.message).toContain('FORCE_RERUN')

    const resetCall = calls.find((call) => call.path.includes('/v1/sort/reset'))
    expect(resetCall).toBeTruthy()
    expect(
      calls.some((call) => call.path.includes('/v1/pipeline/start')),
    ).toBe(false)

    expect(
      Notify.create.mock.calls.some((call) =>
        String(call[0]?.message || '').includes('В архив: DINO 10, HYBRID 12'),
      ),
    ).toBe(true)

    wrapper.unmount()
  })
})
