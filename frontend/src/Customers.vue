<script setup lang="ts">
import { ref } from 'vue'
import Finance from './Finance.vue'
import IdentityQueue from './IdentityQueue.vue'
import type { Session } from './model'

const props = defineProps<{ state: Session }>()
const pending = defineModel<boolean>('pending', { required: true })
const emit = defineEmits<{ unauthorized: [] }>()
const queue = ref(props.state.role !== 'owner')
const query = ref('')
function showQueue(uid?: number) {
  query.value = uid ? String(uid) : ''
  queue.value = true
  window.scrollTo(0, 0)
}
</script>

<template>
  <Finance v-if="state.role === 'owner' && !queue" section="customers" :owner="true" :credit="true" :csrf="state.csrf"
    v-model:pending="pending" @unauthorized="emit('unauthorized')" @identity="showQueue">
    <div class="subnav">
      <button aria-current="page">کاربران</button>
      <button @click="showQueue()">احراز کامل</button>
    </div>
  </Finance>
  <IdentityQueue v-else-if="state.role === 'owner' || state.permissions.includes('identity.review')"
    :csrf="state.csrf" :initial="query" v-model:pending="pending" @unauthorized="emit('unauthorized')">
    <div v-if="state.role === 'owner'" class="subnav">
      <button @click="queue = false">کاربران</button>
      <button aria-current="page">احراز کامل</button>
    </div>
  </IdentityQueue>
</template>
