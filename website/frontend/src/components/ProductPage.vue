<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { ArrowLeft, ArrowRight, Check, ChevronDown, Gift, Info, UserRound } from '@lucide/vue'
import Art from './Art.vue'
import { api, connected, problem, choices, listed, limits } from '../localApi'
import { fa, labels, parseQuantity, parseRecipient, type Product } from '../catalog'
import { session } from '../session'

const props = defineProps<{ page: Product | 'prices' }>()
const kind: Product = props.page === 'premium' ? 'premium' : 'stars'
const stars = kind === 'stars'
const groups = ['stars', 'premium'] as const
const packages = choices('stars')
const periods = choices('premium')
const [minimum,maximum] = limits()
const popular = connected ? packages.slice(0,6) : [50, 75, 100, 150, 250, 500]
const initial = stars ? (packages.includes(100) ? 100 : packages[0] ?? minimum) : periods[0] ?? 3
const busy = ref(false)
const problemText = ref('')
const saved = [session.selection, session.draft].find(item => item?.product === kind)
const amount = ref(String(saved?.amount ?? initial))
const expanded = ref(false)
const options = computed(() => stars ? (expanded.value ? packages : popular) : periods)
const chosen = computed(() => {
  const value = parseQuantity(amount.value)
  return value && value >= minimum && value <= maximum ? value : null
})
const quantity = computed(() => stars ? chosen.value : Number(amount.value))
const total = ref<number>()
watch(quantity, (n,_,cleanup) => {
  problemText.value = ''
  total.value = n ? listed(kind,n) : undefined
  if (!connected || !n || total.value || props.page === 'prices') return
  let current = true
  const timer = setTimeout(async () => {
    try {
      const result = await api<{price: number}>('prices',{product:kind,amount:n})
      if (current) total.value = result.price
    } catch (e) { if (current) problemText.value = problem(e) }
  },180)
  cleanup(() => { current = false; clearTimeout(timer) })
},{immediate:true})
const gift = ref(saved?.gift ?? false)
const name = ref(saved?.recipient ?? '')
const recipient = ref<HTMLInputElement>()
const count = ref<HTMLInputElement>()
const invalidName = ref(false)
const custom = ref(stars && !popular.includes(Number(amount.value)))
const customText = ref(custom.value ? amount.value : '')

watch([amount, name, gift], () => {
  session.selection = { product: kind, amount: amount.value, recipient: name.value, gift: gift.value }
})

function setAmount(value: number) {
  customText.value = ''
  amount.value = String(value)
  custom.value = false
}
function editCount() {
  custom.value = true
  amount.value = customText.value
}
function setGift(other: boolean) {
  if (gift.value === other) return
  gift.value = other
  name.value = ''
  invalidName.value = false
  nextTick(() => recipient.value?.focus())
}
async function purchase() {
  if (busy.value) return
  if (!total.value || !quantity.value) {
    count.value?.focus()
    return
  }
  const username = parseRecipient(name.value)
  if (!username) {
    invalidName.value = true
    recipient.value?.focus()
    return
  }
  const selection = { product: kind, amount: quantity.value, recipient: username, gift: gift.value }
  busy.value = true
  try {
    session.draft = connected
      ? await api<NonNullable<typeof session.draft>>('quotes',selection)
      : { ...selection, price: total.value, quotedAt: Date.now() }
  } catch (e) { problemText.value = problem(e); return }
  finally { busy.value = false }
  session.selection = undefined
  session.checkout = true
  session.next = ''
  location.hash = session.loggedIn ? '/summary' : '/login'
}
</script>

