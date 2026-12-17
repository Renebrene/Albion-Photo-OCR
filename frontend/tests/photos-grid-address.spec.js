// Адрес на плитке грида: показываем определившийся адрес (распознанный,
// ручной override или suggested_address из DINO-гибрида), но не пишем
// «требует проверки» (владелец, 17.12.2026).
// @vitest-environment happy-dom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { h, nextTick } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { Notify, QLayout, QPageContainer, Quasar } from 'quasar'
import { createPinia, setActivePinia } from 'pinia'

import PhotosGrid from '../src/pages/PhotosGrid.vue'

Notify.create = vi.fn()

function json(body, status = 200) {
  return { ok: status < 400, status, json: async () => body }
}

function photo(id, extra = {}) {
  return {
    photo_id: 'PH_' + id.repeat(24),
    filename: `${id}.jpg`,
    width: 100,
    height: 100,
    container_format: 'JPEG',
    address: null,
    legal_address: null,
    simple_address: null,
    suggested_address: null,
    client: '',
    brand: '',
    source_directory: 'test',
    source_root: 'TEST',
    taken_at: '2026-12-16 10:00:00',
    size_bytes: 1,
    ...extra,
  }
}

const photos = [
  photo('a', { suggested_address: 'Космонавтов 15-17' }),
  photo('b', { simple_address: 'Вавилова 52' }),
  photo('c'),
]

function installFetch(items = photos) {
  global.fetch = vi.fn((url) => {
    const path = new URL(String(url), 'http://localhost').pathname

    if (path.endsWith('/v1/photos')) {
      return Promise.resolve(
        json({ items, next_cursor: null, total: items.length }),
      )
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

async function mountGrid() {
  const pinia = createPinia()
  setActivePinia(pinia)
  const wrapper = mount(Host, { global: { plugins: [Quasar, pinia] } })
  await flushPromises()
  await nextTick()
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

describe('грид: адрес плитки без «требует проверки»', () => {
  it('показывает suggested_address вместо «требует проверки»', async () => {
    const wrapper = await mountGrid()
    const texts = wrapper.findAll('.photo-card').map((el) => el.text())

    expect(texts.some((text) => text.includes('Космонавтов 15-17'))).toBe(true)
    // Ручной override без порога (legal/simple есть, address null).
    expect(texts.some((text) => text.includes('Вавилова 52'))).toBe(true)
    expect(wrapper.text().toLowerCase()).not.toContain('требует проверки')
    wrapper.unmount()
  })

  it('плитка без адреса не пишет «требует проверки»', async () => {
    const wrapper = await mountGrid()
    const cards = wrapper.findAll('.photo-card')
    expect(cards).toHaveLength(3)
    expect(cards[2].text().toLowerCase()).not.toContain('требует проверки')
    expect(cards[2].text()).toContain('c.jpg')
    wrapper.unmount()
  })
})
