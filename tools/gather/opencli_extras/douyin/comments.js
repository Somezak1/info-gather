/**
 * Douyin comments — Read-only top comments reader for a single Douyin video.
 *
 * Bridges the gap in OpenCLI 2.0.3 (which ships `douyin detail` and
 * `douyin user-videos` but no standalone `douyin comments` command).
 * Uses the same authenticated same-origin `/aweme/v1/web/comment/list/`
 * endpoint already used by OpenCLI's `douyin/_shared/public-api.js`.
 *
 * Install copy:
 *   mkdir -p ~/.opencli/clis/douyin
 *   cp tools/gather/opencli_extras/douyin/comments.js ~/.opencli/clis/douyin/comments.js
 */
import { cli, Strategy } from '@jackwener/opencli/registry';
import {
  ArgumentError,
  AuthRequiredError,
  CommandExecutionError,
  EmptyResultError,
} from '@jackwener/opencli/errors';

const ID_RE = /^\d{16,20}$/;
const ALLOWED_HOSTS = new Set([
  'douyin.com',
  'www.douyin.com',
  'v.douyin.com',
  'www.iesdouyin.com',
  'iesdouyin.com',
]);
const DEFAULT_LIMIT = 20;
const MAX_LIMIT = 50;

function trustedUrl(input, base) {
  let url;
  try {
    url = new URL(input, base);
  } catch {
    throw new ArgumentError('Expected a Douyin video ID or HTTPS URL');
  }
  if (
    url.protocol !== 'https:' ||
    !ALLOWED_HOSTS.has(url.hostname) ||
    url.port ||
    url.username ||
    url.password
  ) {
    throw new ArgumentError('Only HTTPS Douyin share/video URLs are supported');
  }
  return url;
}

export function extractVideoId(input) {
  const text = String(input ?? '').trim();
  if (ID_RE.test(text)) return text;
  const url = trustedUrl(text);
  if (url.hostname === 'v.douyin.com') return '';
  const pathId = url.pathname.match(/^\/(?:share\/)?(?:video|note)\/(\d{16,20})\/?$/)?.[1];
  const modalId = url.searchParams.get('modal_id');
  return pathId || (ID_RE.test(modalId ?? '') ? modalId : '');
}

async function resolveToId(input) {
  const text = String(input ?? '').trim();
  let id = extractVideoId(text);
  if (id) return id;
  let url = trustedUrl(text);
  if (url.hostname !== 'v.douyin.com') {
    throw new ArgumentError(`No video ID found in Douyin URL: ${text}`);
  }
  const visited = new Set();
  for (let hop = 0; hop < 6; hop++) {
    if (visited.has(url.href)) {
      throw new CommandExecutionError('Douyin share URL redirect loop');
    }
    visited.add(url.href);
    let res;
    try {
      res = await fetch(url.href, {
        redirect: 'manual',
        signal: AbortSignal.timeout(10000),
      });
      await res.body?.cancel();
    } catch (error) {
      throw new CommandExecutionError(
        `Douyin share URL request failed: ${error instanceof Error ? error.message : String(error)}`,
      );
    }
    if (![301, 302, 303, 307, 308].includes(res.status)) {
      throw new CommandExecutionError(`Douyin share URL did not redirect (HTTP ${res.status})`);
    }
    const location = res.headers.get('location');
    if (!location) {
      throw new CommandExecutionError('Douyin share redirect missing Location header');
    }
    url = trustedUrl(location, url);
    id = extractVideoId(url.href);
    if (id) return id;
  }
  throw new CommandExecutionError('Douyin share URL exceeded six redirects');
}

function unwrapEvaluateResult(payload) {
  if (
    payload &&
    !Array.isArray(payload) &&
    typeof payload === 'object' &&
    'session' in payload &&
    'data' in payload
  ) {
    return payload.data;
  }
  return payload;
}

function isAuthLikeError(code, message) {
  const text = String(message ?? '');
  return (
    code === 401 ||
    code === 403 ||
    /login|cookie|auth|captcha|verify|forbidden|permission|登录|登陆|权限|验证|验证码/i.test(text)
  );
}

function fmtTime(ts) {
  if (!ts) return '';
  try {
    return new Date(Number(ts) * 1000).toISOString().slice(0, 19).replace('T', ' ');
  } catch {
    return String(ts);
  }
}

