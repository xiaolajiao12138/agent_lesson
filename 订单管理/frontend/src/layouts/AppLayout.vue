<script setup lang="ts">
import { computed, h, ref, watch } from 'vue';
import { RouterLink, useRoute, useRouter } from 'vue-router';
import { NAvatar, NButton, NMenu } from 'naive-ui';
import type { MenuOption } from 'naive-ui';
import { auth, logoutWithServer } from '../stores/auth';
import { useChatStore } from '../stores/chat';
import { useMemoryStore } from '../stores/memory';
import Icon from '../components/Icon.vue';
const route = useRoute(), router = useRouter();
const chat = useChatStore();
const memoryStore = useMemoryStore();
const mobileOpen = ref(false);
// 退出登录清空 auth.user 时同步重置聊天缓存与长期记忆缓存，同时配合下方 v-if="auth.user" 避免重建页面触发无权限请求。
watch(() => auth.user, (user) => {
  if (!user) {
    chat.clear();
    memoryStore.clear();
  } else {
    memoryStore.ensureUser(user);
  }
});
// 更换身份时销毁整组缓存，避免复用上一位用户的聊天实例。
const chatCacheKey = computed(() => JSON.stringify([
  auth.user?.tenant_id ?? null, auth.user?.id ?? null,
]));
// 菜单按当前身份展示，真正的访问限制仍由路由守卫和后端鉴权负责。
const menus = computed<MenuOption[]>(() => [
  { path: '/chat', title: '智能客服', icon: 'chat', show: true },
  { path: '/orders', title: '订单查询', icon: 'box', show: auth.user?.role === 'admin' },
  { path: '/approvals', title: '审批中心', icon: 'clipboard', show: true },
  { path: '/knowledge', title: '知识库管理', icon: 'file', show: true },
].filter(item => item.show).map(item => ({
  key: item.path,
  label: () => h(RouterLink, { to: item.path, onClick: () => { mobileOpen.value = false; } }, { default: () => item.title }),
  icon: () => h(Icon, { name: item.icon }),
})));
const signingOut = ref(false);
async function signOut() {
  if (signingOut.value) return;
  signingOut.value = true;
  try {
    await logoutWithServer();
  } finally {
    signingOut.value = false;
    await router.push('/login');
  }
}
</script>

<template>
  <div class="app-shell">
    <div v-if="mobileOpen" class="sidebar-backdrop" @click="mobileOpen = false"></div>
    <aside id="workspace-navigation" class="sidebar" :class="{ open: mobileOpen }">
      <RouterLink class="brand" to="/"><span class="brand-mark"><Icon name="box" :size="25" /></span><span>订单管理<small>ORDER WORKSPACE</small></span></RouterLink>
      <div class="workspace-tag"><span class="workspace-avatar">{{ auth.user?.role === 'admin' ? '管' : '客' }}</span><div><strong>{{ auth.user?.role === 'admin' ? '管理工作台' : '客户服务台' }}</strong><small>订单与服务，统一管理</small></div></div>
      <span class="nav-caption">工作空间</span>
      <nav aria-label="工作空间导航"><NMenu :value="route.path" :options="menus" inverted :indent="16" /></nav>
      <div class="sidebar-bottom">
        <div class="help-card"><Icon name="headset" /><strong>每个问题，都有回应</strong><p>从订单咨询到人工处理，<br>让服务流程清晰可见。</p></div>
        <div class="sidebar-user"><NAvatar round :size="35">{{ auth.user?.name.slice(0, 1) }}</NAvatar><div class="grow"><strong>{{ auth.user?.name }}</strong><small>{{ auth.user?.role === 'admin' ? '管理员' : '客户账号' }}</small></div><NButton quaternary circle color="#c6d3ed" aria-label="退出登录" title="退出登录" :loading="signingOut" @click="signOut"><template #icon><Icon name="logout" :size="18" /></template></NButton></div>
      </div>
    </aside>
    <main class="workspace">
      <header class="topbar"><div class="breadcrumb"><NButton class="mobile-menu" quaternary circle aria-label="展开菜单" aria-controls="workspace-navigation" :aria-expanded="mobileOpen" @click="mobileOpen = !mobileOpen"><template #icon><Icon name="menu" /></template></NButton><span>工作台</span><span class="slash">/</span><strong>{{ route.meta.title }}</strong></div><div class="topbar-right"><span class="environment"><span></span>接口联调</span><span class="topbar-divider"></span><span class="topbar-name">{{ auth.user?.name }}</span><NAvatar round :size="28">{{ auth.user?.name.slice(0, 1) }}</NAvatar><NButton size="small" quaternary :loading="signingOut" @click="signOut"><template #icon><Icon name="logout" :size="16" /></template>退出登录</NButton></div></header>
      <div class="mode-banner live"><Icon name="shield" :size="16" /><span>数据通过后端接口加载，尚未实现的接口会显示错误。</span></div>
      <div class="page-content">
        <RouterView v-slot="{ Component }">
          <KeepAlive v-if="auth.user" :key="chatCacheKey" include="ChatView">
            <component :is="Component" />
          </KeepAlive>
        </RouterView>
      </div>
      <footer class="workspace-footer"><span>订单管理 · 服务工作台</span><span>前后端接口联调中</span></footer>
    </main>
  </div>
</template>

<style scoped>
.mobile-menu { display: none; }
@media (max-width: 850px) { .mobile-menu { display: inline-flex; } }
</style>
