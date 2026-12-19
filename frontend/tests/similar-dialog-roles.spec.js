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

    if (path.includes('/v1/search/visual/all-ids')) {
      // Серверное «Выбрать все» по показанным карточкам: бэкенд получает
      // limit = число загруженных совпадений и отдаёт id только из них.
      const allIds = ['PH_' + 'x'.repeat(24), 'PH_' + 'y'.repeat(24)]
      const limit = parsed.searchParams.get('limit')
      const photoIds = limit ? allIds.slice(0, Number(limit)) : allIds
      return Promise.resolve(
        json({
          photo_ids: photoIds,
          count: photoIds.length,
          total: allIds.length,
        }),
      )
    }

    if (path.includes('/v1/search/visual') && visual) {
      const days = parsed.searchParams.get('days')
      return Promise.resolve(json(visual(days, parsed)))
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

  it('заголовок показывает «найдено» рядом с «показано», «Выбрать все» берёт только показанные на бэкенде', async () => {
    const wrapper = await mountGridWithRole('Администратор')
    const grid = wrapper.findComponent(PhotosGrid)

    // Найдено за период больше загруженной страницы (показана 1 карточка).
    grid.vm.similarTotal = 1234
    grid.vm.similarChecked = {}
    await nextTick()

    expect(document.body.textContent).toContain('найдено 1234')
    expect(document.body.textContent).toContain('показано 1')

    const selectAll = wrapper
      .findAllComponents({ name: 'QBtn' })
      .find((btn) => btn.text().includes('Выбрать все'))
    expect(selectAll).toBeTruthy()
    await selectAll.trigger('click')
    await flushPromises()
    await nextTick()

    // Выбор пришёл с бэкенда, но ограничен показанными карточками:
    // limit = 1 (одна загруженная карточка), поэтому второе фото
    // из недогруженной страницы не отмечается.
    const allIdsCalls = global.fetch.mock.calls
      .map(([url]) => String(url))
      .filter((url) => url.includes('/v1/search/visual/all-ids'))
    expect(allIdsCalls).toHaveLength(1)
    expect(allIdsCalls[0]).toContain(matches[0].photo_id)
    expect(allIdsCalls[0]).toContain('limit=1')
    expect(grid.vm.similarChecked['PH_' + 'x'.repeat(24)]).toBe(true)
    expect(grid.vm.similarChecked['PH_' + 'y'.repeat(24)]).toBeUndefined()
    expect(document.body.textContent).toContain('отмечено 1')
  })

  it('при смене периода перезагружает выдачу и пересчитывает «найдено»', async () => {
    // days=0 (всё время) → total 100, неделя → 12: заголовок обязан
    // пересчитываться при каждом переключении диапазона.
    installFetch((days) => ({
      matches: [],
      count: 0,
      total: days === '0' ? 100 : 12,
      offset: 0,
      has_more: false,
    }))
    const wrapper = await mountGridWithRole('Администратор')
    const grid = wrapper.findComponent(PhotosGrid)

    const visualCalls = () =>
      global.fetch.mock.calls
        .map(([url]) => String(url))
        .filter((url) => url.includes('/v1/search/visual'))

    // Открываем через метод компонента: он сам вызывает загрузку.
    await grid.vm.openSimilar({
      photo_id: matches[0].photo_id,
      has_billboard_crop: true,
    })
    await flushPromises()
    expect(visualCalls().some((url) => url.includes('days=0'))).toBe(true)
    expect(grid.vm.similarTotal).toBe(100)
    expect(document.body.textContent).toContain('найдено 100')

    await grid.vm.cycleSimilarRange()
    await flushPromises()
    expect(visualCalls().some((url) => url.includes('days=7'))).toBe(true)
    expect(grid.vm.similarTotal).toBe(12)
    expect(document.body.textContent).toContain('найдено 12')

    wrapper.unmount()
  })

  it('гость не видит ни номера кропа, ни сходства', async () => {
    await mountGridWithRole('Гость')

    expect(document.body.textContent).toContain('Тенет')
    expect(document.body.textContent).not.toContain('кроп')
    expect(document.body.textContent).not.toContain('0.95')
  })

  it('«Показать менее похожие» активна после основной выдачи и добавляет 0.75..0.79', async () => {
    const lessMatch = {
      ...matches[0],
      region_id: 59456,
      photo_id: 'PH_' + 'b'.repeat(24),
      score: 0.77,
    }
    installFetch((days, parsed) => {
      if (parsed.searchParams.get('less') === 'true') {
        return {
          matches: [lessMatch],
          count: 1,
          total: 1,
          offset: 0,
          has_more: false,
          less: true,
        }
      }
      return { matches, count: 1, total: 1, offset: 0, has_more: false }
    })
    const wrapper = await mountGridWithRole('Администратор')
    const grid = wrapper.findComponent(PhotosGrid)
    grid.vm.similarHasMore = true
    grid.vm.similarShowingLess = false
    await nextTick()

    const lessBtn = () =>
      wrapper
        .findAllComponents({ name: 'QBtn' })
        .find((btn) => btn.text().includes('Показать менее похожие'))
    // Пока показаны не все совпадения >= 0.79, кнопка неактивна.
    expect(lessBtn()).toBeTruthy()
    expect(lessBtn().props('disable')).toBe(true)

    grid.vm.similarHasMore = false
    await nextTick()
    expect(lessBtn().props('disable')).toBe(false)

    await lessBtn().trigger('click')
    await flushPromises()
    await nextTick()

    const lessCalls = global.fetch.mock.calls
      .map(([url]) => String(url))
      .filter((url) => url.includes('/v1/search/visual?')
        && url.includes('less=true'))
    expect(lessCalls).toHaveLength(1)
    expect(grid.vm.similarItems).toHaveLength(2)
    expect(grid.vm.similarShowingLess).toBe(true)
    expect(document.body.textContent).toContain(
      'Показаны все совпадения до сходства 0.75',
    )

    wrapper.unmount()
  })
})

describe('«Похожие»: нижняя панель с кнопками', () => {
  it('«Выбрать все» не прячет панель: она вне прокручиваемого тела', async () => {
    const wrapper = await mountGridWithRole('Администратор')
    const grid = wrapper.findComponent(PhotosGrid)

    const actions = document.body.querySelector('.similar-actions')
    const body = document.body.querySelector('.similar-body')

    expect(actions).toBeTruthy()
    expect(body).toBeTruthy()
    // Панель с кнопками не должна лежать внутри области прокрутки:
    // иначе длинный список или появившееся поле названия избранного
    // выталкивает кнопки за пределы карточки.
    expect(body.contains(actions)).toBe(false)
    expect(actions.textContent).toContain('Выбрать все')
    expect(actions.textContent).toContain('Закрыть')

    const selectAll = wrapper
      .findAllComponents({ name: 'QBtn' })
      .find((btn) => btn.text().includes('Выбрать все'))
    await selectAll.trigger('click')
    await flushPromises()
    await nextTick()

    // После выбора панель на месте (появилось поле названия избранного).
    expect(document.body.querySelector('.similar-actions')).toBeTruthy()
    expect(document.body.textContent).toContain('Избранное')

    wrapper.unmount()
  })
})
