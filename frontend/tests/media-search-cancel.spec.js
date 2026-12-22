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

  it('по фразе запускает отчёт, показывает статус и отменяет задание', async () => {
    const wrapper = await mountGrid()

    const search = wrapper.find('input[placeholder*="Название файла"]')
    await search.setValue('Собери фотоотчет за декабрь')
    await search.trigger('keyup.enter')
    await flushPromises()
    await nextTick()

    expect(reportPosts).toHaveLength(1)
    expect(reportPosts[0]).toMatchObject({ query: 'Собери фотоотчет за декабрь' })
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

  it('дописывает выбранную подсказку уточнения после фразы', async () => {
    suggestionItems = [{ kind: 'client', value: 'Яндекс Лавка', uses: 12 }]

    const wrapper = await mountGrid()

    const search = wrapper.find('input[placeholder*="Название файла"]')
    await search.setValue('Собери фотоотч')
    await nextTick()

    Array.from(document.body.querySelectorAll('.q-menu .q-item'))
      .find((node) => node.textContent.includes('ключевая фраза'))
      .click()
    await flushPromises()
    await nextTick()

    // Уточнение набирается в той же строке: подсказка клиента дописывается
    // после нередактируемой фразы, а не превращается в фильтр грида.
    await search.setValue('Ян')
    await vi.advanceTimersByTimeAsync(300)
    await flushPromises()
    await nextTick()

    const option = Array.from(document.body.querySelectorAll('.q-menu .q-item'))
      .find((node) => node.textContent.includes('Яндекс Лавка'))
    expect(option).toBeTruthy()
    option.click()
    await flushPromises()
    await nextTick()

    expect(search.element.value).toBe('Яндекс Лавка')

    await search.trigger('keyup.enter')
    await flushPromises()
    await nextTick()

    expect(reportPosts).toHaveLength(1)
    expect(reportPosts[0].query).toBe('Собери фотоотчет по Яндекс Лавка')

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

    // Фраза показана фиксированным префиксом, ввод пуст.
    expect(wrapper.text()).toContain('Собери фотоотчет по')
    expect(search.element.value).toBe('')

    wrapper.unmount()
  })

  it('склеивает написания одного значения в одну подсказку', async () => {
    suggestionItems = [
      { kind: 'brand', value: 'Вкусно и Точка', uses: 36 },
      { kind: 'brand', value: 'Вкусно – и точка', uses: 114 },
      { kind: 'tag', value: 'Вкусно-и-Точка', uses: 80 },
    ]

    const wrapper = await mountGrid()

    const search = wrapper.find('input[placeholder*="Название файла"]')
    await search.setValue('вкусно')
    await vi.advanceTimersByTimeAsync(300)
    await flushPromises()
    await nextTick()

    const items = Array.from(document.body.querySelectorAll('.q-menu .q-item'))
      .filter((node) => /вкусно/i.test(node.textContent))

    // Регистр, ё, дефисы/тире, союзы и пунктуация не различаются.
    expect(items).toHaveLength(1)
    // Осталось самое частое написание, счётчики суммированы.
    expect(items[0].textContent).toContain('Вкусно – и точка')
    expect(items[0].textContent).toContain('230 фото')
    expect(items[0].textContent).toContain('бренд')
    expect(items[0].textContent).toContain('тег')

    wrapper.unmount()
  })

  it('склеивает варианты по каноническому имени из справочника', async () => {
    suggestionItems = [
      { kind: 'brand', value: 'Союз машиностроителей', uses: 3, canonical: 'Союз машиностроителей России' },
      { kind: 'client', value: 'СОЮЗ МАШИНОСТРОИТЕЛЕЙ РОССИИ', uses: 467, canonical: 'Союз машиностроителей России' },
      { kind: 'brand', value: 'Магнит', uses: 500 },
    ]

    const wrapper = await mountGrid()

    const search = wrapper.find('input[placeholder*="Название файла"]')
    await search.setValue('союз')
    await vi.advanceTimersByTimeAsync(300)
    await flushPromises()
    await nextTick()

    const items = Array.from(document.body.querySelectorAll('.q-menu .q-item'))
    const union = items.filter((node) => /союз/i.test(node.textContent))

    expect(union).toHaveLength(1)
    // Осталось самое частое написание, счётчики суммированы.
    expect(union[0].textContent).toContain('СОЮЗ МАШИНОСТРОИТЕЛЕЙ РОССИИ')
    expect(union[0].textContent).toContain('470 фото')
    expect(items.some((node) => node.textContent.includes('Магнит'))).toBe(true)

    wrapper.unmount()
  })

  it('склеивает частично размеченный канон и не путает Мегафон-М с Мегафоном', async () => {
    suggestionItems = [
      { kind: 'brand', value: 'Вкусно – и точка', uses: 84, canonical: 'Вкусно – и точка' },
      { kind: 'brand', value: 'Вкусно - и точка', uses: 6 },
      { kind: 'brand', value: 'Вкусно и точка', uses: 11 },
      { kind: 'brand', value: 'Полёт', uses: 17, canonical: 'Полёт' },
      { kind: 'brand', value: 'Полет', uses: 4 },
      { kind: 'brand', value: 'Мегафон', uses: 100 },
      { kind: 'brand', value: 'Мегафон-М', uses: 5 },
    ]

    const wrapper = await mountGrid()

    const search = wrapper.find('input[placeholder*="Название файла"]')
    await search.setValue('вкусно')
    await vi.advanceTimersByTimeAsync(300)
    await flushPromises()
    await nextTick()

    const items = Array.from(document.body.querySelectorAll('.q-menu .q-item'))
    const vkusno = items.filter((node) => /вкусно/i.test(node.textContent))
    const polet = items.filter((node) => /пол[её]т/i.test(node.textContent))
    const megafon = items.filter((node) => /мегафон/i.test(node.textContent))

    // Вариант без алиаса всё равно склеивается с каноном по нормализации.
    expect(vkusno).toHaveLength(1)
    expect(vkusno[0].textContent).toContain('101 фото')
    expect(polet).toHaveLength(1)
    expect(polet[0].textContent).toContain('21 фото')
    // Одиночная буква после дефиса значима: «Мегафон-М» — отдельная строка.
    expect(megafon).toHaveLength(2)

    wrapper.unmount()
  })

  it('держит фразу отчёта нередактируемой: вводится только уточнение', async () => {
    const wrapper = await mountGrid()

    const search = wrapper.find('input[placeholder*="Название файла"]')
    await search.setValue('Собери фотоотч')
    await nextTick()

    const item = Array.from(document.body.querySelectorAll('.q-menu .q-item')).find(
      (node) => node.textContent.includes('ключевая фраза'),
    )
    item.click()
    await flushPromises()
    await nextTick()

    // Поле принимает только хвост после префикса.
    await search.setValue('яндекс лавка')
    await nextTick()
    expect(search.element.value).toBe('яндекс лавка')
    expect(wrapper.text()).toContain('Собери фотоотчет по')

    await search.trigger('keyup.enter')
    await flushPromises()
    await nextTick()

    expect(reportPosts).toHaveLength(1)
    expect(reportPosts[0].query).toBe('Собери фотоотчет по яндекс лавка')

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
    // Количество фото у значения — рядом с названием.
    expect(client.textContent).toContain('3 фото')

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
