import { DurableObject } from "cloudflare:workers";
import { APP, ownSecrets, SLOT, splitSlot } from "./apps";
import { line, MAX_APPS, PARTS, people, readPart, SESSION } from "./settings";
import { hex, safeEqual } from "./slack";
import type { Blocked, ChannelInput, Inbox, LocalChannel, Part, People, PersonState, Report, Session, Version } from "./settings";

const DAY = 86_400_000;
const THREAD_DAYS = 30;
const MAX_CHANNELS = 200;
const UNCLAIMED = ""; // 還沒有電腦登記這個頻道
// 只留一小時：夠新頻道等到電腦回報，又不會在停用很久的頻道重開時湧出舊訊息
const UNCLAIMED_MS = 3_600_000;
const MAX_REPORT = 200_000; // 字元
const KEEP_CHANGES = 200;
// 電腦每 30 秒一次心跳；睡著或斷網時連線可能還掛著，超過這個時間就不算在線
const ONLINE_MS = 90_000;

// 申請接上的電腦每 5 秒問一次；停了十分鐘就當它不等了
const JOIN_MS = 600_000;
const INVITE_MS = 3_600_000;
const MAX_MACHINES = 20;
// 電腦要在這段時間內回答「這個 session 用哪個收件匣」
const TAKE_MS = 8_000;
const MAX_PROPOSALS = 10; // 每台電腦各算各的，一台塞滿不會擋到別台

export type Os = Version["os"];

export interface Incoming {
  /** 哪個 App 送的；大門驗過簽章 */
  app: string;
  /** 是不是用第一把密鑰簽的 */
  first: boolean;
  channel: string;
  ts: string;
  thread: string;
  named: string | null;
  payload: string;
}

/** 不用全域的 Env：管理頁是另一個 Worker，也要引用這個類別的型別。 */
export type RouterEnv = { SLACK_SIGNING_SECRET: string; MACHINES: Record<string, string>; RETENTION_DAYS: string; RESEND_SECONDS: string };

/** 在管理頁設定過的頻道。設定跟著每則訊息送到電腦，電腦不必另外同步。 */
export interface Channel {
  /** 頻道 ID；第一個以外的 App 前面加「App ID:」（見 apps.ts） */
  channel: string;
  name: string;
  machine: string;
  inbox: string;
  enabled: boolean;
  people: People;
  version: number;
}

export type Saved = { ok: true } | { ok: false; field: "channel" | "name" | "inbox" | "people" | "limit" | "machine" | null; error: string };

export interface Overview {
  /** 等著允許的電腦。label 是那台自己報的名字，不能當成身分。 */
  joins: { hash: string; os: Os; label: string; at: number }[];
  machines: { name: string; hash: string; label: string | null; paused: boolean; threshold: number | null; version: Version | null; online: boolean; seen: number | null; receiving: boolean; apps: Report["apps"]; inboxes: Inbox[]; sessions: Session[] | null; usage: Report["usage"]; blocked: Blocked }[];
  /** here：機器人在不在這個頻道，看不出來是 null */
  channels: (Channel & { app: string; queued: number; here: boolean | null })[];
  /** 每個機器人：key 是頻道名稱前面的那段（第一個是空字串）；secret 是雲端有沒有它的密鑰 */
  apps: { key: string; id: string | null; name: string | null; secret: boolean; machines: string[] }[];
  /** 機器人已經在裡面、還沒設定的頻道 */
  rooms: { channel: string; app: string; name: string; machines: string[] }[];
  /** 機器人（key 同 apps）→ 自動列出頻道還缺的 Slack 權限 */
  needs: Record<string, string[]>;
  proposals: { id: number; at: number; who: string; channel: string; app: string; name: string; fresh: boolean; remove: boolean; machine: string | null; session: string | null; people: { id: string; name: string; state: PersonState | "off"; warn: string | null }[]; warn: string | null; why: string }[];
  /** 電腦自己登記、還沒交給管理頁的頻道 */
  local: (LocalChannel & { machine: string })[];
  people: { id: string; name: string }[];
  bot: string | null;
  changes: { at: number; who: string; what: string }[];
}

/** AI 提出、等管理者按同意的修改。內容存成資料，畫面照資料寫，不採用 AI 寫的描述。 */
type Change = { remove?: true; name?: string; machine?: string; session?: string; inbox?: string; people?: Record<string, PersonState | "off"> };
type ProposalRow = { id: number; at: number; who: string; channel: string; change: string; why: string };
export type Asked = Saved & { proposed?: true };

type Attachment = { machine: string; hash: string; ready: boolean; at?: number; apps?: string[] };
type MachineRow = { name: string; hash: string | null; label: string; paused: number; since: number };
type JoinRow = { hash: string; os: Os; label: string; at: number; denied: number };
type MessageRow = { id: number; channel: string; payload: string; created: number };
type ChannelRow = { channel: string; name: string; machine: string; inbox: string; enabled: number; people: string; version: number; removed: number };

const count = (cursor: SqlStorageCursor<{ n: number }>) => cursor.one().n;

/**
 * 🎯 所有 Slack App 共用一個 Router：去重、討論串歸屬、佇列要看同一份資料，一天只有幾百則，不需要拆。
 * 訊息先寫進佇列才回 Slack，電腦確認收下才刪；同一則可能送兩次，由電腦端去重。
 */
export class Router extends DurableObject<RouterEnv> {
  private sql = this.ctx.storage.sql;
  /** 正在等電腦回答的指定；只活在這次呼叫裡 */
  private asking = new Map<string, (msg: { inbox?: unknown; error?: unknown }) => void>();

