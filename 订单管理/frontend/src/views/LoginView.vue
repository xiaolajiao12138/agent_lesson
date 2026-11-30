<script setup lang="ts">
import { reactive, ref } from 'vue';
import { NButton, NCard, NForm, NFormItem, NInput } from 'naive-ui';
import type { FormInst, FormRules } from 'naive-ui';
import { useRouter } from 'vue-router';
import { login } from '../stores/auth';
import { showError } from '../stores/notice';
import Icon from '../components/Icon.vue';

const form = reactive({ username: '', password: '' });
const formRef = ref<FormInst | null>(null), busy = ref(false);
const router = useRouter();
const rules: FormRules = {
  username: { required: true, whitespace: true, message: '请输入账号', trigger: ['input', 'blur'] },
  password: { required: true, message: '请输入密码', trigger: ['input', 'blur'] },
};
async function submit() {
  if (busy.value) return;
  busy.value = true;
  try {
    // validate 返回 Promise；未通过校验时展示错误，不请求后端。
    try { await formRef.value?.validate(); } catch { return; }
    const user = await login({ username: form.username, password: form.password });
    await router.push(user.role === 'admin' ? '/orders' : '/chat');
  } catch (error) { showError(error); }
  finally { busy.value = false; }
}
</script>

<template>
  <div class="login-page naive-login">
    <section class="login-form-area">
      <NCard class="login-form-wrap" :bordered="false">
        <span class="login-chip"><Icon name="shield" :size="15" />订单服务工作台</span>
        <h2>欢迎回来</h2>
        <p class="login-subtitle">登录你的账号，开始今天的工作。</p>
        <NForm ref="formRef" :model="form" :rules="rules" :disabled="busy" size="large" class="login-form" @submit.prevent="submit">
          <NFormItem label="账号" path="username">
            <NInput v-model:value="form.username" placeholder="请输入账号" :maxlength="64" :input-props="{ name: 'username', autocomplete: 'username', 'aria-label': '账号' }">
              <template #prefix><Icon name="user" :size="18" /></template>
            </NInput>
          </NFormItem>
          <NFormItem label="密码" path="password">
            <NInput v-model:value="form.password" type="password" show-password-on="click" placeholder="请输入密码" :maxlength="128" :input-props="{ name: 'password', autocomplete: 'current-password', 'aria-label': '密码' }">
              <template #prefix><Icon name="lock" :size="18" /></template>
            </NInput>
          </NFormItem>
          <div class="login-note"><Icon name="shield" :size="14" />登录后，根据账号角色展示对应功能</div>
          <NButton type="primary" attr-type="submit" block :loading="busy" :disabled="busy">{{ busy ? '正在登录…' : '登录工作台' }}</NButton>
        </NForm>
        <div class="real-login-tip">请使用你在 Python 后端创建的账号登录。</div>
      </NCard>
      <footer class="login-bottom">订单管理 · 让每一次服务有迹可循</footer>
    </section>
  </div>
</template>

<style scoped>
.naive-login { display: flex; justify-content: center; }
.login-form-area { width: 100%; min-height: 100vh; }
.login-form-wrap { max-width: 440px; }
</style>
