<script setup lang="ts">
import { computed, h, onBeforeUnmount, onMounted, ref } from "vue";
import {
  NAlert,
  NButton,
  NCard,
  NDataTable,
  NDescriptions,
  NDescriptionsItem,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NSelect,
  NSpace,
  NStatistic,
  NTag,
} from "naive-ui";
import type { DataTableColumns } from "naive-ui";
import { api } from "../api";
import Icon from "../components/Icon.vue";
import Modal from "../components/Modal.vue";
import { notify } from "../stores/notice";
import type {
  KnowledgeCategory,
  KnowledgeDoc,
  KnowledgeIndexStatus,
  KnowledgeRecallItem,
  KnowledgeStatus,
} from "../types";
import { dateTime } from "../utils/format";

const categoryLabels: Record<KnowledgeCategory, string> = {
  order: "订单问答",
  after_sales: "退换货政策",
  refund: "退款说明",
  shipping: "发货与物流",
  ticket: "工单与审批",
};

const statusLabels: Record<KnowledgeStatus, string> = {
  enabled: "已启用",
  draft: "已停用",
};

const indexStatusLabels: Record<KnowledgeIndexStatus, string> = {
  processing: "建立索引中…",
  ready: "索引就绪",
  failed: "索引失败",
};

const docs = ref<KnowledgeDoc[]>([]);
const loading = ref(false);
const errorText = ref("");

const keyword = ref("");
const categoryFilter = ref<KnowledgeCategory | "">("");
const statusFilter = ref<KnowledgeStatus | "">("");

const categoryOptions = [
  { label: "全部分类", value: "" },
  ...Object.entries(categoryLabels).map(([value, label]) => ({
    label,
    value,
  })),
];

const formCategoryOptions = Object.entries(categoryLabels).map(
  ([value, label]) => ({ label, value }),
);

const statusOptions = [
  { label: "全部状态", value: "" },
  ...Object.entries(statusLabels).map(([value, label]) => ({ label, value })),
];

const formStatusOptions = Object.entries(statusLabels).map(
  ([value, label]) => ({ label, value }),
);

const enabledCount = computed(
  () => docs.value.filter((doc) => doc.status === "enabled").length,
);

const totalChunks = computed(() =>
  docs.value
    .filter((doc) => doc.status === "enabled" && (doc.index_status ?? "ready") === "ready")
    .reduce((sum, doc) => sum + (doc.chunk_count || 0), 0),
);

// 串联式 setTimeout 轮询：仅当列表中存在 processing 文档时启动，避免 setInterval 请求堆积与组件卸载后泄漏
const POLL_INTERVAL_MS = 1500;
let pollTimer: ReturnType<typeof setTimeout> | null = null;
let unmounted = false;

function stopPolling() {
  if (pollTimer !== null) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
}

function schedulePollingIfNeeded() {
  if (unmounted || pollTimer !== null) return;
  const hasProcessing = docs.value.some((doc) => doc.index_status === "processing");
  if (!hasProcessing) return;
  pollTimer = setTimeout(() => {
    pollTimer = null;
    void pollProcessingDocs();
  }, POLL_INTERVAL_MS);
}

async function pollProcessingDocs() {
  if (unmounted) return;
  const targets = docs.value.filter((doc) => doc.index_status === "processing");
  if (targets.length === 0) return;

  await Promise.all(
    targets.map(async (target) => {
      try {
        const latest = await api.knowledgeDetail(target.id);
        if (unmounted) return;
        docs.value = docs.value.map((item) => (item.id === latest.id ? latest : item));
        if (viewing.value?.id === latest.id) {
          viewing.value = latest;
        }
        if (latest.index_status === "ready") {
          notify(`文档「${latest.title}」索引构建完成（共 ${latest.chunk_count} 段切片）`);
        } else if (latest.index_status === "failed") {
          notify(
            `文档「${latest.title}」索引构建失败：${latest.error_message || "请检查文件内容后重新上传"}`,
            "error",
          );
        }
      } catch (error) {
        // 若轮询期间文档已被删除（404），从本地列表安全移除即可，不反复弹窗打扰用户
        if (error instanceof Error && "code" in error && error.code === 404) {
          docs.value = docs.value.filter((item) => item.id !== target.id);
        }
      }
    }),
  );

  schedulePollingIfNeeded();
}

