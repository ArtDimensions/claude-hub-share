import { hex, namedMachine, readBody, safeEqual, verifySlack } from "./slack";

export { Router } from "./router";

type SlackBody = {
  type?: string;
  challenge?: string;
  event?: { type?: string; channel?: string; ts?: string; thread_ts?: string; text?: string };
};

// 🔒 紀錄只寫頻道與結果，不寫訊息內容
const log = (o: Record<string, unknown>) => console.log(JSON.stringify(o));
const text = (body: string, status: number) => new Response(body, { status });

async function slackEvents(request: Request, env: Env): Promise<Response> {
  const raw = await readBody(request);
  if (!raw) return text("too large", 413);
  if (!(await verifySlack(request, raw, env.SLACK_SIGNING_SECRET))) return text("bad signature", 401);
  const payload = new TextDecoder().decode(raw);
  let body: SlackBody;
  try {
    body = JSON.parse(payload) as SlackBody;
  } catch {
    return text("bad json", 400);
  }
  if (body.type === "url_verification") return Response.json({ challenge: body.challenge });
  const e = body.event;
  if (body.type !== "event_callback" || e?.type !== "app_mention" || !e.channel || !e.ts) return text("ignored", 200);

  // 進了佇列才回 200；出錯就讓 Slack 重送
  const out = await env.ROUTER.getByName("main").enqueue({
    channel: e.channel,
    ts: e.ts,
    thread: e.thread_ts ?? e.ts,
    named: namedMachine(e.text ?? ""),
    payload,
  });
  log({ at: "event", channel: e.channel, ts: e.ts, ...out });
  return text("ok", 200);
}

async function connect(request: Request, env: Env): Promise<Response> {
  if (request.headers.get("upgrade")?.toLowerCase() !== "websocket") return text("expected websocket", 426);
  const key = /^Bearer ([\w-]{32,128})$/.exec(request.headers.get("authorization") ?? "")?.[1];
  const digest = key ? hex(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(key))) : "";
  const machine = digest && Object.entries(env.MACHINES as Record<string, string>).find(([, hash]) => safeEqual(hash.toLowerCase(), digest))?.[0];
  if (!machine) return text("unauthorized", 401);
  log({ at: "connect", machine });
  const inner = new Request(request);
  inner.headers.delete("authorization");
  inner.headers.set("x-machine", machine); // 覆寫，不採用外面送來的值
  inner.headers.set("x-machine-hash", digest);
  return env.ROUTER.getByName("main").fetch(inner);
}

export default {
  async fetch(request, env): Promise<Response> {
    const { pathname } = new URL(request.url);
    try {
      if (pathname === "/slack/events" && request.method === "POST") return await slackEvents(request, env);
      if (pathname === "/connect") return await connect(request, env);
      return text("not found", 404);
    } catch (err) {
      console.error(JSON.stringify({ at: "error", path: pathname, name: err instanceof Error ? err.name : "unknown" }));
      return text("error", 500);
    }
  },
} satisfies ExportedHandler<Env>;
