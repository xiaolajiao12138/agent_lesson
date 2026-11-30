// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import LoginView from '../src/views/LoginView.vue';
import Modal from '../src/components/Modal.vue';

// 只替换网络登录和路由跳转，表单与弹窗使用实际组件。
const actions = vi.hoisted(() => ({ login: vi.fn(), push: vi.fn(), showError: vi.fn() }));
vi.mock('../src/stores/auth', () => ({ login: actions.login }));
vi.mock('vue-router', () => ({ useRouter: () => ({ push: actions.push }) }));
vi.mock('../src/stores/notice', () => ({ showError: actions.showError }));
const wrappers: VueWrapper[] = [];
beforeEach(() => { vi.clearAllMocks(); });
afterEach(() => { wrappers.splice(0).forEach(wrapper => wrapper.unmount()); });

describe('登录表单', () => {
  it('账号密码为空时展示校验信息，不发送登录请求', async () => {
    const wrapper = mount(LoginView); wrappers.push(wrapper);
    await wrapper.get('form').trigger('submit'); await flushPromises();
    expect(actions.login).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain('请输入账号');
    expect(wrapper.text()).toContain('请输入密码');
  });
  it('提交真实输入，并按后端返回的管理员角色跳转', async () => {
    actions.login.mockResolvedValue({ role: 'admin' });
    const wrapper = mount(LoginView); wrappers.push(wrapper);
    await wrapper.get('input[placeholder="请输入账号"]').setValue('my-admin');
    await wrapper.get('input[placeholder="请输入密码"]').setValue('my-password');
    await wrapper.get('form').trigger('submit'); await flushPromises();
    expect(actions.login).toHaveBeenCalledExactlyOnceWith({ username: 'my-admin', password: 'my-password' });
    expect(actions.push).toHaveBeenCalledWith('/orders');
  });
});

describe('业务确认弹窗', () => {
  it('提交期间按 Escape 不关闭，提交结束后可以关闭', async () => {
    const wrapper = mount(Modal, { props: { title: '处理申请', busy: true }, slots: { default: '<button>提交</button>' }, attachTo: document.body });
    wrappers.push(wrapper); await flushPromises();
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', code: 'Escape', bubbles: true }));
    await flushPromises();
    expect(wrapper.emitted('close')).toBeUndefined();
    await wrapper.setProps({ busy: false });
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', code: 'Escape', bubbles: true }));
    await flushPromises();
    expect(wrapper.emitted('close')).toHaveLength(1);
  });
});