function formatSize(bytes?: number): string {
  if (!bytes || bytes <= 0) return "—";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

let loadSeq = 0;
async function load() {
  const seq = ++loadSeq;
  loading.value = true;
  errorText.value = "";
  try {
    const list = await api.knowledgeList({
      q: keyword.value.trim() || undefined,
      category: categoryFilter.value || undefined,
      status: statusFilter.value || undefined,
    });
    if (seq !== loadSeq) return;
    docs.value = list;
    stopPolling();
    schedulePollingIfNeeded();
  } catch (error) {
    if (seq !== loadSeq) return;
    errorText.value =
      error instanceof Error && "code" in error && error.code === 404
        ? "知识库列表接口（GET /api/knowledge）尚未接入"
        : error instanceof Error
          ? error.message
          : "加载知识库失败";
  } finally {
    if (seq === loadSeq) loading.value = false;
  }
}

function resetFilters() {
  keyword.value = "";
  categoryFilter.value = "";
  statusFilter.value = "";
  load();
}

// 文档详情预览弹窗
const viewing = ref<KnowledgeDoc | null>(null);

// 上传文档弹窗
const uploadOpen = ref(false);
const uploading = ref(false);
const uploadError = ref("");
const dragActive = ref(false);
const selectedFile = ref<File | null>(null);
const uploadTitle = ref("");
const uploadCategory = ref<KnowledgeCategory>("order");
const uploadStatus = ref<KnowledgeStatus>("enabled");
const uploadTags = ref("");
const fileInput = ref<HTMLInputElement | null>(null);

const ALLOWED_EXTENSIONS = [".md", ".markdown", ".txt", ".pdf", ".docx"];

function openUpload() {
  selectedFile.value = null;
  uploadTitle.value = "";
  uploadCategory.value = "order";
  uploadStatus.value = "enabled";
  uploadTags.value = "";
  uploadError.value = "";
  dragActive.value = false;
  uploadOpen.value = true;
}

function acceptFile(file: File | null | undefined) {
  if (!file) return;
  const lower = file.name.toLowerCase();
  if (!ALLOWED_EXTENSIONS.some((ext) => lower.endsWith(ext))) {
    uploadError.value = `仅支持上传 ${ALLOWED_EXTENSIONS.join(" / ")} 格式文件`;
    return;
  }
  if (file.size > 10 * 1024 * 1024) {
    uploadError.value = "单个文件不能超过 10 MB";
    return;
  }
  uploadError.value = "";
  selectedFile.value = file;
  if (!uploadTitle.value.trim()) {
    uploadTitle.value = file.name.replace(/\.(md|markdown|txt|pdf|docx)$/i, "");
  }
}

function handleFileInput(event: Event) {
  const input = event.target as HTMLInputElement;
  acceptFile(input.files?.[0]);
  input.value = "";
}

function handleDrop(event: DragEvent) {
  dragActive.value = false;
  acceptFile(event.dataTransfer?.files?.[0]);
}

async function submitUpload() {
  if (uploading.value) return;
  if (!selectedFile.value) {
    uploadError.value = "请先选择要上传的知识库文件";
    return;
  }
  const title = uploadTitle.value.trim();
  if (!title || title.length > 60) {
    uploadError.value = "请输入 1 至 60 字的文档标题";
    return;
  }
  uploading.value = true;
  uploadError.value = "";
  try {
    const formData = new FormData();
    formData.append("file", selectedFile.value);
    formData.append("title", title);
    formData.append("category", uploadCategory.value);
    formData.append("status", uploadStatus.value);
    const tags = uploadTags.value
      .split(/[,，、\s]+/)
      .map((item) => item.trim())
      .filter(Boolean)
      .slice(0, 8);
    formData.append("tags", JSON.stringify(tags));
    const created = await api.uploadKnowledge(formData);
    uploadOpen.value = false;
    notify(
      created.index_status === "processing"
        ? `文档「${title}」已上传，后台正在切片与建立索引…`
        : `文档「${title}」上传成功`,
    );
    await load();
  } catch (error) {
    uploadError.value =
      error instanceof Error && "code" in error && error.code === 404
        ? "文档上传接口（POST /api/knowledge/upload）尚未接入"
        : error instanceof Error
          ? error.message
          : "上传失败，请重试";
  } finally {
    uploading.value = false;
  }
}

async function toggleStatus(doc: KnowledgeDoc) {
  const nextStatus: KnowledgeStatus =
    doc.status === "enabled" ? "draft" : "enabled";
  try {
    await api.updateKnowledgeStatus(doc.id, nextStatus);
    notify(
      nextStatus === "enabled"
        ? `已启用「${doc.title}」`
        : `已停用「${doc.title}」`,
    );
    await load();
  } catch (error) {
    notify(error instanceof Error ? error.message : "状态更新失败", "error");
  }
}

async function removeDoc(doc: KnowledgeDoc) {
  try {
    await api.deleteKnowledge(doc.id);
    if (viewing.value?.id === doc.id) viewing.value = null;
    notify(`已删除「${doc.title}」`);
    await load();
  } catch (error) {
    notify(error instanceof Error ? error.message : "删除失败", "error");
  }
}

// 召回测试弹窗（对接后端 RAG 检索接口）
const recallOpen = ref(false);
const recallQuery = ref("七天无理由退货的运费谁承担？");
const recallLoading = ref(false);
const recallError = ref("");
const recallResults = ref<KnowledgeRecallItem[]>([]);
const recallSearched = ref(false);

function openRecallModal() {
  recallError.value = "";
  recallResults.value = [];
  recallSearched.value = false;
  recallOpen.value = true;
}

async function runRecall() {
  const q = recallQuery.value.trim();
  if (!q || recallLoading.value) return;
  recallLoading.value = true;
  recallError.value = "";
  recallSearched.value = true;
  try {
    recallResults.value = await api.recallKnowledge(q, 5);
  } catch (error) {
    recallResults.value = [];
    recallError.value =
      error instanceof Error && "code" in error && error.code === 404
        ? "召回测试接口（POST /api/knowledge/recall）尚未接入"
        : error instanceof Error
          ? error.message
          : "召回测试失败";
  } finally {
    recallLoading.value = false;
  }
}

const columns: DataTableColumns<KnowledgeDoc> = [
  {
    title: "文档标题 / 文件名",
    key: "title",
    minWidth: 240,
    render: (row) =>
      h("div", { class: "doc-title-cell" }, [
        h("strong", row.title),
        h(
          "span",
          { class: "muted doc-filename" },
          `${row.file_name}（${formatSize(row.file_size)}）`,
        ),
        row.tags?.length
          ? h(
              "div",
              { class: "doc-tags" },
              row.tags.map((tag) =>
                h(
                  NTag,
                  { size: "small", bordered: false, round: true },
                  { default: () => tag },
                ),
              ),
            )
          : null,
      ]),
  },
  {
    title: "分类",
    key: "category",
    width: 120,
    render: (row) =>
      h(
        NTag,
        { type: "info", size: "small", bordered: false },
        { default: () => categoryLabels[row.category] || row.category },
      ),
  },
  {
    title: "切片 / 索引",
    key: "chunk_count",
    width: 150,
    render: (row) => {
      const idxStatus = row.index_status ?? "ready";
      if (idxStatus === "processing") {
        return h(
          NTag,
          { type: "info", size: "small", round: true },
          { default: () => indexStatusLabels.processing },
        );
      }
      if (idxStatus === "failed") {
        return h("div", { class: "index-failed-cell" }, [
          h(
            NTag,
            { type: "error", size: "small", round: true, title: row.error_message || undefined },
            { default: () => indexStatusLabels.failed },
          ),
          row.error_message
            ? h("span", { class: "index-error-hint", title: row.error_message }, row.error_message)
            : null,
        ]);
      }
      return `${row.chunk_count ?? 0} 段`;
    },
  },
  {
    title: "状态",
    key: "status",
    width: 100,
    render: (row) =>
      h(
        NTag,
        {
          type: row.status === "enabled" ? "success" : "warning",
          size: "small",
          round: true,
        },
        { default: () => statusLabels[row.status] || row.status },
      ),
  },
  {
    title: "更新时间",
    key: "updated_at",
    width: 160,
    render: (row) => dateTime(row.updated_at),
  },
  {
    title: "操作",
    key: "actions",
    width: 210,
    render: (row) =>
      h(NSpace, { size: 6 }, () => [
        h(
          NButton,
          { size: "small", secondary: true, onClick: () => (viewing.value = row) },
          { default: () => "详情" },
        ),
        h(
          NButton,
          {
            size: "small",
            quaternary: true,
            type: row.status === "enabled" ? "warning" : "success",
            onClick: () => toggleStatus(row),
          },
          { default: () => (row.status === "enabled" ? "停用" : "启用") },
        ),
        h(
          NButton,
          {
            size: "small",
            quaternary: true,
            type: "error",
            onClick: () => removeDoc(row),
          },
          { default: () => "删除" },
        ),
      ]),
  },
];

onMounted(() => {
  load();
});

onBeforeUnmount(() => {
  unmounted = true;
  stopPolling();
});
</script>

<template>
  <div class="page-head">
    <div>
      <h1>知识库管理</h1>
      <p>
        上传订单、退换货、物流与工单等业务政策文档，供智能客服 RAG 检索回答。
      </p>
    </div>
    <NSpace>
      <NButton type="primary" @click="openUpload">
        <template #icon><Icon name="plus" :size="17" /></template>
        上传文档
      </NButton>
      <NButton secondary @click="openRecallModal">
        <template #icon><Icon name="spark" :size="17" /></template>
        召回测试
      </NButton>
      <NButton :loading="loading" @click="load">
        <template #icon><Icon name="refresh" :size="17" /></template>
        刷新数据
      </NButton>
    </NSpace>
  </div>

  <div class="stats-grid">
    <NCard>
      <NStatistic label="已上传文档" :value="docs.length">
        <template #suffix><small>篇</small></template>
      </NStatistic>
    </NCard>
    <NCard>
      <NStatistic label="已启用检索" :value="enabledCount">
        <template #suffix><small>篇生效中</small></template>
      </NStatistic>
    </NCard>
    <NCard>
      <NStatistic label="有效知识切片" :value="totalChunks">
        <template #suffix><small>个片段</small></template>
      </NStatistic>
    </NCard>
  </div>

  <NCard title="知识文档列表">
    <template #header-extra>
      <span class="muted">共 {{ docs.length }} 篇</span>
    </template>
    <NForm class="kb-filter" @submit.prevent="load">
      <NInput
        v-model:value="keyword"
        clearable
        placeholder="搜索文档标题、文件名或标签"
        :input-props="{ 'aria-label': '搜索知识文档' }"
        class="kb-search"
      >
        <template #prefix><Icon name="search" :size="18" /></template>
      </NInput>
      <NSelect
        v-model:value="categoryFilter"
        :options="categoryOptions"
        aria-label="文档分类"
        class="kb-select"
        @update:value="load"
      />
      <NSelect
        v-model:value="statusFilter"
        :options="statusOptions"
        aria-label="文档状态"
        class="kb-select"
        @update:value="load"
      />
      <NSpace :wrap="false">
        <NButton type="primary" attr-type="submit" :loading="loading">
          查询
        </NButton>
        <NButton @click="resetFilters">重置</NButton>
      </NSpace>
    </NForm>

    <NAlert
      v-if="errorText"
      type="error"
      title="暂时无法加载知识库"
      class="table-error"
    >
      {{ errorText }}
      <NButton size="small" class="retry-button" @click="load">
        重新加载
      </NButton>
    </NAlert>
    <NDataTable
      v-else
      :columns="columns"
      :data="docs"
      :loading="loading"
      :row-key="(row) => row.id"
      :bordered="false"
      :scroll-x="880"
    >
      <template #empty>
        <NEmpty description="尚未上传知识库文档，请点击右上角「上传文档」" />
      </template>
    </NDataTable>
  </NCard>

  <div class="page-footnote">
    <Icon name="file" :size="15" />
    支持上传 Markdown（.md）、纯文本（.txt）、PDF、Word（.docx）文档，单文件上限 10 MB。
  </div>

  <!-- 文档详情 -->
  <Modal v-if="viewing" :title="viewing.title" @close="viewing = null">
    <NAlert
      v-if="viewing.index_status === 'failed'"
      type="error"
      title="后台索引构建失败"
      class="form-error"
    >
      {{ viewing.error_message || "文档切片或向量化失败，请删除后重新上传。" }}
    </NAlert>
    <NDescriptions bordered :column="1" size="small">
      <NDescriptionsItem label="原始文件">
        {{ viewing.file_name }}（{{ formatSize(viewing.file_size) }}）
      </NDescriptionsItem>
      <NDescriptionsItem label="所属分类">
        {{ categoryLabels[viewing.category] || viewing.category }}
      </NDescriptionsItem>
      <NDescriptionsItem label="索引状态">
        {{ indexStatusLabels[viewing.index_status ?? "ready"] }}
      </NDescriptionsItem>
      <NDescriptionsItem label="切片数量">
        {{ viewing.chunk_count ?? 0 }} 段
      </NDescriptionsItem>
      <NDescriptionsItem label="当前状态">
        {{ statusLabels[viewing.status] || viewing.status }}
      </NDescriptionsItem>
      <NDescriptionsItem label="更新时间">
        {{ viewing.updated_by ? `${viewing.updated_by} · ` : ""
        }}{{ dateTime(viewing.updated_at) }}
      </NDescriptionsItem>
    </NDescriptions>
    <div v-if="viewing.content" class="doc-content-preview">
      <div class="preview-label">文档正文预览</div>
      <pre>{{ viewing.content }}</pre>
    </div>
  </Modal>

  <!-- 上传文档弹窗 -->
  <Modal
    v-if="uploadOpen"
    title="上传知识库文档"
    :busy="uploading"
    @close="uploadOpen = false"
  >
    <NForm :disabled="uploading" @submit.prevent="submitUpload">
      <NFormItem label="选择文档文件" required>
        <div
          class="upload-dropzone"
          :class="{ active: dragActive, filled: !!selectedFile }"
          @click="fileInput?.click()"
          @dragover.prevent="dragActive = true"
          @dragleave.prevent="dragActive = false"
          @drop.prevent="handleDrop"
        >
          <Icon name="file" :size="28" />
          <template v-if="selectedFile">
            <strong>{{ selectedFile.name }}</strong>
            <span class="muted">
              {{ formatSize(selectedFile.size) }} · 点击或拖拽可重新选择
            </span>
          </template>
          <template v-else>
            <strong>点击选择文件，或将文档拖拽到此处</strong>
            <span class="muted">
              支持 .md / .txt / .pdf / .docx，单文件不超过 10 MB
            </span>
          </template>
          <input
            ref="fileInput"
            type="file"
            accept=".md,.markdown,.txt,.pdf,.docx"
            class="hidden-file"
            @change="handleFileInput"
          />
        </div>
      </NFormItem>
      <NFormItem label="文档标题" required>
        <NInput
          v-model:value="uploadTitle"
          :maxlength="60"
          placeholder="选择文件后自动填充，可自定义修改"
        />
      </NFormItem>
      <div class="form-row">
        <NFormItem label="文档分类" required class="form-col">
          <NSelect v-model:value="uploadCategory" :options="formCategoryOptions" />
        </NFormItem>
        <NFormItem label="上传后状态" required class="form-col">
          <NSelect v-model:value="uploadStatus" :options="formStatusOptions" />
        </NFormItem>
      </div>
      <NFormItem label="关键词标签（可选，逗号或空格分隔）">
        <NInput
          v-model:value="uploadTags"
          placeholder="例如：退货，运费，工单驳回"
        />
      </NFormItem>
      <NAlert v-if="uploadError" type="error" class="form-error">
        {{ uploadError }}
      </NAlert>
      <div class="modal-actions">
        <NButton :disabled="uploading" @click="uploadOpen = false">取消</NButton>
        <NButton type="primary" attr-type="submit" :loading="uploading">
          确认上传
        </NButton>
      </div>
    </NForm>
  </Modal>

  <!-- 召回测试弹窗 -->
  <Modal
    v-if="recallOpen"
    title="知识库召回测试"
    :busy="recallLoading"
    @close="recallOpen = false"
  >
    <p class="muted recall-tip">
      输入客户可能提出的问题，调用后端检索接口测试已上传知识库的切片命中效果。
    </p>
    <NForm class="recall-bar" @submit.prevent="runRecall">
      <NInput
        v-model:value="recallQuery"
        placeholder="例如：待发货的订单可以退款吗？"
        clearable
      />
      <NButton type="primary" attr-type="submit" :loading="recallLoading">
        开始检索
      </NButton>
    </NForm>
    <NAlert v-if="recallError" type="error" class="form-error">
      {{ recallError }}
    </NAlert>
    <div v-else-if="recallResults.length" class="recall-list">
      <div
        v-for="item in recallResults"
        :key="`${item.doc_id}-${item.chunk_index}`"
        class="chunk-card"
      >
        <div class="recall-head">
          <strong>{{ item.doc_title }} · Chunk #{{ item.chunk_index }}</strong>
          <NTag type="success" size="small" round>
            相关度 {{ Math.round(item.score * 100) }}%
          </NTag>
        </div>
        <p>{{ item.snippet }}</p>
      </div>
    </div>
    <NEmpty
      v-else-if="recallSearched && !recallLoading"
      description="未检索到相关片段"
    />
  </Modal>
</template>

<style scoped>
.kb-filter {
  display: flex;
  gap: 12px;
  margin-bottom: 20px;
  flex-wrap: wrap;
}
.kb-search {
  flex: 1;
  min-width: 220px;
}
.kb-select {
  width: 150px;
}
.table-error {
  margin: 16px 0;
}
.retry-button {
  margin-left: 12px;
}
.doc-title-cell {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.doc-filename {
  font-size: 12px;
}
.doc-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 2px;
}
.index-failed-cell {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
}
.index-error-hint {
  font-size: 12px;
  color: #dc2626;
  max-width: 140px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.upload-dropzone {
  width: 100%;
  padding: 24px 16px;
  border: 1.5px dashed rgba(15, 23, 42, 0.2);
  border-radius: 10px;
  background: rgba(15, 23, 42, 0.02);
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  cursor: pointer;
  text-align: center;
  transition: border-color 0.2s, background 0.2s;
}
.upload-dropzone:hover,
.upload-dropzone.active {
  border-color: #2563eb;
  background: rgba(37, 99, 235, 0.05);
}
.upload-dropzone.filled {
  border-color: #16a34a;
  background: rgba(22, 163, 74, 0.04);
}
.hidden-file {
  display: none;
}
.form-row {
  display: flex;
  gap: 12px;
}
.form-col {
  flex: 1;
}
.form-error {
  margin-bottom: 12px;
}
.doc-content-preview {
  margin-top: 16px;
}
.preview-label {
  font-size: 13px;
  font-weight: 600;
  margin-bottom: 8px;
}
.doc-content-preview pre {
  margin: 0;
  padding: 12px;
  border-radius: 8px;
  background: rgba(15, 23, 42, 0.04);
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 300px;
  overflow-y: auto;
  font-size: 13px;
  line-height: 1.6;
  font-family: inherit;
}
.recall-tip {
  margin: 0 0 12px;
  font-size: 13px;
}
.recall-bar {
  display: flex;
  gap: 10px;
  margin-bottom: 16px;
}
.recall-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
  max-height: 360px;
  overflow-y: auto;
}
.chunk-card {
  padding: 10px 12px;
  border-radius: 8px;
  background: rgba(15, 23, 42, 0.04);
  border: 1px solid rgba(15, 23, 42, 0.08);
}
.chunk-card p {
  margin: 6px 0 0;
  white-space: pre-wrap;
  line-height: 1.6;
  font-size: 13px;
}
.recall-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
</style>
