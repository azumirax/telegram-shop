<script setup lang="ts">
import Pager from './Pager.vue'
import { diff, stamp, type RuleChange } from './business'
import { digits } from './model'
import { useListing } from './useListing'
const emit = defineEmits<{ unauthorized: [] }>()
const { page, data, loading, failure, size, retry } = useListing<RuleChange>(
  () => 'rules/history?', () => emit('unauthorized'))
</script>
<template>
  <section class="panel">
    <h2>سابقه تنظیمات</h2>
    <p v-if="loading" role="status">دریافت تاریخچه…</p>
    <div v-else-if="failure"><p role="alert">{{ failure }}</p>
      <button class="btn white mt-3" @click="retry++">تلاش دوباره</button></div>
    <template v-else-if="data?.items.length">
      <details v-for="item in data.items" :key="item.revision" class="border-b border-line py-4">
        <summary class="cursor-pointer">نسخه {{ digits(item.revision) }} · {{ stamp(item.at) }}<template v-if="item.reason"> · {{ item.reason }}</template></summary>
        <div class="mt-4 rounded-xl bg-pale p-4">
          <div class="detail"><span>شناسه مالک</span><bdi>{{ item.actor_id }}</bdi></div>
          <div v-for="change in diff(item.previous, item.current_value)" :key="change.name" class="detail flex-wrap">
            <span>{{ change.name }}</span><div>{{ change.before }} ← <b>{{ change.after }}</b></div>
          </div>
          <small class="text-muted">لینک‌ها و شناسه کانال در تاریخچه نمایش داده نمی‌شوند.</small>
        </div>
      </details>
      <Pager v-model="page" :total="data.total" :size="size" />
    </template>
    <p v-else class="mt-3">تغییری ثبت نشده است.</p>
  </section>
</template>
