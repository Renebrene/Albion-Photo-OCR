// @vitest-environment happy-dom
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { nextTick } from 'vue'

import {
  DOWNLOAD_NAME_MODES,
  LIST_FIELDS,
  PANEL_LIMITS,
  SIDE_LIST_LIMITS,
  TILE_COUNTS,
  downloadFileName,
  fieldText,
  safeFilePart,
  sortPhotos,
  useDisplayStore,
} from '../src/stores/display'

const STORAGE_KEY = 'scene.display.v1'

// Локальная запись настроек отложена дебаунсом: при перетаскивании панели
// persist() вызывается на каждое движение указателя, а setItem синхронный.
const LOCAL_WRITE_DELAY = 400

function waitLocalWrite() {
  return new Promise((resolve) => setTimeout(resolve, LOCAL_WRITE_DELAY + 100))
}

describe('display store', () => {
  beforeEach(() => {
    window.localStorage.clear()
    setActivePinia(createPinia())
  })

  it('starts from documented defaults', () => {
    const display = useDisplayStore()

    expect(display.tileColumns).toBe('auto')
    expect(display.listFields).toEqual(['filename', 'address', 'client'])
    expect(TILE_COUNTS.map((option) => option.value)).toContain(
      display.tileColumns,
    )
  })

  it('drops unknown fields and invalid tile counts from storage', () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        tileColumns: 9,
        listFields: ['filename', 'nope', 'client'],
      }),
    )

    const display = useDisplayStore()

    expect(display.tileColumns).toBe('auto')
    expect(display.listFields).toEqual(['filename', 'client'])
  })

  it('keeps an explicitly empty listFields and recovers from all-unknown ones', () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ listFields: [] }),
    )

    expect(useDisplayStore().listFields).toEqual([])

    setActivePinia(createPinia())
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ listFields: ['nope', 'also-nope'] }),
    )

    expect(useDisplayStore().listFields).toEqual([
      'filename', 'address', 'client',
    ])
  })

  it('reset() also restores the ○ △ □ mode', () => {
    const display = useDisplayStore()

    display.addressClientMode = 'client'
    display.reset()

    expect(display.addressClientMode).toBe('union')
  })

  it('flushes settings with keepalive for page teardown', async () => {
    const calls = []
    global.fetch = async (url, options = {}) => {
      calls.push({ url: String(url), options })
      return { ok: true, status: 200, json: async () => ({}) }
    }

    const display = useDisplayStore()

    await display.flush()

    expect(calls).toHaveLength(1)
    expect(calls[0].options.keepalive).toBe(true)
    delete global.fetch
  })

  it('пишет localStorage один раз на серию изменений', async () => {
    const display = useDisplayStore()

    // Наблюдатели и отложенные записи прошлых тестов доводятся до конца
    // здесь, чтобы считать только свои.
    await waitLocalWrite()
    await display.flush()

    const writes = []
    const setItem = window.localStorage.setItem.bind(window.localStorage)

    vi.spyOn(window.localStorage, 'setItem').mockImplementation((key, value) => {
      writes.push(String(key))
      setItem(key, value)
    })

    // Так ведёт себя перетаскивание панели: каждое движение указателя — своя
    // задача, между ними наблюдатель успевает сработать.
    display.resizePanel('left', 40)
    await nextTick()
    display.resizePanel('left', 45)
    await nextTick()
    display.resizePanel('left', 50)

    expect(writes).toEqual([])

    await waitLocalWrite()

    expect(writes).toEqual([STORAGE_KEY])
    // Записано итоговое состояние, а не первое из серии.
    expect(JSON.parse(window.localStorage.getItem(STORAGE_KEY)).leftPanelWidth)
      .toBe(display.leftPanelWidth)
  })

  it('дописывает отложенную запись при закрытии вкладки', async () => {
    const display = useDisplayStore()

    display.tileColumns = 6
    expect(window.localStorage.getItem(STORAGE_KEY)).toBeNull()

    // Страница уходит (pagehide) — ждать дебаунс некогда.
    await display.flush()

    expect(JSON.parse(window.localStorage.getItem(STORAGE_KEY)).tileColumns).toBe(6)
  })

  it('persists changes and reset() restores the defaults', async () => {
    const display = useDisplayStore()

    display.tileColumns = 6
    display.listFields = ['filename', 'brand']
    await waitLocalWrite()

    expect(JSON.parse(window.localStorage.getItem(STORAGE_KEY))).toEqual({
      // Вид грида и настройки запуска — личные (п. 2б и 2в задания).
      viewMode: 'tiles',
      runOptions: { skipRefine: false, scanDays: 7 },
      // Группа верхней панели (задание, п. 7) — тоже личная настройка.
      photoGroup: 'screens',
      // Период и сортировка грида — такие же личные настройки.
      filters: {
        period: 'week',
        from: null,
        to: null,
        sortKey: 'date',
        sortDirection: 'desc',
      },
      tileColumns: 6,
      listFields: ['filename', 'brand'],
      downloadNameMode: 'filename',
      tileShowFilename: true,
      tileShowAddressName: true,
      dateFilterMode: 'capture',
      addressClientMode: 'union',
      leftPanelOpen: true,
      rightPanelOpen: true,
      leftPanelWidth: 340,
      rightPanelWidth: 340,
      sideListHeight: 300,
      lastFolders: {},
      similarRankMode: 'client_brand',
    })

    display.reset()

    expect(display.tileColumns).toBe('auto')
    expect(display.listFields).toEqual(['filename', 'address', 'client'])
    expect(display.downloadNameMode).toBe('filename')
  })

  it('keeps the grid filters with the rest of the settings', async () => {
    const display = useDisplayStore()

    display.setFilters({ period: 'month', sortKey: 'filename', sortDirection: 'asc' })
    await waitLocalWrite()

    const stored = JSON.parse(window.localStorage.getItem(STORAGE_KEY))

    expect(stored.filters).toEqual({
      period: 'month',
      from: null,
      to: null,
      sortKey: 'filename',
      sortDirection: 'asc',
    })

    // Снимок отдаёт копию: правка возвращённого объекта не меняет настройки.
    const snapshot = display.snapshot()
    snapshot.filters.period = 'year'

    expect(display.filters.period).toBe('month')
  })

  it('does not persist layout changes when persistence is disabled for a Guest', async () => {
    const display = useDisplayStore()
    display.setPersistence(false)

    display.tileColumns = 5
    await new Promise((resolve) => setTimeout(resolve, 0))

    expect(window.localStorage.getItem(STORAGE_KEY)).toBeNull()

    display.reset()
    expect(display.tileColumns).toBe('auto')

    // The next describe reuses the active store; do not leak the Guest mode.
    display.setPersistence(true)
  })
})

