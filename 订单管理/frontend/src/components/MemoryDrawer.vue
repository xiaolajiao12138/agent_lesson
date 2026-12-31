<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { storeToRefs } from "pinia";
import {
  NAlert,
  NButton,
  NCard,
  NEmpty,
  NForm,
  NFormItem,
  NSelect,
  NSwitch,
  NTag,
} from "naive-ui";
import { auth } from "../stores/auth";
import { useMemoryStore } from "../stores/memory";
import { notify, showError } from "../stores/notice";
import type { MemoryKey, MemoryType, UserMemoryItem } from "../types";
import { dateTime } from "../utils/format";
import Icon from "./Icon.vue";

const props = withDefaults(defineProps<{ syncTick?: number }>(), {
  syncTick: 0,
});
const emit = defineEmits<{ close: [] }>();

interface PreferencePreset {
  key: MemoryKey;
  type: MemoryType;
  label: string;
  field: string;
  isNumber?: boolean;
  options: Array<{ label: string; value: string | number }>;
}

const PRESETS: PreferencePreset[] = [
  {
    key: "order_default_status",
    type: "order_query_preference",
    label: "订单查询偏好（默认订单状态）",
    field: "status",
    options: [
      { label: "默认查询待付款订单", value: "pending_payment" },
      { label: "默认查询待发货订单", value: "paid" },
      { label: "默认查询已发货订单", value: "shipped" },
      { label: "默认查询已完成订单", value: "completed" },
      { label: "默认查询已取消订单", value: "cancelled" },
    ],
  },
  {
    key: "ticket_default_status",
    type: "ticket_query_preference",
    label: "工单查询偏好（默认工单状态）",
    field: "status",
    options: [
      { label: "默认查询待审批工单", value: "pending_review" },
      { label: "默认查询已通过工单", value: "approved" },
      { label: "默认查询已驳回工单", value: "rejected" },
    ],
  },
  {
    key: "response_style",
    type: "response_style",
    label: "回复风格",
    field: "style",
    options: [
      { label: "尽量简洁地回答问题，减少多余解释", value: "concise" },
      { label: "提供详细、完整的解释说明与步骤指引", value: "detailed" },
    ],
  },
  {
    key: "display_format",
    type: "display_format",
    label: "展示方式",
    field: "format",
    options: [
      { label: "多条记录优先使用条目列表展示", value: "list" },
      { label: "多条记录优先使用 Markdown 表格展示", value: "table" },
    ],
  },
  {
    key: "order_sort",
    type: "sort_preference",
    label: "排序偏好",
    field: "sort_by",
    options: [
      { label: "最新订单优先（按创建时间倒序）", value: "created_at_desc" },
      { label: "最早订单优先（按创建时间正序）", value: "created_at_asc" },
      { label: "高金额订单优先（按金额从高到低）", value: "amount_desc" },
      { label: "低金额订单优先（按金额从低到高）", value: "amount_asc" },
    ],
  },
  {
    key: "order_time_range",
    type: "common_filter",
    label: "常用查询条件（订单时间范围）",
    field: "days",
    isNumber: true,
    options: [
      { label: "默认查询最近 7 天的订单", value: 7 },
      { label: "默认查询最近 30 天的订单", value: 30 },
      { label: "默认查询最近 90 天的订单", value: 90 },
    ],
  },
];

const memoryStore = useMemoryStore();
const { items, loading, saving, errorText, memoryEnabled } = storeToRefs(memoryStore);

const editorMode = ref<"closed" | "create" | "edit">("closed");
const editingItem = ref<UserMemoryItem | null>(null);
const selectedKey = ref<MemoryKey>("order_default_status");
const selectedVal = ref<string | number>("pending_payment");
const showClearConfirm = ref(false);

const keySelectOptions = PRESETS.map((p) => ({ label: p.label, value: p.key }));
const activePreset = computed(
  () => PRESETS.find((p) => p.key === selectedKey.value) ?? PRESETS[0]!,
);

function handleKeyChange(nextKey: MemoryKey) {
  selectedKey.value = nextKey;
  const preset = PRESETS.find((p) => p.key === nextKey) ?? PRESETS[0]!;
  selectedVal.value = preset.options[0]!.value;
}

