// Арбитраж → проверка одного фото по ID: цепочка DINO/HYBRID/финал из базы.
// @vitest-environment happy-dom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { Notify, Quasar } from 'quasar'

import ArbitrationStage from '../src/components/ArbitrationStage.vue'

Notify.create = vi.fn()

function json(body, status = 200) {
  return { ok: status < 400, status, json: async () => body }
}

const tracePayload = {
  photo: {
    photo_id: 'PH_0b23fea554a6c62fbfe254a3',
    filename: 'Космонавтов 42 А (4).JPG',
    source_path: '/media/alexice/TEST/новаябазафото/октябрь/IMG.JPG',
    taken_at: '2026-10-01T09:05:51',
    size_bytes: 3019148,
    width: 3552,
    height: 2664,
  },
  plate: { number: '1717', suffix: 'М', status: 'DONE', confidence: 1 },
  dino: {
    run_id: 630147, batch_id: 26, status: 'DONE', best_id: '11_ts_v33',
    best_label: '1717 · Космонавтов 42 Б в центр', score: 0.9411,
    second_score: 0.927, margin: 0.014, confidence: 'AMBIGUOUS',
    finished_at: '2026-12-12T20:20:44', error: null,
  },
  hybrid: {
    run_id: 46, status: 'DONE', original_id: '11_ts_v33',
    original_label: '1717 · Космонавтов 42 Б в центр', final_id: '11_ts_v33',
    final_label: '1717 · Космонавтов 42 Б в центр', changed_flag: true,
    differs_from_dino: false, old_score: 9.41, score: 10.19, margin: 0.014,
    neighbors: '{"left":"12_v33","right":"08_v33","votes":{"06_v34":3}}',
    finished_at: '2026-12-12T20:20:49', error: null,
  },
  arbitration: {
    override: null,
    final: {
      label: '1717 · Космонавтов 42 Б в центр',
      source: 'hybrid',
      fingerprint_id: '11_ts_v33',
    },
  },
}

beforeEach(() => vi.restoreAllMocks())
afterEach(() => {
  document.body.innerHTML = ''
  delete global.fetch
})

describe('Арбитраж: проверка одного фото', () => {
  it('показывает номер, DINO, HYBRID, финал и путь оригинала', async () => {
    const calls = []

    global.fetch = vi.fn(async (url) => {
      const path = String(url)
      calls.push(path)
      if (path.includes('/trace')) return json(tracePayload)
      return json({})
    })

    const wrapper = mount(ArbitrationStage, {
      attachTo: document.body,
      global: { plugins: [Quasar] },
    })
    await flushPromises()

    const inputs = wrapper.findAll('input')
    await inputs.at(-1).setValue('PH_0b23fea554a6c62fbfe254a3')

    const button = wrapper
      .findAll('button')
      .find((item) => item.text().includes('Показать'))
    await button.trigger('click')
    await flushPromises()

    expect(calls.some((path) => path.includes('/trace'))).toBe(true)

    const text = wrapper.text()
    expect(text).toContain('/media/alexice/TEST/новаябазафото/октябрь/IMG.JPG')
    expect(text).toContain('1717М')
    expect(text).toContain('1717 · Космонавтов 42 Б в центр')
    expect(text).toContain('DINO')
    expect(text).toContain('HYBRID')
    expect(text).toContain('Итоговый арбитраж')
    expect(text).toContain('источник: hybrid')
    expect(text).toContain('Открыть оригинал')

    wrapper.unmount()
  })

  it('не найдено — показывает ошибку, а не пустую таблицу', async () => {
    global.fetch = vi.fn(async () => json({ detail: 'photo not found' }, 404))

    const wrapper = mount(ArbitrationStage, {
      attachTo: document.body,
      global: { plugins: [Quasar] },
    })
    await flushPromises()

    await wrapper.findAll('input').at(-1).setValue('PH_missing')
    const button = wrapper
      .findAll('button')
      .find((item) => item.text().includes('Показать'))
    await button.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('Фото не найдено')

    wrapper.unmount()
  })

  it('переключатели overload грузятся и сохраняют выбор', async () => {
    const calls = []

    global.fetch = vi.fn(async (url, options = {}) => {
      const path = String(url)
      const method = options.method || 'GET'
      calls.push({ path, method, body: options.body })
      if (path.includes('/v1/arbitration/overloads') && method === 'GET') {
        return json({ double_plate: true, dachnaya_vavilova: false })
      }
      if (path.includes('/v1/arbitration/overloads')) {
        return json({ double_plate: false, dachnaya_vavilova: false })
      }
      return json({})
    })

    const wrapper = mount(ArbitrationStage, {
      attachTo: document.body,
      global: { plugins: [Quasar] },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('«Дабл» Малиновского 25')
    expect(wrapper.text()).toContain('Дачная/Вавилова')

    const toggles = wrapper.findAllComponents({ name: 'QToggle' })
    expect(toggles.length).toBeGreaterThanOrEqual(2)

    await toggles[0].setValue(false)
    await flushPromises()

    const put = calls.find((call) => call.method === 'PUT')
    expect(put).toBeTruthy()
    expect(JSON.parse(put.body)).toEqual({ double_plate: false })

    wrapper.unmount()
  })
})