describe('fieldText', () => {
  it('formats the pixel size field', () => {
    expect(fieldText({ width: 1920, height: 1080 }, 'size')).toBe('1920×1080')
    expect(fieldText({ width: null, height: null }, 'size')).toBe('—')
  })

  it('renders a dash for empty values and passes strings through', () => {
    expect(fieldText({ address: '' }, 'address')).toBe('—')
    expect(fieldText({}, 'client')).toBe('—')
    expect(fieldText(null, 'filename')).toBe('—')
    expect(fieldText({ client: 'Яндекс' }, 'client')).toBe('Яндекс')
  })

  it('shows dates by day only', () => {
    expect(fieldText({ created_at: '2026-05-01T10:00:00' }, 'created_at')).toBe(
      '2026-05-01',
    )
    expect(fieldText({ taken_at: '2026-04-30T08:15:02' }, 'taken_at')).toBe(
      '2026-04-30',
    )
    expect(fieldText({ taken_at: null }, 'taken_at')).toBe('—')
  })

  it('every configurable field has a label', () => {
    for (const field of LIST_FIELDS) {
      expect(field.label).toBeTruthy()
    }
  })
})


describe('download file names (item 11b)', () => {
  // Этот блок верхнего уровня: без своего beforeEach он наследовал бы
  // Pinia и localStorage предыдущего теста.
  beforeEach(() => {
    window.localStorage.clear()
    setActivePinia(createPinia())
  })

  const photo = {
    filename: 'Комарова13_11.JPG',
    address: '78_v33',
    simple_address: 'Мира 1',
    legal_address: 'ООО «Ромашка», ул. Мира, 1',
  }

  it('keeps the original name by default', () => {
    expect(downloadFileName(photo)).toBe('Комарова13_11.JPG')
    expect(downloadFileName(photo, 'filename')).toBe('Комарова13_11.JPG')
    expect(DOWNLOAD_NAME_MODES.map((mode) => mode.value)).toEqual([
      'filename',
      'legal',
    ])
  })

  it('names under the legal address, not the original name', () => {
    expect(downloadFileName(photo, 'legal')).toBe(
      'ООО «Ромашка», ул. Мира, 1 (1).JPG',
    )

    // Unsafe file-name characters become underscores, whitespace collapses.
    expect(
      downloadFileName(
        { filename: 'a.jpg', legal_address: 'ООО "Р/С" * тест' },
        'legal',
      ),
    ).toBe('ООО _Р_С_ _ тест (1).jpg')
  })

  it('takes the iteration from the original name', () => {
    expect(
      downloadFileName(
        {
          filename: '40 лет Победы 154 А (10).JPG',
          legal_address: '40 Лет Победы пр-кт 154, A',
        },
        'legal',
      ),
    ).toBe('40 Лет Победы пр-кт 154, A (10).JPG')
  })

  it('uses the batch position when the name has no iteration', () => {
    expect(downloadFileName(photo, 'legal', 7)).toBe(
      'ООО «Ромашка», ул. Мира, 1 (7).JPG',
    )

    // A number in the name wins over the batch position: it is the real
    // shooting iteration, while the position is only a fallback.
    expect(
      downloadFileName({ ...photo, filename: 'снимок (3).jpg' }, 'legal', 7),
    ).toBe('ООО «Ромашка», ул. Мира, 1 (3).jpg')
  })

  it('falls back to the alias and the recognised id', () => {
    expect(downloadFileName({ ...photo, legal_address: '' }, 'legal')).toBe(
      'Мира 1 (1).JPG',
    )
    expect(downloadFileName({ filename: 'a.jpg', address: '83_v33' }, 'legal'))
      .toBe('83_v33 (1).jpg')
  })

  it('keeps the original name when there is no address at all', () => {
    expect(downloadFileName({ filename: 'a.jpg' }, 'legal')).toBe('a.jpg')
    expect(downloadFileName({}, 'legal')).toBe('photo.jpg')
    expect(downloadFileName(null, 'legal')).toBe('photo.jpg')
  })

  it('reads the old "simple" mode as the legal one', () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ downloadNameMode: 'simple' }),
    )

    const display = useDisplayStore()
    // Предыдущие тесты могли включить личный ключ пользователя.
    display.setUserKey('')

    expect(display.downloadNameMode).toBe('legal')
  })

  it('safeFilePart collapses whitespace and handles empty values', () => {
    expect(safeFilePart('  ул.   Мира,  1 ')).toBe('ул. Мира, 1')
    expect(safeFilePart(null)).toBe('')
    expect(safeFilePart(42)).toBe('42')
  })

  it('persists the chosen mode', async () => {
    const display = useDisplayStore()

    expect(display.downloadNameMode).toBe('filename')

    display.downloadNameMode = 'legal'
    await waitLocalWrite()

    expect(JSON.parse(window.localStorage.getItem(STORAGE_KEY)).downloadNameMode).toBe(
      'legal',
    )

    display.reset()
    expect(display.downloadNameMode).toBe('filename')
  })

  it('ignores an unknown stored mode', () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ downloadNameMode: 'nonsense' }),
    )

    const display = useDisplayStore()
    display.setUserKey('')

    expect(display.downloadNameMode).toBe('filename')
  })
})