async function reload() {
  if (!auth.user) return;
  try {
    await memoryStore.load(auth.user);
  } catch (error) {
    showError(error);
  }
}

onMounted(() => {
  void reload();
});

watch(
  () => props.syncTick,
  () => {
    void reload();
  },
);

watch(
  () => auth.user,
  (user) => {
    memoryStore.ensureUser(user);
    if (user) void reload();
  },
);

async function handleToggle(nextVal: boolean) {
  if (!auth.user || saving.value) return;
  try {
    await memoryStore.toggleEnabled(auth.user, nextVal);
    notify(nextVal ? "已开启长期记忆" : "已关闭长期记忆（已有记忆仍为您保留）");
  } catch (error) {
    showError(error);
  }
}

function openCreate() {
  editingItem.value = null;
  selectedKey.value = "order_default_status";
  selectedVal.value = "pending_payment";
  editorMode.value = "create";
}

function openEdit(item: UserMemoryItem) {
  editingItem.value = item;
  selectedKey.value = item.memory_key;
  const preset = PRESETS.find((p) => p.key === item.memory_key) ?? PRESETS[0]!;
  const rawVal = item.memory_value?.[preset.field];
  selectedVal.value =
    typeof rawVal === "string" || typeof rawVal === "number"
      ? rawVal
      : preset.options[0]!.value;
  editorMode.value = "edit";
}

function cancelEdit() {
  if (saving.value) return;
  editorMode.value = "closed";
  editingItem.value = null;
}

async function submitEditor() {
  if (!auth.user || saving.value) return;
  const preset = activePreset.value;
  const finalVal = preset.isNumber ? Number(selectedVal.value) : String(selectedVal.value);
  const payloadValue = { [preset.field]: finalVal };

  try {
    if (editorMode.value === "edit" && editingItem.value) {
      await memoryStore.updateItem(auth.user, editingItem.value.id, {
        memory_value: payloadValue,
        version: editingItem.value.version,
      });
      notify("记忆偏好已更新");
    } else {
      await memoryStore.createOrUpsert(auth.user, {
        memory_type: preset.type,
        memory_key: preset.key,
        memory_value: payloadValue,
      });
      notify("长期记忆已保存");
    }
    editorMode.value = "closed";
    editingItem.value = null;
  } catch (error) {
    showError(error);
  }
}

async function handleDeleteItem(item: UserMemoryItem) {
  if (!auth.user || saving.value) return;
  try {
    await memoryStore.removeItem(auth.user, item.id);
    notify("已删除该条记忆");
  } catch (error) {
    showError(error);
  }
}

async function confirmClearAll() {
  if (!auth.user || saving.value) return;
  try {
    const count = await memoryStore.clearAll(auth.user);
    showClearConfirm.value = false;
    notify(`已清空全部长期记忆（共 ${count} 条）`);
  } catch (error) {
    showError(error);
  }
}
</script>

