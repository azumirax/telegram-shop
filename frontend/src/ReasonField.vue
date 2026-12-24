<script setup lang="ts">
import { lengthOf, validReason } from './model'

const reason = defineModel<string>({ required: true })
const invalid = () => !!reason.value && !validReason(reason.value)
</script>

<template>
  <div class="mt-4">
    <div class="split mb-2">
      <label for="reason">دلیل تغییر</label>
      <span class="hint">در تاریخچه ثبت می‌شود</span>
    </div>
    <input id="reason" v-model="reason" class="field" required :aria-invalid="invalid()"
      placeholder="دلیل این تغییر را بنویسید" :aria-describedby="invalid() ? 'reason-error' : undefined">
    <p v-if="invalid()" id="reason-error" class="invalid mt-1" role="alert">
      {{ lengthOf(reason) > 160 ? 'دلیل تغییر نباید بیشتر از ۱۶۰ نویسه باشد.' : 'دلیل تغییر را بنویسید.' }}
    </p>
  </div>
</template>