describe('grid sorting', () => {
  const rows = [
    { photo_id: 'b', filename: 'б.jpg', client: 'Бета', taken_at: '2026-05-01T10:00:00' },
    { photo_id: 'a', filename: 'а.jpg', client: 'Альфа', created_at: '2026-01-01T10:00:00' },
    { photo_id: 'c', filename: 'в.jpg', client: null, taken_at: '2026-03-01T10:00:00' },
  ]

  it('sorts text fields in both directions', () => {
    expect(sortPhotos(rows, 'filename').map((r) => r.photo_id)).toEqual(['a', 'b', 'c'])
    expect(sortPhotos(rows, 'filename', 'desc').map((r) => r.photo_id)).toEqual([
      'c',
      'b',
      'a',
    ])
  })

  it('sorts by date using the capture date, falling back to the upload time', () => {
    // a has no capture date -> its upload time (January) puts it first.
    expect(sortPhotos(rows, 'date').map((r) => r.photo_id)).toEqual(['a', 'c', 'b'])
    expect(sortPhotos(rows, 'date', 'desc').map((r) => r.photo_id)).toEqual([
      'b',
      'c',
      'a',
    ])
  })

  it('sorts by the visible address name, so an override moves the photo', () => {
    const addressed = [
      { photo_id: 'x', address: '99_v33', simple_address: 'Ясная 5' },
      { photo_id: 'y', address: '01_v33', simple_address: 'Айвовая 1' },
      // Исправленный адрес: технический id остался прежним, имя новое.
      { photo_id: 'z', address: '50_v33', simple_address: 'Боровая 7' },
    ]

    expect(sortPhotos(addressed, 'address').map((r) => r.photo_id)).toEqual([
      'y',
      'z',
      'x',
    ])
  })

  it('treats a missing field as an empty string and never mutates the input', () => {
    const sorted = sortPhotos(rows, 'client')

    expect(sorted.map((r) => r.client)).toEqual([null, 'Альфа', 'Бета'])
    expect(rows.map((r) => r.photo_id)).toEqual(['b', 'a', 'c'])
  })

  it('tolerates a missing list', () => {
    expect(sortPhotos(null, 'filename')).toEqual([])
  })
})


