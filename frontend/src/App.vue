<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Users, Wallet, Ellipsis, CalendarDays, ChevronLeft, History, House, LogOut, PanelsTopLeft,
  RefreshCw, ShoppingBag, Settings, ShieldAlert, ShieldCheck } from '@lucide/vue'
import Login from './Login.vue'
import Appearance from './Appearance.vue'
import SettingsPanel from './SettingsPanel.vue'
import Sales from './Sales.vue'
import OwnerDevice from './OwnerDevice.vue'
import Finance from './Finance.vue'
import FinanceAction from './FinanceAction.vue'
import Customers from './Customers.vue'
import Access from './Access.vue'
import Activity from './Activity.vue'
import { roleNames, shopTitle, today, type Section } from './model'
import { usePanel } from './usePanel'

const { state, allowed, section, pending, checking, unavailable, notice, saved, expired, salesMemory,
  refresh, enter, save, logout } = usePanel()
const more = ref<HTMLDialogElement>()
const overflow = (item: Section) => allowed.value.length > 5 && (item === 'access' || item === 'appearance' || (allowed.value.length > 6 && item === 'history'))
const destinations = computed(() => {
  const order: Section[] = ['finance', 'sales', 'customers', 'settings', 'appearance', 'access', 'history']
  return state.value?.role === 'owner' ? order.filter(item => allowed.value.includes(item)) : allowed.value
})
const menu = {
  sales: { label: 'مدیریت فروش', short: 'فروش', icon: ShoppingBag },
  credit: { label: 'شارژ دستی', short: 'شارژ', icon: Wallet },
  finance: { label: 'امور مالی', short: 'مالی', icon: Wallet },
  identity: { label: 'احراز کامل', short: 'احراز', icon: ShieldCheck },
  customers: { label: 'کاربران', short: 'کاربران', icon: Users },
  appearance: { label: 'ظاهر و منوها', short: 'ظاهر', icon: PanelsTopLeft },
  settings: { label: 'تنظیمات فروشگاه', short: 'تنظیمات', icon: Settings },
  access: { label: 'دسترسی‌ها', short: 'دسترسی‌ها', icon: ShieldCheck },
  history: { label: 'تاریخچه فعالیت‌ها', short: 'تاریخچه', icon: History },
}

const creditVersion = ref(0)
const creditResult = ref('')
watch(() => state.value?.csrf, () => { creditResult.value = '' })
function startCredit(msg = '') {
  creditVersion.value++
  creditResult.value = msg
}
const device = ref(location.hash === '#passkey')
function showDevice(open: boolean) {
  device.value = open
  history.replaceState(null, '', open ? '#passkey' : '#sales')
  window.scrollTo(0, 0)
}
async function navigate(target: Section) {
  creditResult.value = ''
  if (pending.value) return
  if (device.value) showDevice(false)
  more.value?.close()
  await refresh(target)
  window.scrollTo(0, 0)
}
</script>

