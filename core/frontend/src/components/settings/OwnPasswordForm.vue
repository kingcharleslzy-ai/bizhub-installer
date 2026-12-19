<script setup lang="ts">
// 修改我的密码：电脑设置页和手机“账号与设置”共用。能不能改只认后端核过的 selfPasswordChangeAllowed（见 erpnext/accounts.ts）。
import { Password } from 'frappe-ui'
import { reactive } from 'vue'
import { changeOwnPassword } from '../../erpnext/accounts'
import { clearSession, selfPasswordChangeAllowed } from '../../stores/auth'
import { loginUrlForCurrentPage } from '../../loginRedirect'
import UiButton from '../ui/UiButton.vue'
import { accountErrorText } from './accountPresentation'

const emit = defineEmits<{ changed: [] }>()
const password = reactive({ old: '', next: '', again: '', busy: false, error: '', done: '', relogin: false })

async function save() {
  if (password.busy || !selfPasswordChangeAllowed.value) return
  password.error = ''
  password.done = ''
  if (!password.old || !password.next) {
    password.error = '请填写当前密码和新密码。'
    return
  }
  if (password.next !== password.again) {
    password.error = '两次输入的新密码不一样。'
    return
  }
  password.busy = true
  try {
    const result = await changeOwnPassword(password.old, password.next)
    password.old = password.next = password.again = ''
    if (result === 'relogin') {
      password.relogin = true
      password.done = '密码已更新，请用新密码重新登录。'
    } else {
      password.done = '密码已更新。'
      emit('changed')
    }
  } catch (error) {
    password.error = accountErrorText(error, '密码修改失败，请再试一次。')
  } finally {
    password.busy = false
  }
}

function relogin() {
  clearSession()
  window.location.href = loginUrlForCurrentPage()
}
</script>

<template>
  <p v-if="!selfPasswordChangeAllowed" class="own-password__note">这个账号的密码请联系管理员修改。</p>
  <form v-else class="own-password" @submit.prevent="save">
    <Password v-model="password.old" label="当前密码" autocomplete="current-password" size="md" :disabled="password.busy || password.relogin" />
    <Password v-model="password.next" label="新密码" autocomplete="new-password" size="md" :disabled="password.busy || password.relogin" />
    <Password v-model="password.again" label="确认新密码" autocomplete="new-password" size="md" :disabled="password.busy || password.relogin" />
    <p v-if="password.error" class="own-password__error" role="alert">{{ password.error }}</p>
    <p v-if="password.done" class="own-password__done" role="status">{{ password.done }}</p>
    <div class="own-password__actions">
      <UiButton v-if="password.relogin" variant="primary" @click="relogin">去登录</UiButton>
      <UiButton v-else type="submit" variant="primary" :disabled="password.busy">{{ password.busy ? '正在保存…' : '保存密码' }}</UiButton>
    </div>
  </form>
</template>

<style scoped>
.own-password { display: grid; gap: var(--ds-space-3); width: min(100%, 24rem); }
.own-password__actions { display: flex; align-items: center; gap: var(--ds-space-2); }
.own-password__note, .own-password__error, .own-password__done { margin: 0; font-size: var(--ds-fs-caption); }
.own-password__note { color: var(--ds-muted); }
.own-password__error { color: var(--ds-danger); }
.own-password__done { color: var(--ds-success); }
</style>
