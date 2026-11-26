<script setup>
import { onBeforeUnmount, onMounted, ref } from 'vue'

import './style.css'

const props = defineProps({
  plugin: {
    type: Object,
    required: true,
  },
  requestBackend: {
    type: Function,
    required: true,
  },
})

const colmonStatus = ref(null)
const colmonStatusError = ref('')
const refreshIntervalInput = ref(60)
const refreshIntervalDirty = ref(false)
const refreshIntervalSaving = ref(false)
const refreshIntervalMessage = ref('')
const refreshIntervalMessageTone = ref('success')
const authActionBusy = ref(false)
const authMessage = ref('')
const authMessageTone = ref('success')
let colmonStatusTimer = null

async function loadColmonStatus() {
  try {
    const nextStatus = await props.requestBackend('/api/plugins/colmon/status')
    colmonStatus.value = nextStatus
    if (!refreshIntervalDirty.value && !refreshIntervalSaving.value) {
      refreshIntervalInput.value = nextStatus.refresh_interval_seconds
    }
    colmonStatusError.value = ''
  } catch (error) {
    colmonStatusError.value = error instanceof Error ? error.message : String(error)
  }
}

function markRefreshIntervalDirty() {
  refreshIntervalDirty.value = true
  refreshIntervalMessage.value = ''
}

async function saveRefreshInterval() {
  refreshIntervalSaving.value = true
  refreshIntervalMessage.value = ''
  try {
    const nextStatus = await props.requestBackend('/api/plugins/colmon/settings', {
      method: 'POST',
      body: JSON.stringify({
        refresh_interval_seconds: refreshIntervalInput.value,
      }),
    })
    colmonStatus.value = nextStatus
    refreshIntervalInput.value = nextStatus.refresh_interval_seconds
    refreshIntervalDirty.value = false
    refreshIntervalMessageTone.value = 'success'
    refreshIntervalMessage.value = '刷新频率已经保存'
  } catch (error) {
    refreshIntervalMessageTone.value = 'error'
    refreshIntervalMessage.value = error instanceof Error ? error.message : String(error)
  } finally {
    refreshIntervalSaving.value = false
  }
}

function runtimeLabel(status) {
  return {
    running: '运行中',
    stopped: '已停止',
    error: '运行错误',
  }[status] ?? '等待中'
}

function windowStatusLabel(status) {
  return {
    ready: '已更新',
    stale: '数据过期',
    waiting: '等待数据',
    stopped: '已停止',
    error: '读取错误',
  }[status] ?? '等待中'
}

function formatUpdatedAt(value) {
  if (!value) return '尚未写入'
  return value.replace('T', ' ').replace(/([+-]\d\d:\d\d|Z)$/, '')
}

async function runGeminiAuthAction(action, successMessage) {
  authActionBusy.value = true
  authMessage.value = ''
  try {
    const nextStatus = await props.requestBackend(`/api/plugins/colmon/actions/${action}`, {
      method: 'POST',
      body: JSON.stringify({}),
    })
    colmonStatus.value = nextStatus
    authMessageTone.value = 'success'
    authMessage.value = successMessage
  } catch (error) {
    authMessageTone.value = 'error'
    authMessage.value = error instanceof Error ? error.message : String(error)
  } finally {
    authActionBusy.value = false
  }
}

function geminiAuthStatusLabel(auth) {
  if (auth?.login_in_progress) return '等待授权'
  if (auth?.signed_in) return '已登录'
  if (auth?.source === 'local_rpc') return '本地同步'
  return '未登录'
}

function geminiAuthStatusClass(auth) {
  if (auth?.login_in_progress) return 'is-waiting'
  if (auth?.signed_in || auth?.source === 'local_rpc') return 'is-ready'
  return 'is-stopped'
}

async function copyAuthUrl() {
  const url = colmonStatus.value?.gemini_auth?.auth_url
  if (!url) return
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(url)
    } else {
      const input = document.createElement('textarea')
      input.value = url
      input.style.position = 'fixed'
      input.style.opacity = '0'
      document.body.appendChild(input)
      input.select()
      document.execCommand('copy')
      document.body.removeChild(input)
    }
    authMessageTone.value = 'success'
    authMessage.value = '登录链接已复制到剪贴板'
  } catch (error) {
    authMessageTone.value = 'error'
    authMessage.value = error instanceof Error ? `复制失败：${error.message}` : '复制失败'
  }
}

onMounted(async () => {
  await loadColmonStatus()
  colmonStatusTimer = window.setInterval(loadColmonStatus, 2000)
})

onBeforeUnmount(() => {
  if (colmonStatusTimer !== null) {
    window.clearInterval(colmonStatusTimer)
  }
})
</script>