<template>
  <div class="wrap shop">
    <nav class="back" aria-label="بازگشت">
      <a href="#/services"><ArrowRight :size="17" />همه خدمات</a>
      <a v-if="page !== 'prices'" href="#/prices">لیست قیمت‌ها</a>
    </nav>
    <template v-if="page === 'prices'">
      <h1>قیمت محصولات</h1>
      <p>مبلغ‌ها به تومان و برای پیش‌نمایش هستند. امکان پرداخت واقعی وجود ندارد.</p>
      <div class="price-list">
        <section v-for="key in groups" :key="key" class="sheet">
          <h2><Art :kind="key" />{{ labels[key] }}</h2>
          <p v-if="!choices(key).length">قیمت فعلاً در دسترس نیست.</p>
          <table v-else>
            <thead><tr><th>{{ key === 'stars' ? 'تعداد استارز' : 'دوره اشتراک' }}</th><th>قیمت به تومان</th></tr></thead>
            <tbody>
              <tr v-for="item in (key === 'stars' ? packages : periods)" :key="item">
                <td>{{ fa(item) }} {{ key === 'premium' ? 'ماهه' : '' }}</td>
                <td>{{ fa(listed(key,item)!) }}</td>
              </tr>
            </tbody>
          </table>
          <a class="btn" :href="'#/'+key">خرید {{ labels[key] }} <ArrowLeft :size="18" /></a>
        </section>
      </div>
    </template>
    <form v-else class="buy" @submit.prevent="purchase" novalidate>
      <div class="sheet">
        <div class="product">
          <Art :kind="kind" />
          <div>
            <h1>خرید {{ labels[kind] }}</h1>
            <p>{{ stars ? 'برای خرید محتوای دیجیتال و حمایت از سازندگان در تلگرام.' : 'با پرمیوم، فایل‌های بزرگ‌تر بفرستید، صدا را به متن تبدیل کنید و از امکانات بیشتر چت استفاده کنید.' }}</p>
          </div>
        </div>
        <h2 id="select-amount">{{ stars ? 'تعداد استارز' : 'مدت اشتراک' }}</h2>
        <div role="group" aria-labelledby="select-amount" class="options" :class="{ periods: !stars }">
          <button v-for="n of options" :key="n" type="button" :aria-pressed="!custom && quantity === n" @click="setAmount(n)">
            <Check v-if="!custom && quantity === n" :size="16" />
            <strong>{{ fa(n) }}{{ stars ? '' : ' ماهه' }}</strong>
            <span>{{ fa(listed(kind,n)!) }} تومان</span>
          </button>
        </div>
        <template v-if="stars">
          <button v-if="packages.length > popular.length" type="button" class="text-link more" :aria-expanded="expanded" @click="expanded = !expanded">
            {{ expanded ? 'بسته‌های پرکاربرد' : 'نمایش همه ' + fa(packages.length) + ' بسته' }} <ChevronDown :size="17" />
          </button>
          <label for="quantity">تعداد دلخواه</label>
          <input id="quantity" ref="count" v-model="customText" inputmode="numeric" dir="ltr" placeholder="مثلاً ۳۲۰"
            :aria-invalid="!quantity" aria-describedby="range" :class="{ active: custom }" @input="editCount">
          <small id="range" :class="{ error: !quantity }" aria-live="polite">
            {{ quantity ? 'از ' + fa(minimum) + ' تا ' + fa(maximum) + ' استارز' : 'یک عدد صحیح از ' + fa(minimum) + ' تا ' + fa(maximum) + '، بدون جداکننده بنویسید.' }}
          </small>
        </template>
        <h2 id="select-target" class="target">گیرنده</h2>
        <div class="toggle" role="group" aria-labelledby="select-target">
          <button type="button" :aria-pressed="!gift" @click="setGift(false)"><UserRound :size="18" />برای خودم</button>
          <button type="button" :aria-pressed="gift" @click="setGift(true)"><Gift :size="18" />برای دیگری</button>
        </div>
        <label for="recipient">نام کاربری تلگرام {{ gift ? 'گیرنده' : 'شما' }}</label>
        <input id="recipient" v-model="name" ref="recipient" dir="ltr" spellcheck="false" autocapitalize="off" autocomplete="off"
          :aria-invalid="invalidName" aria-describedby="name-help" placeholder="@sample_user" @input="invalidName=false">
        <small id="name-help" :class="{ error: invalidName }" aria-live="polite">
          {{ invalidName ? 'با یک حرف انگلیسی شروع کنید و ۵ تا ۳۲ حرف، عدد یا زیرخط بنویسید. آخرین نویسه نباید زیرخط باشد.' : 'فقط قالب نام کاربری بررسی می‌شود. از نام کاربری آزمایشی استفاده کنید.' }}
        </small>
        <button type="button" class="text-link example" @click="name = gift ? 'sample_friend' : 'sample_user'; invalidName=false">استفاده از نام کاربری نمونه</button>
      </div>
      <aside class="sheet overview">
        <h2>انتخاب شما</h2>
        <div class="item">
          <Art :kind="kind" />
          <div>
            <strong>{{ labels[kind] }}</strong>
            <p>{{ quantity ? fa(quantity) + (stars ? ' استارز' : ' ماه اشتراک') : 'تعداد را مشخص کنید' }}</p>
          </div>
        </div>
        <div class="target-row"><span>{{ gift ? 'هدیه برای' : 'برای خودم' }}</span><bdi dir="ltr">{{ parseRecipient(name) ? '@'+parseRecipient(name) : '—' }}</bdi></div>
        <div class="sum" aria-live="polite">مبلغ نهایی <strong>{{ total ? fa(total) + ' تومان' : '—' }}</strong></div>
        <p role="alert" v-if="problemText" class="error">{{ problemText }}</p>
        <button class="btn" type="submit" :disabled="busy || (connected && !total)">{{ stars ? 'خرید استارز' : 'خرید پرمیوم' }} <ArrowLeft :size="19" /></button>
        <p class="notice"><Info :size="17" />قیمت نمونه است. این خرید آزمایشی است و پرداخت واقعی ندارد.</p>
        <a class="text-link" href="#/guide">راهنمای خرید</a>
      </aside>
    </form>
  </div>
</template>

