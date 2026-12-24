import type { Router, Saved } from "../../src/router";
import type { ChannelInput } from "../../src/settings";
import releases from "../releases.json";
import page from "./page.html";

const MAX_BODY = 100_000;

const json = (body: unknown, status = 200) => Response.json(body, { status, headers: { "cache-control": "no-store" } });

const DENIED = `<!DOCTYPE html><html lang="zh-Hant-TW"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>不能開啟</title>
<body style="font:16px/1.7 system-ui,sans-serif;max-width:34em;margin:15vh auto;padding:0 20px"><h1 style="font-size:22px">這個帳號不能開啟管理頁</h1>
<p>請用管理者的帳號登入。</p>`;

function html(body: string, status = 200): Response {
  const nonce = crypto.randomUUID();
  return new Response(body.replaceAll("__NONCE__", nonce), {
    status,
    headers: {
      "content-type": "text/html; charset=utf-8",
      "cache-control": "no-store",
      "content-security-policy":
        `default-src 'none'; script-src 'nonce-${nonce}'; style-src 'unsafe-inline'; connect-src 'self'; img-src data:; ` +
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
      "x-content-type-options": "nosniff",
      "referrer-policy": "no-referrer",
    },
  });
}

/**
 * 🔒 兩道都要過：Cloudflare Access 驗過登入（沒開 Access 時 ctx.access 不存在），而且 email 在名單上。
 * 名單是空的就全部擋掉，所以忘了設定時不會變成公開。
 */
async function admin(env: Env, ctx: ExecutionContext): Promise<string | null> {
  const email = (await ctx.access?.getIdentity())?.email?.trim().toLowerCase();
  const allowed = (env.ADMIN_EMAILS ?? "").toLowerCase().split(",").map((e) => e.trim()).filter(Boolean);
  return email && allowed.includes(email) ? email : null;
}

/** 🔒 登入靠 cookie，所以寫入要擋別的網站代送：同源，而且是 JSON（跨站送 JSON 會先被瀏覽器攔下來問）。 */
const fromOurPage = (request: Request, url: URL) =>
  request.headers.get("origin") === url.origin && request.headers.get("content-type")?.split(";")[0] === "application/json";

async function body(request: Request): Promise<Record<string, unknown> | null> {
  if (Number(request.headers.get("content-length") ?? MAX_BODY + 1) > MAX_BODY) return null;
  try {
    const value: unknown = await request.json();
    return typeof value === "object" && value !== null && !Array.isArray(value) ? (value as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

async function write(path: string, b: Record<string, unknown>, router: DurableObjectStub<Router>, who: string): Promise<Saved | null> {
  switch (path) {
    case "/api/channel": // 內容由 Router 逐欄檢查
      return router.saveChannel({ ...b, version: typeof b.version === "number" ? b.version : null } as ChannelInput, who);
    case "/api/assign":
      return router.assign(
        { channel: String(b.channel), machine: String(b.machine), session: typeof b.session === "string" ? b.session : undefined, inbox: typeof b.inbox === "string" ? b.inbox : undefined }, who);
    case "/api/proposal":
      return router.decide(Number(b.id), b.ok === true, who);
    case "/api/enabled":
      return router.setEnabled(String(b.channel), b.enabled === true, who);
    case "/api/remove":
      return router.removeChannel(String(b.channel), who);
    case "/api/machine/invite":
      return router.invite();
    case "/api/machine/allow":
      return router.allowMachine(String(b.hash), typeof b.replace === "string" ? b.replace : null, String(b.label), who);
    case "/api/machine/deny":
      return router.denyMachine(String(b.hash), who);
    case "/api/machine/paused":
      return router.pauseMachine(String(b.name), b.paused === true, who);
    case "/api/machine/remove":
      return router.removeMachine(String(b.name), who);
    case "/api/threshold":
      return router.setThreshold(b.machine as string, Number(b.percent), who);
    default:
      return null;
  }
}

export default {
  async fetch(request, env, ctx): Promise<Response> {
    const url = new URL(request.url);
    const api = url.pathname.startsWith("/api/");
    try {
      const who = await admin(env, ctx);
      if (!who) return api ? json({ error: "請重新登入" }, 403) : html(DENIED, 403);
      const router = env.ROUTER.getByName("main") as DurableObjectStub<Router>;
      if (request.method === "GET" && url.pathname === "/") return html(page);
      if (request.method === "GET" && url.pathname === "/api/state") return json({ ...(await router.overview()), releases, repo: env.REPO });
      if (request.method === "POST" && api) {
        if (!fromOurPage(request, url)) return json({ error: "不接受這個來源" }, 403);
        const b = await body(request);
        if (!b) return json({ error: "格式不對" }, 400);
        const saved = await write(url.pathname, b, router, who);
        if (saved) return json(saved, saved.ok ? 200 : 422);
      }
      return json({ error: "沒有這個頁面" }, 404);
    } catch (err) {
      console.error(JSON.stringify({ at: "error", path: url.pathname, name: err instanceof Error ? err.name : "unknown" }));
      return json({ error: "雲端暫時沒有回應" }, 500);
    }
  },
} satisfies ExportedHandler<Env>;
