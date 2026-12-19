<script setup lang="ts">
import { Avatar, SettingsBody, SettingsHeader } from 'frappe-ui'
import { computed, onMounted, ref } from 'vue'
import { ADMIN_ROLE, readOwnAccount, type OwnAccount } from '../../erpnext/accounts'
import UiCard from '../ui/UiCard.vue'
import UiButton from '../ui/UiButton.vue'
import UiTag from '../ui/UiTag.vue'
import OwnPasswordForm from './OwnPasswordForm.vue'
import { accountDate, accountErrorText, accountRoleLabel, shownRoles } from './accountPresentation'

const account = ref<OwnAccount>()
const roles = computed(() => shownRoles(account.value?.roles ?? []).filter((role) => role !== ADMIN_ROLE))
const loading = ref(true)
const loadError = ref('')

async function load() {
  loading.value = true
  loadError.value = ''
  try {
    account.value = await readOwnAccount()
  } catch (error) {
    loadError.value = accountErrorText(error, '个人账号没读到，请再试一次。')
  } finally {
    loading.value = false
  }
}

onMounted(() => void load())
</script>

<template>
  <SettingsHeader class="settings-heading" title="个人账号与安全" />
  <SettingsBody class="settings-body">
    <div class="personal-account">
      <p v-if="loading" class="account-note" role="status">正在读取个人账号…</p>
      <div v-else-if="loadError" class="account-actions">
        <p class="account-error" role="alert">{{ loadError }}</p>
        <UiButton @click="load">再读一次</UiButton>
      </div>
      <template v-else-if="account">
        <UiCard aria-label="账号资料">
          <div class="account-profile">
            <div class="account-name">
              <Avatar :label="account.fullName" size="lg" shape="square" />
              <h3>{{ account.fullName }}</h3>
              <UiTag v-if="account.roles.includes(ADMIN_ROLE)" meaning="plan">系统管理员</UiTag>
            </div>
            <dl>
              <dt>邮箱</dt><dd>{{ account.email || '未记录' }}</dd>
              <dt>用户名</dt><dd>{{ account.username || '未设置' }}</dd>
              <dt v-if="roles.length || !account.roles.length">角色</dt>
              <dd v-if="roles.length || !account.roles.length" class="account-roles">
                <UiTag v-for="role in roles" :key="role">{{ accountRoleLabel(role) }}</UiTag>
                <span v-if="!account.roles.length">未分配</span>
              </dd>
              <dt>最近登录</dt><dd>{{ accountDate(account.lastLogin) }}</dd>
            </dl>
            <p class="account-note">登录状态自动保持（最长 90 天免重复输入密码）。</p>
          </div>
        </UiCard>

        <section class="account-security" aria-labelledby="personal-password-heading">
          <h3 id="personal-password-heading">修改我的密码</h3>
          <OwnPasswordForm @changed="load" />
        </section>
      </template>
      <section class="session-actions">
        <slot />
      </section>
    </div>
  </SettingsBody>
</template>

<style scoped>
.personal-account { display: grid; gap: var(--ds-space-6); }
.account-profile, .account-security { display: grid; gap: var(--ds-space-3); }
.account-security { padding-block-start: var(--ds-space-4); border-top: 1px solid var(--ds-line); }
.account-name, .account-roles, .account-actions { display: flex; align-items: center; flex-wrap: wrap; gap: var(--ds-space-2); }
h3 { margin: 0; font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); overflow-wrap: anywhere; }
dl { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: var(--ds-space-2) var(--ds-space-4); margin: 0; font-size: var(--ds-fs-caption); }
dt { color: var(--ds-muted); }
dd { margin: 0; overflow-wrap: anywhere; }
.account-note, .account-error { margin: 0; font-size: var(--ds-fs-caption); }
.account-note { color: var(--ds-muted); }
.account-error { color: var(--ds-danger); }
</style>
