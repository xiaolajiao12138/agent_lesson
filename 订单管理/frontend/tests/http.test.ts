import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AxiosError, AxiosHeaders, type AxiosAdapter, type InternalAxiosRequestConfig } from 'axios';
import { VAxios } from '../src/utils/http/axios/Axios';
import { transform } from '../src/utils/http/axios/axiosTransform';
import { getRefreshToken, getToken, setRefreshToken, setToken } from '../src/utils/token';

function memoryStorage(): Storage {
  const data = new Map<string, string>();
  return {
    get length() { return data.size; },
    getItem: key => data.get(key) ?? null,
    setItem: (key, value) => { data.set(key, value); },
    removeItem: key => { data.delete(key); },
    clear: () => data.clear(),
    key: index => [...data.keys()][index] ?? null,
  };
}

const ok = (config: InternalAxiosRequestConfig, data: unknown) => ({
  data: { code: 200, message: 'ok', data },
  status: 200,
  statusText: 'OK',
  headers: new AxiosHeaders(),
  config,
});

const unauthorized = (config: InternalAxiosRequestConfig, message = '登录凭证无效或已过期') =>
  new AxiosError('Unauthorized', 'ERR_BAD_REQUEST', config, undefined, {
    config,
    data: { code: 401, message, data: null },
    status: 401,
    statusText: 'Unauthorized',
    headers: new AxiosHeaders(),
  });

const adapter: AxiosAdapter = async (config) => ({
  data: { code: 200, message: 'ok', data: { value: 7 } },
  status: 200, statusText: 'OK', headers: new AxiosHeaders(), config,
});

describe('参考 VAxios 的响应转换入口', () => {
  it('调用配置的 transform 解包 data，不让页面反复写 response.data.data', async () => {
    const http = new VAxios({ adapter, transform: {
      transformRequestData: (response) => response.data.data,
    } });
    expect(await http.request({ url: '/test' })).toEqual({ value: 7 });
  });
  it('请求选项传递给 transform，支持按次返回原生响应', async () => {
    const http = new VAxios({ adapter, transform: {
      transformRequestData: (response, options) => options.isReturnNativeResponse ? response : response.data.data,
    } });
    const response = await http.request<{ status: number }>({ url: '/test' }, { isReturnNativeResponse: true });
    expect(response.status).toBe(200);
  });
  it('流式接口开始前的 JSON 错误仍可读出后端错误信息', async () => {
    const errorAdapter: AxiosAdapter = async config => {
      const body = new ReadableStream({
        start(controller) {
          controller.enqueue(new TextEncoder().encode(JSON.stringify({ code: 503, message: '问答模型尚未配置', data: null })));
          controller.close();
        },
      });
      throw new AxiosError('Unavailable', 'ERR_BAD_RESPONSE', config, undefined, {
        config, data: body, status: 503, statusText: 'Unavailable', headers: new AxiosHeaders(),
      });
    };
    const http = new VAxios({ adapter: errorAdapter, transform });
    await expect(http.post({ url: '/answer/stream' })).rejects.toThrow('问答模型尚未配置');
  });
});

describe('VAxios 401 单飞刷新与并发队列重放', () => {
  beforeEach(() => {
    vi.stubGlobal('localStorage', memoryStorage());
    setToken('expired-access-token');
    setRefreshToken('valid-refresh-token');
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('单请求遇 401 时自动刷新双令牌并无感重放原请求', async () => {
    let refreshCalls = 0;
    const refreshAdapter: AxiosAdapter = async (config) => {
      if (config.url === '/auth/refresh') {
        refreshCalls += 1;
        expect(config.headers.has('Authorization')).toBe(false);
        expect(JSON.parse(String(config.data))).toEqual({ refresh_token: 'valid-refresh-token' });
        return ok(config, {
          access_token: 'fresh-access-token',
          refresh_token: 'fresh-refresh-token',
          expires_in: 900,
        });
      }
      if (config.headers.get('Authorization') === 'Bearer fresh-access-token') {
        return ok(config, { id: 'order-1' });
      }
      throw unauthorized(config);
    };

    const http = new VAxios({ adapter: refreshAdapter, transform });
    const result = await http.get<{ id: string }>({ url: '/order/list' });

    expect(result).toEqual({ id: 'order-1' });
    expect(refreshCalls).toBe(1);
    expect(getToken()).toBe('fresh-access-token');
    expect(getRefreshToken()).toBe('fresh-refresh-token');
  });

  it('3 个并发请求同时遇 401 时仅触发 1 次 /auth/refresh，且全部重放成功', async () => {
    let refreshCalls = 0;
    let onRefreshStarted!: () => void;
    const refreshStarted = new Promise<void>((resolve) => { onRefreshStarted = resolve; });
    let releaseRefresh!: () => void;
    const refreshGate = new Promise<void>((resolve) => { releaseRefresh = resolve; });

    const concurrentAdapter: AxiosAdapter = async (config) => {
      if (config.url === '/auth/refresh') {
        refreshCalls += 1;
        onRefreshStarted();
        await refreshGate;
        return ok(config, {
          access_token: 'rotated-access-token',
          refresh_token: 'rotated-refresh-token',
          expires_in: 900,
        });
      }
      if (config.headers.get('Authorization') === 'Bearer rotated-access-token') {
        return ok(config, { from: config.url });
      }
      throw unauthorized(config);
    };

    const http = new VAxios({ adapter: concurrentAdapter, transform });
    const p1 = http.get<{ from: string }>({ url: '/auth/me' });
    const p2 = http.get<{ from: string }>({ url: '/agent/conversations' });
    const p3 = http.post<{ from: string }>({ url: '/order/list' });

    // 等待唯一的一次 /auth/refresh 真正发起，再让一个宏任务周期给其余并发 401 汇聚到单飞锁上
    await refreshStarted;
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(refreshCalls).toBe(1);
    releaseRefresh();

    const results = await Promise.all([p1, p2, p3]);
    expect(results).toEqual([
      { from: '/auth/me' },
      { from: '/agent/conversations' },
      { from: '/order/list' },
    ]);
    expect(refreshCalls).toBe(1);
    expect(getToken()).toBe('rotated-access-token');
    expect(getRefreshToken()).toBe('rotated-refresh-token');
  });

  it('/auth/refresh 本身返回 401 时清理本地双令牌并派发 app:unauthorized，不死循环', async () => {
    let refreshCalls = 0;
    const dispatched: string[] = [];
    vi.stubGlobal('window', {
      dispatchEvent: (event: Event) => {
        dispatched.push(event.type);
        return true;
      },
    });

    const failingAdapter: AxiosAdapter = async (config) => {
      if (config.url === '/auth/refresh') {
        refreshCalls += 1;
        throw unauthorized(config, '刷新令牌无效或已过期，请重新登录');
      }
      throw unauthorized(config);
    };

    const http = new VAxios({ adapter: failingAdapter, transform });
    await expect(http.get({ url: '/auth/me' })).rejects.toThrow('刷新令牌无效或已过期，请重新登录');

    expect(refreshCalls).toBe(1);
    expect(getToken()).toBe('');
    expect(getRefreshToken()).toBe('');
    expect(dispatched).toEqual(['app:unauthorized']);
  });
});
