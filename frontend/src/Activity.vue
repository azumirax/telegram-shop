<script setup lang="ts">
import { computed, onUnmounted, reactive, ref, watch } from 'vue'
import { Settings2, ChevronDown, ChevronLeft, ChevronRight, ChevronUp, Globe, Search, Send, SlidersHorizontal } from '@lucide/vue'
import { api, ApiError, errorMessage } from './api'
import { date, digits, roleNames, time, type Entry } from './model'

const emit = defineEmits<{ unauthorized: [] }>()
const labels = { settings: 'تغییر نام فروشگاه', appearance: 'ویرایش ظاهر و منوها', access: 'تغییر دسترسی مدیر' }
const actors = { ...roleNames, system: 'سامانه' }
const source = { web: 'وب', telegram: 'تلگرام', system: 'استقرار' }
const query = ref('')
const filters = reactive({ role: '', source: '', kind: '', days: '0', q: '' })
const showFilters = ref(false)
const page = ref(1)
const size = 4
const total = ref(0)
const items = ref<Entry[]>([])
const error = ref('')
const loading = ref(true)
const expanded = ref<number>()
const pages = computed(() => Math.ceil(total.value / size))
const start = computed(() => Math.max(1, Math.min(page.value - 1, pages.value - 2)))
const pageNumbers = computed(() => Array.from({ length: Math.min(3, pages.value) }, (_, i) => start.value + i))
let timer: number | undefined
watch(query, q => {
  clearTimeout(timer)
  timer = window.setTimeout(() => { filters.q = q.trim() }, 300)
})
onUnmounted(() => clearTimeout(timer))
watch(filters, () => { page.value = 1 })

const retry = ref(0)
watch([filters, page, retry], async (_, __, cleanup) => {
  const controller = new AbortController()
  cleanup(() => controller.abort())
  const params = new URLSearchParams({ ...filters, page: String(page.value), size: String(size) })
  loading.value = true
  error.value = ''
  try {
    const data = await api.history(params, controller.signal)
    if (controller.signal.aborted) return
    total.value = data.total
    items.value = data.items
    expanded.value = undefined
    if (page.value > Math.max(1, pages.value)) page.value = 1
  } catch (cause) {
    if (controller.signal.aborted) return
    items.value = []
    if (cause instanceof ApiError && [401, 403].includes(cause.status)) emit('unauthorized')
    error.value = errorMessage(cause)
  } finally {
    if (!controller.signal.aborted) loading.value = false
  }
}, { immediate: true })
</script>