<template>
  <div class="memory-drawer-root" role="dialog" aria-label="我的记忆">
    <div class="memory-backdrop" @click="emit('close')"></div>
    <aside class="memory-drawer-panel">
      <header class="memory-header">
        <div>
          <h2>我的记忆</h2>
          <small>跨会话个人习惯偏好 · 严格仅对当前账号生效</small>
        </div>
        <NButton
          quaternary
          circle
          aria-label="关闭记忆管理"
          data-testid="close-memory-drawer-btn"
          @click="emit('close')"
        >
          <template #icon><Icon name="x" :size="18" /></template>
        </NButton>
      </header>

      <div class="memory-switch-bar">
        <div>
          <strong>长期记忆</strong>
          <p>
            {{
              memoryEnabled
                ? "开启中：Agent 会记住你明确表达的习惯，并在新对话中自动应用。"
                : "已关闭：暂停自动提取与注入长期偏好，已保存的记忆仍为你保留。"
            }}
          </p>
        </div>
        <NSwitch
          :value="memoryEnabled"
          :disabled="loading || saving"
          aria-label="长期记忆开关"
          data-testid="memory-enable-switch"
          @update:value="handleToggle"
        />
      </div>

      <div class="memory-toolbar">
        <span data-testid="memory-count-text">已保存 {{ items.length }} 条记忆</span>
        <NButton
          text
          type="primary"
          size="small"
          :disabled="loading || saving"
          data-testid="refresh-memories-btn"
          @click="reload"
        >
          <template #icon><Icon name="refresh" :size="14" /></template>刷新
        </NButton>
      </div>

      <div class="memory-scroll-body">
        <NAlert
          v-if="errorText"
          type="error"
          title="获取记忆失败"
          class="memory-alert"
          data-testid="memory-error-alert"
        >
          <div class="memory-error-row">
            <span>{{ errorText }}</span>
            <NButton size="tiny" @click="reload">重试</NButton>
          </div>
        </NAlert>

        <NCard
          v-if="editorMode !== 'closed'"
          size="small"
          class="memory-editor-card"
          data-testid="memory-editor-card"
          :title="editorMode === 'create' ? '新增长期记忆' : '编辑长期记忆'"
        >
          <NForm @submit.prevent="submitEditor">
            <NFormItem label="偏好类别">
              <NSelect
                :value="selectedKey"
                :options="keySelectOptions"
                :disabled="editorMode === 'edit' || saving"
                aria-label="偏好类别"
                @update:value="handleKeyChange"
              />
            </NFormItem>
            <NFormItem label="偏好设定值">
              <NSelect
                v-model:value="selectedVal"
                :options="activePreset.options"
                :disabled="saving"
                aria-label="偏好设定值"
              />
            </NFormItem>
            <div class="memory-editor-actions">
              <NButton size="small" :disabled="saving" @click="cancelEdit">取消</NButton>
              <NButton
                size="small"
                type="primary"
                :loading="saving"
                data-testid="save-memory-btn"
                @click="submitEditor"
              >
                保存记忆
              </NButton>
            </div>
          </NForm>
        </NCard>

        <NCard
          v-if="showClearConfirm"
          size="small"
          class="memory-confirm-card"
          data-testid="clear-confirm-dialog"
        >
          <strong>确认清空全部长期记忆？</strong>
          <p>清空后 Agent 将不再保留你此前设置的所有跨会话习惯偏好（不会删除历史聊天记录），此操作不可恢复。</p>
          <div class="memory-editor-actions">
            <NButton
              size="small"
              :disabled="saving"
              data-testid="cancel-clear-memories-btn"
              @click="showClearConfirm = false"
            >
              取消
            </NButton>
            <NButton
              size="small"
              type="error"
              :loading="saving"
              data-testid="confirm-clear-memories-btn"
              @click="confirmClearAll"
            >
              确认清空
            </NButton>
          </div>
        </NCard>

        <div v-if="loading && items.length === 0" class="memory-loading" data-testid="memory-loading">
          正在加载你的长期记忆…
        </div>

        <div v-else-if="!loading && items.length === 0 && !errorText" class="memory-empty">
          <NEmpty description="暂未保存任何长期偏好记忆" />
          <p class="memory-empty-tip">
            你可以在聊天中直接对客服说：「以后查询订单默认只展示待付款订单，请记住」，或点击下方按钮手动添加。
          </p>
        </div>

        <div v-else class="memory-list">
          <NCard
            v-for="item in items"
            :key="item.id"
            size="small"
            class="memory-item-card"
            data-testid="memory-item-card"
          >
            <div class="memory-item-top">
              <div class="memory-tags">
                <NTag size="small" type="info" :bordered="false">
                  {{ item.memory_type_label }}
                </NTag>
                <NTag size="small" :bordered="false">
                  {{ item.source_label }}
                </NTag>
              </div>
              <small class="memory-version">v{{ item.version }}</small>
            </div>

            <div class="memory-display-text">{{ item.display_text }}</div>

            <div class="memory-item-meta">
              <span>创建：{{ dateTime(item.created_at) }}</span>
              <span>更新：{{ dateTime(item.updated_at) }}</span>
            </div>

            <div class="memory-item-actions">
              <NButton
                size="tiny"
                secondary
                :disabled="saving"
                :data-testid="`edit-memory-${item.memory_key}`"
                @click="openEdit(item)"
              >
                编辑
              </NButton>
              <NButton
                size="tiny"
                secondary
                type="error"
                :disabled="saving"
                :data-testid="`delete-memory-${item.memory_key}`"
                @click="handleDeleteItem(item)"
              >
                删除
              </NButton>
            </div>
          </NCard>
        </div>
      </div>

      <footer class="memory-footer">
        <NButton
          type="primary"
          :disabled="loading || saving"
          data-testid="open-create-memory-btn"
          @click="openCreate"
        >
          <template #icon><Icon name="plus" :size="16" /></template>新增记忆
        </NButton>
        <NButton
          type="error"
          ghost
          :disabled="loading || saving || items.length === 0"
          data-testid="open-clear-memories-btn"
          @click="showClearConfirm = true"
        >
          清空全部记忆
        </NButton>
      </footer>
    </aside>
  </div>
