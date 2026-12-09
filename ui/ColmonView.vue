<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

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
const layoutSaving = ref(false)
const layoutMessage = ref('')
const layoutMessageTone = ref('success')
const draggingId = ref(null)
const dragOverId = ref(null)
let colmonStatusTimer = null

const windows = computed(() => colmonStatus.value?.windows ?? [])

async function loadColmonStatus() {
  if (draggingId.value || layoutSaving.value) {
    return
  }
  try {
    const nextStatus = await props.requestBackend('/api/plugins/colmon/status')
    if (draggingId.value || layoutSaving.value) {
      return
    }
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

async function persistWindowLayout(nextOrder, nextHidden, feedbackText) {
  layoutSaving.value = true
  layoutMessage.value = ''
  try {
    const nextStatus = await props.requestBackend('/api/plugins/colmon/settings', {
      method: 'POST',
      body: JSON.stringify({
        window_order: nextOrder,
        hidden_windows: nextHidden,
      }),
    })
    colmonStatus.value = nextStatus
    layoutMessageTone.value = 'success'
    layoutMessage.value = feedbackText
  } catch (error) {
    layoutMessageTone.value = 'error'
    layoutMessage.value = error instanceof Error ? error.message : String(error)
    await loadColmonStatus()
  } finally {
    layoutSaving.value = false
  }
}

function onDragStart(windowId, event) {
  draggingId.value = windowId
  dragOverId.value = null
  if (event.dataTransfer) {
    event.dataTransfer.effectAllowed = 'move'
    event.dataTransfer.setData('text/plain', windowId)
  }
}

function onDragOver(targetId, event) {
  event.preventDefault()
  if (event.dataTransfer) {
    event.dataTransfer.dropEffect = 'move'
  }
  if (draggingId.value && draggingId.value !== targetId) {
    dragOverId.value = targetId
  }
}

function onDragLeave(targetId) {
  if (dragOverId.value === targetId) {
    dragOverId.value = null
  }
}

async function onDrop(targetId, event) {
  event.preventDefault()
  const sourceId = draggingId.value || event.dataTransfer?.getData('text/plain')
  draggingId.value = null
  dragOverId.value = null
  if (!sourceId || sourceId === targetId || !colmonStatus.value) {
    return
  }

  const currentList = [...colmonStatus.value.windows]
  const fromIndex = currentList.findIndex((item) => item.id === sourceId)
  const toIndex = currentList.findIndex((item) => item.id === targetId)
  if (fromIndex < 0 || toIndex < 0 || fromIndex === toIndex) {
    return
  }

  const [moved] = currentList.splice(fromIndex, 1)
  currentList.splice(toIndex, 0, moved)

  // 先在本地更新顺序，避免界面闪烁
  colmonStatus.value = {
    ...colmonStatus.value,
    windows: currentList,
  }
  const nextOrder = currentList.map((item) => item.id)
  const nextHidden = currentList
    .filter((item) => !item.show_on_taskbar)
    .map((item) => item.id)

  await persistWindowLayout(nextOrder, nextHidden, '已更新任务栏顺序')
}

function onDragEnd() {
  draggingId.value = null
  dragOverId.value = null
}

async function toggleTaskbarVisibility(windowItem) {
  if (!colmonStatus.value || layoutSaving.value) {
    return
  }
  const nextShow = !windowItem.show_on_taskbar
  const currentList = colmonStatus.value.windows.map((item) =>
    item.id === windowItem.id ? { ...item, show_on_taskbar: nextShow } : item,
  )
  colmonStatus.value = {
    ...colmonStatus.value,
    windows: currentList,
  }
  const nextOrder = currentList.map((item) => item.id)
  const nextHidden = currentList
    .filter((item) => !item.show_on_taskbar)
    .map((item) => item.id)

  await persistWindowLayout(
    nextOrder,
    nextHidden,
    nextShow ? `已在任务栏显示「${windowItem.title}」` : `已从任务栏隐藏「${windowItem.title}」`,
  )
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
        <p class="colmon-order-hint">
          拖拽列表项调整顺序，自上而下对应任务栏从左到右的排列顺序
        </p>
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

    <div v-if="colmonStatus" class="colmon-window-list">
      <article
        v-for="(windowItem, index) in windows"
        :key="windowItem.id"
        class="colmon-window-row"
        :class="{
          'is-hidden-taskbar': !windowItem.show_on_taskbar,
          'is-dragging': draggingId === windowItem.id,
          'is-drag-over': dragOverId === windowItem.id,
        }"
        draggable="true"
        @dragstart="onDragStart(windowItem.id, $event)"
        @dragover="onDragOver(windowItem.id, $event)"
        @dragleave="onDragLeave(windowItem.id)"
        @drop="onDrop(windowItem.id, $event)"
        @dragend="onDragEnd"
      >
        <div class="colmon-drag-handle" title="按住拖拽调整顺序">
          <span class="colmon-drag-dots" aria-hidden="true">⋮⋮</span>
          <span class="colmon-row-index">{{ index + 1 }}</span>
        </div>

        <div class="colmon-row-main">
          <div class="colmon-window-heading">
            <span class="colmon-row-title">{{ windowItem.title }}</span>
            <strong :class="`is-${windowItem.status}`">{{ windowStatusLabel(windowItem.status) }}</strong>
            <span v-if="!windowItem.show_on_taskbar" class="colmon-hidden-tag">已隐藏</span>
          </div>
          <p class="colmon-row-detail">{{ windowItem.detail }}</p>
          <small class="colmon-row-meta">
            更新于 {{ formatUpdatedAt(windowItem.updated_at) }} · 每 {{ windowItem.refresh_interval_seconds }} 秒刷新
          </small>
        </div>

        <div class="colmon-row-value">{{ windowItem.value }}</div>

        <label
          class="colmon-taskbar-toggle"
          @mousedown.stop
          @click.stop
        >
          <input
            type="checkbox"
            :checked="windowItem.show_on_taskbar"
            :disabled="layoutSaving"
            @change="toggleTaskbarVisibility(windowItem)"
          />
          <span class="colmon-toggle-slider"></span>
          <span class="colmon-toggle-label">任务栏</span>
        </label>
      </article>
    </div>

    <div
      v-if="layoutMessage"
      class="colmon-message"
      :class="`is-${layoutMessageTone}`"
    >
      {{ layoutMessage }}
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
        <span>所有监控项使用相同的更新间隔</span>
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
      colmon 插件管理 {{ colmonStatus.window_count }} 项监控，当前在任务栏显示 {{ colmonStatus.visible_window_count ?? colmonStatus.window_count }} 项。
    </div>
  </div>
</template>
