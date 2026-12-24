<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { ArrowRight, Check, CircleCheck, CreditCard, FileText, ShieldCheck, Video } from '@lucide/vue'
import { ApiError, errorMessage, privateMedia, request } from './api'
import { money, operationError, stamp, uncertain } from './business'
import { decisions, evidence, mediaNames, validDecisionReason,
  type Decision, type DocumentKind, type IdentityCase, type MediaKind, type QueueSummary } from './identity'
import Confirmation from './Confirmation.vue'

const props = defineProps<{ item: IdentityCase; csrf: string; summary: QueueSummary }>()
const pending = defineModel<boolean>('pending', { required: true })
const emit = defineEmits<{ close: [saved?: boolean]; unauthorized: [] }>()
const { id, revision } = props.item
const icons = { card: CreditCard, pledge: FileText, video: Video }
const modal = ref<InstanceType<typeof Confirmation>>()
const viewer = ref<HTMLDialogElement>()
const source = ref(''), failure = ref(''), locked = ref(false)
const kind = ref<MediaKind>()
const seen = ref(new Set<MediaKind>())
const checks = ref(props.item.checks.map(() => false))
const decision = ref<Decision>('approved')
const correction = ref<DocumentKind>('card')
const reason = ref('')
const incomplete = computed(() => decision.value === 'approved' &&
  (seen.value.size !== 3 || !checks.value.length || !checks.value.every(Boolean)))
const ready = computed(() => !kind.value && !pending.value && !locked.value &&
  validDecisionReason(reason.value) && !incomplete.value)
let current: AbortController | undefined

function clearMedia() {
  current?.abort()
  current = undefined
  kind.value = undefined
  viewer.value?.close()
  const video = viewer.value?.querySelector('video')
  if (video) {
    video.pause()
    video.removeAttribute('src')
    video.load()
  }
  if (source.value) URL.revokeObjectURL(source.value)
  source.value = ''
}
function hide() {
  if (document.hidden) clearMedia()
}
onMounted(() => {
  document.addEventListener('visibilitychange', hide)
  window.addEventListener('pagehide', clearMedia)
})
onUnmounted(() => {
  document.removeEventListener('visibilitychange', hide)
  window.removeEventListener('pagehide', clearMedia)
  clearMedia()
})
function problem(error: unknown, writing: boolean) {
  clearMedia()
  if (error instanceof ApiError && [401, 403].includes(error.status)) {
    locked.value = true
    failure.value = 'شما اجازه بررسی این پرونده را ندارید.'
    emit('unauthorized')
  } else if (error instanceof ApiError && error.status === 409) {
    locked.value = true
    failure.value = 'پرونده یا تنظیمات بررسی تغییر کرده است. نتیجه شما ثبت نشد. صف را دوباره بررسی کنید.'
  } else if (writing) {
    locked.value = uncertain(error)
    failure.value = operationError(error)
  } else {
    failure.value = error instanceof ApiError ? errorMessage(error) : 'نمایش مدرک ممکن نشد. دوباره تلاش کنید.'
  }
  window.scrollTo(0, 0)
}
async function view(file: MediaKind) {
  if (kind.value || pending.value || locked.value || props.item.state !== 'pending') return
  const controller = new AbortController()
  current = controller
  failure.value = ''
  kind.value = file
  viewer.value?.showModal()
  try {
    const blob = await privateMedia({ id, revision, kind: file }, props.csrf, controller.signal)
    if (controller.signal.aborted) return
    if (!blob.size || blob.type !== (file === 'video' ? 'video/mp4' : 'image/jpeg')) throw new Error('Invalid media')
    source.value = URL.createObjectURL(blob)
  } catch (error) {
    if (!controller.signal.aborted) problem(error, false)
  }
}
function viewed(event: Event) {
  const media = event.currentTarget as HTMLImageElement | HTMLVideoElement
  if (!kind.value || !viewer.value?.open || document.hidden || !source.value || media.currentSrc !== source.value) return
  if (media instanceof HTMLVideoElement) {
    if (!media.ended || media.played.length !== 1 || media.played.start(0) > 0.1 ||
      media.played.end(0) < media.duration - 0.1 || media.muted || !media.volume) return
  } else if (!media.naturalWidth) return
  seen.value.add(kind.value)
}
async function submit() {
  if (!ready.value || props.item.state !== 'pending') return
  pending.value = true
  failure.value = ''
  let error: unknown
  try {
    const response = await request<{ state: string }>('identity/decision', {
      id, revision, policy_revision: props.summary.policy_revision, decision: decision.value,
      correction: decision.value === 'correction' ? correction.value : null,
      checks: checks.value, reason: reason.value.trim(), confirmed: true,
    }, props.csrf)
    if (response.state !== decision.value) throw new Error('Unconfirmed')
    locked.value = true
    emit('close', true)
  } catch (cause) {
    error = cause
  } finally { pending.value = false }
  if (error) problem(error, true)
}
</script>

