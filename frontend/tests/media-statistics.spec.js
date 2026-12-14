// Раздел СТАТИСТИКА технической страницы: сводка и данные по дате съёмки.
// @vitest-environment happy-dom

import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { Quasar } from 'quasar'

import MediaStatistics from '../src/components/MediaStatistics.vue'

const stats = {
  photos: 326,
  videos: 9,
  period_start: '2025-04-01T10:00:00',
  period_end: '2026-10-17T09:30:00',
  last_photo_at: '2026-10-17T09:30:00',
  last_video_at: '2026-09-02T12:00:00',
  by_capture_date: [
    { date: '2026-10-17', photos: 12, videos: 1, bytes: 5242880, addresses: 4, errors: 0 },
    { date: '2026-10-16', photos: 30, videos: 0, bytes: 1048576, addresses: 7, errors: 2 },
    { date: null, photos: 3, videos: 0, bytes: 2048, addresses: 1, errors: 3 },
  ],
}

beforeEach(() => {
  global.fetch = vi.fn(async () => ({
    ok: true,
    status: 200,
    json: async () => stats,
  }))
})

it('показывает последние загрузки, итоги и таблицу по дате съёмки', async () => {
  const wrapper = mount(MediaStatistics, {
    global: { plugins: [Quasar] },
  })

  await flushPromises()

  const text = wrapper.text()

  expect(text).toContain('Последняя загрузка фото')
  expect(text).toContain('17.10.2026 09:30')
  expect(text).toContain('Последняя загрузка видео')
  expect(text).toContain('02.09.2026 12:00')
  expect(text).toContain('326 фото · 9 видео')
  expect(text).toContain('01.04.2025 — 17.10.2026')

  // Периодов и месяцев больше нет — одна таблица по дате съёмки.
  expect(text).not.toContain('По периодам')
  expect(text).not.toContain('Сегодня')
  expect(text).toContain('По дате съёмки')
  expect(text).toContain('17.10.2026')
  expect(text).toContain('Общий объём')
  expect(text).toContain('5.0 МБ')
  expect(text).toContain('без даты съёмки')
  expect(text).toContain('Ошибки файлов')

  wrapper.unmount()
})

it('показывает ошибку загрузки', async () => {
  global.fetch = vi.fn(async () => ({
    ok: false,
    status: 503,
    json: async () => ({ detail: 'stats unavailable' }),
  }))

  const wrapper = mount(MediaStatistics, {
    global: { plugins: [Quasar] },
  })

  await flushPromises()

  // Причина от сервера важнее кода состояния.
  expect(wrapper.text()).toContain('stats unavailable')

  wrapper.unmount()
})