function normalizeLimit(raw) {
  const n = Number(raw);
  if (!Number.isFinite(n)) return DEFAULT_LIMIT;
  return Math.min(MAX_LIMIT, Math.max(1, Math.round(n)));
}

cli({
  site: 'douyin',
  name: 'comments',
  access: 'read',
  description: '获取单条抖音视频的热门评论（只读）',
  domain: 'www.douyin.com',
  strategy: Strategy.COOKIE,
  browser: true,
  example: 'opencli douyin comments "https://www.douyin.com/video/7707934332022787343" --limit 20',
  args: [
    {
      name: 'target',
      type: 'string',
      required: true,
      positional: true,
      help: '分享短链 / 视频链接 / 纯数字 aweme_id',
    },
    {
      name: 'limit',
      type: 'int',
      default: DEFAULT_LIMIT,
      help: `返回评论条数（默认 ${DEFAULT_LIMIT}，最大 ${MAX_LIMIT}）`,
    },
  ],
  columns: ['index', 'cid', 'author', 'text', 'digg_count', 'reply_count', 'created', 'ip_label'],
  func: async (page, kwargs) => {
    const target = String(kwargs.target ?? '').trim();
    if (!target) {
      throw new ArgumentError('douyin comments 需要 <分享短链/链接/ID>');
    }
    const id = await resolveToId(target);
    if (!id) {
      throw new ArgumentError(`没能从输入里解析出视频 ID: ${target}`);
    }
    const limit = normalizeLimit(kwargs.limit);

    await page.goto(`https://www.douyin.com/video/${id}`);
    await page.wait({ time: 2 });

    const params = new URLSearchParams({
      aweme_id: id,
      count: String(limit),
      cursor: '0',
      aid: '6383',
    });
    const apiUrl = `https://www.douyin.com/aweme/v1/web/comment/list/?${params.toString()}`;
    const js = `
      (async () => {
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 30000);
        try {
          const res = await fetch(${JSON.stringify(apiUrl)}, {
            method: 'GET',
            credentials: 'include',
            signal: controller.signal,
            headers: {
              'Content-Type': 'application/json',
              'referer': 'https://www.douyin.com/'
            }
          });
          const text = await res.text();
          if (!text.trim()) return res.ok ? null : { status_code: res.status, status_msg: 'Empty response body' };
          try {
            const data = JSON.parse(text);
            if (!res.ok) return { status_code: res.status, status_msg: data?.status_msg || data?.message || 'HTTP request failed' };
            return data;
          } catch (err) {
            return { status_code: res.ok ? -2 : res.status, status_msg: 'JSON parse failed: ' + text.slice(0, 300) };
          }
        } catch (err) {
          return { status_code: -1, status_msg: String(err && err.message || err) };
        } finally {
          clearTimeout(timer);
        }
      })()
    `;

    let result;
    try {
      result = unwrapEvaluateResult(await page.evaluate(js));
    } catch (error) {
      throw new CommandExecutionError(
        `Douyin comments API request failed: ${error instanceof Error ? error.message : String(error)}`,
      );
    }

    if (result == null) {
      throw new EmptyResultError('douyin comments', `No response body for video ${id}`);
    }
    if (Array.isArray(result) || typeof result !== 'object') {
      throw new CommandExecutionError('Malformed response from Douyin comments API');
    }
    if ('status_code' in result && result.status_code !== 0) {
      const code = result.status_code;
      const msg = result.status_msg ?? result.message ?? 'unknown error';
      if (isAuthLikeError(code, msg)) {
        throw new AuthRequiredError('www.douyin.com', `Douyin comments auth error ${code}: ${msg}`);
      }
      throw new CommandExecutionError(`Douyin comments API error ${code}: ${msg}`);
    }

    const items = Array.isArray(result.comments) ? result.comments.slice(0, limit) : [];
    if (items.length === 0) {
      throw new EmptyResultError('douyin comments', `No comments returned for video ${id}`);
    }

    return items.map((c, idx) => ({
      index: idx + 1,
      cid: String(c?.cid ?? ''),
      author: String(c?.user?.nickname ?? ''),
      text: String(c?.text ?? '').replace(/\s+/g, ' ').trim(),
      digg_count: Number(c?.digg_count ?? 0),
      reply_count: Number(c?.reply_comment_total ?? 0),
      created: fmtTime(c?.create_time),
      ip_label: String(c?.ip_label ?? ''),
    }));
  },
});
