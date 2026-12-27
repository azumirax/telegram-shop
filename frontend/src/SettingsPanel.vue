<script setup lang="ts">
import { serviceLink } from './services'
import { ref } from 'vue'
import { History } from '@lucide/vue'
import Services from './Services.vue'
import ShopSettings from './ShopSettings.vue'
import ProviderSettings from './ProviderSettings.vue'
import RuleForm from './RuleForm.vue'
import CardSettings from './CardSettings.vue'
import TonSettings from './TonSettings.vue'
import RuleHistory from './RuleHistory.vue'
import { botLink, type Change, type Session } from './model'

const props = defineProps<{ state: Session; saved: boolean }>()
const pending = defineModel<boolean>('pending', { required: true })
const emit = defineEmits<{ save: [Change]; unauthorized: []; history: [] }>()
const tabs = { name: 'نام فروشگاه', channels: 'عضویت', auth: 'احراز و سقف‌ها', kyc: 'احراز کامل', methods: 'روش‌های شارژ', card: 'کارت‌به‌کارت', sms: 'سرویس پیامک', gateway: 'سرویس پرداخت', ton: 'خرید و واریز TON', services: 'خدمات تلگرام', history: 'سابقه' }
const tab = ref<keyof typeof tabs>(props.state.services_trial && props.state.role === 'owner' && serviceLink(location.hash)?.section === 'settings' ? 'services' : 'name')
</script>

<template>
  <header class="lead">
    <div>
      <h1>{{ tab === 'kyc' ? 'تنظیمات احراز کامل' : tab === 'sms' || tab === 'gateway' || tab === 'card' ? tabs[tab] : 'تنظیمات فروشگاه' }}</h1>
      <p v-if="tab === 'ton'">قیمت و شرایط خرید و واریز آزمایشی رو اینجا تنظیم کنین.</p>
      <p v-else-if="tab === 'services'">وضعیت، قیمت و مسیر آزمایشی هر خدمت رو اینجا تنظیم کنین.</p>
      <p v-else-if="tab === 'name'">نام جدید از پیام بعدی ربات نمایش داده می‌شود. پیام‌های قبلی تغییری نمی‌کنند.</p>
      <p v-else-if="tab === 'card'">تغییر مقصد فقط روی درخواست‌های تازه اثر دارد.</p>
      <p v-else-if="tab === 'history'">تغییرات عضویت، احراز و شارژ به وقت تهران</p>
      <p v-else-if="tab === 'kyc'">تغییرات برای پرونده‌های تازه اعمال می‌شوند.</p>
      <p v-else-if="tab === 'sms' || tab === 'gateway'">مدیریت ← تنظیمات ← {{ tabs[tab] }}</p>
      <p v-else>تغییرات از درخواست بعدی اعمال می‌شوند.</p>
    </div>
    <button v-if="tab === 'name' && state.permissions.includes('history.view')" class="btn white"
      :disabled="pending" @click="emit('history')"><History />تاریخچه تغییرات</button>
  </header>
  <div class="subnav">
    <template v-for="(label, key) in state.role === 'owner' ? tabs : { name: tabs.name, ton: tabs.ton }" :key="key">
      <button v-if="key !== 'services' || state.services_trial" :aria-current="tab === key ? 'page' : undefined"
      :disabled="pending" @click="tab = key">{{ label }}</button>
    </template>
  </div>
  <ShopSettings v-if="tab === 'name'" :state="state" :saved="saved" :pending="pending" @save="emit('save', $event)" />
  <Services v-else-if="tab === 'services' && state.role === 'owner' && state.services_trial" :csrf="state.csrf"
    v-model:pending="pending" @unauthorized="emit('unauthorized')" />
  <TonSettings v-else-if="tab === 'ton'" :state="state" v-model:pending="pending" @unauthorized="emit('unauthorized')" />
  <CardSettings v-else-if="tab === 'card'" :csrf="state.csrf" v-model:pending="pending" @unauthorized="emit('unauthorized')" />
  <RuleHistory v-else-if="tab === 'history'" @unauthorized="emit('unauthorized')" />
  <ProviderSettings v-else-if="tab === 'sms' || tab === 'gateway'" :key="tab" :name="tab"
    :csrf="state.csrf" v-model:pending="pending" @unauthorized="emit('unauthorized')" />
  <RuleForm v-else-if="tab !== 'services'" :key="tab" :tab="tab" :csrf="state.csrf" :bot-url="botLink(state.bot_url)" v-model:pending="pending" @unauthorized="emit('unauthorized')" />
</template>
