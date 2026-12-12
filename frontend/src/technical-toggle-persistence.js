/**
 * Persist Quasar switches inside the technical section.
 *
 * KeepAlive preserves switches while changing tabs. These wrappers additionally
 * restore values after leaving/re-entering the page or reloading the browser.
 * Values are per-user in localStorage; keys use tab + control name + occurrence.
 */

import {
  defineComponent,
  getCurrentInstance,
  h,
  inject,
  nextTick,
  onMounted,
  ref,
} from 'vue'

import { QBtnToggle, QCheckbox, QOptionGroup, QRadio, QToggle } from 'quasar'

export const TECHNICAL_TOGGLE_PERSISTENCE = Symbol('technical-toggle-persistence')
export const TECHNICAL_TAB = Symbol('technical-tab')

function safeStorage() {
  try {
    return window.localStorage
  } catch {
    return null
  }
}

function readState(storageKey) {
  if (!storageKey) return {}

  try {
    const raw = safeStorage()?.getItem(storageKey)
    const parsed = raw ? JSON.parse(raw) : null
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {}
  } catch {
    return {}
  }
}

function writeState(storageKey, key, value) {
  if (!storageKey || !key) return

  try {
    const storage = safeStorage()
    if (!storage) return

    const state = readState(storageKey)
    state[key] = value
    storage.setItem(storageKey, JSON.stringify(state))
  } catch {
    // Private mode / disabled localStorage must not break a switch.
  }
}

function readSaved(storageKey, key) {
  const state = readState(storageKey)

  return Object.prototype.hasOwnProperty.call(state, key)
    ? { exists: true, value: state[key] }
    : { exists: false, value: undefined }
}

function elementRoot(instance) {
  const root = instance?.proxy?.$el
  if (root?.nodeType === 1) return root
  return root?.parentElement || null
}

function panelRoot(el) {
  return el?.closest?.('.q-tab-panel') || document.body
}

function cleanPart(value) {
  return String(value || '')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, 160)
}

function controlName(el, props, attrs) {
  const ariaLabel = attrs['aria-label'] || attrs['aria-labelledby'] || attrs.title || ''
  const renderedLabel =
    el?.querySelector?.('.q-toggle__label,.q-checkbox__label,.q-radio__label,.q-btn')?.textContent ||
    ''

  return cleanPart(
    props.label || ariaLabel || props.name || attrs.name || attrs.id || renderedLabel,
  )
}

function occurrence(el, type) {
  if (!el) return 0

  const classByType = {
    QToggle: '.q-toggle',
    QCheckbox: '.q-checkbox',
    QBtnToggle: '.q-btn-toggle',
    QOptionGroup: '.q-option-group',
    QRadio: '.q-radio',
  }
  const selector = classByType[type] || `[data-technical-toggle="${type}"]`
  const panel = panelRoot(el)
  const all = [...(panel?.querySelectorAll?.(selector) || [])].filter(
    (item) => item.closest('.q-tab-panel') === panel || panel === document.body,
  )
  const index = all.indexOf(el)
  return index >= 0 ? index : 0
}

function persistentToggle(Original, type) {
  return defineComponent({
    name: `TechnicalPersistent${type}`,
    inheritAttrs: false,
    props: Original.props,
    emits: Original.emits,
    setup(props, { attrs, slots, emit }) {
      const storageKey = inject(TECHNICAL_TOGGLE_PERSISTENCE, '')
      const technicalTab = inject(TECHNICAL_TAB, ref(''))
      const instance = getCurrentInstance()

      function currentKey() {
        const el = elementRoot(instance)
        const tab = technicalTab?.value || technicalTab || ''
        const name = controlName(el, props, attrs)
        const index = occurrence(el, type)

        return `${cleanPart(tab)}::${type}::${name}::${index}`
      }

      function restore() {
        if (!storageKey) return

        const saved = readSaved(storageKey, currentKey())
        if (!saved.exists) return

        emit('update:modelValue', saved.value)
      }

      function onUpdate(value) {
        writeState(storageKey, currentKey(), value)
        emit('update:modelValue', value)
      }

      onMounted(() => {
        void nextTick(() => restore())
      })

      return () => {
        const childAttrs = { ...attrs }
        delete childAttrs['onUpdate:modelValue']
        delete childAttrs['onUpdate:model-value']

        return h(
          Original,
          {
            ...childAttrs,
            ...props,
            modelValue: props.modelValue,
            'onUpdate:modelValue': onUpdate,
          },
          slots,
        )
      }
    },
  })
}

export function installTechnicalTogglePersistence(app) {
  app.component('QToggle', persistentToggle(QToggle, 'QToggle'))
  app.component('QCheckbox', persistentToggle(QCheckbox, 'QCheckbox'))
  app.component('QBtnToggle', persistentToggle(QBtnToggle, 'QBtnToggle'))
  app.component('QOptionGroup', persistentToggle(QOptionGroup, 'QOptionGroup'))
  app.component('QRadio', persistentToggle(QRadio, 'QRadio'))
}

export const __testing = { readState, readSaved, writeState, cleanPart }
