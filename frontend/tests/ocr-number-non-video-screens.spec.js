// @vitest-environment happy-dom

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import { Notify, Quasar } from 'quasar'

import OcrNumberStage from '../src/components/OcrNumberStage.vue'
import { usePipelineStore } from '../src/stores/pipeline'

Notify.create = vi.fn()

vi.mock('../src/api/client', () => ({
  fetchAddressPickerRows: vi.fn(async () => ({
    groups: [],
    items: [
      { address_id: 1, legal_address: 'Экран', simple_address: 'Экран', scope: 'screens', panel_group: 'screens', format: 'Видеоэкран', number: '1' },
      { address_id: 2, legal_address: 'Щит A', simple_address: 'Щит A', scope: 'other', panel_group: 'rostov', format: 'Щит', number: '2' },
      { address_id: 3, legal_address: 'Щит B', simple_address: 'Щит B', scope: 'other', panel_group: 'rostov', format: 'Щит', number: '3' },
      { address_id: 4, legal_address: 'Скроллер', simple_address: 'Скроллер', scope: 'other', panel_group: 'small', format: 'Скроллер', number: '4' },
      { address_id: 9, legal_address: 'Экран 9', simple_address: 'Экран 9', scope: 'screens', panel_group: 'screens', format: 'Видеоэкран', number: '9' },
    ],
  })),
  fetchOcrNumberModels: vi.fn(async () => ({ models: [], providers: [] })),
  fetchOcrNumberSettings: vi.fn(async () => ({
    enabled: true,
    mode: 'all',
    backend: 'qwen',
    provider: 'ollama',
    model: '',
    variants: ['strip'],
    workers: 1,
    device: 'cpu',
    gpu_ratio: 0.5,
    enhance: 'auto',
    address_ids: [1, 2, 3, 4, 9],
    numbering_only_enabled: false,
    numbering_only_address_ids: [9],
    run_after_sort: false,
    scan_only_new: true,
  })),
  pauseOcrNumberJobs: vi.fn(),
  resumeOcrNumberJobs: vi.fn(),
  runOcrNumber: vi.fn(),
  saveOcrNumberSettings: vi.fn(async (payload) => payload),
  stopOcrNumberJobs: vi.fn(),
}))

beforeEach(() => {
  vi.clearAllMocks()
})

describe('Нумерация: все не видеоэкраны', () => {
  it('включает numbering_only и выбирает только не-видеоэкраны, не меняя остальные переключатели', async () => {
    const { saveOcrNumberSettings } = await import('../src/api/client')
    const wrapper = mount(OcrNumberStage, {
      attachTo: document.body,
      global: { plugins: [Quasar] },
    })
    await flushPromises()

    const button = wrapper
      .findAll('button')
      .find((item) => item.text().includes('Выбрать все не видеоэкраны'))
    expect(button).toBeTruthy()

    await button.trigger('click')
    await flushPromises()

    const select = wrapper
      .findAllComponents({ name: 'QSelect' })
      .find((item) => item.props('label') === 'Адреса только по нумерации')

    expect(select).toBeTruthy()
    expect(select.props('modelValue')).toEqual([2, 3, 4])

    const numberingToggle = wrapper
      .findAllComponents({ name: 'QToggle' })
      .find((item) => item.props('label') === 'Только по нумерации: назначить адрес напрямую')
    expect(numberingToggle.props('modelValue')).toBe(true)

    const saveButton = wrapper.findAll('button').find((item) => item.text().trim() === 'Сохранить')
    await saveButton.trigger('click')
    await flushPromises()

    expect(saveOcrNumberSettings).toHaveBeenCalledOnce()
    const payload = saveOcrNumberSettings.mock.calls[0][0]
    expect(payload.numbering_only_enabled).toBe(true)
    expect(payload.numbering_only_address_ids).toEqual([2, 3, 4])
    expect(payload.address_ids).toEqual([1, 2, 3, 4, 9])
    expect(payload.scan_only_new).toBe(true)
    expect(payload.mode).toBe('all')
    expect(payload.run_after_sort).toBe(false)

    wrapper.unmount()
  })
})

describe('Нумерация: резюм OCR с фильтром', () => {
  async function mountWithPipeline(runStatus, runId) {
    const pinia = createPinia()
    setActivePinia(pinia)

    const wrapper = mount(OcrNumberStage, {
      attachTo: document.body,
      global: { plugins: [Quasar, pinia] },
    })
    await flushPromises()

    const pipeline = usePipelineStore()
    pipeline.runStatus = runStatus
    pipeline.runId = runId

    return wrapper
  }

  it('передаёт run_id, если последний прогон остановлен', async () => {
    const { resumeOcrNumberJobs } = await import('../src/api/client')
    resumeOcrNumberJobs.mockResolvedValue({ resumed: 7 })

    const wrapper = await mountWithPipeline('STOPPED', 42)
    const button = wrapper
      .findAll('button')
      .find((item) => item.text().includes('Продолжить OCR'))

    await button.trigger('click')
    await flushPromises()

    // Остановленный прогон: поднимаем только его задания, не чужие.
    expect(resumeOcrNumberJobs).toHaveBeenCalledWith(42)
    wrapper.unmount()
  })

  it('без run_id поднимает только ручные паузы, если прогон не остановлен', async () => {
    const { resumeOcrNumberJobs } = await import('../src/api/client')
    resumeOcrNumberJobs.mockResolvedValue({ resumed: 2 })

    const wrapper = await mountWithPipeline('DONE', 42)
    const button = wrapper
      .findAll('button')
      .find((item) => item.text().includes('Продолжить OCR'))

    await button.trigger('click')
    await flushPromises()

    expect(resumeOcrNumberJobs).toHaveBeenCalledWith(null)
    wrapper.unmount()
  })
})
