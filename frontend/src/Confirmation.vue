<script setup lang="ts">
import { ref, watch } from 'vue'
import OwnerProof, { type Authorization } from './OwnerProof.vue'
import { ShieldCheck, X } from '@lucide/vue'
const props = defineProps<{ title: string; reason: string; action: string; pending: boolean; authorization?: Authorization }>()
const emit = defineEmits<{ confirm: []; reload: []; unauthorized: [] }>()
const modal = ref<HTMLDialogElement>()
const showing = ref(false)
function dismiss() {
  modal.value?.close()
  showing.value = false
}
// Save handlers clear the reviewed intent on success before the proof component unmounts.
watch(() => props.authorization, (current, previous) => {
  if (previous && !current && modal.value?.open) dismiss()
})
defineExpose({ show() { showing.value = true; modal.value?.showModal() }, dismiss })
function confirm() {
  if (props.pending || props.authorization || !modal.value?.open) return
  dismiss()
  emit('confirm')
}
</script>
<template>
  <dialog ref="modal" class="panel" aria-labelledby="confirmation" @close="showing = false">
    <div class="split mb-4">
      <span class="icon peach"><ShieldCheck /></span>
      <button type="button" class="p-2" aria-label="بستن" @click="dismiss"><X /></button>
    </div>
    <h2 id="confirmation">{{ title }}</h2>
    <div class="mt-4 rounded-xl border border-line px-4 bg-[#f8faf9]">
      <slot />
      <div v-if="reason" class="detail"><span>دلیل تغییر</span><b>{{ reason }}</b></div>
    </div>
    <OwnerProof v-if="authorization && showing" :intent="authorization" :pending="pending" :label="action"
      @cancel="dismiss" @saved="dismiss" @reload="dismiss(); emit('reload')" @unauthorized="dismiss(); emit('unauthorized')" />
    <div v-else class="actions">
      <button type="button" class="btn grow" :disabled="pending" @click="confirm">{{ action }}</button>
      <button type="button" class="btn white" @click="modal?.close()">انصراف</button>
    </div>
  </dialog>
</template>
