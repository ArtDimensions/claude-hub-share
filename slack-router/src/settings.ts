/** 頻道設定與電腦回報的格式。管理頁與電腦送來的東西都在這裡檢查過才存。 */
import { APP, CHANNEL_ID, SLOT } from "./apps";

export type PersonState = "on" | "mute";
export type People = Record<string, { name: string; state: PersonState }>;

export interface ChannelInput {
  channel: string;
  name: string;
  machine: string;
  inbox: string;
  /** 有給就不看 inbox：由那台電腦決定這個 session 用哪個收件匣 */
  session?: string;
  people: People;
  /** 只在新增時用；之後的開關走 setEnabled。 */
  enabled?: boolean;
  /** 開啟編輯時看到的版本；新增時是 null。不一致代表別處已改過。 */
  version: number | null;
}

export interface Inbox {
  name: string;
  label: string;
  session: string | null;
  reachable: boolean;
  pending: number;
  /** 頻道 → 還沒回完的討論串數 */
  open: Record<string, number>;
  /** 正在收的那個 session 的代號，對得上 sessions；舊版不會回報 */
  key: string | null;
  /** 自動叫醒：正在叫、或叫不醒；開著、沒叫過與舊版電腦都是 null */
  wake: "waking" | "failed" | null;
}

/** 電腦上開著的 session。🔒 key 是 session ID 的雜湊；不送 ID、路徑與內容。 */
export interface Session {
  key: string;
  name: string;
  /** 登記過通行碼，能指定給頻道 */
  ready: boolean;
}

/** 一個機器人在哪些頻道。missing 是查頻道還缺的 Slack 權限，缺的時候 list 不完整。 */
export interface Rooms {
  app: string;
  missing: string[];
  list: { channel: string; name: string }[];
}

/** 只在那台電腦上暫停的人（頻道 → 使用者 ID）；管理頁看得到，要到電腦上解除。 */
export type Blocked = Record<string, string[]>;

export interface LocalChannel {
  channel: string;
  name: string;
  inbox: string;
  enabled: boolean;
  people: People;
}

export interface Usage {
  percent: number;
  resets_at: number;
  threshold: number;
}

/** 電腦上那份程式的版本與檔案指紋；管理頁拿來跟正式版比對。電腦自己報的，只用來抓「忘了更新」與「改了沒推回來」。 */
export interface Version {
  os: "windows" | "mac";
  version: string;
  digest: string;
}

export interface Report {
  /** 這台有 token 的機器人；還沒更新的電腦不會回報，只當它有第一個 App */
  apps: { id: string; name: string }[] | null;
  inboxes: Inbox[];
  people: { id: string; name: string }[];
  channels: LocalChannel[];
  usage: Usage | null;
  /** 機器人在 Slack 的名字，管理頁用來寫 /invite */
  bot: string | null;
  /** 那台電腦的 Slack 收件總開關 */
  receiving: boolean;
  blocked: Blocked;
  version: Version | null;
  /** null 是舊版，不會回報 */
  sessions: Session[] | null;
  rooms: Rooms[] | null;
}

export const PARTS = ["apps", "inboxes", "people", "channels", "usage", "bot", "receiving", "blocked", "version", "sessions", "rooms"] as const;
export type Part = (typeof PARTS)[number];

/** 電腦最多有幾個機器人的 token */
export const MAX_APPS = 20;
const USER = /^[UW][A-Z0-9]{5,31}$/;
export const HASH = /^[0-9a-f]{64}$/;
const INBOX = /^[a-z0-9_-]{1,32}$/;
export const SESSION = /^[0-9a-f]{16}$/;
const MAX_LIST = 500;