describe('side panels of the photo page', () => {
  beforeEach(() => {
    window.localStorage.clear()
    setActivePinia(createPinia())
  })

  it('are open by default and remember being collapsed', async () => {
    const display = useDisplayStore()

    expect(display.leftPanelOpen).toBe(true)
    expect(display.rightPanelOpen).toBe(true)

    display.leftPanelOpen = false
    display.rightPanelOpen = false
    await waitLocalWrite()

    const stored = JSON.parse(window.localStorage.getItem(STORAGE_KEY))
    expect(stored.leftPanelOpen).toBe(false)
    expect(stored.rightPanelOpen).toBe(false)

    display.reset()
    expect(display.leftPanelOpen).toBe(true)
    expect(display.rightPanelOpen).toBe(true)
  })

  it('honour stored false values', () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ leftPanelOpen: false, rightPanelOpen: true }),
    )

    const display = useDisplayStore()
    expect(display.leftPanelOpen).toBe(false)
    expect(display.rightPanelOpen).toBe(true)
  })
})


describe('draggable panel sizes', () => {
  beforeEach(() => {
    window.localStorage.clear()
    setActivePinia(createPinia())
  })

  it('starts from the documented sizes', () => {
    const display = useDisplayStore()

    expect(display.leftPanelWidth).toBe(340)
    expect(display.rightPanelWidth).toBe(340)
    expect(display.sideListHeight).toBe(300)
  })

  it('moves the left border with the cursor and clamps it', () => {
    const display = useDisplayStore()

    display.resizePanel('left', 60)
    expect(display.leftPanelWidth).toBe(400)

    // Never below the minimum or above the maximum.
    display.resizePanel('left', -10_000)
    expect(display.leftPanelWidth).toBe(PANEL_LIMITS.min)

    display.resizePanel('left', 10_000)
    expect(display.leftPanelWidth).toBe(PANEL_LIMITS.max)
  })

  it('grows the right panel when its border moves left', () => {
    const display = useDisplayStore()

    // The right panel sits on the opposite edge, so a negative delta grows it.
    display.resizePanel('right', -40)

    expect(display.rightPanelWidth).toBe(380)
  })

  it('resizes the list/collections divider inside a panel', () => {
    const display = useDisplayStore()

    display.resizeSideList(50)
    expect(display.sideListHeight).toBe(350)

    display.resizeSideList(-10_000)
    expect(display.sideListHeight).toBe(SIDE_LIST_LIMITS.min)
  })

  it('ignores nonsense stored sizes and keeps sane ones', () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        leftPanelWidth: 'широкая',
        rightPanelWidth: 500,
        sideListHeight: 1e9,
      }),
    )

    const display = useDisplayStore()

    expect(display.leftPanelWidth).toBe(PANEL_LIMITS.min)
    expect(display.rightPanelWidth).toBe(500)
    expect(display.sideListHeight).toBe(SIDE_LIST_LIMITS.max)
  })

  it('persists the sizes and restores the defaults', async () => {
    const display = useDisplayStore()

    display.resizePanel('left', 40)
    display.resizeSideList(40)
    await waitLocalWrite()

    const stored = JSON.parse(window.localStorage.getItem(STORAGE_KEY))
    expect(stored.leftPanelWidth).toBe(380)
    expect(stored.sideListHeight).toBe(340)

    display.reset()
    expect(display.leftPanelWidth).toBe(340)
    expect(display.sideListHeight).toBe(300)
  })

  it('remembers the current settings as the base and returns to them', async () => {
    global.fetch = async () => ({
      ok: true,
      status: 200,
      json: async () => ({ state: {} }),
    })

    const display = useDisplayStore()

    display.tileColumns = 5
    display.saveAsBase()

    expect(display.base.tileColumns).toBe(5)

    // Someone fiddles with the view...
    display.tileColumns = 2
    display.leftPanelOpen = false

    display.restoreBase()

    expect(display.tileColumns).toBe(5)
    expect(display.leftPanelOpen).toBe(true)

    delete global.fetch
  })

  it('takes a settings file as the new base', async () => {
    global.fetch = async () => ({
      ok: true,
      status: 200,
      json: async () => ({ state: {} }),
    })

    const display = useDisplayStore()

    display.adoptBase({ tileColumns: 3, downloadNameMode: 'legal' })

    expect(display.tileColumns).toBe(3)
    expect(display.downloadNameMode).toBe('legal')
    expect(display.base.tileColumns).toBe(3)

    delete global.fetch
  })

  it('restores the settings of the user from the server', async () => {
    global.fetch = async () => ({
      ok: true,
      status: 200,
      json: async () => ({
        state: { display: { tileColumns: 3, leftPanelOpen: false } },
      }),
    })

    const display = useDisplayStore()
    await display.loadFromServer()

    expect(display.tileColumns).toBe(3)
    expect(display.leftPanelOpen).toBe(false)
    // Keys the server does not carry stay at their defaults.
    expect(display.rightPanelWidth).toBe(340)

    delete global.fetch
  })

  it('keeps the local settings when the server has none', async () => {
    global.fetch = async () => ({
      ok: true,
      status: 200,
      json: async () => ({ state: {} }),
    })

    const display = useDisplayStore()
    display.tileColumns = 5
    await display.loadFromServer()

    expect(display.tileColumns).toBe(5)

    delete global.fetch
  })

  it('sends the settings to the server when they change', async () => {
    const calls = []

    global.fetch = async (url, options = {}) => {
      calls.push(JSON.parse(options.body || '{}'))
      return { ok: true, status: 200, json: async () => ({ state: {} }) }
    }

    const display = useDisplayStore()
    display.tileColumns = 4
    await new Promise((resolve) => setTimeout(resolve, 900))

    expect(calls.length).toBeGreaterThan(0)
    expect(calls[calls.length - 1].state.display.tileColumns).toBe(4)

    delete global.fetch
  })
})

