/* Big-A 外部定时器（Cloudflare Worker）
 *
 * 作用：绕开 GitHub Actions schedule 白天被大面积丢弃的问题，由 Cloudflare
 * 按 cron 主动调 workflow_dispatch，盘中数据才能在 10 分钟粒度上准时。
 *
 * 两个入口：
 * - scheduled：Cron Trigger 触发，固定跑 score 档
 * - fetch：浏览器/手机直接打开即可手动触发，支持 ?stage=warmup|score|close|val|sent
 *   （把它加到主屏当「立即刷新数据」按钮用）
 *
 * 需要的 Secret：GH_TOKEN = 仅 Actions:write 的 fine-grained PAT
 */
const REPO = 'chuanwudi46-ops/Big-A';
const WF = 'daily.yml';
const STAGES = ['warmup', 'score', 'close', 'val', 'sent'];

async function dispatch(env, stage) {
  if (!STAGES.includes(stage)) {
    return json({ ok: false, error: `bad stage: ${stage}`, allowed: STAGES }, 400);
  }
  const r = await fetch(
    `https://api.github.com/repos/${REPO}/actions/workflows/${WF}/dispatches`,
    {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${env.GH_TOKEN}`,
        Accept: 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
        'Content-Type': 'application/json',
        'User-Agent': 'biga-cron',
      },
      body: JSON.stringify({ ref: 'main', inputs: { stage } }),
    },
  );
  // GitHub dispatch 成功返回 204 且无 body
  const body = r.status === 204 ? '' : (await r.text()).slice(0, 300);
  return json({ ok: r.ok, stage, status: r.status, at: new Date().toISOString(), body },
    r.ok ? 200 : 502);
}

function json(o, status = 200) {
  return new Response(JSON.stringify(o), {
    status,
    headers: { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' },
  });
}

export default {
  async fetch(req, env) {
    const u = new URL(req.url);
    const stage = u.searchParams.get('stage') || 'score';
    return dispatch(env, stage);
  },
  async scheduled(_ev, env) {
    await dispatch(env, 'score');
  },
};
