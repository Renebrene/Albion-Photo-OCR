// Отмена умного поиска по файлу: закрытие/очистка не должны оставлять
// невидимый ids-фильтр и не должны применять поздний результат.
// @vitest-environment happy-dom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { h, nextTick } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { Notify, QLayout, QPageContainer, Quasar } from 'quasar'
import { createPinia, setActivePinia } from 'pinia'

import { useSessionStore } from '../src/stores/session'

import PhotosGrid from '../src/pages/PhotosGrid.vue'
import { usePhotosStore } from '../src/stores/photos'

Notify.create = vi.fn()

function json(body, status = 200) {
  return { ok: status < 400, status, json: async () => body }
}

const Host = {
  render: () =>
    h(QLayout, null, {
      default: () => h(QPageContainer, null, { default: () => h(PhotosGrid) }),
    }),
}

let store
let cancelCalls
let uploadResponse
let reportPosts
let suggestionItems

function installFetch() {
  cancelCalls = []
  uploadResponse = null
  reportPosts = []
  suggestionItems = []

  global.fetch = vi.fn(async (url, options = {}) => {
    const path = new URL(String(url), 'http://localhost').pathname
    const method = (options.method || 'GET').toUpperCase()

    if (method === 'POST' && path.endsWith('/v1/search/media')) {
      return uploadResponse || json({ job_id: 7 })
    }

    if (method === 'POST' && path.endsWith('/v1/jobs/assistant-report')) {
      reportPosts.push(JSON.parse(options.body || '{}'))
      return json({ job_id: 11 })
    }

    if (path.endsWith('/v1/search/suggestions')) {
      return json({ items: suggestionItems })
    }

    if (method === 'POST' && /\/v1\/jobs\/\d+\/cancel$/.test(path)) {
      cancelCalls.push(path)
      return json({ status: 'CANCELLED' })
    }

    if (path.endsWith('/v1/jobs/media-search/7')) {
      return json({
        job_id: 7,
        status: 'DONE',
        result: { photo_ids: ['PH_late'] },
      })
    }

    if (path.endsWith('/v1/photos')) {
      return json({ items: [], next_cursor: null, total: 0 })
    }

    if (path.endsWith('/v1/runs/activity')) {
      return json({ active: null, message: null })
    }

    if (path.endsWith('/v1/qwen/settings')) return json({ models: {} })

    return json({ items: [] })
  })
}

async function mountGrid() {
  const pinia = createPinia()
  setActivePinia(pinia)
  // Открытый режим (без аутентификации): спека проверяет полный доступ.
  useSessionStore().authEnabled = false

  const wrapper = mount(Host, { global: { plugins: [Quasar, pinia] } })
  await flushPromises()
  await nextTick()

  store = usePhotosStore()
  return wrapper
}

async function chooseFile(wrapper) {
  const input = wrapper.find('input[type=file]')
  const file = new File(['jpeg'], 'billboard.jpg', { type: 'image/jpeg' })

  Object.defineProperty(input.element, 'files', {
    value: [file],
    configurable: true,
  })

  await input.trigger('change')
  await flushPromises()
  await nextTick()
}

function buttonWithText(wrapper, text) {
  return wrapper
    .findAll('button')
    .find((button) => button.text().includes(text))
}

// Диалоги Quasar телепортируются в body — кнопки ищем там.
function buttonInBody(text) {
  return Array.from(document.body.querySelectorAll('button')).find(
    (button) => button.textContent.includes(text),
  )
}

beforeEach(() => {
  vi.useFakeTimers()
  Notify.create = vi.fn()
  installFetch()
})

afterEach(() => {
  vi.useRealTimers()
  delete global.fetch
  vi.restoreAllMocks()
})

