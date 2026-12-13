// Кнопка «Запустить виртуальную сортировку» учитывает не только pipeline,
// но и scheduler/ручную сортировку через /v1/runs/activity.
// @vitest-environment happy-dom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { Notify, QSelect, Quasar } from 'quasar'

import Processing from '../src/pages/Processing.vue'

Notify.create = vi.fn()

function json(body) {
  return { ok: true, status: 200, json: async () => body }
}

beforeEach(() => vi.restoreAllMocks())
afterEach(() => {
  document.body.innerHTML = ''
  delete global.fetch
})

describe('сортировка: активный процесс', () => {
  it('блокирует ручной запуск во время pipeline и показывает стадию', async () => {
    global.fetch = vi.fn(async (url) => {
      const path = String(url)
      if (path.includes('/v1/runs/activity')) {
        return json({
          active: { kind: 'pipeline', run_id: 7, stage: 'DINO' },
          message: 'идёт «Обновление базы» (стадия DINO)',
        })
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
      .find((item) => item.text().includes('Запустить виртуальную сортировку'))

    expect(button.attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('стадия DINO')
    wrapper.unmount()
  })
})

describe('сортировка: сброс, устройство и статистика', () => {
  it('одна кнопка сброса, GPU с выбором ядер, блоки DINO/HYBRID', async () => {
    global.fetch = vi.fn(async (url) => {
      const path = String(url)
      if (path.includes('/v1/runs/activity')) return json({ active: null })
      if (path.includes('/v1/dino/settings')) {
        return json({
          device: 'gpu', effective_device: 'gpu', workers: 6,
          default_workers: 6, max_workers: 12, cuda_available: true,
        })
      }
      if (path.includes('/v1/sort/status')) {
        return json({
          last: null, current: null, active: null, resume: null, modes: {},
          dino: {
            batch_id: 27, status: 'DONE', total: 100, done: 97, failed: 3,
            mode: 'manual', started_at: '2026-12-13T10:01:00',
          },
          hybrid: {
            hybrid_run_id: 46, status: 'DONE', total: 100, done: 99, failed: 1,
            disagreements: 9, disagreement_pct: 9.09, no_verdict: 2,
            started_at: '2026-12-13T11:00:00',
          },
        })
      }
      if (path.includes('/v1/hybrid/settings')) {
        return json({ low_score: 0.8, min_margin: 0.015 })
      }
      return json({ items: [], next_cursor: null })
    })

    const wrapper = mount(Processing, {
      attachTo: document.body,
      global: { plugins: [Quasar] },
    })
    await flushPromises()

    const text = wrapper.text()

    // Осталась одна кнопка сброса/пересчёта; полного пересчёта базы здесь нет.
    expect(text).toContain('Сбросить сортировку и пересчитать')
    expect(text).not.toContain('Полный пересчёт всей базы')

    // Устройство: GPU-процесс + выбор активных ядер, выбора «CPU + GPU» нет.
    const selectLabels = wrapper
      .findAllComponents(QSelect)
      .map((item) => String(item.props('label') || ''))
    expect(selectLabels).toContain('Активных ядер (потоков DINO)')
    expect(selectLabels).not.toContain('Считать на')
    const workerSelect = wrapper
      .findAllComponents(QSelect)
      .find((item) => String(item.props('label') || '').includes('Активных ядер'))
    expect(workerSelect.props('options').map((o) => o.value)).not.toContain('both')

    // Статистика DINO и HYBRID последнего прогона.
    expect(text).toContain('batch 27')
    expect(text).toContain('вручную')
    expect(text).toContain('97')
    expect(text).toContain('Разногласий с DINO')
    expect(text).toContain('9.09%')
    expect(text).toContain('Запустить гибрид по последнему DINO')
    expect(text).toContain('Параметры DINO и их смысл')
    expect(text).toContain('Как работает Гибрид')

    wrapper.unmount()
  })
})

describe('переключение вкладок', () => {
  it('не стирает несохранённый порог уверенности', async () => {
    global.fetch = vi.fn(async (url) => {
      const path = String(url)

      if (path.includes('/v1/hybrid/settings')) {
        // Сервер хранит 0.9: если бы вкладка перечитывала настройки, введённое
        // значение вернулось бы к серверному.
        return json({ low_score: 0.9, min_margin: 0, enabled: true })
      }

      return json({ items: [], next_cursor: null })
    })

    const wrapper = mount(Processing, {
      attachTo: document.body,
      global: { plugins: [Quasar] },
    })
    await flushPromises()

    wrapper.vm.lowScore = 0.75
    await flushPromises()

    // Переключаем вкладку так же, как пользователь.
    const hybridTab = wrapper
      .findAll('.q-tab')
      .find((item) => item.text().includes('HYBRID runs'))

    expect(hybridTab).toBeTruthy()
    await hybridTab.trigger('click')
    await flushPromises()

    expect(wrapper.vm.lowScore).toBe(0.75)
    wrapper.unmount()
  })
})
