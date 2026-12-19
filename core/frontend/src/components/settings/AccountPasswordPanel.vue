<script setup lang="ts">
// 团队成员与岗位（事项 #241）：读数和每一步修改都交后端 /api/ops/team-accounts/*（管理员本人会话、护栏、防并发、回读）。
// 页面只显示、收输入、弹确认；哪个账号能动、能不能换岗由后端回的 lock_reason / posts 定，这里不另判。
import { Avatar, Password, SettingsBody, SettingsHeader, TextInput, Tooltip } from 'frappe-ui'
import { computed, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { DESKTOP_ROLE_LANDINGS } from '@bizhub-desktop-profile/routes'
import { getTeamContext, teamAccountsAction, type TeamContext, type TeamMember } from '../../api'
import { requestCardAction } from '../../composables/useCardActions'
import UiButton from '../ui/UiButton.vue'
import UiCard from '../ui/UiCard.vue'
import UiDetailPanel from '../ui/UiDetailPanel.vue'
import UiTag from '../ui/UiTag.vue'
import { accountDate, accountRoleLabel, shownRoles } from './accountPresentation'
import { settingsSurface } from './settingsSurface'

const props = defineProps<{ readOnly?: boolean }>()
const router = useRouter()
const surface = settingsSurface()
const context = ref<TeamContext>()
const loading = ref(true)
const loadError = ref('')
const editable = computed(() => !props.readOnly && Boolean(context.value?.editable_on_this_surface))
const groups = computed(() => [
  { title: '团队成员', rows: context.value?.members.filter((row) => !row.program_account) ?? [] },
  { title: '系统与服务账号', rows: context.value?.members.filter((row) => row.program_account) ?? [] },
])
// 电视大屏号只在本企业配了大屏落脚页的站点给选。
const hasScreen = Boolean(DESKTOP_ROLE_LANDINGS.screen_viewer)
const postOptions = computed(() => (context.value?.posts ?? []).filter((post) => post.key !== 'screen_viewer' || hasScreen))
const entryPostKeys = ['sales_entry', 'warehouse_entry', 'purchase_entry']
const entryRolesReady = computed(() => context.value?.entry_roles.status === 'already_done')

function errorText(error: any, fallback: string) {
  const detail = error?.response?.data?.detail
  if (detail && typeof detail === 'object') return String(detail.message || fallback)
  if (typeof detail === 'string') return detail
  if (error?.code === 'ECONNABORTED') return '网络超时，结果待核，请刷新列表核对。'
  return fallback
}

function postLabel(posts: string[] | null) {
  if (!posts) return ''
  return posts.map((key) => context.value?.posts.find((post) => post.key === key)?.label || key).join('、')
}

async function load() {
  loading.value = true
  loadError.value = ''
  try {
    context.value = await getTeamContext(surface)
  } catch (error) {
    loadError.value = errorText(error, '团队账号没读到，请再试一次。')
  } finally {
    loading.value = false
  }
}

function replaceMember(member: TeamMember) {
  if (!context.value) return
  const exists = context.value.members.some((row) => row.name === member.name)
  context.value.members = exists
    ? context.value.members.map((row) => row.name === member.name ? member : row)
    : [...context.value.members, member]
}

// —— 岗位多选：录单三岗能兼任；只读查看员、电视号只能单选 ——
function togglePost(target: string[], key: string) {
  const next = entryPostKeys.includes(key)
    ? (target.includes(key) ? target.filter((item) => item !== key) : [...target.filter((item) => entryPostKeys.includes(item)), key])
    : (target.includes(key) ? [] : [key])
  target.splice(0, target.length, ...next)
}

function postDisabled(key: string) {
  const option = context.value?.posts.find((post) => post.key === key)
  return !option?.available
}

// —— 开通录单角色（开箱同一步） ——
const rolesBusy = ref(false)
const rolesMessage = ref('')
async function openEntryRoles(costOnly = false) {
  if (rolesBusy.value || !editable.value) return
  rolesBusy.value = true
  rolesMessage.value = ''
  try {
    const scope = { cost_only: costOnly }
    const preview = await teamAccountsAction<Record<string, any>>(surface, 'entry-roles/preview', scope)
    if (costOnly && preview.cost_only !== true) throw new Error('请刷新后再核对权限。')
    if (preview.status === 'already_done') {
      rolesMessage.value = '权限已生效。'
      await load()
      return
    }
    if (preview.status === 'blocked') {
      rolesMessage.value = (preview.blockers || []).join('；') || '暂时开通不了，请在账本后台核对权限。'
      return
    }
    const changes = (preview.operations || []).length
    await requestCardAction({
      title: costOnly ? '收紧成本与毛利权限' : '开通录单角色',
      description: costOnly
        ? `调整 ${preview.cost_setters.length} 个成本与毛利字段和 ${changes} 项字段权限。保留原有单据范围，不开通录单岗位。`
        : `为销售录单员、仓管收发货员、采购录单员三种岗位建好角色，调整 ${changes} 项权限和 ${preview.cost_setters?.length || 0} 个成本与毛利字段。录单员只能存草稿，不能入账、删除。主管沿用原有单据范围。`,
      fields: [],
      confirmLabel: costOnly ? '确认收紧' : '确认开通',
      run: async () => {
        const result = await teamAccountsAction<Record<string, any>>(surface, 'entry-roles/apply', { ...scope, expected_preview_hash: preview.preview_hash })
        rolesMessage.value = result.status === 'needs_review'
          ? `有几处要核对：${(result.problems || []).join('；')}`
          : costOnly ? '成本与毛利权限已收紧。' : '录单角色已开通。'
      },
    })
    await load()
  } catch (error) {
    rolesMessage.value = errorText(error, '开通没能完成，请再试一次。')
  } finally {
    rolesBusy.value = false
  }
}

// —— 管理已有成员 ——
const editing = ref<TeamMember>()
const change = reactive({ username: '', posts: [] as string[], next: '', again: '', busy: false, error: '', done: '' })
const nextUsername = computed(() => change.username.trim().toLowerCase())
const postsChanged = computed(() => {
  const current = [...(editing.value?.posts || [])].sort().join(',')
  return change.posts.length > 0 && [...change.posts].sort().join(',') !== current
})

function openMember(row: TeamMember) {
  if (row.lock_reason || !editable.value) return
  editing.value = row
  Object.assign(change, { username: row.username, posts: [...(row.posts || [])], next: '', again: '', error: '', done: '' })
}

function closeMember() {
  if (change.busy) return
  editing.value = undefined
  change.next = change.again = ''
}

async function runChange(title: string, description: string, confirmLabel: string,
  action: () => Promise<{ member: TeamMember }>, done: (member: TeamMember) => string) {
  if (change.busy) return
  change.error = ''
  change.done = ''
  await requestCardAction({
    title, description, fields: [], confirmLabel,
    run: async () => {
      change.busy = true
      try {
        const { member } = await action()
        replaceMember(member)
        editing.value = member
        Object.assign(change, { username: member.username, posts: [...(member.posts || [])] })
        change.done = done(member)
      } catch (error: any) {
        change.error = errorText(error, '修改没能确认，请刷新后核对。')
        if (error?.response?.status === 409) void load()
      } finally {
        change.busy = false
      }
    },
  })
}

function saveUsername() {
  const row = editing.value
  if (!row || !nextUsername.value || nextUsername.value === row.username) return
  void runChange('改登录用户名', `将「${row.full_name}」的登录用户名从「${row.username || '未设置'}」改为「${nextUsername.value}」，之后要用新用户名登录。`,
    '保存用户名', () => teamAccountsAction(surface, 'update', { name: row.name, modified: row.modified, username: nextUsername.value }),
    (member) => `登录用户名已改为「${member.username}」。`)
}

function savePosts() {
  const row = editing.value
  if (!row || !postsChanged.value) return
  void runChange('调换岗位', `将「${row.full_name}」的岗位从「${postLabel(row.posts)}」换成「${postLabel(change.posts)}」，下次操作起按新岗位生效。`,
    '确认调换', () => teamAccountsAction(surface, 'update', { name: row.name, modified: row.modified, posts: change.posts }),
    (member) => `岗位已换成「${postLabel(member.posts)}」。`)
}

function toggleEnabled() {
  const row = editing.value
  if (!row) return
  const enable = !row.enabled
  void runChange(enable ? '重新启用账号' : '停用账号',
    enable ? `「${row.full_name}」重新启用后可以照常登录。` : `「${row.full_name}」停用后不能再登录，正在用的页面下一次操作就会被拒。账号和记录都保留，随时可以重新启用。`,
    enable ? '确认启用' : '确认停用',
    () => teamAccountsAction(surface, 'toggle-enabled', { name: row.name, modified: row.modified, enabled: enable }),
    (member) => member.enabled ? '账号已重新启用。' : '账号已停用。')
}

function resetPassword() {
  const row = editing.value
  if (!row) return
  if (!change.next) {
    change.error = '请填写新密码。'
    return
  }
  if (change.next !== change.again) {
    change.error = '两次输入的新密码不一样。'
    return
  }
  const password = change.next
  void runChange('重置密码', `「${row.full_name}」会在所有设备上退出，之后用新密码登录。请提醒员工登录后在「个人账号与安全」改成自己的密码。`,
    '确认重置', async () => {
      const result = await teamAccountsAction<{ member: TeamMember }>(surface, 'reset-password', { name: row.name, modified: row.modified, new_password: password })
      change.next = change.again = ''
      return result
    }, () => '密码已重置。')
}

// —— 新建成员 ——
const creating = ref(false)
const draft = reactive({ fullName: '', username: '', email: '', posts: [] as string[], password: '', busy: false, error: '' })
const created = ref<{ name: string; login: string; password: string; url: string } | null>(null)
const copied = ref(false)

function openCreate() {
  if (!editable.value || !context.value?.can_create) return
  Object.assign(draft, { fullName: '', username: '', email: '', posts: [], password: '', busy: false, error: '' })
  created.value = null
  copied.value = false
  creating.value = true
}

function closeCreate() {
  if (draft.busy) return
  creating.value = false
  created.value = null
  draft.password = ''
}

function generatePassword() {
  const alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789'
  const bytes = crypto.getRandomValues(new Uint8Array(12))
  draft.password = Array.from(bytes, (value) => alphabet[value % alphabet.length]).join('')
}

async function submitCreate() {
  if (draft.busy) return
  draft.error = ''
  const username = draft.username.trim().toLowerCase()
  if (!draft.fullName.trim() || !username || !draft.posts.length || !draft.password) {
    draft.error = '请填写员工姓名、登录用户名、岗位和初始密码。'
    return
  }
  if (!/^[a-z0-9][a-z0-9._-]{1,30}$/.test(username)) {
    draft.error = '登录用户名只能用小写字母、数字和 . _ -，2 到 31 位。'
    return
  }
  const password = draft.password
  await requestCardAction({
    title: '新建团队成员',
    description: `为「${draft.fullName.trim()}」新建「${postLabel(draft.posts)}」账号，登录用户名「${username}」。`,
    fields: [],
    confirmLabel: '确认新建',
    run: async () => {
      draft.busy = true
      try {
        const result = await teamAccountsAction<{ member: TeamMember; login_name: string }>(surface, 'create', {
          full_name: draft.fullName.trim(), username, email: draft.email.trim(), posts: draft.posts, password,
        })
        replaceMember(result.member)
        created.value = {
          name: result.member.full_name, login: result.login_name, password,
          url: new URL(router.resolve('/login').href, window.location.origin).href,
        }
        draft.password = ''
      } catch (error) {
        draft.error = errorText(error, '新建没能完成，请刷新列表核对。')
        void load()
      } finally {
        draft.busy = false
      }
    },
  })
}

async function copyCreated() {
  const info = created.value
  if (!info) return
  try {
    await navigator.clipboard.writeText(`登录网址：${info.url}\n登录用户名：${info.login}\n初始密码：${info.password}\n登录后请在“个人账号与安全”里改成自己的密码。`)
    copied.value = true
  } catch {
    draft.error = '没能复制，请直接选中文字复制。'
  }
}

onMounted(() => void load())
</script>

<template>
  <SettingsHeader class="settings-heading" title="团队成员与岗位">
    <template v-if="editable && context?.can_create" #actions>
      <UiButton variant="primary" @click="openCreate">新建成员</UiButton>
    </template>
  </SettingsHeader>
  <SettingsBody class="settings-body">
    <div class="team-accounts">
      <p v-if="loading && !context" class="account-note" role="status">正在读取团队账号…</p>
      <div v-else-if="loadError && !context" class="account-actions">
        <p class="account-error" role="alert">{{ loadError }}</p>
        <UiButton @click="load">再读一次</UiButton>
      </div>
      <template v-else-if="context">
        <UiCard aria-label="员工手动录入">
          <div class="entry-status">
            <p>员工手动录入：<strong>{{ context.manual_entry_enabled ? '已开启' : '未开启' }}</strong>
              <span class="account-note">（{{ context.manual_entry_source }}）</span></p>
            <template v-if="context.manual_entry_enabled && !entryRolesReady">
              <p class="account-note">录单岗位权限还没开通，开通后才能新建录单员。</p>
              <UiButton v-if="editable" :disabled="rolesBusy" @click="openEntryRoles()">开通录单角色</UiButton>
            </template>
            <UiButton v-if="editable && context.entry_roles.cost_pending" :disabled="rolesBusy" @click="openEntryRoles(true)">只收紧成本与毛利权限</UiButton>
            <p v-if="rolesBusy" class="account-note" role="status">正在核对…</p>
            <p v-if="rolesMessage" class="account-note" role="status">{{ rolesMessage }}</p>
            <p v-if="readOnly" class="account-note">手机上只能查看，请到电脑上办理。</p>
          </div>
        </UiCard>
        <section v-for="group in groups" :key="group.title" :aria-label="group.title">
          <h3>{{ group.title }}</h3>
          <p v-if="!group.rows.length" class="account-note">暂无{{ group.title }}</p>
          <ul v-else class="account-list">
            <li v-for="row in group.rows" :key="row.name" class="member-row">
              <Avatar :label="row.full_name" size="lg" shape="square" />
              <div class="member-info">
                <div class="member-name">{{ row.full_name }}<UiTag v-if="row.is_me">当前账号</UiTag></div>
                <p class="account-note">{{ row.email || row.name }}<template v-if="row.username"> · {{ row.username }}</template></p>
                <div class="account-tags">
                  <UiTag v-if="row.posts" meaning="info">{{ postLabel(row.posts) }}</UiTag>
                  <template v-else>
                    <UiTag v-for="role in shownRoles(row.roles).slice(0, 2)" :key="role" :meaning="role === 'System Manager' ? 'plan' : 'info'">{{ accountRoleLabel(role) }}</UiTag>
                    <Tooltip v-if="shownRoles(row.roles).length > 2" :text="shownRoles(row.roles).slice(2).map(accountRoleLabel).join('、')">
                      <UiTag tabindex="0" :aria-label="shownRoles(row.roles).slice(2).map(accountRoleLabel).join('、')">+{{ shownRoles(row.roles).length - 2 }}</UiTag>
                    </Tooltip>
                    <span v-if="!shownRoles(row.roles).length" class="account-note">未分配角色</span>
                  </template>
                </div>
                <div class="account-tags">
                  <UiTag :meaning="row.enabled ? 'done' : 'info'" quiet>{{ row.enabled ? '已启用' : '已停用' }}</UiTag>
                  <span class="account-note">最近登录 {{ accountDate(row.last_login) }}</span>
                </div>
              </div>
              <span v-if="row.lock_reason" class="account-note member-action">{{ row.lock_reason }}</span>
              <UiButton v-else-if="editable" class="member-action" @click="openMember(row)">管理</UiButton>
            </li>
          </ul>
        </section>
        <p class="account-note">新增系统管理员、特殊权限请到底层账本管理后台办理。</p>
      </template>
    </div>
  </SettingsBody>

  <UiDetailPanel :open="Boolean(editing)" :title="editing?.full_name || ''" :subtitle="editing?.email || editing?.name" @close="closeMember">
    <template v-if="editing">
      <section class="account-form" aria-label="账号状态">
        <h3>账号状态</h3>
        <div class="account-actions">
          <UiTag :meaning="editing.enabled ? 'done' : 'info'" quiet>{{ editing.enabled ? '已启用' : '已停用' }}</UiTag>
          <UiButton :disabled="change.busy" @click="toggleEnabled">{{ editing.enabled ? '停用账号' : '重新启用' }}</UiButton>
        </div>
      </section>
      <form class="account-form section-form" @submit.prevent="saveUsername">
        <TextInput v-model="change.username" label="登录用户名" size="md" :disabled="change.busy" />
        <div class="account-actions">
          <UiButton type="submit" :disabled="change.busy || !nextUsername || nextUsername === editing.username">保存用户名</UiButton>
        </div>
      </form>
      <section class="account-form section-form" aria-label="岗位">
        <h3>岗位</h3>
        <template v-if="context?.can_change_post && editing.posts">
          <div class="post-options">
            <label v-for="post in postOptions" :key="post.key" class="post-option">
              <input type="checkbox" :checked="change.posts.includes(post.key)" :disabled="change.busy || postDisabled(post.key)"
                @change="togglePost(change.posts, post.key)" />
              {{ post.label }}
            </label>
          </div>
          <div class="account-actions">
            <UiButton :disabled="change.busy || !postsChanged" @click="savePosts">保存岗位</UiButton>
          </div>
        </template>
        <p v-else class="account-note">{{ editing.posts ? postLabel(editing.posts) : '自定义权限（在账本后台维护）' }}</p>
      </section>
      <form class="account-form section-form" aria-label="重置密码" @submit.prevent="resetPassword">
        <h3>重置密码</h3>
        <Password v-model="change.next" label="新密码" autocomplete="new-password" size="md" :disabled="change.busy" />
        <Password v-model="change.again" label="确认新密码" autocomplete="new-password" size="md" :disabled="change.busy" />
        <div class="account-actions">
          <UiButton type="submit" :disabled="change.busy">重置密码</UiButton>
        </div>
      </form>
      <p v-if="change.error" class="account-error" role="alert">{{ change.error }}</p>
      <p v-if="change.done" class="account-done" role="status">{{ change.done }}</p>
    </template>
  </UiDetailPanel>

  <UiDetailPanel :open="creating" title="新建团队成员" @close="closeCreate">
    <section v-if="created" class="account-form" aria-label="登录信息">
      <h3>「{{ created.name }}」的账号已建好</h3>
      <dl class="created-info">
        <dt>登录网址</dt><dd>{{ created.url }}</dd>
        <dt>登录用户名</dt><dd>{{ created.login }}</dd>
        <dt>初始密码</dt><dd>{{ created.password }}</dd>
      </dl>
      <p class="account-note">关掉这里后不再显示初始密码。请员工登录后在「个人账号与安全」改成自己的密码。</p>
      <div class="account-actions">
        <UiButton variant="primary" @click="copyCreated">{{ copied ? '已复制' : '复制登录信息' }}</UiButton>
        <UiButton @click="closeCreate">完成</UiButton>
      </div>
    </section>
    <form v-else class="account-form" @submit.prevent="submitCreate">
      <TextInput v-model="draft.fullName" label="员工姓名" size="md" :disabled="draft.busy" />
      <TextInput v-model="draft.username" label="登录用户名（小写字母、数字）" size="md" autocomplete="off" :disabled="draft.busy" />
      <TextInput v-model="draft.email" label="邮箱（选填）" type="email" size="md" autocomplete="off" :disabled="draft.busy" />
      <fieldset class="post-fieldset" :disabled="draft.busy">
        <legend>岗位</legend>
        <div class="post-options">
          <label v-for="post in postOptions" :key="post.key" class="post-option">
            <input type="checkbox" :checked="draft.posts.includes(post.key)" :disabled="postDisabled(post.key)"
              @change="togglePost(draft.posts, post.key)" />
            {{ post.label }}
          </label>
        </div>
        <p v-if="context?.manual_entry_enabled && !entryRolesReady" class="account-note">录单岗位要先开通录单角色。</p>
      </fieldset>
      <div class="password-row">
        <Password v-model="draft.password" label="初始密码" autocomplete="new-password" size="md" :disabled="draft.busy" />
        <UiButton :disabled="draft.busy" @click="generatePassword">随机生成</UiButton>
      </div>
      <p class="account-note">要给最高权限的系统管理员，请到底层账本管理后台办理。</p>
      <div class="account-actions">
        <UiButton type="submit" variant="primary" :disabled="draft.busy">{{ draft.busy ? '正在新建…' : '新建' }}</UiButton>
      </div>
    </form>
    <p v-if="draft.error" class="account-error" role="alert">{{ draft.error }}</p>
  </UiDetailPanel>
</template>

<style scoped>
.team-accounts { display: grid; gap: var(--ds-space-6); }
h3 { margin: 0; font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); }
.entry-status { display: grid; gap: var(--ds-space-2); justify-items: start; }
.entry-status p { margin: 0; }
.account-list { margin: var(--ds-space-2) 0 0; padding: 0; list-style: none; }
.member-row { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; align-items: start; gap: var(--ds-space-3); padding-block: var(--ds-space-4); border-bottom: 1px solid var(--ds-line); }
.member-info { display: grid; gap: var(--ds-space-1); min-width: 0; overflow-wrap: anywhere; }
.member-name { display: flex; align-items: center; flex-wrap: wrap; gap: var(--ds-space-2); font-weight: var(--ds-weight-medium); }
.member-action { align-self: center; }
.account-tags, .account-actions { display: flex; align-items: center; flex-wrap: wrap; gap: var(--ds-space-2); }
.account-note, .account-error, .account-done { margin: 0; font-size: var(--ds-fs-caption); }
.account-note { color: var(--ds-muted); }
.account-error { color: var(--ds-danger); }
.account-done { color: var(--ds-success); }
.account-form { display: grid; gap: var(--ds-space-3); }
.section-form { padding-block-start: var(--ds-space-4); border-top: 1px solid var(--ds-line); }
.post-fieldset { display: grid; gap: var(--ds-space-2); margin: 0; padding: 0; border: 0; }
.post-fieldset legend { margin-bottom: var(--ds-space-1); color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.post-options { display: flex; flex-wrap: wrap; gap: var(--ds-space-2) var(--ds-space-4); }
.post-option { display: inline-flex; align-items: center; gap: var(--ds-space-2); font-size: var(--ds-fs-caption); }
.password-row { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: end; gap: var(--ds-space-2); }
.created-info { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: var(--ds-space-2) var(--ds-space-4); margin: 0; font-size: var(--ds-fs-caption); }
.created-info dt { color: var(--ds-muted); }
.created-info dd { margin: 0; overflow-wrap: anywhere; user-select: all; }
@media (max-width: 480px) {
  .member-row { grid-template-columns: auto minmax(0, 1fr); }
  .member-action { grid-column: 2; justify-self: start; }
}
</style>
