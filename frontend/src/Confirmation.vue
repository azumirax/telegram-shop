<script setup lang="ts">
import { ref } from 'vue'
import { ShieldCheck, X } from '@lucide/vue'
const props = defineProps<{ title: string; reason: string; action: string; pending: boolean }>()
const emit = defineEmits<{ confirm: [] }>()
const modal = ref<HTMLDialogElement>()
defineExpose({ show: () => modal.value?.showModal(), dismiss: () => modal.value?.close() })
function confirm() {
  if (props.pending || !modal.value?.open) return
  modal.value.close()
  emit('confirm')
}
</script>
<template>
  <dialog ref="modal" class="panel" aria-labelledby="confirmation">
    <div class="split mb-4">
      <span class="icon peach"><ShieldCheck /></span>
      <button type="button" class="p-2" aria-label="بستن" @click="modal?.close()"><X /></button>
    </div>
    <h2 id="confirmation">{{ title }}</h2>
    <div class="mt-4 rounded-xl border border-line px-4 bg-[#f8faf9]">
      <slot />
      <div v-if="reason" class="detail"><span>دلیل تغییر</span><b>{{ reason }}</b></div>
    </div>
    <div class="actions">
      <button type="button" class="btn grow" :disabled="pending" @click="confirm">{{ action }}</button>
      <button type="button" class="btn white" @click="modal?.close()">انصراف</button>
    </div>
  </dialog>
</template>