const record = (v: unknown): Record<string, unknown> => (typeof v === "object" && v !== null && !Array.isArray(v) ? (v as Record<string, unknown>) : {});
const fits = (re: RegExp, v: unknown): v is string => typeof v === "string" && re.test(v);
const list = (v: unknown): unknown[] => (Array.isArray(v) ? v.slice(0, MAX_LIST) : []);
const num = (v: unknown): number => (typeof v === "number" && Number.isFinite(v) ? v : 0);
/** 單行文字：控制字元換成空白，超長截掉。 */
// 🔒 去掉看不見的方向控制字元：名字裡有它，後面的 ID 會被倒過來顯示
export const line = (v: unknown, max = 80): string => (typeof v === "string" ? v.replace(/\p{Cf}+/gu, "").replace(/[\p{Cc}\u2028\u2029]+/gu, " ").trim().slice(0, max) : "");

export function people(v: unknown): People {
  const out: People = {};
  for (const [id, raw] of Object.entries(record(v)).slice(0, MAX_LIST)) {
    const p = record(raw);
    if (USER.test(id) && (p.state === "on" || p.state === "mute")) out[id] = { name: line(p.name) || id, state: p.state };
  }
  return out;
}

const readers: { [K in Part]: (v: unknown) => Report[K] } = {
  apps: (v) => (Array.isArray(v) ? v.slice(0, MAX_APPS).map(record).filter((a) => fits(APP, a.id)).map((a) => ({ id: String(a.id), name: line(a.name) || String(a.id) })) : null),
  inboxes: (v) =>
    list(v).map(record).filter((b) => fits(INBOX, b.name)).map((b) => ({
      name: String(b.name),
      label: line(b.label) || String(b.name),
      session: line(b.session) || null,
      reachable: b.reachable === true,
      pending: num(b.pending),
      open: Object.fromEntries(Object.entries(record(b.open)).slice(0, MAX_LIST).filter(([c]) => SLOT.test(c)).map(([c, n]) => [c, num(n)])),
      key: fits(SESSION, b.key) ? b.key : null,
      wake: b.wake === "waking" || b.wake === "failed" ? b.wake : null,
    })),
  people: (v) => list(v).map(record).filter((p) => fits(USER, p.id)).map((p) => ({ id: String(p.id), name: line(p.name) || String(p.id) })),
  channels: (v) =>
    list(v).map(record).filter((c) => fits(SLOT, c.channel) && fits(INBOX, c.inbox)).map((c) => ({
      channel: String(c.channel),
      name: line(c.name) || String(c.channel),
      inbox: String(c.inbox),
      enabled: c.enabled !== false,
      people: people(c.people),
    })),
  usage: (v) => {
    const u = record(v);
    return typeof u.percent === "number" ? { percent: num(u.percent), resets_at: num(u.resets_at), threshold: num(u.threshold) } : null;
  },
  bot: (v) => line(v) || null,
  receiving: (v) => v !== false,
  blocked: (v) => Object.fromEntries(
    Object.entries(record(v)).slice(0, MAX_LIST).filter(([c]) => SLOT.test(c)).map(([c, ids]) => [c, list(ids).filter((id) => fits(USER, id))]),
  ),
  version: (v) => {
    const r = record(v);
    if ((r.os !== "windows" && r.os !== "mac") || !fits(HASH, r.digest) || !fits(/^\d{1,4}(\.\d{1,4}){1,3}$/, r.version)) return null;
    return { os: r.os, version: r.version, digest: r.digest };
  },
  sessions: (v) => (Array.isArray(v) ? list(v).map(record).filter((s) => fits(SESSION, s.key)).map((s) => ({ key: String(s.key), name: line(s.name) || "沒有名字", ready: s.ready === true })) : null),
  rooms: (v) =>
    Array.isArray(v)
      ? v.slice(0, MAX_APPS).map(record).filter((r) => fits(APP, r.app)).map((r) => ({
          app: String(r.app),
          missing: list(r.missing).map((x) => line(x, 40)).filter(Boolean).slice(0, 5),
          list: list(r.list).map(record).filter((c) => fits(CHANNEL_ID, c.channel)).map((c) => ({ channel: String(c.channel), name: line(c.name) || String(c.channel) })),
        }))
      : null,
};

export const readPart = <K extends Part>(part: K, value: unknown): Report[K] => readers[part](value);
