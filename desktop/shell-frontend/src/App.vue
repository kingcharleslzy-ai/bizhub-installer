<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref } from "vue";

const state = ref({
  appVersion: "",
  mode: "none",
  status: "idle",
  displayName: "",
  profileId: "",
  error: "",
  accountLookupStatus: "idle",
  autoLoginStatus: "resolving",
  activeAccountId: "",
  savedAccounts: [],
  updateStatus: "idle",
  updateVersion: "",
  updateProgress: 0,
  updateError: "",
  updateReleaseNotes: "",
  updateDownloaded: false,
  updateLastCheckedAt: "",
});
const form = reactive({ accountId: "", password: "", remember: true });
const accountEntryExpanded = ref(false);
const accountInput = ref(null);
const windowChrome = ref(null);
let unsubscribe = () => {};
let unsubscribePreferences = () => {};
let unsubscribeWindowChrome = () => {};

function applyWindowChrome(next) {
  if (next && typeof next === "object") windowChrome.value = next;
}

function applyDesktopPreferences(next) {
  if (!next) return;
  document.documentElement.dataset.theme = next.effectiveTheme || "light";
  document.documentElement.dataset.density = next.density || "standard";
  document.documentElement.style.colorScheme = next.effectiveTheme || "light";
}

const connected = computed(() => state.value.status === "connected");
// 系统按钮和标题栏都由主进程的窗口顶栏参数决定：苹果左上让红绿灯，Windows 右上让最小化/最大化/关闭，全屏时都不留。
const dragRegion = computed(() => {
  const chrome = windowChrome.value || {
    titleBarStyle: state.value.platform === "darwin" ? "hiddenInset" : "default",
    titleBarHeight: 44,
    isFullScreen: false,
    trailingInset: 0,
  };
  if (chrome.titleBarStyle === "default" || chrome.isFullScreen) return null;
  return {
    height: `${Number(chrome.titleBarHeight) || 44}px`,
    right: `${Number(chrome.trailingInset) || 0}px`,
  };
});
const autoLoginPending = computed(() => ["resolving", "authenticating"].includes(state.value.autoLoginStatus));
const selectedSavedAccount = computed(() => state.value.savedAccounts.find(
  (account) => account.accountId === form.accountId,
) || null);
const working = computed(() => (
  state.value.status === "loading"
  || state.value.accountLookupStatus === "resolving"
  || autoLoginPending.value
));
const errorCode = computed(() => state.value.error || "");
const errorLabel = computed(() => {
  const known = {
    desktop_account_id_invalid: "账号格式无效，请检查后重试。",
    desktop_account_not_found: "没有找到这个企业账号，请核对后重试或联系管理员。",
    desktop_account_no_workspace: "这个账号已登记，但当前没有可登录的企业工作区。",
    desktop_account_directory_not_configured: "当前客户端没有配置账号目录，暂时无法登录云端。",
    desktop_account_directory_timeout: "账号查询超时，请稍后重试。",
    desktop_account_directory_unreachable: "账号目录暂时不可达，请检查网络后稍后重试。",
    desktop_cloud_login_invalid: "账号或密码不正确。",
    desktop_cloud_login_rate_limited: "登录尝试过多，请稍后再试。",
    desktop_cloud_login_unavailable: "云端登录暂时不可用。",
    desktop_cloud_workspace_access_denied: "云端没有确认这个账号可以进入工作台，请核对账号或联系管理员。",
    desktop_saved_account_session_missing: "该账号需要重新输入密码。",
    desktop_remembered_session_expired: "保持登录已到期，请重新输入密码。",
    desktop_remembered_session_invalid: "保持登录已失效，请重新输入密码。",
    desktop_remembered_erpnext_required: "云端未确认上次的登录，请在这里重新输入密码。",
    profile_expired: "电脑时间与标准时间相差过大，请开启系统自动同步时间后重试。",
    profile_signing_key_inactive: "电脑时间与标准时间相差过大，请开启系统自动同步时间后重试。",
  };
  if (known[errorCode.value]) return known[errorCode.value];
  if (errorCode.value.startsWith("desktop_account_directory_http_")) return "账号目录暂时无法完成查询。";
  return errorCode.value ? "操作未完成，请检查账号、密码或网络后重试。" : "";
});
const statusLabel = computed(() => {
  if (state.value.autoLoginStatus === "authenticating") return "正在自动登录";
  if (state.value.accountLookupStatus === "resolving") return "正在识别账号";
  if (working.value) return "正在登录";
  if (errorLabel.value) return "操作未完成";
  return "登录后自动进入企业云端工作台";
});
const updateWorking = computed(() => ["checking", "downloading", "installing"].includes(state.value.updateStatus));
const updateLabel = computed(() => {
  if (state.value.updateStatus === "checking") return "正在检查更新…";
  if (state.value.updateStatus === "downloading") return `正在下载 ${state.value.updateProgress || 0}%`;
  if (state.value.updateStatus === "downloaded") return `新版本 ${state.value.updateVersion} 已下载`;
  if (state.value.updateStatus === "available") return `发现新版本 ${state.value.updateVersion}`;
  if (state.value.updateStatus === "installing") return "正在重启更新…";
  if (state.value.updateStatus === "error") return "暂时无法检查更新";
  if (state.value.updateStatus === "up-to-date") return "已是最新版本";
  return state.value.appVersion ? `客户端 ${state.value.appVersion}` : "BizHub BOS";
});
const updateAttention = computed(() => (
  ["available", "downloading", "downloaded", "installing"].includes(state.value.updateStatus)
));

