<script setup lang="ts">
defineProps<{ kind: 'stars' | 'premium' | 'gift' | 'boost' | 'reaction' | 'plane' }>()
</script>
<template><span class="art" :class="'art-' + kind" aria-hidden="true"></span></template>
<style scoped>
.art { background: url('../assets/services.webp') 0 0 / 300% 200% no-repeat; display: inline-block; width: 1em; height: 1em; flex-shrink: 0 }
.art-premium { background-position: 50% 0 }
.art-gift { background-position: 100% 0 }
.art-boost { background-position: 0 100% }
.art-reaction { background-position: 50% 100% }
.art-plane { background-position: 100% 100% }
</style>