<style scoped>
.shop { padding-block: 24px 72px }
.back, .back a, .product, .item, .target-row, .sum, .toggle, .toggle button, .notice, h2 { display: flex; align-items: center; gap: 8px }
.back { justify-content: space-between; margin-bottom: 18px; color: var(--muted); font-weight: 590; font-size: 14px }
.back a { min-height: 44px }
.back a:hover, .back a+a { color: var(--brand) }
.buy, .price-list { display: grid; gap: 26px; grid-template-columns: 1.65fr 1fr; align-items: start }
.sheet { background: #fff; border: 1px solid var(--line); border-radius: 24px; padding: 32px; min-width: 0; box-shadow: 0 12px 42px #20205208 }
h1 { font-size: 26px }
h2 { font-size: 19px; margin-bottom: 16px }
p, small { color: var(--muted); font-size: 14px; margin-top: 6px; line-height: 1.95 }
.product { gap: 18px; border-bottom: 1px solid var(--line); padding-bottom: 24px; margin-bottom: 24px }
.product .art { font-size: 83px }
.item { gap: 13px; background: var(--body); border-radius: 15px; padding: 15px }
.item p { margin-top: 0 }
.item .art, h2 .art { font-size: 46px }
.options { display: grid; grid-template-columns: repeat(3,minmax(0,1fr)); gap: 12px }
.options button, .toggle button, input { border-radius: 14px; border: 1px solid #dbdbe9; background: white }
.options button { display: grid; text-align: center; padding: 13px 4px; position: relative; gap: 2px }
.options svg { position: absolute; left: 8px; top: 8px }
.options strong { font-size: 18px }
.options span { font-size: 13px; color: var(--muted) }
button[aria-pressed="true"], input.active, input:focus {
  background: #f8f6ff; color: #5838cc; box-shadow: inset 0 0 0 .5px var(--brand); border-color: var(--brand);
}
.options button:hover, .toggle button:hover { border-color: var(--brand) }
.options button[aria-pressed="true"] span { color: inherit }
.more { display: flex; margin: 7px auto 13px; font-size: 14px }
.more[aria-expanded="true"] svg { transform: rotate(180deg) }
label, small { display: block }
label { font-size: 15px; font-weight: 680; margin-bottom: 8px }
input { width: 100%; height: 51px; padding: 0 15px }
#quantity { text-align: right }
input::placeholder { color: #838397 }
.error { color: #a12137 }
input[aria-invalid="true"] { border-color: #b42039; box-shadow: none }
.target { border-top: 1px solid var(--line); padding-top: 24px; margin-top: 23px }
.toggle { margin-bottom: 20px; gap: 12px }
.toggle button { font-weight: 650; font-size: 15px; flex: 1; justify-content: center; min-height: 48px }
.example { font-size: 14px }
.overview { position: sticky; top: 18px }
.target-row, .sum { justify-content: space-between; padding-block: 22px; font-size: 15px; color: var(--muted); flex-wrap: wrap }
bdi { color: var(--ink); overflow-wrap: anywhere }
.sum { border-top: 1px dashed var(--line) }
.sum strong { color: var(--brand); font-size: 20px }
.notice { margin: 14px 0 0; align-items: flex-start; font-size: 13px }
.notice svg { margin-top: 4px }
.sheet .btn { width: 100% }
.overview .text-link { display: flex; width: fit-content; margin: 8px auto -10px }
.price-list { margin-top: 24px; grid-template-columns: 1fr 1fr }
table { width: 100%; border-collapse: collapse; margin-bottom: 18px; text-align: right }
tr { border-bottom: 1px solid var(--line) }
th { color: var(--muted); font-size: 14px }
td, th { padding-block: 10px }
td:last-child, th:last-child { text-align: left }
@media(max-width: 1020px) {
  .sheet { padding: 22px }
  .buy { grid-template-columns: 1.55fr 1fr; gap: 14px }
  .options { gap: 8px }
  .options:not(.periods) { grid-template-columns: 1fr 1fr }
  .periods button { display: flex; align-items: center; justify-content: space-between; padding-inline: 20px }
  .periods { grid-template-columns: 1fr }
  .periods svg { position: static; order: 2 }
  .periods span { margin-inline-start: auto }
}
@media(max-width: 790px) {
  .shop { padding-block: 10px 36px }
  .back { margin-bottom: 9px }
  .buy, .price-list { display: flex; flex-direction: column; gap: 16px }
  .sheet { width: 100%; padding: 20px 16px; border-radius: 18px }
  .price-list .sheet:last-child { order: -1 }
  .product .art { font-size: 54px }
  h1 { font-size: 21px }
  h2 { font-size: 17px; margin-bottom: 12px }
  .product { gap: 11px; padding-bottom: 18px; margin-bottom: 19px }
  .options strong { font-size: 16px }
  .options svg { width: 13px; height: 13px; left: 5px; top: 5px }
  .options span, small { font-size: 12px }
  .options button { padding-block: 10px }
  .toggle button { font-size: 14px }
  p { font-size: 13px }
  .sum strong { font-size: 18px }
  .target-row, .sum { padding-block: 15px; font-size: 14px }
  .overview { position: static }
}
@media(max-width: 365px) {
  .options span { font-size: 11px }
  .periods button { padding-inline: 10px }
  .options svg { display: none }
}
</style>