</template>

<style scoped>
.memory-drawer-root {
  position: fixed;
  inset: 0;
  z-index: 1000;
  display: flex;
  justify-content: flex-end;
}
.memory-backdrop {
  position: absolute;
  inset: 0;
  background: rgba(20, 32, 56, 0.36);
}
.memory-drawer-panel {
  position: relative;
  z-index: 1;
  width: min(460px, 100vw);
  height: 100%;
  background: #ffffff;
  box-shadow: -8px 0 28px rgba(24, 39, 75, 0.14);
  display: flex;
  flex-direction: column;
}
.memory-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 18px 20px 14px;
  border-bottom: 1px solid #e6ecf7;
}
.memory-header h2 {
  margin: 0;
  font-size: 1.12rem;
  color: #243656;
}
.memory-header small {
  color: #7d8ba3;
  font-size: 0.78rem;
}
.memory-switch-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 14px 20px;
  background: #f6f8fd;
  border-bottom: 1px solid #e6ecf7;
}
.memory-switch-bar strong {
  display: block;
  font-size: 0.92rem;
  color: #2a3d60;
}
.memory-switch-bar p {
  margin: 4px 0 0;
  font-size: 0.78rem;
  color: #6f7f99;
  line-height: 1.5;
}
.memory-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 20px;
  font-size: 0.82rem;
  color: #5d6e8c;
}
.memory-scroll-body {
  flex: 1;
  overflow-y: auto;
  padding: 4px 20px 18px;
}
.memory-alert {
  margin-bottom: 12px;
}
.memory-error-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.memory-editor-card {
  margin-bottom: 14px;
  border-color: #c8d6f5;
  background: #fbfcff;
}
.memory-confirm-card {
  margin-bottom: 14px;
  border-color: #f3c4cb;
  background: #fff8f9;
}
.memory-confirm-card strong {
  color: #a93848;
  font-size: 0.92rem;
}
.memory-confirm-card p {
  margin: 8px 0 12px;
  font-size: 0.82rem;
  color: #634850;
  line-height: 1.55;
}
.memory-editor-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
.memory-loading {
  padding: 36px 0;
  text-align: center;
  color: #7d8ba3;
  font-size: 0.88rem;
}
.memory-empty {
  padding: 28px 8px;
  text-align: center;
}
.memory-empty-tip {
  margin-top: 12px;
  font-size: 0.8rem;
  color: #7b879b;
  line-height: 1.6;
}
.memory-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.memory-item-card {
  border-radius: 10px;
  border-color: #e2e9f6;
}
.memory-item-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
}
.memory-tags {
  display: flex;
  align-items: center;
  gap: 6px;
}
.memory-version {
  color: #96a2b8;
  font-size: 0.74rem;
}
.memory-display-text {
  font-size: 0.94rem;
  font-weight: 600;
  color: #293b5c;
  margin-bottom: 8px;
}
.memory-item-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  font-size: 0.75rem;
  color: #8492a9;
  margin-bottom: 10px;
}
.memory-item-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
.memory-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px 20px;
  border-top: 1px solid #e6ecf7;
  background: #fbfcfe;
}
</style>
