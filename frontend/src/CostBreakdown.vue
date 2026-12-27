<script setup lang="ts">
import { costs } from './sales'
import { toman } from './ton'
defineProps<{ parts: Record<string, string> }>()
</script>

<template>
  <div v-if="parts.purchase_toman != null">
    <h3 class="mt-4">جزئیات بهای تامین</h3>
    <div v-for="(field,k) in costs" :key="k" class="detail flex-wrap"><span>{{ field[0] }}</span>{{ toman(parts[k]) }}</div>
    <div v-if="parts.difference_toman != null" class="detail flex-wrap">
      <span>اختلاف با نرخ مرجع تتر</span><bdi>{{ toman(parts.difference_toman) }}</bdi>
    </div>
    <details v-if="parts.network_purchase_toman != null" class="my-3">
      <summary class="cursor-pointer text-brand">جزئیات تامین کارمزد شبکه</summary>
      <div v-for="(field,k) in costs" :key="k" class="detail flex-wrap">
        <span>{{ field[0] }}</span>{{ toman(parts['network_' + k]) }}
      </div>
      <div v-if="parts.network_difference_toman != null" class="detail flex-wrap">
        <span>اختلاف با نرخ مرجع تتر</span><bdi>{{ toman(parts.network_difference_toman) }}</bdi>
      </div>
    </details>
    <p class="hint">این ریزهزینه‌ها داخل جمع کل حساب شدن. اختلاف با مرجع بخشی از اصل خریده.</p>
  </div>
</template>