function syncActiveAccount() {
  if (!form.accountId && state.value.activeAccountId) {
    form.accountId = state.value.activeAccountId;
    accountEntryExpanded.value = false;
  } else if (!form.accountId && !state.value.savedAccounts.length) {
    accountEntryExpanded.value = true;
  }
}

async function login() {
  state.value = await window.bizhubDesktop.loginAccount({ ...form });
  if (state.value.status === "connected") form.password = "";
}

async function checkUpdate() {
  await window.bizhubDesktop.checkUpdate();
}

async function downloadUpdate() {
  await window.bizhubDesktop.downloadUpdate();
}

async function installUpdate() {
  await window.bizhubDesktop.installUpdate();
}

async function selectSaved(account) {
  form.accountId = account.accountId;
  form.password = "";
  accountEntryExpanded.value = false;
  if (account.canAutoLogin) state.value = await window.bizhubDesktop.resumeAccount(account.accountId);
}

async function expandAccountEntry() {
  accountEntryExpanded.value = true;
  await nextTick();
  accountInput.value?.focus();
  accountInput.value?.select();
}

onMounted(async () => {
  let receivedState = false;
  unsubscribeWindowChrome = window.bizhubDesktop.onWindowChromeChange(applyWindowChrome);
  unsubscribe = window.bizhubDesktop.onStateChange((next) => {
    receivedState = true;
    state.value = next;
    syncActiveAccount();
  });
  const [nextState, preferences] = await Promise.all([
    window.bizhubDesktop.getState(),
    window.bizhubDesktop.getPreferences(),
  ]);
  if (!receivedState) state.value = nextState;
  if (!windowChrome.value) applyWindowChrome(nextState.windowChrome);
  applyDesktopPreferences(preferences || nextState.preferences);
  syncActiveAccount();
  unsubscribePreferences = window.bizhubDesktop.onPreferencesChange(applyDesktopPreferences);
});

onBeforeUnmount(() => {
  unsubscribe();
  unsubscribePreferences();
  unsubscribeWindowChrome();
});
</script>