  constructor(ctx: DurableObjectState, env: RouterEnv) {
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
      CREATE TABLE IF NOT EXISTS channels (
        channel TEXT PRIMARY KEY, name TEXT NOT NULL, machine TEXT NOT NULL, inbox TEXT NOT NULL,
        enabled INTEGER NOT NULL, people TEXT NOT NULL, version INTEGER NOT NULL, removed INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID;
      CREATE TABLE IF NOT EXISTS reports (
        machine TEXT NOT NULL, part TEXT NOT NULL, value TEXT NOT NULL, at INTEGER NOT NULL, PRIMARY KEY (machine, part)) WITHOUT ROWID;
      CREATE TABLE IF NOT EXISTS machines (
        name TEXT PRIMARY KEY, hash TEXT, label TEXT NOT NULL, paused INTEGER NOT NULL, since INTEGER NOT NULL) WITHOUT ROWID;
      CREATE TABLE IF NOT EXISTS joins (
        hash TEXT PRIMARY KEY, os TEXT NOT NULL, label TEXT NOT NULL, at INTEGER NOT NULL, denied INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID;
      CREATE TABLE IF NOT EXISTS proposals (
        id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, who TEXT NOT NULL, channel TEXT NOT NULL, change TEXT NOT NULL, why TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS changes (id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, who TEXT NOT NULL, what TEXT NOT NULL);
    `);
    this.sql.exec("INSERT OR IGNORE INTO meta (key, value) VALUES ('store', ?)", crypto.randomUUID());
    // 心跳由平台直接回，不會叫醒這個物件，也不計執行時間
    ctx.setWebSocketAutoResponse(new WebSocketRequestResponsePair("ping", "pong"));
  }

  /** 收一則訊息：去重 → 選電腦 → 進佇列 → 對方在線就馬上送。中間沒有 await，寫入會一起成功或一起失敗。 */
  async enqueue(m: Incoming): Promise<{ status: "queued" | "duplicate" | "unclaimed" | "off" | "wrong app"; machine?: string; online?: boolean }> {
    const now = Date.now();
    if (m.first && !this.learn(m.app)) return { status: "wrong app" };
    m = { ...m, channel: this.slot(`${m.app}:${m.channel}`) }; // 往下都用雲端的名稱：同一則 @ 兩個機器人是兩件事
    const key = `${m.channel}:${m.ts}`;
    if (count(this.sql.exec("SELECT COUNT(*) AS n FROM seen WHERE key = ?", key))) return { status: "duplicate" };
    this.sql.exec("INSERT INTO seen (key, at) VALUES (?, ?)", key, now);
    if (this.closed(m.channel)) return { status: "off" };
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
      online = this.send(machine, [{ id, channel: m.channel, payload: m.payload, created: now }]);
    }
    // 🔧 佇列空的時候鬧鐘排在一天後，有新信要往前調，不然沒處理成功的信會等一天才重送
    const due = now + this.resendMs();
    const alarm = await this.ctx.storage.getAlarm();
    if (alarm === null || alarm > due) await this.ctx.storage.setAlarm(due);
    return machine ? { status: "queued", machine, online } : { status: "unclaimed" };
  }

  // ───────── 機器人（Slack App） ─────────

  /**
   * 第一個 App 的 ID。收過它的訊息才確定；在那之前，電腦回報的機器人裡只有一個沒有自己密鑰，就先當成它，
   * 只有一個 App 的人在第一則訊息之前也能登記頻道。🔒 有兩個可能、或有舊版電腦（不說自己是哪個）就不猜，
   * 猜錯會套到別的機器人的名單。
   */
  private first(): string | undefined {
    const known = this.meta("first_app");
    if (known) return known;
    const own = ownSecrets(this.env);
    const each = this.sql.exec<{ machine: string }>("SELECT DISTINCT machine FROM reports").toArray()
      .filter((r) => this.known(r.machine)).map((r) => this.appsOf(r.machine));
    if (each.includes(undefined)) return undefined;
    const maybe = new Set(each.flatMap((a) => a ?? []).filter((a) => !own.has(a)));
    return maybe.size === 1 ? [...maybe][0] : undefined;
  }

  private isFirst(app: string): boolean {
    return this.first() === app;
  }

  /** 這台有哪些機器人，主要的排最前面；舊版不會回報，就是 undefined。 */
  private appsOf(machine: string): string[] | undefined {
    return this.report(machine, "apps")?.map((a) => a.id);
  }

  /**
   * 換成雲端的名稱。電腦回報的名稱沒有前綴時，是它的主要機器人（main）的；沒給 main 就是第一個 App。
   * 🎯 主要機器人不帶前綴：雲端退回舊版時，更新過的電腦才不會整台收不到信。
   */
  private slot(name: string, main?: string): string {
    const full = main && !name.includes(":") ? `${main}:${name}` : name;
    const [app, channel] = splitSlot(full);
    return app && this.isFirst(app) ? channel : full;
  }

  /** 🔒 有這個機器人的 token 才能交給它，不然會收了信卻用別的機器人回。沒回報的是舊版，只有第一個 App。 */
  private canServe(apps: string[] | undefined, slot: string): boolean {
    const [app] = splitSlot(slot);
    return !apps ? !app : app ? apps.includes(app) : apps.some((a) => this.isFirst(a));
  }

  /**
   * 從簽過的訊息得知第一個 App 是誰，之後就不再換。🔒 換了，原本的名單會整份變成另一個機器人的；不一致回 false。
   */
  private learn(app: string): boolean {
    const known = this.meta("first_app");
    if (known) return known === app;
    this.sql.exec("INSERT INTO meta (key, value) VALUES ('first_app', ?)", app);
    // 先前猜的、或還分不出來時用全名登記的，照確定的答案改過來
    this.sql.exec("INSERT OR IGNORE INTO claims (channel, machine, since) SELECT substr(channel, ?), machine, since FROM claims WHERE channel LIKE ?", app.length + 2, `${app}:%`);
    this.sql.exec("DELETE FROM claims WHERE channel LIKE ?", `${app}:%`);
    for (const name of this.names()) {
      if (this.canServe(this.appsOf(name), "")) continue;
      this.sql.exec("DELETE FROM claims WHERE machine = ? AND channel NOT LIKE '%:%'", name);
      for (const ws of this.ctx.getWebSockets(name)) ws.close(1012, "apps changed"); // 重新報到，用對的名稱登記
    }
    for (const name of this.names()) this.send(name, this.unsent(name)); // 還分不出來時先留著的，排在這則前面送
    return true;
  }

  private machine(name: string): MachineRow | undefined {
    return this.sql.exec<MachineRow>("SELECT * FROM machines WHERE name = ?", name).toArray()[0];
  }

  /**
   * 這台電腦的金鑰指紋；沒登記或已移除就是 undefined。
   * 🎯 電腦有兩個來源：wrangler.jsonc 的 MACHINES，和在管理頁允許的。在管理頁動過的以管理頁為準；
   * hash 空白代表已移除，要留著這一列，不然設定檔裡那把舊金鑰又會生效；NULL 代表金鑰沒在管理頁動過，照設定檔。
   */
  private known(name: string): string | undefined {
    const row = this.machine(name);
    if (row && row.hash !== null) return row.hash || undefined;
    const all = this.env.MACHINES;
    return Object.hasOwn(all, name) ? all[name]?.toLowerCase() : undefined;
  }

  private names(): string[] {
    const rows = this.sql.exec<{ name: string }>("SELECT name FROM machines ORDER BY since, name").toArray().map((r) => r.name);
    return [...new Set([...Object.keys(this.env.MACHINES), ...rows])].filter((n) => this.known(n));
  }

  /**
   * 新電腦的名稱。🔒 避開所有出現過的，包括已移除的：頻道與排隊中的信還記著舊名稱，
   * 沿用就等於把別台的訊息交給它。
   */
  private freeName(base: string): string {
    const used = new Set(Object.keys(this.env.MACHINES));
    const seen = `SELECT name AS n FROM machines UNION SELECT machine FROM channels UNION SELECT machine FROM messages
      UNION SELECT machine FROM claims UNION SELECT machine FROM threads`;
    for (const { n } of this.sql.exec<{ n: string }>(seen)) used.add(n);
    for (let i = 1; ; i++) {
      const name = i === 1 ? base : `${base}-${i}`;
      if (!used.has(name)) return name;
    }
  }

  private paused(name: string): boolean {
    return this.machine(name)?.paused === 1;
  }

  private put(name: string, change: Partial<MachineRow>): void {
    const row = { hash: null, label: "", paused: 0, since: Date.now(), ...this.machine(name), ...change };
    this.sql.exec("INSERT OR REPLACE INTO machines (name, hash, label, paused, since) VALUES (?, ?, ?, ?, ?)", name, row.hash, row.label, row.paused, row.since);
  }

  /**
   * 🔒 移除的頻道留一列記號，不真的刪：電腦上可能還有接手前的舊名單，刪了就會照舊名單收信，
   * 在這裡拿掉的人又能指揮 Claude。
   */
  private closed(channel: string): boolean {
    return count(this.sql.exec("SELECT COUNT(*) AS n FROM channels WHERE channel = ? AND (removed = 1 OR enabled = 0)", channel)) > 0;
  }

  private channel(id: string): Channel | null {
    const row = this.sql.exec<ChannelRow>("SELECT * FROM channels WHERE channel = ? AND removed = 0", id).toArray()[0];
    if (!row) return null;
    const { removed: _, ...rest } = row;
    return { ...rest, enabled: row.enabled === 1, people: JSON.parse(row.people) as People };
  }

  private meta(key: string): string | undefined {
    return this.sql.exec<{ value: string }>("SELECT value FROM meta WHERE key = ?", key).toArray()[0]?.value;
  }

  /** 管理頁設定過的頻道只看管理頁。其他的由上而下：訊息指定 → 同一討論串上次那台 → 最早登記這個頻道的那台。只在有登記該頻道的電腦裡選。 */
  private pick(channel: string, thread: string, named: string | null): string | null {
    const managed = this.channel(channel);
    if (managed) return this.known(managed.machine) ? managed.machine : null;
    // 暫停的電腦照樣算：信留著等它恢復，不會悄悄改給別台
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

  private socket(machine: string): WebSocket | undefined {
    return this.ctx.getWebSockets(machine).find((s) => s.readyState === WebSocket.OPEN && this.trusted(s)?.ready);
  }

  private send(machine: string, rows: MessageRow[]): boolean {
    const ws = this.paused(machine) ? undefined : this.socket(machine);
    if (!ws) return false;
    const threshold = this.threshold(machine) ?? undefined;
    const { apps } = ws.deserializeAttachment() as Attachment;
    try {
      for (const r of rows) {
        if (this.closed(r.channel) || !this.canServe(apps, r.channel)) continue; // 關著的、還沒有那個機器人的 token 的，先留在佇列
        // 🎯 每次送都帶當下的設定：排隊期間改過名單或 session，補送時就照新的
        // 頻道給真的 ID；是哪個機器人，電腦看 payload 的 api_app_id（大門核對過）
        const set = this.channel(r.channel);
        const managed = set ? { ...set, channel: splitSlot(r.channel)[1] } : undefined;
        ws.send(JSON.stringify({ type: "event", id: r.id, queued_at: r.created / 1000, payload: JSON.parse(r.payload), managed, threshold }));
        this.sql.exec("UPDATE messages SET sent = ? WHERE id = ?", Date.now(), r.id);
      }
      return true;
    } catch {
      return false; // 剛好斷線：信還在佇列，重連時會再送
    }
  }

  /** 指紋由 Worker 從金鑰算出來填的；認得才讓它連。 */
  async fetch(request: Request): Promise<Response> {
    const hash = request.headers.get("x-machine-hash");
    const machine = hash && this.names().find((n) => this.known(n) === hash);
    if (!hash || !machine) return new Response("unauthorized", { status: 401 });
    console.log(JSON.stringify({ at: "connect", machine }));
    for (const old of this.ctx.getWebSockets(machine)) old.close(4000, "replaced"); // 一台只留最新的連線
    const { 0: client, 1: server } = new WebSocketPair();
    this.ctx.acceptWebSocket(server, [machine]);
    server.serializeAttachment({ machine, hash, ready: false, at: Date.now() } satisfies Attachment);
    return new Response(null, { status: 101, webSocket: client });
  }

  async webSocketMessage(ws: WebSocket, raw: string | ArrayBuffer): Promise<void> {
    const who = this.trusted(ws);
    if (!who) return;
    const { machine } = who;
    let msg: { type?: unknown; id?: unknown; n?: unknown; channels?: unknown; apps?: unknown; take?: unknown; parts?: unknown; inbox?: unknown; error?: unknown } | null;
    try {
      msg = JSON.parse(typeof raw === "string" ? raw : "null");
    } catch {
      return;
    }
    if (typeof msg !== "object" || msg === null) return;
    if (msg.type === "ack" && Number.isSafeInteger(msg.id)) {
      this.sql.exec("DELETE FROM messages WHERE id = ? AND machine = ?", msg.id as number, machine); // 只能刪自己的
    } else if (msg.type === "taken" && typeof msg.id === "string") {
      this.asking.get(`${machine} ${msg.id}`)?.(msg); // 🔒 鍵裡有電腦名稱，別台答的不算
    } else if (msg.type === "expired_ack" && Number.isSafeInteger(msg.n)) {
      this.sql.exec("UPDATE expired SET n = n - ? WHERE machine = ?", msg.n as number, machine);
      this.sql.exec("DELETE FROM expired WHERE n <= 0");
    } else if (msg.type === "info" && typeof msg.parts === "object" && msg.parts !== null && ws.readyState === WebSocket.OPEN) {
      const parts = msg.parts as Partial<Record<Part, unknown>>;
      for (const part of PARTS) {
        if (!(part in parts)) continue;
        const read = readPart(part, parts[part]);
        const value = JSON.stringify(part === "inboxes" ? this.named(machine, read as Inbox[]) : read);
        if (value.length <= MAX_REPORT) this.keep(machine, part, value);
      }
    } else if (msg.type === "hello" && Array.isArray(msg.channels) && ws.readyState === WebSocket.OPEN) {
      // ⚠️ 被新連線取代、正在關閉的舊連線也可能送來遲到的 hello，不能讓它蓋掉新的頻道清單
      try {
        const strings = (v: unknown[], re: RegExp) => v.filter((x): x is string => typeof x === "string" && re.test(x));
        const apps = Array.isArray(msg.apps) ? strings(msg.apps, APP).slice(0, MAX_APPS) : undefined;
        this.hello(ws, { ...who, apps }, msg.take === true, strings(msg.channels, /^(?:A[A-Z0-9]{5,31}:)?[A-Z0-9]{3,32}$/));
      } catch (err) {
        console.error(JSON.stringify({ at: "hello", machine, name: err instanceof Error ? err.name : "unknown" }));
        ws.close(1011, "retry"); // 讓電腦重連再來一次，不要停在「連著但收不到」
      }
    }
  }

  /** session 關掉後電腦報不出名字：沿用同一個 session 上次的，管理頁才會跟 Claude 側欄寫的一樣。 */
  private named(machine: string, boxes: Inbox[]): Inbox[] {
    const last = new Map((this.report(machine, "inboxes") ?? []).map((b) => [b.key, b.session]));
    return boxes.map((b) => (b.key && !b.session ? { ...b, session: last.get(b.key) ?? null } : b));
  }

  private keep(machine: string, part: Part, value: string): void {
    this.sql.exec("INSERT OR REPLACE INTO reports (machine, part, value, at) VALUES (?, ?, ?, ?)", machine, part, value, Date.now());
  }

  private hello(ws: WebSocket, who: Attachment, takes: boolean, channels: string[]): void {
    const { machine, apps } = who;
    // 退回舊版的電腦不會再回報這兩樣，留著上次的只會讓人指定到不能用的 session
    if (!takes) this.sql.exec("DELETE FROM reports WHERE machine = ? AND part IN ('sessions', 'rooms')", machine);
    // 🔒 有哪些機器人以這次報到為準；退回舊版的電腦就清掉，不能照上次的清單把別的 App 交給它
    if (apps) {
      const names = new Map(this.report(machine, "apps")?.map((a) => [a.id, a.name]));
      this.keep(machine, "apps", JSON.stringify(apps.map((id) => ({ id, name: names.get(id) ?? id }))));
    } else {
      this.sql.exec("DELETE FROM reports WHERE machine = ? AND part = 'apps'", machine);
    }
    this.claim(machine, channels.map((c) => this.slot(c, apps?.[0])).filter((c) => this.canServe(apps, c)));
    this.reroute();
    const expired = this.sql.exec<{ n: number }>("SELECT n FROM expired WHERE machine = ?", machine).toArray()[0]?.n ?? 0;
    const rows = this.sql.exec<MessageRow>("SELECT id, channel, payload, created FROM messages WHERE machine = ? ORDER BY id", machine).toArray();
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
    this.rehome();
  }

  /** 還沒有主人的信、留給已撤銷電腦的信、排給一台之後它拿掉了那個機器人的 token 的信，有人收就重新分配。 */
  private rehome(): void {
    const orphans = this.sql
      .exec<{ id: number; machine: string; channel: string; thread: string; named: string | null }>(
        "SELECT id, machine, channel, thread, named FROM messages ORDER BY id")
      .toArray()
      .filter((r) => !this.known(r.machine) || (!this.channel(r.channel) && !this.canServe(this.appsOf(r.machine), r.channel)));
    const to = new Set<string>();
    for (const r of orphans) {
      const next = this.pick(r.channel, r.thread, r.named);
      if (!next) continue;
      this.sql.exec("UPDATE messages SET machine = ?, sent = 0 WHERE id = ?", next, r.id);
      this.remember(r.channel, r.thread, next);
      to.add(next);
    }
    for (const name of to) this.send(name, this.unsent(name)); // 正在報到的那台還沒準備好，會在報到完一次送
  }

  /**
   * 頻道換了電腦：把還沒處理的信改給新的那台。
   * ⚠️ 已經送出、舊電腦還在線的先不動：它多半正在處理，立刻轉走會兩台都回。等到該重送時還沒確認才轉。
   */
  private reroute(): void {
    const stale = Date.now() - this.resendMs();
    const moved = this.sql
      .exec<{ id: number; old: string; next: string; sent: number }>(
        `SELECT m.id, m.machine AS old, c.machine AS next, m.sent FROM messages m JOIN channels c ON c.channel = m.channel
         WHERE m.machine <> c.machine AND c.removed = 0 ORDER BY m.id`)
      .toArray();
    for (const r of moved) {
      if (!this.known(r.next) || (r.sent > stale && this.socket(r.old))) continue;
      this.sql.exec("UPDATE messages SET machine = ?, sent = 0 WHERE id = ?", r.next, r.id);
    }
  }

  private unsent(machine: string): MessageRow[] {
    return this.sql
      .exec<MessageRow>("SELECT id, channel, payload, created FROM messages WHERE machine = ? AND sent = 0 ORDER BY id", machine)
      .toArray();
  }

  // ───────── 給管理頁用；身分由管理頁的 Worker 驗過，who 是登入的 email ─────────

  private report<K extends Part>(machine: string, part: K): Report[K] | undefined {
    const row = this.sql.exec<{ value: string }>("SELECT value FROM reports WHERE machine = ? AND part = ?", machine, part).toArray()[0];
    if (!row) return undefined;
    const value = JSON.parse(row.value) as Report[K];
    if (part !== "channels" && part !== "inboxes" && part !== "blocked") return value;
    // 讀的時候才換名稱：回報當時可能還不知道第一個 App 是誰
    const main = this.appsOf(machine)?.[0];
    const rename = <T>(o: Record<string, T>) => Object.fromEntries(Object.entries(o).map(([c, v]) => [this.slot(c, main), v]));
    if (part === "channels") return (value as LocalChannel[]).map((c) => ({ ...c, channel: this.slot(c.channel, main) })) as Report[K];
    if (part === "inboxes") return (value as Inbox[]).map((b) => ({ ...b, open: rename(b.open) })) as Report[K];
    return rename(value as Blocked) as Report[K];
  }

  private changed(who: string, what: string): void {
    this.sql.exec("INSERT INTO changes (at, who, what) VALUES (?, ?, ?)", Date.now(), who, what);
    this.sql.exec("DELETE FROM changes WHERE id <= (SELECT MAX(id) FROM changes) - ?", KEEP_CHANGES);
  }

  private apps(names: string[]): Overview["apps"] {
    const first = this.first() ?? null;
    const out = new Map<string, Overview["apps"][number]>();
    out.set("", { key: "", id: first, name: null, secret: true, machines: [] });
    for (const id of ownSecrets(this.env).keys()) if (id !== first) out.set(id, { key: id, id, name: null, secret: true, machines: [] });
    for (const m of names) {
      const apps = this.report(m, "apps");
      if (!apps) {                                       // 舊版只報一個名字
        const app = out.get("")!;
        app.name ??= this.report(m, "bot") ?? null;
        app.machines.push(m);
      }
      for (const { id, name } of apps ?? []) {
        const key = this.isFirst(id) ? "" : id;
        const app = out.get(key) ?? { key, id, name, secret: false, machines: [] };
        app.name = name;
        app.id = id;
        app.machines.push(m);
        out.set(key, app);
      }
    }
    return [...out.values()];
  }

  async overview(): Promise<Overview> {
    const names = this.names();
    const channels = this.sql
      .exec<{ channel: string }>("SELECT channel FROM channels WHERE removed = 0 ORDER BY name, channel")
      .toArray()
      .flatMap(({ channel }) => this.channel(channel) ?? [])
      .map((c) => ({ ...c, app: splitSlot(c.channel)[0], here: this.here(c.channel, names), queued: count(this.sql.exec("SELECT COUNT(*) AS n FROM messages WHERE channel = ?", c.channel)) }));
    const taken = new Set(this.sql.exec<{ channel: string }>("SELECT channel FROM channels").toArray().map((c) => c.channel)); // 含已移除的
    // 名單裡的人就算離開工作區也要看得到、拿得掉；名字以電腦最近回報的為準
    const known = new Map(channels.flatMap((c) => Object.entries(c.people).map(([id, p]) => [id, p.name] as const)));
    for (const m of names) {
      for (const c of this.report(m, "channels") ?? []) for (const [id, p] of Object.entries(c.people)) known.set(id, p.name);
    }
    for (const m of names) for (const p of this.report(m, "people") ?? []) known.set(p.id, p.name);
    const rooms = this.rooms(names);
    // 🔒 誰在收以雲端的分配為準，不只看電腦說的：它登記了卻沒回報，也要讓人看到
    const local = names.flatMap((machine) => (this.report(machine, "channels") ?? []).filter((c) => !taken.has(c.channel)).map((c) => ({ ...c, machine })));
    for (const { channel, machine } of this.sql.exec<{ channel: string; machine: string }>("SELECT channel, machine FROM claims ORDER BY since, machine")) {
      if (taken.has(channel) || !this.known(machine) || local.some((c) => c.channel === channel && c.machine === machine)) continue;
      local.push({ channel, name: rooms.find((r) => r.channel === channel)?.name ?? splitSlot(channel)[1], inbox: "", enabled: true, people: {}, machine });
    }
    return {
      joins: this.sql
        .exec<JoinRow>("SELECT * FROM joins WHERE denied = 0 AND at > ? ORDER BY hash", Date.now() - JOIN_MS)
        .toArray()
        .map(({ denied: _, ...j }) => j),
      machines: names.map((name) => {
        const ws = this.socket(name);
        const ping = ws ? (this.ctx.getWebSocketAutoResponseTimestamp(ws)?.getTime() ?? 0) : 0;
        const alive = ws ? Math.max(ping, (ws.deserializeAttachment() as Attachment).at ?? 0) : 0;
        const reported = this.sql.exec<{ at: number | null }>("SELECT MAX(at) AS at FROM reports WHERE machine = ?", name).one().at ?? 0;
        return {
          name,
          hash: this.known(name) ?? "",
          label: this.machine(name)?.label || null,
          paused: this.paused(name),
          threshold: this.threshold(name),
          version: this.report(name, "version") ?? null,
          online: Date.now() - alive < ONLINE_MS,
          seen: Math.max(alive, reported) || null,
          apps: this.report(name, "apps") ?? null,
          inboxes: this.report(name, "inboxes") ?? [],
          sessions: this.report(name, "sessions") ?? null,
          usage: this.report(name, "usage") ?? null,
          receiving: this.report(name, "receiving") ?? true,
          blocked: this.report(name, "blocked") ?? {},
        };
      }),
      channels,
      rooms: rooms.filter((r) => ![...channels, ...local].some((c) => c.channel === r.channel)),
      needs: this.needs(names),
      proposals: this.proposals(names, known),
      apps: this.apps(names),
      local,
      people: [...known].map(([id, name]) => ({ id, name })),
      bot: names.map((m) => this.report(m, "bot")).find(Boolean) ?? null,
      changes: this.sql.exec<{ at: number; who: string; what: string }>("SELECT at, who, what FROM changes ORDER BY id DESC LIMIT 20").toArray(),
    };
  }

  // ───────── 機器人在哪些頻道 ─────────

  private rooms(names: string[]): Overview["rooms"] {
    const out = new Map<string, Overview["rooms"][number]>();
    for (const m of names) {
      for (const r of this.report(m, "rooms") ?? []) {
        for (const c of r.list) {
          const channel = this.slot(`${r.app}:${c.channel}`);
          const row = out.get(channel) ?? { channel, app: splitSlot(channel)[0], name: c.name, machines: [] };
          row.machines.push(m);
          out.set(channel, row);
        }
      }
    }
    return [...out.values()].sort((a, b) => a.name.localeCompare(b.name));
  }

  /** 機器人在不在這個頻道；沒有電腦查得完整就是 null，不亂猜。 */
  private here(slot: string, names: string[]): boolean | null {
    const [app, channel] = splitSlot(slot);
    let sure = false;
    for (const m of names) {
      for (const r of this.report(m, "rooms") ?? []) {
        if ((this.isFirst(r.app) ? "" : r.app) !== app) continue;
        if (r.list.some((c) => c.channel === channel)) return true;
        sure ||= !r.missing.length && !!this.socket(m); // 沒連線的那台，清單可能是很久以前的
      }
    }
    return sure ? false : null;
  }

  private needs(names: string[]): Overview["needs"] {
    const out: Overview["needs"] = {};
    for (const m of names) for (const r of this.report(m, "rooms") ?? []) if (r.missing.length) out[this.isFirst(r.app) ? "" : r.app] = r.missing;
    return out;
  }

  // ───────── 把 session 指定給頻道 ─────────

  /**
   * 問那台電腦這個 session 用哪個收件匣；還沒有的話它會建一個只屬於這個 session 的。
   * 🔒 session 只能從那台回報過的裡面選；收件匣由電腦決定，雲端指不到任意資料夾。
   */
  private async take(machine: string, session: string): Promise<{ inbox: string } | { error: string }> {
    const found = SESSION.test(session) && this.known(machine) ? this.report(machine, "sessions")?.find((s) => s.key === session) : undefined;
    const ws = this.known(machine) ? this.socket(machine) : undefined;
    if (!ws) return { error: "那台電腦沒連線，先把它打開再試一次。" };
    if (!found) return { error: "那台電腦上沒有這個 session，可能剛關掉。" };
    if (!found.ready) return { error: `「${found.name}」還不能指定：先在那個 session 傳一句話，幾秒後再試。` };
    const id = crypto.randomUUID();
    const key = `${machine} ${id}`;
    try {
      const answer = await new Promise<{ inbox?: unknown; error?: unknown } | null>((done) => {
        const timer = setTimeout(() => done(null), TAKE_MS);
        this.asking.set(key, (msg) => (clearTimeout(timer), done(msg)));
        ws.send(JSON.stringify({ type: "take", id, session }));
      });
      if (!answer) return { error: "那台電腦沒有回應，等一下再試。" };
      const box = readPart("inboxes", [answer.inbox])[0];
      if (!box) return { error: line(answer.error) || "那台電腦沒辦法接上這個 session。" };
      // 下一次回報之前就先看得到新的收件匣。讀原始的那份，名稱才不會被換算兩次
      const raw = this.sql.exec<{ value: string }>("SELECT value FROM reports WHERE machine = ? AND part = 'inboxes'", machine).toArray()[0]?.value;
      const rest = (JSON.parse(raw ?? "[]") as Inbox[]).filter((b) => b.name !== box.name);
      this.keep(machine, "inboxes", JSON.stringify([...rest, box]));
      return { inbox: box.name };
    } catch {
      return { error: "那台電腦剛好斷線，等一下再試。" };
    } finally {
      this.asking.delete(key);
    }
  }

  /** 只換頻道的 session，名單與開關都不動。 */
  async assign(input: { channel: string; machine: string; session?: string; inbox?: string }, who: string): Promise<Saved> {
    const old = this.channel(this.slot(input.channel));
    if (!old) return { ok: false, field: null, error: "這個頻道還沒設定，或剛剛被移除了。" };
    const got = input.session ? await this.take(input.machine, input.session) : { inbox: input.inbox ?? "" };
    if ("error" in got) return { ok: false, field: "inbox", error: got.error };
    // 🔒 用「問之前」的版本去存：等電腦回答的期間有人改過就作廢。不然電腦故意拖著不回，就能把剛被移走的頻道搶回來
    return this.saveChannel({ ...old, machine: input.machine, inbox: got.inbox }, who);
  }

  // ───────── 給電腦上的 AI 用；身分是那台電腦的金鑰 ─────────

  /**
   * 🔒 AI 會讀 Slack 訊息，可能被訊息騙。誰可以 @、新增與移除頻道只能提出，由管理者在管理頁同意；接電腦完全不開放。
   * 把頻道換到另一台電腦也只能提出：不然一把電腦金鑰外流，就能把所有頻道的訊息轉到自己手上。
   */
  async board(hash: string, b: Record<string, unknown>): Promise<Asked | object | null> {
    const me = this.names().find((n) => this.known(n) === hash);
    if (!me) return null;
    const who = `AI（${this.machine(me)?.label || { mac: "Mac", pc: "Windows" }[me] || me}）`;
    const text = (v: unknown) => (typeof v === "string" ? v : "");
    const channel = this.slot(text(b.channel));
    const target = { channel, machine: text(b.machine), session: text(b.session) || undefined, inbox: text(b.inbox) || undefined };
    switch (b.do) {
      case "list": {
        const { joins: _, local, bot: __, ...o } = await this.overview();
        const changes = o.changes.map((c) => ({ ...c, who: c.who.includes("@") ? "管理者" : c.who })); // 不把信箱給 AI
        return { ...o, local, changes, machines: o.machines.map(({ hash: ___, ...m }) => ({ ...m, me: m.name === me })) };
      }
      case "assign": {
        const old = this.channel(channel);
        if (!old) return { ok: false, field: null, error: "這個頻道還沒設定。新頻道要連名單一起提出（propose），由管理者同意。" };
        if (old.machine !== target.machine) return this.propose(target, {}, "", who);
        return this.assign(target, who);
      }
      case "enable":
        return this.setEnabled(channel, b.enabled === true, who);
      case "pause":
        return this.pauseMachine(target.machine, b.paused === true, who);
      case "limit":
        return this.setThreshold(target.machine || me, Number(b.percent), who);
      case "propose":
        return this.propose(target, b, text(b.why), who);
      default:
        return { ok: false, field: null, error: "AI 不能做這件事。" };
    }
  }

  private async propose(
    target: { channel: string; machine: string; session?: string; inbox?: string }, b: { remove?: unknown; people?: unknown }, why: string, who: string,
  ): Promise<Asked> {
    const no = (error: string): Asked => ({ ok: false, field: null, error });
    const names = this.names();
    const change: Change = {};
    if (b.remove === true) {
      if (target.session || target.inbox || b.people) return no("移除頻道不能跟其他修改一起提出。");
      change.remove = true;
    }
    if (typeof b.people === "object" && b.people !== null) {
      // 🔒 只收電腦回報過的人，名字也用回報的：不能塞一個看起來像別人的名字進來
      const real = new Set(names.flatMap((m) => this.report(m, "people") ?? []).map((p) => p.id));
      change.people = {};
      for (const [id, state] of Object.entries(b.people).slice(0, 50)) {
        if (!real.has(id)) return no(`Slack 名單裡沒有 ${line(id, 40)}。`);
        if (state !== "on" && state !== "mute" && state !== "off") return no("每個人只能是 on、mute 或 off。");
        change.people[id] = state;
      }
      if (!Object.keys(change.people).length) delete change.people;
    }
    if (!change.remove && (target.session || target.inbox)) {
      // 這裡只記下來，同意時才去問那台電腦：還沒同意就不該動到它
      const known = this.known(target.machine) && (target.session
        ? this.report(target.machine, "sessions")?.some((s) => s.key === target.session)
        : this.report(target.machine, "inboxes")?.some((x) => x.name === target.inbox));
      if (!known) return no("請選一個電腦回報的 session。");
      Object.assign(change, { machine: target.machine }, target.session ? { session: target.session } : { inbox: target.inbox });
    }
    const old = this.channel(target.channel);
    const room = this.rooms(names).find((r) => r.channel === target.channel);
    if (!old && !room) return no("沒有這個頻道：先把機器人加進去。");
    if (!old && (change.remove || !change.machine || !Object.values(change.people ?? {}).includes("on"))) return no("新頻道要同時提出 session 和至少一個可以 @ 的人。");
    if (!old) change.name = room!.name;
    if (!Object.keys(change).length) return no("沒有寫要改什麼。");
    const value = JSON.stringify(change);
    this.sql.exec("DELETE FROM proposals WHERE channel = ? AND change = ?", target.channel, value); // 同一件事只留最新一次
    if (count(this.sql.exec("SELECT COUNT(*) AS n FROM proposals WHERE who = ?", who)) >= MAX_PROPOSALS) return no("等著同意的太多了，先請管理者處理。");
    this.sql.exec("INSERT INTO proposals (at, who, channel, change, why) VALUES (?, ?, ?, ?, ?)", Date.now(), who, target.channel, value, line(why, 300));
    return { ok: true, proposed: true };
  }

  /** 🔒 人名和頻道名是電腦報的，可能是假的或剛好同名。看起來不單純的都講出來，讓管理者對 ID。 */
  private proposals(names: string[], known: Map<string, string>): Overview["proposals"] {
    const said = (id: string) => [...new Set(names.flatMap((m) => this.report(m, "people") ?? []).filter((p) => p.id === id).map((p) => p.name))];
    const listed = new Set(this.sql.exec<{ people: string }>("SELECT people FROM channels WHERE removed = 0").toArray().flatMap((c) => Object.keys(JSON.parse(c.people) as People)));
    const doubt = (id: string, state: string) => state === "off" ? null : [
      said(id).length > 1 && `各台電腦報的名字不一樣：${said(id).join("、")}`,
      [...known].some(([other, name]) => other !== id && name === known.get(id)) && "有同名的另一個人",
      !listed.has(id) && "還不在任何頻道的名單上",
    ].filter(Boolean).join("；") || null;
    return this.sql.exec<ProposalRow>("SELECT * FROM proposals ORDER BY id").toArray().map((p) => {
      const c = JSON.parse(p.change) as Change;
      const there = c.machine && names.includes(c.machine) ? c.machine : null;
      const box = there && c.inbox ? this.report(there, "inboxes")?.find((b) => b.name === c.inbox) : undefined;
      const sess = there && c.session ? this.report(there, "sessions")?.find((s) => s.key === c.session) : undefined;
      const fresh = !this.channel(p.channel);
      const called = fresh
        ? [...new Set(names.flatMap((m) => (this.report(m, "rooms") ?? []).flatMap((r) => r.list.filter((x) => this.slot(`${r.app}:${x.channel}`) === p.channel).map((x) => x.name))))]
        : [];
      return {
        id: p.id, at: p.at, who: p.who, channel: p.channel, why: p.why,
        name: this.channel(p.channel)?.name ?? c.name ?? p.channel,
        app: splitSlot(p.channel)[0],
        fresh,
        warn: called.length > 1 ? `各台電腦報的頻道名稱不一樣：${called.join("、")}` : null,
        remove: c.remove === true,
        machine: c.machine ?? null,
        session: c.session ? (sess?.name ?? "已經關掉的 session") : c.inbox ? (box?.session ?? box?.label ?? c.inbox) : null,
        people: Object.entries(c.people ?? {}).map(([id, state]) => ({ id, name: known.get(id) ?? id, state, warn: doubt(id, state) })),
      };
    });
  }

  /** 同意或不要。套用的是當初存下的內容，照現在的頻道狀態檢查一次。 */
  async decide(id: number, ok: boolean, who: string): Promise<Saved> {
    const p = this.sql.exec<ProposalRow>("SELECT * FROM proposals WHERE id = ?", id).toArray()[0];
    if (!p) return { ok: false, field: null, error: "這一項已經處理過了，請重新整理。" };
    const c = JSON.parse(p.change) as Change;
    let saved: Saved = { ok: true };
    if (ok && c.remove) saved = await this.removeChannel(p.channel, who);
    else if (ok) {
      const old = this.channel(p.channel);
      if (!old && !c.name) saved = { ok: false, field: null, error: "這個頻道已經被移除了。" };
      else if (old && c.name) saved = { ok: false, field: null, error: "這個頻道已經設定過了，按「不要」就好。" };
      else {
        const names = new Map(this.names().flatMap((m) => this.report(m, "people") ?? []).map((x) => [x.id, x.name]));
        const list: People = { ...old?.people };
        for (const [uid, state] of Object.entries(c.people ?? {})) {
          if (state === "off") delete list[uid];
          else list[uid] = { name: names.get(uid) ?? list[uid]?.name ?? uid, state };
        }
        saved = await this.saveChannel(
          { channel: p.channel, name: old?.name ?? c.name!, machine: c.machine ?? old!.machine, session: c.session, inbox: c.inbox ?? old?.inbox ?? "", people: list, version: old?.version ?? null }, who);
      }
    }
    if (!saved.ok) return saved;
    this.sql.exec("DELETE FROM proposals WHERE id = ?", id);
    if (!ok) this.changed(who, `沒有同意 ${p.who} 對 #${this.channel(p.channel)?.name ?? c.name ?? p.channel} 提出的修改`);
    return { ok: true };
  }

  async saveChannel(input: ChannelInput, who: string): Promise<Saved> {
    if (typeof input.channel !== "string" || !SLOT.test(input.channel)) return { ok: false, field: "channel", error: "這不是頻道連結。" };
    if (input.session) {
      const got = await this.take(input.machine, input.session);
      if ("error" in got) return { ok: false, field: "inbox", error: got.error };
      input = { ...input, inbox: got.inbox };
    }
    const id = this.slot(input.channel); // 往下都沒有 await：檢查與寫入看的是同一份狀態
    const [app] = splitSlot(id);
    const old = this.channel(id);
    // 只擋新增：已經有的頻道，把人拿掉不能等
    if (!old && !this.first() && this.appsOf(input.machine) && !ownSecrets(this.env).has(app)) {
      return { ok: false, field: "channel", error: "雲端還分不出這是哪個機器人：先在 Slack @ 它一次，再回來存。" };
    }
    if (app && !ownSecrets(this.env).has(app)) return { ok: false, field: "channel", error: "雲端還沒有這個機器人的 Signing Secret，要先加上。" };
    const name = line(line(input.name).replace(/^#+/, ""));
    if (!name) return { ok: false, field: "name", error: "請填頻道名稱。" };
    if ((old?.version ?? null) !== input.version) {
      return { ok: false, field: null, error: old ? "這個頻道剛剛在別處改過，請重新整理再改一次。" : "這個頻道已經被移除，請重新整理。" };
    }
    // 🔒 只能選電腦自己回報的 session，從這裡指不到任意資料夾
    const same = old?.machine === input.machine && old.inbox === input.inbox;
    const reported = this.known(input.machine) && this.report(input.machine, "inboxes")?.some((b) => b.name === input.inbox);
    if (!same && !reported) return { ok: false, field: "inbox", error: "請選一個電腦回報的 session。" };
    if (!same && !this.canServe(this.appsOf(input.machine), id)) {
      return { ok: false, field: "inbox", error: "這台電腦還沒有這個機器人的 token，要先在那台加上。" };
    }
    const list = people(input.people);
    const on = Object.values(list).filter((p) => p.state === "on").length;
    if (!on) return { ok: false, field: "people", error: "至少要有一個人可以 @。" };
    const enabled = old ? old.enabled : input.enabled !== false;
    this.sql.exec(
      `INSERT INTO channels (channel, name, machine, inbox, enabled, people, version) VALUES (?, ?, ?, ?, ?, ?, ?)
       ON CONFLICT (channel) DO UPDATE SET name = excluded.name, machine = excluded.machine, inbox = excluded.inbox,
         people = excluded.people, enabled = excluded.enabled, version = excluded.version, removed = 0`,
      // 版本用時間：移除後重新登記，舊分頁手上的版本也對不起來
      id, name, input.machine, input.inbox, enabled ? 1 : 0, JSON.stringify(list), Math.max(Date.now(), (old?.version ?? 0) + 1),
    );
    this.changed(who, `${old ? "修改" : "新增"} #${name}：${input.machine}／${input.inbox}，${on} 人可以 @`);
    this.reroute();
    this.send(input.machine, this.unsent(input.machine));
    return { ok: true };
  }

  async setEnabled(channel: string, enabled: boolean, who: string): Promise<Saved> {
    const old = this.channel(channel);
    if (!old) return { ok: false, field: null, error: "這個頻道已經被移除，請重新整理。" };
    // 不換版本：編輯不會動到開關，邊開關邊編輯不算衝突
    this.sql.exec("UPDATE channels SET enabled = ? WHERE channel = ?", enabled ? 1 : 0, channel);
    if (enabled) this.send(old.machine, this.unsent(old.machine));
    this.changed(who, `${enabled ? "打開" : "關閉"} #${old.name}`);
    return { ok: true };
  }

  /** 移除登記，連同還在排隊的信。要再用就重新新增。 */
  async removeChannel(channel: string, who: string): Promise<Saved> {
    const old = this.channel(channel);
    if (!old) return { ok: true };
    this.sql.exec("UPDATE channels SET removed = 1 WHERE channel = ?", channel);
    this.sql.exec("DELETE FROM proposals WHERE channel = ?", channel);
    const gone = this.sql.exec("DELETE FROM messages WHERE channel = ? RETURNING id", channel).toArray().length;
    this.changed(who, `移除 #${old.name}${gone ? `，刪掉 ${gone} 則排隊中的訊息` : ""}`);
    return { ok: true };
  }

  /** 每台的週用量上限，跟著訊息送過去。沒設過的先照 1.4 以前那個全部共用的；都沒有就讓電腦照自己的。 */
  private threshold(machine: string): number | null {
    return Number(this.meta(`threshold:${machine}`) ?? this.meta("threshold")) || null;
  }

  async setThreshold(machine: string, percent: number, who: string): Promise<Saved> {
    if (typeof machine !== "string" || !this.known(machine)) return { ok: false, field: "limit", error: "沒有這台電腦，請重新整理。" };
    if (!Number.isInteger(percent) || percent < 1 || percent > 100) return { ok: false, field: "limit", error: "上限要在 1 到 100 之間。" };
    this.sql.exec("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", `threshold:${machine}`, String(percent));
    this.changed(who, `電腦「${this.machine(machine)?.label || machine}」的週用量上限改為 ${percent}%`);
    return { ok: true };
  }

  /**
   * 🔒 這個入口是公開的，所以申請要帶管理頁給的一次性邀請碼：陌生人連申請都送不進來，也佔不了名額。
   * hash 是 Worker 從對方手上的金鑰算的，拿別人的指紋來申請沒有用；label 只當顯示文字。
   */
  async join(hash: string, os: Os, label: unknown, invite: string): Promise<{ status: "ok"; name: string } | { status: "pending" | "denied" | "invite" }> {
    const now = Date.now();
    const name = this.names().find((n) => this.known(n) === hash);
    if (name) return { status: "ok", name: this.machine(name)?.label || name };
    const old = this.sql.exec<JoinRow>("SELECT * FROM joins WHERE hash = ?", hash).toArray()[0];
    const waiting = old && !old.denied && old.at > now - JOIN_MS;
    if (!waiting) {
      const [code, until] = this.invitation();
      if (!code || until < now || !safeEqual(code, invite)) return { status: old?.denied ? "denied" : "invite" };
      this.sql.exec("DELETE FROM meta WHERE key = 'invite'"); // 用過就作廢
    }
    this.sql.exec("INSERT OR REPLACE INTO joins (hash, os, label, at) VALUES (?, ?, ?, ?)", hash, os, line(label, 40), now);
    return { status: "pending" };
  }

  private invitation(): [code: string, until: number] {
    const [code = "", until = "0"] = (this.meta("invite") ?? "").split(" ");
    return [code, Number(until)];
  }

  /** 給新電腦用的邀請碼；還沒被用掉、剩超過半小時就沿用，重開視窗才不會讓剛複製的那行失效。 */
  async invite(): Promise<{ ok: true; code: string; until: number }> {
    let [code, until] = this.invitation();
    if (!code || until < Date.now() + INVITE_MS / 2) {
      code = hex(crypto.getRandomValues(new Uint8Array(10)).buffer);
      until = Date.now() + INVITE_MS;
      this.sql.exec("INSERT OR REPLACE INTO meta (key, value) VALUES ('invite', ?)", `${code} ${until}`);
    }
    return { ok: true, code, until };
  }

  /** 允許接上。replace 是重灌或換過金鑰的那台：沿用原本的名稱與頻道，舊金鑰立刻失效。 */
  async allowMachine(hash: string, replace: string | null, label: string, who: string): Promise<Saved> {
    const ask = this.sql.exec<JoinRow>("SELECT * FROM joins WHERE hash = ? AND denied = 0 AND at > ?", hash, Date.now() - JOIN_MS).toArray()[0];
    if (!ask) return { ok: false, field: null, error: "這台電腦已經沒在等了，請到那台重跑一次指令。" };
    const names = this.names();
    if (replace !== null && !names.includes(replace)) return { ok: false, field: "machine", error: "要取代的那台已經不在了，請重新整理。" };
    if (replace === null && names.length >= MAX_MACHINES) return { ok: false, field: null, error: "電腦太多了，先移除用不到的。" };
    const shown = line(label, 40);
    if (!shown) return { ok: false, field: "name", error: "請幫這台電腦取個名字。" };
    const name = replace ?? this.freeName(ask.os === "mac" ? "mac" : "pc");
    this.put(name, { hash, label: shown, paused: 0, ...(replace === null && { since: Date.now() }) });
    this.sql.exec("DELETE FROM joins WHERE hash = ?", hash);
    this.sql.exec("DELETE FROM reports WHERE machine = ?", name); // 換了一台，舊的 session 清單不能再拿來選
    this.cut(name);
    this.changed(who, replace === null ? `允許電腦「${shown}」接上` : `電腦「${shown}」換成新的金鑰`);
    return { ok: true };
  }

  async denyMachine(hash: string, who: string): Promise<Saved> {
    const row = this.sql.exec<{ label: string }>("UPDATE joins SET denied = 1 WHERE hash = ? AND denied = 0 RETURNING label", hash).toArray()[0];
    if (row) this.changed(who, `拒絕電腦「${row.label || "沒有名字"}」接上`);
    return { ok: true };
  }

  /** 暫停：連線留著、看得到狀態，但信先在雲端排隊。 */
  async pauseMachine(name: string, paused: boolean, who: string): Promise<Saved> {
    if (!this.known(name)) return { ok: false, field: null, error: "這台電腦已經被移除，請重新整理。" };
    this.put(name, { paused: paused ? 1 : 0 });
    if (!paused) this.send(name, this.unsent(name));
    this.changed(who, `${paused ? "暫停" : "恢復"}電腦「${this.machine(name)?.label || name}」收信`);
    return { ok: true };
  }

  /** 🔒 移除立刻生效：金鑰作廢、斷線。交給它的頻道先排隊，等改給別台。 */
  async removeMachine(name: string, who: string): Promise<Saved> {
    if (!this.known(name)) return { ok: true };
    const label = this.machine(name)?.label || name;
    this.put(name, { hash: "", label: "" });
    this.sql.exec("DELETE FROM meta WHERE key = ?", `threshold:${name}`); // 之後用同一個代號接上的是另一台
    this.sql.exec("DELETE FROM reports WHERE machine = ?", name);
    this.sql.exec("DELETE FROM claims WHERE machine = ?", name);
    this.cut(name);
    this.rehome();
    for (const n of this.names()) this.send(n, this.unsent(n));
    this.changed(who, `移除電腦「${label}」`);
    return { ok: true };
  }

  private cut(name: string): void {
    for (const ws of this.ctx.getWebSockets(name)) ws.close(4001, "revoked");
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
        "DELETE FROM messages WHERE created < ? OR (machine = ? AND created < ? AND channel NOT IN (SELECT channel FROM channels)) RETURNING machine",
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

    this.reroute();
    this.sql.exec("DELETE FROM joins WHERE at < ?", now - JOIN_MS);
    for (const machine of this.names()) {
      this.send(
        machine,
        this.sql
          .exec<MessageRow>("SELECT id, channel, payload, created FROM messages WHERE machine = ? AND sent <= ? ORDER BY id", machine, now - this.resendMs())
          .toArray(),
      );
    }
    const left = count(this.sql.exec("SELECT COUNT(*) AS n FROM messages"));
    const rest = count(this.sql.exec("SELECT (SELECT COUNT(*) FROM seen) + (SELECT COUNT(*) FROM threads) AS n"));
    if (left || rest) await this.ctx.storage.setAlarm(now + (left ? this.resendMs() : DAY));
  }
}