<template>
  <main v-if="checking || unavailable" class="grid place-items-center min-h-dvh p-6 text-center">
    <p v-if="checking" role="status">در حال بررسی نشست…</p>
    <div v-else class="panel p-8">
      <p role="alert">{{ notice }}</p>
      <button class="btn mx-auto mt-5" :disabled="pending" @click="refresh(section)">تلاش دوباره</button>
    </div>
  </main>
  <Login v-else-if="!state" :expired="expired" @signed-in="enter" />
  <div v-else class="layout">
    <aside>
      <div class="brand flex items-center gap-3">
        <img src="./assets/mark.svg" alt="" width="50" height="50">
        <div><h2>{{ shopTitle(state.shop_name) }}</h2><small>پنل مدیریت</small></div>
      </div>
      <nav v-if="allowed.length" aria-label="منوی مدیریت">
        <template v-for="item in destinations" :key="item">
          <div v-if="item === destinations[0] || item === 'settings'" class="nav-label">
            {{ ['settings', 'access', 'history'].includes(item) ? 'مدیریت' : 'فروشگاه' }}
          </div>
          <button :aria-current="section === item ? 'page' : undefined" :disabled="pending"
            @click="navigate(item)" :class="{ overflowItem: overflow(item) }">
            <component :is="menu[item].icon" />
            <span>{{ menu[item].label }}</span><small>{{ menu[item].short }}</small>
          </button>
        </template>
        <button v-if="allowed.length > 5" class="more" :disabled="pending" @click="more?.showModal()"
          :aria-current="section && overflow(section) ? 'page' : undefined"><Ellipsis /><small>بیشتر</small></button>
      </nav>
      <dialog ref="more" class="panel text-ink" aria-label="بیشتر">
        <div class="grid gap-3">
          <button v-for="item in destinations.filter(overflow)" :key="item" class="btn white"
            :disabled="pending" @click="navigate(item)">
            <component :is="menu[item].icon" />{{ menu[item].label }}
          </button>
          <button class="btn" @click="more?.close()">بستن</button>
        </div>
      </dialog>
      <div class="illustration" aria-hidden="true"></div>
      <div class="profile flex items-center justify-between">
        <div class="flex items-center gap-2">
          <div class="avatar" :class="{ manager: state.role === 'manager' }">{{ state.name[0] }}</div>
          <div class="profile-name"><strong>{{ state.name }}</strong> <small>{{ roleNames[state.role] }}</small></div>
        </div>
        <button class="flex items-center gap-2" :disabled="pending" @click="logout"><LogOut />خروج</button>
      </div>
    </aside>
    <main :aria-busy="pending">
      <header class="topbar items-center justify-between">
        <div class="flex items-center gap-2"><House /> پنل مدیریت
          <template v-if="section && allowed.includes(section)"><ChevronLeft />
            <b>{{ menu[section].label }}</b>
          </template>
        </div>
        <div class="flex items-center gap-2"><CalendarDays />{{ today() }}</div>
      </header>
      <div v-if="section && allowed.includes(section)" :key="state.csrf + section + (section === 'sales' ? state.sales_scope ?? '' : state.revision)" class="work">
        <p v-if="notice" class="warning mb-4" role="alert">{{ notice }}</p>
        <Appearance v-if="section === 'appearance' && state.appearance" :data="state.appearance"
          :shop-name="state.shop_name" :bot-url="state.bot_url" />
        <Activity v-else-if="section === 'history'" @unauthorized="refresh(section)" />
        <Customers v-else-if="section === 'customers' || section === 'identity'" :state="state"
          v-model:pending="pending" @unauthorized="refresh(section)" />
        <template v-else-if="section === 'credit'">
          <div v-if="creditResult" role="status" class="success mb-4">{{ creditResult }}</div>
          <FinanceAction :key="creditVersion" mode="credit" :csrf="state.csrf" :standalone="true"
            v-model:pending="pending" @close="startCredit" @unauthorized="refresh(section)" />
        </template>
        <template v-else-if="section === 'sales' && (state.sales_admin ?? state.services_trial) && state.role === 'owner'">
          <OwnerDevice v-if="device" :csrf="state.csrf" @close="showDevice(false)" @unauthorized="refresh(section)" />
          <Sales v-else :csrf="state.csrf" :memory="salesMemory" v-model:pending="pending" @unauthorized="refresh(section)" @device="showDevice(true)" />
        </template>
        <Finance v-else-if="section === 'finance'" :section="section"
          :services-trial="state.services_trial" :owner="state.role === 'owner'" :credit="state.role === 'owner' || state.permissions.includes('wallet.credit')"
          :csrf="state.csrf" v-model:pending="pending" @unauthorized="refresh(section)" />
        <SettingsPanel v-else-if="section === 'settings'" :state="state" :saved="saved"
          v-model:pending="pending" @save="save" @unauthorized="refresh(section)" @history="navigate('history')" />
        <template v-else>
          <header class="lead">
            <div>
              <h1>{{ menu[section].label }}</h1>
              <p>فقط مالک می‌تواند مجوزهای مدیر را تغییر دهد.</p>
            </div>
            <button v-if="allowed.includes('history')" class="btn white" :disabled="pending"
              @click="navigate('history')"><History />تاریخچه تغییرات</button>
          </header>
          <Access v-if="section === 'access'" :state="state" :saved="saved" :pending="pending"
            @save="save" @history="navigate('history')" />
        </template>
      </div>
      <div v-else class="work max-w-xl mx-auto">
        <div class="panel grid gap-5">
          <div class="icon peach"><ShieldAlert /></div>
          <h1>{{ section ? 'دسترسی شما تغییر کرده است' : 'بخشی برای شما فعال نیست' }}</h1>
          <p>برای دریافت دسترسی با مالک فروشگاه هماهنگ کنید.</p>
          <button v-if="allowed[0]" class="btn" :disabled="pending" @click="navigate(allowed[0])">
            بازگشت به {{ menu[allowed[0]].label }}
          </button>
          <button class="btn white" :disabled="pending" @click="refresh(section)">
            <RefreshCw />بررسی دوباره دسترسی
          </button>
        </div>
      </div>
    </main>
  </div>
</template>
