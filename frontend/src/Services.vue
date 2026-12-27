<script setup lang="ts">
import { ref } from 'vue'
import ServiceSettings from './ServiceSettings.vue'
import ServiceOrders from './ServiceOrders.vue'
import { serviceLink, services, type Service } from './services'

defineProps<{ csrf: string; finance?: boolean }>()
const pending = defineModel<boolean>('pending', { required: true })
const emit = defineEmits<{ unauthorized: [] }>()
const link = serviceLink(location.hash)
const service = ref<Service>(link?.service ?? 'stars')
if (link) history.replaceState(history.state, '', location.pathname + location.search)
</script>
<template>
  <div class="split flex-wrap mb-4">
    <label class="flex items-center gap-3">خدمت
      <select class="field" v-model="service" :disabled="pending">
        <option v-for="([name], key) in services" :value="key" :key="key">{{ name }}</option>
      </select>
    </label>
    <span class="pill neutral">محیط آزمایشی مالک</span>
  </div>
  <ServiceOrders v-if="finance" :service="service" :key="service" @unauthorized="emit('unauthorized')" />
  <ServiceSettings v-else :service="service" :key="service" :csrf="csrf"
    v-model:pending="pending" @unauthorized="emit('unauthorized')" />
</template>