<template>
  <header class="lead"><div><h1>تاریخچه فعالیت‌ها</h1><p>همه ساعت‌ها به وقت تهران است.</p></div></header>
  <section class="panel p-0 overflow-hidden">
    <div class="filters">
      <div class="split search-row">
        <label class="field flex items-center gap-2 font-normal">
          <Search />
          <input v-model="query" type="search" aria-label="جست‌وجو در تغییرات" maxlength="100"
            class="w-full min-w-0" placeholder="جست‌وجو در تغییرات">
        </label>
        <button class="filter-button btn white" :aria-expanded="showFilters" @click="showFilters = !showFilters">
          <SlidersHorizontal /> فیلتر
        </button>
      </div>
      <div class="options" :class="{ opened: showFilters }">
        <select v-model="filters.role" class="field" aria-label="عضو">
          <option value="">همه اعضا</option>
          <option v-for="(label, key) in actors" :key="key" :value="key">{{ label }}</option>
        </select>
        <select v-model="filters.kind" class="field" aria-label="بخش">
          <option value="">همه بخش‌ها</option>
          <option value="appearance">ظاهر و منوها</option>
          <option value="settings">تنظیمات</option>
          <option value="access">دسترسی‌ها</option>
        </select>
        <select v-model="filters.source" class="field" aria-label="محل ثبت">
          <option value="">همه مسیرها</option>
          <option v-for="(label, key) in source" :key="key" :value="key">{{ label }}</option>
        </select>
        <select v-model="filters.days" class="field" aria-label="بازه زمانی">
          <option value="0">همه زمان‌ها</option>
          <option value="1">۲۴ ساعت اخیر</option>
          <option value="7">۷ روز اخیر</option>
          <option value="30">۳۰ روز اخیر</option>
        </select>
      </div>
    </div>
    <p v-if="loading" role="status" class="p-5">دریافت تاریخچه…</p>
    <div v-else-if="error" class="p-5">
      <p role="alert">{{ error }}</p>
      <button class="btn mt-3" @click="retry++">تلاش دوباره</button>
    </div>
    <p v-else-if="!items.length" class="p-5">تغییری با این مشخصات پیدا نشد.</p>
    <template v-else>
      <div class="log-grid heading"><span>تغییر</span><span>انجام‌دهنده</span><span>محل ثبت</span><span>تاریخ و ساعت</span></div>
      <article v-for="entry in items" :key="entry.revision" :class="{ expanded: expanded === entry.revision }">
        <button class="log-grid w-full text-right" :aria-expanded="expanded === entry.revision"
          @click="expanded = expanded === entry.revision ? undefined : entry.revision">
          <b>{{ labels[entry.kind] }}</b>
          <span class="flex items-center gap-2">
            <span class="avatar" :class="{ manager: entry.role === 'manager' }">{{ entry.actor[0] }}</span>
            {{ entry.actor }} <small class="text-muted">{{ actors[entry.role] }}</small>
          </span>
          <span class="flex items-center gap-2"><Globe v-if="entry.source === 'web'" /><Send v-else-if="entry.source === 'telegram'" /><Settings2 v-else />{{ source[entry.source] }}</span>
          <span>{{ date(new Date(entry.at)) }}، ساعت <bdi>{{ time(new Date(entry.at)) }}</bdi></span>
          <ChevronUp v-if="expanded === entry.revision" /><ChevronDown v-else />
        </button>
        <dl v-if="expanded === entry.revision">
          <dt>قبل</dt><dd>{{ entry.before }}</dd>
          <dt>بعد</dt><dd>{{ entry.after }}</dd>
          <template v-if="entry.reason"><dt>دلیل</dt><dd>{{ entry.reason }}</dd></template>
        </dl>
      </article>
      <footer class="split flex-wrap px-4 py-3 border-t border-line">
        <span class="hint">{{ digits((page-1)*size+1) }} تا {{ digits(Math.min(page*size,total)) }} از {{ digits(total) }} تغییر</span>
        <div class="flex gap-1">
          <button aria-label="صفحه قبل" :disabled="page === 1" @click="page--"><ChevronRight /></button>
          <button v-for="n in pageNumbers" :key="n" :aria-current="n === page ? 'page' : undefined" @click="page = n">{{ digits(n) }}</button>
          <button aria-label="صفحه بعد" :disabled="page === pages" @click="page++"><ChevronLeft /></button>
        </div>
      </footer>
    </template>
  </section>
</template>

<style scoped>
.filters { display: grid; grid-template-columns: minmax(195px,1.8fr) 4fr; padding: 20px 23px; gap: 12px; font-size: 14px; }
.options { display: grid; grid-template-columns: repeat(4, minmax(0,1fr)); gap: 10px; }
select { padding-inline: 7px; }
.filter-button { display: none; }
.log-grid { display: grid; grid-template-columns: 1.5fr 1fr .8fr 1.36fr 20px; align-items: center; gap: 12px; padding: 15px 24px; font-size: 14px; border-top: 1px solid var(--color-line); }
.heading { background: #f5f8f7; font-size: 13px; font-weight: 650; color: var(--color-muted); padding-block: 10px; }
.log-grid svg { width: 17px; color: var(--color-muted); }
.avatar { width: 32px; height: 32px; font-size: 15px; }
.expanded, article button:hover { background: var(--color-pale); }
dl { display: grid; grid-template-columns: 42px 1fr; gap: 10px; padding: 0 24px 19px; font-size: 14px; }
dt { color: var(--color-muted); }
dd { white-space: pre-wrap; }
footer button { display: grid; place-items: center; height: 34px; width: 34px; border: 1px solid var(--color-line); border-radius: 8px; }
footer button:disabled { color: #9ba7a3; }
footer button[aria-current] { background: var(--color-brand); color: white; }
@media(max-width: 1110px) { .filters { grid-template-columns: 1fr; } }
@media(max-width: 760px) {
  .filters { padding: 15px; }
  .filter-button { display: flex; flex-shrink: 0; }
  .options { grid-template-columns: repeat(2,minmax(0,1fr)); display: none; }
  .opened { display: grid; }
  .heading { display: none; }
  button.log-grid { display: flex; flex-wrap: wrap; padding: 11px 15px; gap: 8px; position: relative; font-size: 12px; }
  .log-grid b { width: 100%; font-size: 14px; }
  .log-grid > svg { position: absolute; left: 15px; top: 11px; }
  .log-grid span svg, .avatar { display: none; }
  dl { padding-inline: 15px; padding-bottom: 13px; font-size: 13px; gap: 6px; }
}
</style>