describe('настройки за пользователем и размеры панелей', () => {
  it('хранит раскладку в личном ключе и один раз переносит старый общий', async () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ tileColumns: 5 }),
    )

    const display = useDisplayStore()
    display.setUserKey('u1', { migrate: true })

    expect(display.tileColumns).toBe(5)
    expect(window.localStorage.getItem(STORAGE_KEY)).toBeNull()

    display.tileColumns = 4
    display.addressClientMode = 'client'
    await waitLocalWrite()

    display.setUserKey('u2')
    expect(display.tileColumns).toBe('auto')
    expect(display.addressClientMode).toBe('union')

    display.setUserKey('u1')
    expect(display.tileColumns).toBe(4)
    expect(display.addressClientMode).toBe('client')

    // Вернуть тестовую среду к общему ключу.
    display.setUserKey('')
  })

  it('не даёт панелям сжать грид, не портя сохранённую ширину', () => {
    const display = useDisplayStore()

    display.leftPanelOpen = true
    display.rightPanelOpen = true
    display.leftPanelWidth = 620
    display.rightPanelWidth = 620

    display.fitPanels(1000)

    // Сохранённое значение остаётся желаемым; окно ограничивает только
    // фактическую ширину при отрисовке.
    expect(display.leftPanelWidth).toBe(620)
    expect(display.rightPanelWidth).toBe(620)
    expect(display.leftPanelWidthEffective).toBeGreaterThanOrEqual(
      PANEL_LIMITS.min,
    )
    expect(display.rightPanelWidthEffective).toBeGreaterThanOrEqual(
      PANEL_LIMITS.min,
    )
    expect(
      display.leftPanelWidthEffective + display.rightPanelWidthEffective,
    ).toBeLessThanOrEqual(1000 - 420)
  })
})
