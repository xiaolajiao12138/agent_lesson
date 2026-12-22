import MarkdownIt from 'markdown-it';
import DOMPurify from 'dompurify';

const md = new MarkdownIt({
  html: false,
  breaks: true,
  linkify: true,
});

const defaultLinkOpen =
  md.renderer.rules.link_open ||
  ((tokens, idx, options, _env, self) => self.renderToken(tokens, idx, options));

md.renderer.rules.link_open = (tokens, idx, options, env, self) => {
  const token = tokens[idx];
  if (token) {
    token.attrSet('target', '_blank');
    token.attrSet('rel', 'noopener noreferrer');
  }
  return defaultLinkOpen(tokens, idx, options, env, self);
};

// 仅允许常见安全链接协议，彻底拦截 javascript: / data: 等注入协议。
const SAFE_URI_REGEXP = /^(?:https?:|mailto:|tel:|\/|#)/i;

const PURIFY_CONFIG = {
  USE_PROFILES: { html: true },
  ADD_ATTR: ['target', 'rel'],
  ALLOWED_URI_REGEXP: SAFE_URI_REGEXP,
};

// DOMPurify 官方推荐做法：在属性白名单校验之后统一给合法外链补齐防钓鱼属性。
let hookRegistered = false;
function ensureLinkSecurityHook(): void {
  if (hookRegistered || typeof DOMPurify.addHook !== 'function') return;
  DOMPurify.addHook('afterSanitizeAttributes', (node) => {
    if (node.tagName === 'A' && node.hasAttribute('href')) {
      node.setAttribute('target', '_blank');
      node.setAttribute('rel', 'noopener noreferrer');
    }
  });
  hookRegistered = true;
}

/** 流式输出阶段若存在未闭合的围栏代码块，临时补齐闭合标记以减少渲染闪烁。 */
function stabilizeStreamingMarkdown(source: string): string {
  const fenceMatches = source.match(/^ {0,3}```/gm);
  if (fenceMatches && fenceMatches.length % 2 === 1) {
    return `${source}\n\`\`\``;
  }
  return source;
}

/** 将 Markdown 文本转换为经过 XSS 白名单净化的安全 HTML。 */
export function renderMarkdown(content: string, streaming = false): string {
  if (!content) return '';
  ensureLinkSecurityHook();
  const prepared = streaming ? stabilizeStreamingMarkdown(content) : content;
  const rawHtml = md.render(prepared);
  return DOMPurify.sanitize(rawHtml, PURIFY_CONFIG);
}
