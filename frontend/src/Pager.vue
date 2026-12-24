<script setup lang="ts">
import { ChevronLeft, ChevronRight } from '@lucide/vue'
import { digits } from './model'
defineProps<{ total: number; size: number }>()
const page = defineModel<number>({ required: true })
</script>
<template>
  <footer class="split mt-4 flex-wrap">
    <span class="hint">{{ digits((page - 1) * size + 1) }} تا {{ digits(Math.min(page * size, total)) }} از {{ digits(total) }} مورد</span>
    <div v-if="total > size" class="flex gap-2">
      <button class="btn white" :disabled="page === 1" @click="page--"><ChevronRight />قبلی</button>
      <button class="btn white" :disabled="page * size >= total" @click="page++">بعدی<ChevronLeft /></button>
    </div>
  </footer>
</template>
