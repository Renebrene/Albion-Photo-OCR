// «Качество»: сводка сортировки DINO/HYBRID за все периоды — общее число фото,
// подписанные, процент совпадений и таблица с путаницей и рекомендациями.
// @vitest-environment happy-dom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { Notify, Quasar } from 'quasar'

import RecognitionQuality from '../src/components/RecognitionQuality.vue'

Notify.create = vi.fn()

function json(body, status = 200) {
  return { ok: status < 400, status, json: async () => body }
}

const snapshot = {
  totals: {
    photos: 42923,
    labelled: 37269,
    correct: 36539,
    wrong: 730,
    review: 12,
    no_label: 5654,
    accuracy: 0.98,
  },
  settings: { low_score: 0.8, min_margin: 0.015 },
  addresses: [
    {
      address_id: 196,
      name: 'Нагибина 19 А',
      fingerprint_photos: 146,
      photos: 66,
      labelled: 100,
      correct: 100,
      wrong: 0,
      review: 0,
      accuracy: 1,
      strict_accuracy: 0.97,
      influence: { kind: 'dino', share: 0.97, counts: { dino: 64, neighbors: 2 } },
      confused_with: [],
      recommendations: [],
    },
    {
      address_id: 227,
      name: 'Шеболдаева 95',
      fingerprint_photos: 111,
      photos: 43,
      labelled: 40,
      correct: 14,
      wrong: 26,
      review: 0,
      accuracy: 0.35,
      strict_accuracy: 0.3,
      influence: { kind: 'neighbors', share: 0.6, counts: { neighbors: 3, dino: 2 } },
      confused_with: [
        {
          address_id: 197,
          name: 'Нагибина 21',
          count: 10,
          pct_of_labelled: 0.25,
          pct_of_errors: 0.3846,
        },
      ],
      recommendations: [
        {
          code: 'low_accuracy',
          severity: 'critical',
          text: 'Совпадение 35% при 40 подписанных: проверьте слепок',
        },
      ],
    },
    {
      address_id: 230,
      name: 'Адрес без подписей',
      fingerprint_photos: 0,
      photos: 12,
      labelled: 0,
      correct: 0,
      wrong: 0,
      review: 0,
      accuracy: null,
      strict_accuracy: null,
      influence: null,
      confused_with: [],
      recommendations: [
        {
          code: 'no_labels',
          severity: 'info',
          text: 'Нет подписанных кадров: процент совпадения вычислить нечем',
        },
      ],
    },
  ],
}

let calls

function installFetch(payload = snapshot) {
  calls = []

  global.fetch = vi.fn(async (url) => {
    const path = String(url).split('?')[0]
    calls.push({ path, url: String(url) })

    if (path.endsWith('/v1/recognition-quality/all')) {
      return json(payload)
    }

    return json({}, 404)
  })
}

function mountPanel() {
  return mount(RecognitionQuality, { global: { plugins: [Quasar] } })
}

function compact(text) {
  return text.replace(/\u00a0|\s/g, '')
}

beforeEach(() => {
  installFetch()
})

afterEach(() => {
  delete global.fetch
  vi.restoreAllMocks()
})

describe('качество распознавания', () => {
  it('показывает фото за все периоды, подписанные и общий процент', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    const text = compact(wrapper.text())
    expect(text).toContain('42923')
    expect(text).toContain('37269')
    expect(text).toContain('98%')
    expect(text).toContain('Верно36539из37269')
    expect(text).toContain('напроверке12')

    wrapper.unmount()
  })

  it('строит таблицу с слепком, распознанными фото, совпадением и путаницей', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    const firstRow = wrapper.findAll('tbody tr')[0]
    expect(firstRow.findAll('td')[0].text()).toBe('1')

    const text = compact(wrapper.text())
    expect(text).toContain('Нагибина19А')
    expect(text).toContain('146')
    expect(text).toContain('66')
    expect(text).toContain('100%')
    expect(text).toContain('Шеболдаева95')
    expect(text).toContain('ниже50%')
    expect(text).toContain('Нагибина21')
    expect(text).toContain('25%')

    // У адреса без подписанных фото процент не выдумывается.
    expect(text).toContain('Адресбезподписей')
    expect(text).toContain('—')

    wrapper.unmount()
  })

  it('показывает рекомендации по улучшению адреса', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('Совпадение 35% при 40 подписанных')
    expect(text).toContain('Замечаний нет')

    wrapper.unmount()
  })

  it('запрашивает сводку за все периоды и не дёргает старые прогоны', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    const all = calls.filter((call) => call.path.endsWith('/recognition-quality/all'))
    expect(all).toHaveLength(1)
    expect(all[0].url).not.toContain('hybrid_run_id')
    expect(calls.some((call) => call.path.endsWith('/recognition-quality/live'))).toBe(false)
    expect(calls.some((call) => call.path.endsWith('/recognition-quality/runs'))).toBe(false)

    wrapper.unmount()
  })
})
