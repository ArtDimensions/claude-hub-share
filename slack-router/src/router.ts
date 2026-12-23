import { DurableObject } from "cloudflare:workers";

const DAY = 86_400_000;
const THREAD_DAYS = 30;
const MAX_CHANNELS = 200;
const UNCLAIMED = ""; // 還沒有電腦登記這個頻道
// 只留一小時：夠新頻道等到電腦回報，又不會在停用很久的頻道重開時湧出舊訊息
const UNCLAIMED_MS = 3_600_000;

export interface Incoming {
  channel: string;
  ts: string;
  thread: string;
  named: string | null;
  payload: string;
}

type Attachment = { machine: string; hash: string; ready: boolean };
type MessageRow = { id: number; payload: string; created: number };

const count = (cursor: SqlStorageCursor<{ n: number }>) => cursor.one().n;

/**
 * 🎯 整個 Slack App 共用一個 Router：去重、討論串歸屬、佇列要看同一份資料，一天只有幾百則，不需要拆。
 * 訊息先寫進佇列才回 Slack，電腦確認收下才刪；同一則可能送兩次，由電腦端去重。
 */
export class Router extends DurableObject<Env> {
  private sql = this.ctx.storage.sql;

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    this.sql.exec(`
      CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, machine TEXT NOT NULL, channel TEXT NOT NULL, thread TEXT NOT NULL,
        named TEXT, payload TEXT NOT NULL, created INTEGER NOT NULL, sent INTEGER NOT NULL DEFAULT 0);
      CREATE INDEX IF NOT EXISTS messages_machine ON messages (machine, id);
      CREATE TABLE IF NOT EXISTS seen (key TEXT PRIMARY KEY, at INTEGER NOT NULL) WITHOUT ROWID;
      CREATE TABLE IF NOT EXISTS threads (key TEXT PRIMARY KEY, machine TEXT NOT NULL, at INTEGER NOT NULL) WITHOUT ROWID;
      CREATE TABLE IF NOT EXISTS claims (
        channel TEXT NOT NULL, machine TEXT NOT NULL, since INTEGER NOT NULL, PRIMARY KEY (channel, machine)) WITHOUT ROWID;
      CREATE TABLE IF NOT EXISTS expired (machine TEXT PRIMARY KEY, n INTEGER NOT NULL) WITHOUT ROWID;
      CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
    `);
    this.sql.exec("INSERT OR IGNORE INTO meta (key, value) VALUES ('store', ?)", crypto.randomUUID());
    // 心跳由平台直接回，不會叫醒這個物件，也不計執行時間
    ctx.setWebSocketAutoResponse(new WebSocketRequestResponsePair("ping", "pong"));
  }

  /** 收一則訊息：去重 → 選電腦 → 進佇列 → 對方在線就馬上送。中間沒有 await，寫入會一起成功或一起失敗。 */
  async enqueue(m: Incoming): Promise<{ status: "queued" | "duplicate" | "unclaimed"; machine?: string; online?: boolean }> {
    const now = Date.now();
    const key = `${m.channel}:${m.ts}`;
    if (count(this.sql.exec("SELECT COUNT(*) AS n FROM seen WHERE key = ?", key))) return { status: "duplicate" };
    this.sql.exec("INSERT INTO seen (key, at) VALUES (?, ?)", key, now);
    // 還沒有電腦登記的頻道先留著：可能剛新增頻道、電腦還沒回報
    const machine = this.pick(m.channel, m.thread, m.named) ?? UNCLAIMED;
    const { id } = this.sql
      .exec<{ id: number }>(
        "INSERT INTO messages (machine, channel, thread, named, payload, created) VALUES (?, ?, ?, ?, ?, ?) RETURNING id",
        machine, m.channel, m.thread, m.named, m.payload, now,
      )
      .one();
    let online = false;
    if (machine) {
      this.remember(m.channel, m.thread, machine);
      online = this.send(machine, [{ id, payload: m.payload, created: now }]);
    }
    // 🔧 佇列空的時候鬧鐘排在一天後，有新信要往前調，不然沒處理成功的信會等一天才重送
    const due = now + this.resendMs();
    const alarm = await this.ctx.storage.getAlarm();
    if (alarm === null || alarm > due) await this.ctx.storage.setAlarm(due);
    return machine ? { status: "queued", machine, online } : { status: "unclaimed" };
  }

  private known(machine: string): string | undefined {
    const all = this.env.MACHINES as Record<string, string>;
    return Object.hasOwn(all, machine) ? all[machine]?.toLowerCase() : undefined;
  }

  /** 由上而下：訊息指定 → 同一討論串上次那台 → 最早登記這個頻道的那台。只在有登記該頻道的電腦裡選。 */
  private pick(channel: string, thread: string, named: string | null): string | null {
    const claimed = this.sql
      .exec<{ machine: string }>("SELECT machine FROM claims WHERE channel = ? ORDER BY since, machine", channel)
      .toArray()
      .map((r) => r.machine)
      .filter((name) => this.known(name)); // 已撤銷的電腦不再分到訊息
    if (named && claimed.includes(named)) return named;
    const last = this.sql
      .exec<{ machine: string }>("SELECT machine FROM threads WHERE key = ?", `${channel}:${thread}`)
      .toArray()[0]?.machine;
    if (last && claimed.includes(last)) return last;
    return claimed[0] ?? null;
  }

  private remember(channel: string, thread: string, machine: string): void {
    this.sql.exec("INSERT OR REPLACE INTO threads (key, machine, at) VALUES (?, ?, ?)", `${channel}:${thread}`, machine, Date.now());
  }

  /** 🔒 連線建立後金鑰可能被撤銷或換掉，每次收送都重新核對，不符就斷線。 */
  private trusted(ws: WebSocket): Attachment | null {
    const a = ws.deserializeAttachment() as Attachment | null;
    if (a && this.known(a.machine) === a.hash) return a;
    ws.close(4001, "revoked");
    return null;
  }

  private send(machine: string, rows: MessageRow[]): boolean {
    const ws = this.ctx.getWebSockets(machine).find((s) => s.readyState === WebSocket.OPEN && this.trusted(s)?.ready);
    if (!ws) return false;
    try {
      for (const r of rows) {
        ws.send(JSON.stringify({ type: "event", id: r.id, queued_at: r.created / 1000, payload: JSON.parse(r.payload) }));
        this.sql.exec("UPDATE messages SET sent = ? WHERE id = ?", Date.now(), r.id);
      }
      return true;
    } catch {
      return false; // 剛好斷線：信還在佇列，重連時會再送
    }
  }

  /** 只有 Worker 驗過金鑰才會呼叫；電腦名稱與識別碼由 Worker 填。 */
  async fetch(request: Request): Promise<Response> {
    const machine = request.headers.get("x-machine");
    const hash = request.headers.get("x-machine-hash");
    if (!machine || !hash) return new Response(null, { status: 400 });
    for (const old of this.ctx.getWebSockets(machine)) old.close(4000, "replaced"); // 一台只留最新的連線
    const { 0: client, 1: server } = new WebSocketPair();
    this.ctx.acceptWebSocket(server, [machine]);
    server.serializeAttachment({ machine, hash, ready: false } satisfies Attachment);
    return new Response(null, { status: 101, webSocket: client });
  }

  async webSocketMessage(ws: WebSocket, raw: string | ArrayBuffer): Promise<void> {
    const who = this.trusted(ws);
    if (!who) return;
    const { machine } = who;
    let msg: { type?: unknown; id?: unknown; n?: unknown; channels?: unknown } | null;
    try {
      msg = JSON.parse(typeof raw === "string" ? raw : "null");
    } catch {
      return;
    }
    if (typeof msg !== "object" || msg === null) return;
    if (msg.type === "ack" && Number.isSafeInteger(msg.id)) {
      this.sql.exec("DELETE FROM messages WHERE id = ? AND machine = ?", msg.id as number, machine); // 只能刪自己的
    } else if (msg.type === "expired_ack" && Number.isSafeInteger(msg.n)) {
      this.sql.exec("UPDATE expired SET n = n - ? WHERE machine = ?", msg.n as number, machine);
      this.sql.exec("DELETE FROM expired WHERE n <= 0");
    } else if (msg.type === "hello" && Array.isArray(msg.channels) && ws.readyState === WebSocket.OPEN) {
      // ⚠️ 被新連線取代、正在關閉的舊連線也可能送來遲到的 hello，不能讓它蓋掉新的頻道清單
      try {
        this.hello(ws, who, msg.channels.filter((c): c is string => typeof c === "string" && /^[A-Z0-9]{3,32}$/.test(c)));
      } catch (err) {
        console.error(JSON.stringify({ at: "hello", machine, name: err instanceof Error ? err.name : "unknown" }));
        ws.close(1011, "retry"); // 讓電腦重連再來一次，不要停在「連著但收不到」
      }
    }
  }

  private hello(ws: WebSocket, who: Attachment, channels: string[]): void {
    const { machine } = who;
    this.claim(machine, channels);
    const expired = this.sql.exec<{ n: number }>("SELECT n FROM expired WHERE machine = ?", machine).toArray()[0]?.n ?? 0;
    const rows = this.sql.exec<MessageRow>("SELECT id, payload, created FROM messages WHERE machine = ? ORDER BY id", machine).toArray();
    ws.serializeAttachment({ ...who, ready: true } satisfies Attachment);
    // store：佇列重建後編號會從頭來，電腦靠它分辨是不是同一份佇列
    const store = this.sql.exec<{ value: string }>("SELECT value FROM meta WHERE key = 'store'").one().value;
    ws.send(JSON.stringify({ type: "ready", store, queued: rows.length, expired }));
    this.send(machine, rows);
  }

  /** 電腦連上時回報自己收哪些頻道，雲端不必另外維護一份對照表。 */
  private claim(machine: string, channels: string[]): void {
    const want = new Set(channels.slice(0, MAX_CHANNELS));
    const have = this.sql.exec<{ channel: string }>("SELECT channel FROM claims WHERE machine = ?", machine).toArray();
    for (const { channel } of have) {
      if (!want.delete(channel)) this.sql.exec("DELETE FROM claims WHERE machine = ? AND channel = ?", machine, channel);
    }
    for (const channel of want) this.sql.exec("INSERT INTO claims (channel, machine, since) VALUES (?, ?, ?)", channel, machine, Date.now());

    // 還沒有主人的信，以及留給已撤銷電腦的信，現在有人收就重新分配
    const orphans = this.sql
      .exec<{ id: number; machine: string; channel: string; thread: string; named: string | null }>(
        "SELECT id, machine, channel, thread, named FROM messages WHERE machine <> ? ORDER BY id", machine)
      .toArray()
      .filter((r) => !this.known(r.machine));
    for (const r of orphans) {
      const next = this.pick(r.channel, r.thread, r.named);
      if (!next) continue;
      this.sql.exec("UPDATE messages SET machine = ?, sent = 0 WHERE id = ?", next, r.id);
      this.remember(r.channel, r.thread, next);
    }
  }

  private resendMs(): number {
    return Math.max(1, Number(this.env.RESEND_SECONDS) || 300) * 1000;
  }

  /** 清過期、重送沒確認的。佇列空了就改成一天醒一次，直到沒有東西要清。 */
  async alarm(): Promise<void> {
    const now = Date.now();
    const keep = (Number(this.env.RETENTION_DAYS) || 7) * DAY;
    // 過期的要讓那台電腦知道少了幾則，不能無聲消失
    const gone = this.sql
      .exec<{ machine: string }>(
        "DELETE FROM messages WHERE created < ? OR (machine = ? AND created < ?) RETURNING machine",
        now - keep, UNCLAIMED, now - Math.min(keep, UNCLAIMED_MS),
      )
      .toArray();
    for (const { machine } of gone) {
      if (!this.known(machine)) continue;
      this.sql.exec("INSERT INTO expired (machine, n) VALUES (?, 1) ON CONFLICT (machine) DO UPDATE SET n = n + 1", machine);
    }
    if (gone.length) console.warn(JSON.stringify({ at: "expired", count: gone.length }));
    this.sql.exec("DELETE FROM seen WHERE at < ?", now - keep - DAY);
    this.sql.exec("DELETE FROM threads WHERE at < ?", now - THREAD_DAYS * DAY);

    for (const machine of Object.keys(this.env.MACHINES)) {
      this.send(
        machine,
        this.sql
          .exec<MessageRow>("SELECT id, payload, created FROM messages WHERE machine = ? AND sent <= ? ORDER BY id", machine, now - this.resendMs())
          .toArray(),
      );
    }
    const left = count(this.sql.exec("SELECT COUNT(*) AS n FROM messages"));
    const rest = count(this.sql.exec("SELECT (SELECT COUNT(*) FROM seen) + (SELECT COUNT(*) FROM threads) AS n"));
    if (left || rest) await this.ctx.storage.setAlarm(now + (left ? this.resendMs() : DAY));
  }
}