describe('отмена умного поиска', () => {
  it('оставляет строку активной и разрешает только фразу фотоотчёта', async () => {
    const wrapper = await mountGrid()

    await chooseFile(wrapper)

    // С файлом поле не блокируется: в него можно ввести только фразу отчёта,
    // период берётся из фильтра дат.
    const search = wrapper.find('input[placeholder*="фотоотчет"]')
    expect(search.exists()).toBe(true)
    expect(search.attributes('disabled')).toBeUndefined()
    expect(search.attributes('readonly')).toBeUndefined()

    // Подсказка единственная — сама фраза отчёта.
    const items = Array.from(document.body.querySelectorAll('.q-menu .q-item'))
    expect(items).toHaveLength(1)
    expect(items[0].textContent).toContain('собери фотоотчет за')

    // Произвольный текст не принимается — заменяется фразой отчёта.
    await search.setValue('произвольный запрос')
    await nextTick()
    expect(search.element.value).toBe('собери фотоотчет за')

    wrapper.unmount()
  })

  it('по фразе открывает уточнение, запускает отчёт по кнопке, показывает статус и отменяет задание', async () => {
    const wrapper = await mountGrid()

    const search = wrapper.find('input[placeholder*="Название файла"]')
    await search.setValue('Собери фотоотчет за декабрь')
    await search.trigger('keyup.enter')
    await flushPromises()
    await nextTick()

    // Сразу не ищем: сначала уточнение, старт — кнопкой.
    expect(reportPosts).toEqual([])
    expect(document.body.textContent).toContain('Фотоотчёт')
    expect(document.body.textContent).toContain('Период:')

    buttonInBody('Собрать отчёт').click()
    await flushPromises()
    await nextTick()

    expect(reportPosts).toHaveLength(1)
    expect(reportPosts[0]).toMatchObject({
      query: 'Собери фотоотчет за декабрь',
      client: null,
      brand: null,
      tag: null,
    })
    expect(reportPosts[0].date_from).toBeTruthy()
    expect(reportPosts[0].date_to).toBeTruthy()

    const status = wrapper.find('input[placeholder*="Название файла"]')
    expect(status.attributes('readonly')).toBeDefined()
    expect(status.element.value).toContain('Собираю отчёт')

    const stop = buttonWithText(wrapper, 'Стоп')
    expect(stop).toBeTruthy()
    await stop.trigger('click')
    await flushPromises()
    await nextTick()

    expect(cancelCalls).toEqual(['/api/v1/jobs/11/cancel'])
    expect(status.attributes('readonly')).toBeUndefined()
    expect(status.element.value).toBe('Собери фотоотчет за декабрь')

    wrapper.unmount()
  })

  it('добавляет клиента из уточнения в задание отчёта', async () => {
    suggestionItems = [
      { kind: 'client', value: 'Яндекс Лавка', uses: 12 },
      { kind: 'tag', value: 'яндекс', uses: 4 },
    ]

    const wrapper = await mountGrid()

    const search = wrapper.find('input[placeholder*="Название файла"]')
    await search.setValue('Собери фотоотчет за декабрь')
    await search.trigger('keyup.enter')
    await flushPromises()
    await nextTick()

    const dialogInput = Array.from(document.body.querySelectorAll('input')).find(
      (node) => node.placeholder.includes('Клиент, бренд или тег'),
    )
    expect(dialogInput).toBeTruthy()

    dialogInput.value = 'Ян'
    dialogInput.dispatchEvent(new Event('input'))
    await vi.advanceTimersByTimeAsync(300)
    await flushPromises()
    await nextTick()

    const option = Array.from(
      document.body.querySelectorAll('.report-suggestions .q-item'),
    ).find((node) => node.textContent.includes('Яндекс Лавка'))
    expect(option).toBeTruthy()
    option.click()
    await flushPromises()
    await nextTick()

    buttonInBody('Собрать отчёт').click()
    await flushPromises()
    await nextTick()

    expect(reportPosts).toHaveLength(1)
    expect(reportPosts[0].client).toBe('Яндекс Лавка')
    expect(reportPosts[0].tag).toBeNull()

    wrapper.unmount()
  })

  it('подсказывает ключевую фразу отчёта и подставляет её', async () => {
    const wrapper = await mountGrid()

    const search = wrapper.find('input[placeholder*="Название файла"]')
    await search.setValue('Собери фотоотч')
    await nextTick()

    const item = Array.from(document.body.querySelectorAll('.q-menu .q-item')).find(
      (node) => node.textContent.includes('ключевая фраза'),
    )
    expect(item).toBeTruthy()
    expect(item.textContent).toContain('Собери фотоотчет')

    item.click()
    await flushPromises()
    await nextTick()

    expect(search.element.value).toBe('Собери фотоотчет по ')

    wrapper.unmount()
  })

  it('показывает ключевую фразу рядом с обычными подсказками', async () => {
    suggestionItems = [{ kind: 'client', value: 'Солнышко', uses: 3 }]

    const wrapper = await mountGrid()

    const search = wrapper.find('input[placeholder*="Название файла"]')
    await search.setValue('Со')
    await vi.advanceTimersByTimeAsync(300)
    await flushPromises()
    await nextTick()

    const items = Array.from(document.body.querySelectorAll('.q-menu .q-item'))
    const report = items.find((node) => node.textContent.includes('ключевая фраза'))
    const client = items.find((node) => node.textContent.includes('Солнышко'))

    expect(report).toBeTruthy()
    expect(report.textContent).toContain('Собери фотоотчет')
    expect(client).toBeTruthy()
    expect(client.textContent).toContain('клиент')

    wrapper.unmount()
  })

  it('очистка файла отменяет job и не применяет поздний ids-фильтр', async () => {
    let resolveUpload

    uploadResponse = new Promise((resolve) => {
      resolveUpload = resolve
    })

    const wrapper = await mountGrid()
    await chooseFile(wrapper)

    const run = buttonWithText(wrapper, 'ИИ-поиск')
    expect(run).toBeTruthy()
    await run.trigger('click')
    await nextTick()

    // Ответ upload ещё не пришёл — очищаем выбранный файл.
    const chip = wrapper.findComponent({ name: 'QChip' })
    expect(chip.exists()).toBe(true)
    chip.vm.$emit('remove')
    await flushPromises()

    resolveUpload(json({ job_id: 7 }))
    await flushPromises()
    await nextTick()

    expect(cancelCalls).toEqual(['/api/v1/jobs/7/cancel'])
    expect(store.nlIds).toEqual([])
    expect(wrapper.text()).not.toContain('billboard.jpg')
    wrapper.unmount()
  })

  it('кнопка «Стоп» останавливает опрос и не применяет результат', async () => {
    const wrapper = await mountGrid()
    await chooseFile(wrapper)

    await buttonWithText(wrapper, 'ИИ-поиск').trigger('click')
    await flushPromises()
    await nextTick()

    const stop = buttonWithText(wrapper, 'Стоп')
    expect(stop).toBeTruthy()
    await stop.trigger('click')
    await flushPromises()

    // Даже если бы опрос продолжился, результат уже не должен примениться.
    await vi.advanceTimersByTimeAsync(4000)
    await flushPromises()

    expect(cancelCalls).toEqual(['/api/v1/jobs/7/cancel'])
    expect(store.nlIds).toEqual([])
    wrapper.unmount()
  })
})
