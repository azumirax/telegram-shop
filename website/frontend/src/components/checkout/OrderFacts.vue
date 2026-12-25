<script setup lang="ts">
import Art from '../Art.vue'
import { fa, labels, type Draft } from '../../catalog'

defineProps<{ item: Draft }>()
</script>

<template>
  <div class="co-facts">
    <div class="product">
      <span class="co-icon" :class="{ gold: item.product === 'stars' }">
        <Art :kind="item.product" style="font-size:36px" />
      </span>
      <div>
        <strong>{{ labels[item.product] }}</strong>
        <small>{{ fa(item.amount) }} {{ item.product === 'stars' ? 'استارز' : 'ماه اشتراک' }}</small>
      </div>
    </div>
    <dl>
      <div><dt>خرید برای</dt><dd>{{ item.gift ? 'شخص دیگر' : 'خودم' }}</dd></div>
      <div><dt>نام کاربری مقصد</dt><dd><bdi dir="ltr">@{{ item.recipient }}</bdi></dd></div>
      <div class="total"><dt>مبلغ نهایی</dt><dd>{{ fa(item.price) }} تومان</dd></div>
    </dl>
  </div>
</template>

<style scoped>
.product { display: flex; gap: 14px; align-items: center; margin: 24px 0 8px }
.product small { display: block; color: var(--muted); margin-top: 4px }
.product .gold { color: #c78400; background: #fff6df }
.co-facts .total { border-top: 1px dashed var(--line); margin-top: 12px; padding-top: 18px; font-size: 17px }
.total dd { color: var(--brand); font-weight: 800 }
</style>
