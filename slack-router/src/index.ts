import { APP, CHANNEL_ID, claims, signedBy, STAMP } from "./apps";
import { hex, namedMachine, readBody } from "./slack";

export { Router } from "./router";

type SlackBody = {
  type?: string;
  challenge?: string;
  api_app_id?: unknown;
  event?: { type?: string; channel?: string; ts?: string; thread_ts?: string; text?: string };
};

// 🔒 紀錄只寫頻道與結果，不寫訊息內容
const log = (o: Record<string, unknown>) => console.log(JSON.stringify(o));
const text = (body: string, status: number) => new Response(body, { status });

async function slackEvents(request: Request, env: Env): Promise<Response> {
  const raw = await readBody(request);
  if (!raw) return text("too large", 413);
  const signer = await signedBy(request, raw, env);
  if (signer === null) return text("bad signature", 401);
  const payload = new TextDecoder().decode(raw);
  let body: SlackBody;
  try {
    body = JSON.parse(payload) as SlackBody;
  } catch {
    return text("bad json", 400);
  }
  if (body.type === "url_verification") return Response.json({ challenge: body.challenge });
  const claimed = body.api_app_id;
  const wrongApp = () => {
    // 🔧 密鑰名稱的 App ID 打錯時，Slack 那邊照樣顯示 Verified；不記下來就查不出為什麼收不到
    log({ at: "wrong app", signer: signer || "first", app: typeof claimed === "string" && APP.test(claimed) ? claimed : null });
    return text("wrong app", 401);
  };
  if (!claims(signer, claimed, env)) return wrongApp();
  const e = body.event;
  if (body.type !== "event_callback" || e?.type !== "app_mention" || !e.channel || !e.ts) return text("ignored", 200);
  const thread = e.thread_ts ?? e.ts;
  if (!CHANNEL_ID.test(e.channel) || !STAMP.test(e.ts) || !STAMP.test(thread)) return text("bad event", 400);

  // 進了佇列才回 200；出錯就讓 Slack 重送
  const out = await env.ROUTER.getByName("main").enqueue({
    app: claimed,
    first: !signer,
    channel: e.channel,
    ts: e.ts,
    thread,
    named: namedMachine(e.text ?? ""),
    payload,
  });
  if (out.status === "wrong app") return wrongApp();
  log({ at: "event", app: claimed, channel: e.channel, ts: e.ts, ...out });
  return text("ok", 200);
}

/** 🔒 電腦的金鑰只在這裡經過，往後都用它的 SHA-256。 */
async function keyHash(request: Request): Promise<string | null> {
  const key = /^Bearer ([\w-]{32,128})$/.exec(request.headers.get("authorization") ?? "")?.[1];
  return key ? hex(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(key))) : null;
}

/** 新電腦申請接上；要有人在管理頁允許才會生效。已經接上的就回它的名字。 */
async function join(request: Request, env: Env): Promise<Response> {
  const hash = await keyHash(request);
  if (!hash) return text("unauthorized", 401);
  if (Number(request.headers.get("content-length") ?? Infinity) > 2000) return text("too large", 413);
  const body = await request.json<{ os?: unknown; label?: unknown; invite?: unknown } | null>().catch(() => null);
  return Response.json(await env.ROUTER.getByName("main").join(hash, body?.os === "mac" ? "mac" : "windows", body?.label, String(body?.invite ?? "")));
}

/** 電腦上的 AI 用的入口。能做什麼由 Router 決定；🔒 名單、頻道的新增與移除在那裡只會變成等人同意的提案。 */
async function board(request: Request, env: Env): Promise<Response> {
  const hash = await keyHash(request);
  if (!hash) return text("unauthorized", 401);
  if (Number(request.headers.get("content-length") ?? Infinity) > 20_000) return text("too large", 413);
  const body = await request.json<Record<string, unknown> | null>().catch(() => null);
  if (typeof body !== "object" || body === null || Array.isArray(body)) return text("bad json", 400);
  const out = await env.ROUTER.getByName("main").board(hash, body);
  if (!out) return text("unauthorized", 401);
  return Response.json(out, { status: "ok" in out && !out.ok ? 422 : 200 });
}

async function connect(request: Request, env: Env): Promise<Response> {
  if (request.headers.get("upgrade")?.toLowerCase() !== "websocket") return text("expected websocket", 426);
  const hash = await keyHash(request);
  if (!hash) return text("unauthorized", 401);
  const inner = new Request(request);
  inner.headers.delete("authorization");
  inner.headers.set("x-machine-hash", hash); // 覆寫，不採用外面送來的值
  return env.ROUTER.getByName("main").fetch(inner);
}

export default {
  async fetch(request, env): Promise<Response> {
    const { pathname } = new URL(request.url);
    try {
      if (pathname === "/slack/events" && request.method === "POST") return await slackEvents(request, env);
      if (pathname === "/join" && request.method === "POST") return await join(request, env);
      if (pathname === "/board" && request.method === "POST") return await board(request, env);
      if (pathname === "/connect") return await connect(request, env);
      return text("not found", 404);
    } catch (err) {
      console.error(JSON.stringify({ at: "error", path: pathname, name: err instanceof Error ? err.name : "unknown" }));
      return text("error", 500);
    }
  },
} satisfies ExportedHandler<Env>;
