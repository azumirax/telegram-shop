<script setup lang="ts">
import { Copy } from '@lucide/vue'
import { ref, watch } from 'vue'

const props = defineProps<{ label: string; value: string }>()
const message = ref('')
watch(() => props.value, () => { message.value = '' })
async function copy() {
  const value = props.value
  try {
    await navigator.clipboard.writeText(value)
    if (value === props.value) message.value = 'کپی شد.'
  } catch {
    if (value === props.value) message.value = 'کپی نشد. متن رو انتخاب و کپی کنین.'
  }
}
</script>

<template>
  <div class="mt-3">
    <div class="split flex-wrap">
      <p>{{ label }}</p>
      <button type="button" class="flex items-center gap-2 text-brand text-sm p-2" :aria-label="'کپی ' + label" @click="copy">
        <Copy class="size-4" />کپی
      </button>
    </div>
    <code class="block bg-pale text-brand rounded-xl p-3 text-left select-all whitespace-pre-wrap" dir="ltr">{{ value }}</code>
    <small v-if="message" role="status">{{ message }}</small>
  </div>
</template>
