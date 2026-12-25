<script setup lang="ts">
import { onUnmounted, ref } from 'vue'

const message = ref('')
let timer: ReturnType<typeof setTimeout> | undefined
function show(text: string) {
  clearTimeout(timer)
  message.value = text
  if (text) timer = setTimeout(() => { message.value = '' }, 3800)
}
onUnmounted(() => clearTimeout(timer))
defineExpose({ show })
</script>

<template>
  <Transition name="fade">
    <div v-if="message" class="toast" role="status" aria-atomic="true">{{ message }}</div>
  </Transition>
</template>

<style scoped>
.toast {
  position: fixed; inset: auto 16px 24px; z-index: 30; pointer-events: none;
  max-width: 420px; margin: auto; padding: 13px 19px; color: white; border-radius: 12px;
  background: var(--color-deep); box-shadow: 0 8px 35px #0003;
}
.fade-leave-active { transition: opacity .35s; }
.fade-leave-to { opacity: 0; }
@media (max-width: 970px) { .toast { bottom: calc(86px + env(safe-area-inset-bottom)); } }
@media (prefers-reduced-motion: reduce) { .fade-leave-active { transition: none; } }
</style>