<template>
  <div class="colmon-content">
    <div class="colmon-overview">
      <div>
        <p class="eyebrow">TASKBAR MONITOR</p>
        <h3>任务栏窗口</h3>
      </div>
      <span
        class="colmon-runtime-pill"
        :class="`is-${colmonStatus?.runtime?.status ?? 'stopped'}`"
      >
        {{ runtimeLabel(colmonStatus?.runtime?.status) }}
      </span>
    </div>

    <div v-if="colmonStatusError" class="colmon-message is-error">
      {{ colmonStatusError }}
    </div>

    <div v-if="colmonStatus" class="colmon-window-grid">
      <article v-for="window in colmonStatus.windows" :key="window.id" class="colmon-window-card">
        <div class="colmon-window-heading">
          <span>{{ window.title }}</span>
          <strong :class="`is-${window.status}`">{{ windowStatusLabel(window.status) }}</strong>
        </div>
        <div class="colmon-window-value">{{ window.value }}</div>
        <p>{{ window.detail }}</p>
        <small>
          更新于 {{ formatUpdatedAt(window.updated_at) }} · {{ window.refresh_interval_seconds }} 秒
        </small>
      </article>
    </div>

    <section v-if="colmonStatus?.gemini_auth" class="colmon-auth">
      <div class="colmon-auth-info">
        <div class="colmon-auth-heading">
          <label>Gemini Google 账号</label>
          <strong :class="geminiAuthStatusClass(colmonStatus.gemini_auth)">
            {{ geminiAuthStatusLabel(colmonStatus.gemini_auth) }}
          </strong>
        </div>
        <span v-if="colmonStatus.gemini_auth.login_in_progress">
          已在浏览器打开 Google 授权页面，请完成登录授权，或点击“复制链接”手动打开
        </span>
        <span v-else-if="colmonStatus.gemini_auth.signed_in">
          当前账号：{{ colmonStatus.gemini_auth.email }}
        </span>
        <span v-else-if="colmonStatus.gemini_auth.source === 'local_rpc'">
          未登录独立账号，当前通过本机运行中的 Antigravity 读取额度{{
            colmonStatus.gemini_auth.local_email ? `（${colmonStatus.gemini_auth.local_email}）` : ''
          }}
        </span>
        <span v-else>
          未登录时将自动尝试读取本机运行中的 Antigravity 额度，也可登录 Google 账号独立监控
        </span>
      </div>

      <div class="colmon-auth-actions">
        <template v-if="colmonStatus.gemini_auth.login_in_progress">
          <button
            v-if="colmonStatus.gemini_auth.auth_url"
            type="button"
            class="is-secondary"
            @click="copyAuthUrl"
          >
            复制链接
          </button>
          <button
            type="button"
            class="is-secondary"
            :disabled="authActionBusy"
            @click="runGeminiAuthAction('gemini-cancel-login', '已取消登录')"
          >
            取消登录
          </button>
        </template>
        <template v-else-if="colmonStatus.gemini_auth.signed_in">
          <button
            type="button"
            class="is-secondary"
            :disabled="authActionBusy"
            @click="runGeminiAuthAction('gemini-refresh', '已触发 Gemini 额度刷新')"
          >
            立即刷新
          </button>
          <button
            type="button"
            class="is-secondary"
            :disabled="authActionBusy"
            @click="runGeminiAuthAction('gemini-login', '已在浏览器打开重新授权页面')"
          >
            切换账号
          </button>
          <button
            type="button"
            class="is-danger"
            :disabled="authActionBusy"
            @click="runGeminiAuthAction('gemini-logout', '已退出 Google 账号')"
          >
            退出登录
          </button>
        </template>
        <template v-else>
          <button
            type="button"
            :disabled="authActionBusy"
            @click="runGeminiAuthAction('gemini-login', '已在浏览器打开 Google 登录页面')"
          >
            {{ authActionBusy ? '打开中' : '登录 Google' }}
          </button>
        </template>
      </div>
    </section>

    <div
      v-if="colmonStatus?.gemini_auth?.error"
      class="colmon-message is-error"
    >
      {{ colmonStatus.gemini_auth.error }}
    </div>

    <div
      v-else-if="authMessage"
      class="colmon-message"
      :class="`is-${authMessageTone}`"
    >
      {{ authMessage }}
    </div>

    <form class="colmon-settings" @submit.prevent="saveRefreshInterval">
      <div>
        <label for="colmon-refresh-interval">信息更新频率</label>
        <span>所有任务栏窗口使用相同的更新间隔</span>
      </div>
      <div class="colmon-settings-control">
        <input
          id="colmon-refresh-interval"
          v-model.number="refreshIntervalInput"
          type="number"
          :min="colmonStatus?.minimum_refresh_interval_seconds ?? 10"
          :max="colmonStatus?.maximum_refresh_interval_seconds ?? 3600"
          step="10"
          @input="markRefreshIntervalDirty"
        />
        <span>秒</span>
        <button type="submit" :disabled="refreshIntervalSaving || !refreshIntervalDirty">
          {{ refreshIntervalSaving ? '保存中' : '保存' }}
        </button>
      </div>
    </form>

    <div
      v-if="refreshIntervalMessage"
      class="colmon-message"
      :class="`is-${refreshIntervalMessageTone}`"
    >
      {{ refreshIntervalMessage }}
    </div>

    <div v-if="colmonStatus" class="colmon-footnote">
      colmon 插件管理 {{ colmonStatus.window_count }} 个任务栏窗口，插件进程和窗口由 Colpilot 统一管理。
    </div>
  </div>
</template>