<template>
  <div class="desktop-shell">
    <main v-if="!connected" class="unified-start">
      <div
        v-if="dragRegion"
        class="window-drag-region"
        :style="dragRegion"
        aria-hidden="true"
      ></div>

      <div class="workspace-backdrop" aria-hidden="true">
        <aside class="preview-sidebar">
          <div class="preview-brand">
            <svg viewBox="10 6 84 90" aria-hidden="true"><path class="logo-ink" d="M18 14H50a15 15 0 0 1 0 30H18Z" fill="none" style="fill:none" stroke-width="8"/><path class="logo-ink" d="M14 54H66a19 19 0 0 1 0 38H14Z" stroke="none"/><rect class="logo-beam" x="76" y="10" width="14" height="14"/></svg>
            <b>BizHub BOS</b>
          </div>
          <div class="preview-nav active"><i></i><span>工作台</span></div>
          <div class="preview-nav"><i></i><span>公司动态</span></div>
          <div class="preview-nav-label">业务</div>
          <div class="preview-nav"><i></i><span>生长</span></div>
          <div class="preview-nav"><i></i><span>加工</span></div>
          <div class="preview-nav"><i></i><span>销售</span></div>
          <div class="preview-nav"><i></i><span>采购</span></div>
          <div class="preview-nav"><i></i><span>库存</span></div>
          <div class="preview-sidebar-foot"><i></i><span>设置</span></div>
        </aside>
        <section class="preview-workspace">
          <header class="preview-toolbar">
            <div><b>工作台</b><span>要你处理的、异常、关注</span></div>
            <div class="preview-search"></div>
          </header>
          <div class="preview-summary">
            <div><span>本月采购</span><b>—</b><small>登录后查看</small></div>
            <div><span>本月销售</span><b>—</b><small>登录后查看</small></div>
            <div><span>当前库存</span><b>—</b><small>登录后查看</small></div>
          </div>
          <div class="preview-content">
            <div class="preview-section-title"><b>最近业务</b><span>查看全部</span></div>
            <div class="preview-table-head"><span>单据</span><span>往来单位</span><span>日期</span><span>状态</span></div>
            <div v-for="row in 6" :key="row" class="preview-table-row">
              <span></span><span></span><span></span><span></span>
            </div>
          </div>
        </section>
      </div>
      <div class="workspace-shade" aria-hidden="true"></div>

      <section class="login-panel" aria-labelledby="login-title">
        <div class="card-heading">
          <h1 id="login-title">进入你的 BizHub BOS</h1>
          <p>面向中小企业的数字化与 AI 平台，输入企业账号登录进入云端工作台。</p>
        </div>

        <p v-if="autoLoginPending" class="login-status" role="status">正在自动登录</p>
        <form v-else class="unified-form" @submit.prevent="login">
          <div v-if="selectedSavedAccount && !accountEntryExpanded" class="selected-account">
            <div>
              <strong>{{ selectedSavedAccount.displayName }}</strong>
              <span>企业云端</span>
            </div>
            <button type="button" :disabled="working" @click="expandAccountEntry">切换账号</button>
          </div>

          <div v-if="accountEntryExpanded && state.savedAccounts.length" class="saved-accounts">
            <span>已保存账号</span>
            <div>
              <button
                v-for="account in state.savedAccounts"
                :key="account.accountId"
                type="button"
                :class="{ active: form.accountId === account.accountId }"
                :disabled="working"
                @click="selectSaved(account)"
              >
                <strong>{{ account.displayName }}</strong>
                <small>云端</small>
              </button>
            </div>
          </div>

          <label v-show="accountEntryExpanded || !selectedSavedAccount" class="form-field">账号<input ref="accountInput" v-model="form.accountId" autocomplete="username" maxlength="128" required></label>
          <label class="form-field">密码<input v-model="form.password" type="password" autocomplete="current-password" maxlength="1024" required></label>
          <label class="remember-login"><input v-model="form.remember" type="checkbox"><span>保持登录</span></label>
          <p class="login-status" aria-live="polite">{{ working ? statusLabel : '' }}</p>
          <div class="login-actions">
            <button class="primary-button" type="submit" :disabled="working">{{ working ? '正在进入…' : '登录并进入' }}</button>
          </div>
        </form>

        <p v-if="errorLabel" class="error-message" role="alert">{{ errorLabel }}</p>

        <div class="update-row" :class="{ attention: updateAttention }" role="status" aria-live="polite">
          <span><strong v-if="updateAttention">客户端更新</strong>{{ updateLabel }}</span>
          <button v-if="state.updateDownloaded" type="button" :disabled="updateWorking" @click="installUpdate">重启并更新</button>
          <button v-else-if="state.updateStatus === 'available'" type="button" :disabled="updateWorking" @click="downloadUpdate">下载更新</button>
          <button v-else type="button" :disabled="updateWorking" @click="checkUpdate">检查更新</button>
        </div>
      </section>
    </main>
  </div>
</template>
