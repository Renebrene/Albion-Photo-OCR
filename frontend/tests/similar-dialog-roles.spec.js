// «Похожие»: служебные данные кропа (номер вырезки и сходство CLIP) видит
// только администратор. Менеджер и гость получают карточку объявления без
// внутренней механики поиска (владелец, 21.11.2026).
// @vitest-environment happy-dom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { h, nextTick } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { Notify, QLayout, QPageContainer, Quasar } from 'quasar'
import { createPinia, setActivePinia } from 'pinia'

import PhotosGrid from '../src/pages/PhotosGrid.vue'
import { useSessionStore } from '../src/stores/session'

Notify.create = vi.fn()

function json(body, status = 200) {
  return { ok: status < 400, status, json: async () => body }
}

const matches = [
  {
    region_id: 59455,
    photo_id: 'PH_' + 'a'.repeat(24),
    address: 'Нагибина M. пр-кт 19/1, A',
    brand: 'Тенет',
    taken_at: '2026-11-20T12:59:39',
    created_at: '2026-11-21T01:26:00',
    score: 0.9545,
    crop_index: 1,
  },
]

function installFetch(visual = null) {
  global.fetch = vi.fn((url) => {
    const parsed = new URL(String(url), 'http://localhost')
    const path = parsed.pathname

    if (path.endsWith('/v1/photos')) {
      return Promise.resolve(json({ items: [], next_cursor: null, total: 0 }))
    }

    if (path.includes('/v1/search/visual') && visual) {
      const days = parsed.searchParams.get('days')
      return Promise.resolve(json(visual(days)))
    }

    return Promise.resolve(json({ items: [] }))
  })
}

const Host = {
  render: () =>
    h(QLayout, null, {
      default: () => h(QPageContainer, null, { default: () => h(PhotosGrid) }),
    }),
}

async function mountGridWithRole(role) {
  const pinia = createPinia()
  setActivePinia(pinia)

  const wrapper = mount(Host, { global: { plugins: [Quasar, pinia] } })
  await flushPromises()

  const session = useSessionStore()
  session.authEnabled = true
  session.user = { name: role, role }

  const grid = wrapper.findComponent(PhotosGrid)
  grid.vm.similarPhotoId = matches[0].photo_id
  grid.vm.similarItems = matches
  grid.vm.similarOpen = true
  await nextTick()
  await flushPromises()

  return wrapper
}

beforeEach(() => {
  Notify.create = vi.fn()
  installFetch()
})

afterEach(() => {
  document.body.innerHTML = ''
  delete global.fetch
  vi.restoreAllMocks()
})

describe('«Похожие»: служебные данные кропа', () => {
  it('администратор видит номер кропа и сходство', async () => {
    await mountGridWithRole('Администратор')

    expect(document.body.textContent).toContain('кроп 2')
    expect(document.body.textContent).toContain('0.95')
  })

  it('менеджер не видит ни номера кропа, ни сходства', async () => {
    await mountGridWithRole('Менеджер')

    expect(document.body.textContent).toContain('Тенет')
    expect(document.body.textContent).not.toContain('кроп')
    expect(document.body.textContent).not.toContain('0.95')
  })

  it('заголовок показывает общее число совпадений по запросу, «Выбрать все» отмечает загруженные', async () => {
    const wrapper = await mountGridWithRole('Администратор')
    const grid = wrapper.findComponent(PhotosGrid)

    // Серверный total за период больше загруженной страницы.
    grid.vm.similarTotal = 1234
    grid.vm.similarChecked = {}
    await nextTick()

    expect(document.body.textContent).toContain('совпадений по запросу: 1234')
    expect(document.body.textContent).toContain('показано 1')

    const selectAll = wrapper
      .findAllComponents({ name: 'QBtn' })
      .find((btn) => btn.text().includes('Выбрать все'))
    expect(selectAll).toBeTruthy()
    await selectAll.trigger('click')
    await nextTick()

    expect(grid.vm.similarChecked[matches[0].photo_id]).toBe(true)
    expect(document.body.textContent).toContain('отмечено 1')
  })

  it('при смене периода пересчитывает общее число найденных', async () => {
    // days=0 (всё время) → 100, days=7 → 12: серверный total обязан
    // пересчитываться при каждом переключении диапазона, а не только при
    // первом открытии окна.
    installFetch((days) => ({
      matches: [],
      count: 0,
      total: days === '0' ? 100 : 12,
      offset: 0,
      has_more: false,
    }))
    const wrapper = await mountGridWithRole('Администратор')
    const grid = wrapper.findComponent(PhotosGrid)

    // Открываем через метод компонента: он сам вызывает загрузку.
    await grid.vm.openSimilar({
      photo_id: matches[0].photo_id,
      has_billboard_crop: true,
    })
    await flushPromises()
    expect(grid.vm.similarTotal).toBe(100)
    expect(document.body.textContent).toContain('совпадений по запросу: 100')

    await grid.vm.cycleSimilarRange()
    await flushPromises()
    expect(grid.vm.similarTotal).toBe(12)
    expect(document.body.textContent).toContain('совпадений по запросу: 12')

    wrapper.unmount()
  })

  it('гость не видит ни номера кропа, ни сходства', async () => {
    await mountGridWithRole('Гость')

    expect(document.body.textContent).toContain('Тенет')
    expect(document.body.textContent).not.toContain('кроп')
    expect(document.body.textContent).not.toContain('0.95')
  })
})
