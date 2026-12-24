<script setup lang="ts">
import { CalendarDays, ChevronLeft, History, House, LogOut, PanelsTopLeft,
  RefreshCw, Settings, ShieldAlert, ShieldCheck } from '@lucide/vue'
import Login from './Login.vue'
import Appearance from './Appearance.vue'
import ShopSettings from './ShopSettings.vue'
import Access from './Access.vue'
import Activity from './Activity.vue'
import { roleNames, shopTitle, today, type Section } from './model'
import { usePanel } from './usePanel'

const { state, allowed, section, pending, checking, unavailable, notice, saved, expired,
  refresh, enter, save, logout } = usePanel()
const menu = {
  appearance: { label: 'ظاهر و منوها', short: 'ظاهر', icon: PanelsTopLeft },
  settings: { label: 'تنظیمات فروشگاه', short: 'تنظیمات', icon: Settings },
  access: { label: 'دسترسی‌ها', short: 'دسترسی‌ها', icon: ShieldCheck },
  history: { label: 'تاریخچه فعالیت‌ها', short: 'تاریخچه', icon: History },
}

async function navigate(target: Section) {
  if (pending.value) return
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
        <template v-for="item in allowed" :key="item">
          <div v-if="item === allowed[0] || item === 'access'" class="nav-label">
            {{ item === 'access' || item === 'history' ? 'مدیریت' : 'فروشگاه' }}
          </div>
          <button :aria-current="section === item ? 'page' : undefined" :disabled="pending"
            @click="navigate(item)">
            <component :is="menu[item].icon" />
            <span>{{ menu[item].label }}</span><small>{{ menu[item].short }}</small>
          </button>
        </template>
      </nav>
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
      <div v-if="section && allowed.includes(section)" :key="state.csrf + section + state.revision" class="work">
        <p v-if="notice" class="warning mb-4" role="alert">{{ notice }}</p>
        <Appearance v-if="section === 'appearance' && state.appearance" :data="state.appearance"
          :shop-name="state.shop_name" :bot-url="state.bot_url" />
        <Activity v-else-if="section === 'history'" @unauthorized="refresh(section)" />
        <template v-else>
          <header class="lead">
            <div>
              <h1>{{ menu[section].label }}</h1>
              <p>{{ section === 'access' ? 'فقط مالک می‌تواند مجوزهای مدیر را تغییر دهد.'
                : 'نام جدید از پیام بعدی ربات نمایش داده می‌شود. پیام‌های قبلی تغییری نمی‌کنند.' }}</p>
            </div>
            <button v-if="allowed.includes('history')" class="btn white" :disabled="pending"
              @click="navigate('history')"><History />تاریخچه تغییرات</button>
          </header>
          <ShopSettings v-if="section === 'settings'" :state="state" :saved="saved" :pending="pending"
            @save="save" />
          <Access v-else-if="section === 'access'" :state="state" :saved="saved" :pending="pending"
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
