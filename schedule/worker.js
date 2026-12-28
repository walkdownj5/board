// Cloudflare Worker: the same dispatch, with no machine to keep awake.
//
// The free tier covers this comfortably and its cron triggers are reliable,
// which is the entire point -- see dispatch.sh for the measurements that
// made this necessary.
//
// Deploy
//   1. wrangler init board-scheduler  (or paste this in the dashboard)
//   2. wrangler secret put GH_DISPATCH_TOKEN
//        a fine-grained token, Actions read and write, this repo only
//   3. wrangler.toml:
//        [triggers]
//        crons = ["*/20 * * * *"]
//   4. wrangler deploy
//
// A GET on the worker's URL dispatches once and reports back, which is a
// convenient way to confirm the token works before trusting the cron.

const REPO = "walkdownj5/board";
const WORKFLOW = "scan.yml";
const REF = "main";

async function dispatch(env) {
  const url =
    `https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches`;
  const res = await fetch(url, {
    method: "POST",
    headers: {
      "Accept": "application/vnd.github+json",
      "Authorization": `Bearer ${env.GH_DISPATCH_TOKEN}`,
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "board-scheduler",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ ref: REF }),
  });
  // 204 is success and carries no body.
  return { ok: res.status === 204, status: res.status,
           body: res.status === 204 ? "" : await res.text() };
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(dispatch(env).then((r) => {
      if (!r.ok) console.error("dispatch failed", r.status, r.body);
    }));
  },
  async fetch(request, env) {
    const r = await dispatch(env);
    return new Response(
      r.ok ? "dispatched\n" : `failed ${r.status}: ${r.body}\n`,
      { status: r.ok ? 200 : 502 },
    );
  },
};
