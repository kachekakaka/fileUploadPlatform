<script setup lang="ts">
import type { Login } from '../../api/types'
import LoginPanel from '../LoginPanel.vue'

defineProps<{
  accountId: string | null
  available: boolean
  open: boolean
  initialSessions?: Login[]
  initialError?: string
  allowLoopbackOauth?: boolean
}>()
defineEmits<{ changed: [] }>()
</script>
<template>
  <LoginPanel
    platform="gdrive"
    :account-id="accountId"
    :available="available"
    :open="open"
    :initial-sessions="initialSessions"
    :initial-error="initialError"
    :allow-loopback-oauth="allowLoopbackOauth"
    @changed="$emit('changed')"
  />
</template>