<template>
  <header class="lead">
    <div><h1>بررسی مدارک</h1><p>اطلاعات خصوصی را فقط برای تطبیق پرونده ببینید.</p></div>
  </header>
  <p v-if="failure" class="warning mb-4" role="alert">{{ failure }}</p>
  <div class="review">
    <section class="panel">
      <div class="split flex-wrap pb-4 border-b border-line">
        <h2>پرونده <bdi>K-{{ id }}</bdi></h2>
        <span class="pill bg-[#ffefd7] text-[#874914]">در انتظار بررسی</span>
      </div>
      <div class="detail"><span>شناسه کاربر</span><bdi>{{ item.user_id }}</bdi></div>
      <div class="detail"><span>شماره تاییدشده</span><bdi dir="ltr">09•• ••• {{ item.phone_suffix }}</bdi></div>
      <div v-if="item.suffix" class="detail"><span>شماره کارت</span><bdi dir="ltr">•••• •••• •••• {{ item.suffix }}</bdi></div>
      <div class="detail"><span>مهلت بررسی</span><b>{{ stamp(item.expires_at) }}</b></div>
      <div v-for="(label, file) in mediaNames" :key="file" class="detail">
        <b>{{ label }}</b>
        <button class="btn white shrink-0" :aria-label="'مشاهده ' + label" :disabled="locked || pending || !!kind"
          @click="view(file)">
          <CircleCheck v-if="seen.has(file)" class="text-brand" /><component v-else :is="icons[file]" />
          {{ seen.has(file) ? 'مشاهده شد' : 'مشاهده' }}
        </button>
      </div>
      <p class="text-sm mt-4">نمایش هر مدرک ثبت می‌شود.</p>
      <button class="btn white mt-5" :disabled="pending" @click="emit('close')"><ArrowRight />بازگشت به صف</button>
    </section>
    <form class="panel" @submit.prevent="ready && modal?.show()">
      <div class="split pb-4 border-b border-line mb-4"><h2>نتیجه بررسی</h2><ShieldCheck /></div>
      <fieldset :disabled="pending || locked" class="grid gap-4">
        <label v-for="(text, i) in item.checks" :key="i" class="flex items-start gap-2 font-medium">
          <input v-model="checks[i]" type="checkbox" class="shrink-0 mt-1" />{{ text }}
        </label>
        <label>تصمیم<select v-model="decision" class="field">
          <option v-for="(label, value) in decisions" :key="value" :value="value">{{ label }}</option>
        </select></label>
        <label v-if="decision === 'correction'">بخش نیازمند اصلاح<select v-model="correction" class="field">
          <option v-for="(label, value) in evidence" :key="value" :value="value">{{ label }}</option>
        </select></label>
        <label>دلیل بررسی<input v-model="reason" class="field" placeholder="بدون اطلاعات شخصی" required autocomplete="off" /></label>
        <p v-if="reason && !validDecisionReason(reason)" class="invalid" role="alert">
          دلیل را بدون اطلاعات شخصی و تا ۱۶۰ نویسه بنویسید.
        </p>
        <p v-if="decision !== 'approved'" class="hint">کاربر دلیل را می‌بیند. اطلاعات شخصی ننویسید.</p>
        <p v-else-if="incomplete" class="hint">برای تایید، هر سه مدرک را ببینید و همه موارد را تطبیق دهید.</p>
        <button class="btn" :disabled="!ready"><Check />مرور و ثبت نتیجه</button>
      </fieldset>
    </form>
  </div>
  <Confirmation ref="modal" title="ثبت نتیجه بررسی" action="ثبت و اعلام نتیجه"
    :pending="pending" :reason="reason" @confirm="submit">
    <div class="detail"><span>پرونده</span><bdi>K-{{ id }}</bdi></div>
    <div class="detail"><span>نتیجه</span><b>{{ decisions[decision] }}</b></div>
    <div v-if="decision === 'correction'" class="detail"><span>ارسال مجدد</span><b>{{ evidence[correction] }}</b></div>
    <div class="detail"><span>سقف روزانه</span><b>{{ money(decision === 'approved' ? summary.full_limit : summary.phone_limit) }}</b></div>
  </Confirmation>
  <dialog ref="viewer" class="panel viewer" aria-labelledby="documentTitle" @cancel.prevent="clearMedia" @contextmenu.prevent>
    <template v-if="kind">
      <h2 id="documentTitle" class="mb-3">{{ mediaNames[kind] }}</h2>
      <p v-if="!source" role="status">دریافت مدرک…</p>
      <template v-else>
        <video v-if="kind === 'video'" :src="source" playsinline controls controlslist="nodownload noremoteplayback"
          disablepictureinpicture @ended="viewed" @error="source && problem(undefined, false)"></video>
        <img v-else :src="source" :alt="mediaNames[kind]" draggable="false" @load="viewed" @error="source && problem(undefined, false)" />
        <p v-if="kind === 'video' && !seen.has('video')" class="mt-3 text-sm">ویدیو را از ابتدا تا انتها با صدا ببینید.</p>
      </template>
      <button class="btn white w-full mt-4" @click="clearMedia">بستن</button>
    </template>
  </dialog>
</template>

<style scoped>
.review { display: grid; grid-template-columns: minmax(0,1fr) min(370px,40%); align-items: start; gap: 20px; }
dialog.viewer { width: min(720px, 100vw - 28px); }
.viewer img, .viewer video { width: 100%; max-height: 60dvh; object-fit: contain; }
@media(max-width: 760px) { .review { grid-template-columns: minmax(0,1fr); } }
</style>
