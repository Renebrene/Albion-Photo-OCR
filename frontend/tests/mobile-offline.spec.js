// Очередь изменений мобильного PWA: офлайн-мутации не теряются и отправляются
// при восстановлении сети.
// @vitest-environment happy-dom

import { beforeEach, describe, expect, it } from 'vitest'

import {
  clearQueue,
  enqueueMutation,
  isNetworkError,
  pendingCount,
  readQueue,
  replayQueue,
} from '../../mobile/js/offline.js'

beforeEach(() => {
  clearQueue()
})

describe('очередь офлайн-изменений', () => {
  it('принимает только мутации API, но не логин и не архив', () => {
    expect(enqueueMutation({ url: '/favorites', method: 'POST', body: '{"photo_ids":[]}' })).toBe(true)
    expect(enqueueMutation({ url: '/photos', method: 'GET' })).toBe(false)
    expect(enqueueMutation({ url: '/auth/login', method: 'POST', body: '{}' })).toBe(false)
    expect(enqueueMutation({ url: '/photos/archive', method: 'POST', body: '{}' })).toBe(false)

    expect(pendingCount()).toBe(1)
    expect(readQueue()[0].body).toBe('{"photo_ids":[]}')
  })

  it('отличает сетевую ошибку от HTTP-статуса', () => {
    expect(isNetworkError(new TypeError('Failed to fetch'))).toBe(true)
    expect(isNetworkError(new Error('network unavailable'))).toBe(true)
    expect(isNetworkError({ status: 503, message: 'server error' })).toBe(false)
  })

  it('отправляет очередь и очищает её после успеха', async () => {
    const calls = []
    const api = {
      request: async (url, options) => {
        calls.push({ url, options })
        return { ok: true }
      },
    }

    enqueueMutation({ url: '/favorites', method: 'POST', body: '{"photo_ids":["PH_1"]}' })

    const result = await replayQueue(api)

    expect(result).toEqual({ sent: 1, failed: 0 })
    expect(calls[0].url).toBe('/favorites')
    expect(calls[0].options.method).toBe('POST')
    expect(calls[0].options._offlineReplay).toBe(true)
    expect(pendingCount()).toBe(0)
  })

  it('оставляет изменение в очереди при потере сети', async () => {
    const api = {
      request: async () => {
        throw new TypeError('Failed to fetch')
      },
    }

    enqueueMutation({ url: '/favorites/PH_1', method: 'DELETE' })

    const result = await replayQueue(api)

    expect(result.sent).toBe(0)
    expect(result.failed).toBe(1)
    expect(pendingCount()).toBe(1)
  })

  it('API сохраняет мутацию офлайн и помечает ошибку', async () => {
    const { api } = await import('../../mobile/js/api.js')

    Object.defineProperty(navigator, 'onLine', {
      configurable: true,
      value: false,
    })

    try {
      await expect(
        api.request('/favorites', { method: 'POST', body: '{"photo_ids":[]}' }),
      ).rejects.toMatchObject({ offlineQueued: true })

      expect(pendingCount()).toBe(1)
    } finally {
      Object.defineProperty(navigator, 'onLine', {
        configurable: true,
        value: true,
      })
    }
  })

  it('удаляет запрос с постоянной HTTP-ошибкой, чтобы не зациклиться', async () => {
    const api = {
      request: async () => {
        throw { status: 400, message: 'bad request' }
      },
    }

    enqueueMutation({ url: '/collections/1', method: 'DELETE' })

    const result = await replayQueue(api)

    expect(result.sent).toBe(0)
    expect(pendingCount()).toBe(0)
  })
})
