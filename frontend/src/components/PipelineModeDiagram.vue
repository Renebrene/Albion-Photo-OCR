<script setup>
// Small process diagram shown next to the pipeline-mode switch. Both chains
// start and end the same way; the difference is what happens before DINO.
import { computed } from 'vue'

const props = defineProps({
  mode: { type: String, default: 'legacy' },
})

const steps = computed(() =>
  props.mode === 'dino_first_disputed'
    ? [
        { label: 'Инспекция', icon: 'folder_open' },
        { label: 'Превью', icon: 'image' },
        { label: 'DINO для всех', icon: 'radar' },
        { label: 'Гибрид', icon: 'hub' },
        { label: 'OCR только спорных', icon: 'qr_code', accent: true },
        { label: 'Арбитраж', icon: 'gavel' },
        { label: 'Описание', icon: 'auto_awesome' },
        { label: 'Уточнение', icon: 'tune' },
      ]
    : props.mode === 'number_first'
    ? [
        { label: 'Инспекция', icon: 'folder_open' },
        { label: 'Превью', icon: 'image' },
        { label: 'Номер → адрес', icon: 'qr_code', accent: true },
        { label: 'DINO только спорных', icon: 'radar', accent: true },
        { label: 'Гибрид', icon: 'hub' },
        { label: 'Арбитраж', icon: 'gavel' },
        { label: 'Описание', icon: 'auto_awesome' },
        { label: 'Уточнение', icon: 'tune' },
      ]
    : [
        { label: 'Инспекция', icon: 'folder_open' },
        { label: 'Превью', icon: 'image' },
        { label: 'DINO для всех', icon: 'radar' },
        { label: 'Нумерация', icon: 'qr_code' },
        { label: 'Гибрид', icon: 'hub' },
        { label: 'Арбитраж', icon: 'gavel' },
        { label: 'Описание', icon: 'auto_awesome' },
        { label: 'Уточнение', icon: 'tune' },
      ],
)
</script>

<template>
  <div class="pipeline-diagram">
    <template v-for="(step, index) in steps" :key="step.label">
      <div
        class="pipeline-step"
        :class="{ 'pipeline-step--accent': step.accent }"
      >
        <q-icon :name="step.icon" size="18px" />
        <span>{{ step.label }}</span>
      </div>
      <q-icon
        v-if="index < steps.length - 1"
        name="arrow_forward"
        size="16px"
        class="pipeline-arrow"
      />
    </template>
  </div>

  <div class="text-caption text-grey-7 q-mt-sm">
    <template v-if="mode === 'dino_first_disputed'">
      Экспериментальный C: сначала DINO и гибрид по всем фото, свежий OCR —
      только спорных вердиктов, затем арбитраж по свежим номерам.
    </template>
    <template v-else-if="mode === 'number_first'">
      Однозначный номер таблички сразу даёт адрес — DINO для такого фото не
      нужен. DINO идёт только по спорным номерам (2+ владельца, нет слепков).
    </template>
    <template v-else>
      DINO сопоставляет каждое фото со всеми активными слепками, затем номер
      таблички уточняет адрес. Это дольше, но не зависит от качества номеров.
    </template>
  </div>
</template>

<style scoped>
.pipeline-diagram {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px;
}

.pipeline-step {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 8px;
  border: 1px solid rgba(0, 0, 0, 0.16);
  border-radius: 6px;
  font-size: 12px;
  line-height: 1.4;
  background: #fff;
  white-space: nowrap;
}

.pipeline-step--accent {
  border-color: var(--q-primary);
  background: rgba(25, 118, 210, 0.08);
  font-weight: 600;
}

.pipeline-arrow {
  color: rgba(0, 0, 0, 0.45);
}
</style>
