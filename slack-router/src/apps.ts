/**
 * 多個 Slack App 共用一個雲端。
 *
 * 🎯 頻道在雲端的名稱（slot）：第一個 App 就是頻道 ID，其他的是「App ID:頻道 ID」。
 * 第一個 App 沿用舊格式，所以原本的資料不用搬、還沒更新的電腦照常收信、部署後也退得回去。
 *
 * 第一個 App 用 SLACK_SIGNING_SECRET；之後每加一個，就多一把 SLACK_SIGNING_SECRET_<App ID>。
 */
import { verifySlack } from "./slack";

const FIRST = "SLACK_SIGNING_SECRET";
export const APP = /^A[A-Z0-9]{5,31}$/;
/** 🔒 Slack 送來的頻道與時間要長這樣才收；夾帶冒號就會變成別的 App 的頻道名稱 */
export const CHANNEL_ID = /^[A-Z0-9]{3,32}$/;
export const STAMP = /^\d{1,12}\.\d{1,12}$/;
export const SLOT = /^(?:A[A-Z0-9]{5,31}:)?[CG][A-Z0-9]{5,31}$/;

/** 有自己密鑰的 App（不含第一個）→ 密鑰。跟第一把一樣的不算：那是把第一個 App 又設了一次。 */
export function ownSecrets(env: { SLACK_SIGNING_SECRET: string }): Map<string, string> {
  const out = new Map<string, string>();
  for (const [name, value] of Object.entries(env)) {
    const id = name.startsWith(`${FIRST}_`) ? name.slice(FIRST.length + 1) : "";
    if (APP.test(id) && typeof value === "string" && value && value !== env[FIRST]) out.set(id, value);
  }
  return out;
}

/** 名稱 → [App ID（第一個 App 是空字串）, 頻道 ID] */
export function splitSlot(slot: string): [app: string, channel: string] {
  const at = slot.lastIndexOf(":");
  return at < 0 ? ["", slot] : [slot.slice(0, at), slot.slice(at + 1)];
}

/**
 * 是哪個 App 送來的：有自己密鑰的回它的 ID，第一個 App 回空字串，都不對回 null。
 * 🔒 只看是哪一把密鑰簽的，不看內容自稱是誰；自稱的由 claims() 再核對。
 */
export async function signedBy(request: Request, raw: Uint8Array, env: { SLACK_SIGNING_SECRET: string }): Promise<string | null> {
  for (const [id, secret] of ownSecrets(env)) if (await verifySlack(request, raw, secret)) return id;
  return (await verifySlack(request, raw, env.SLACK_SIGNING_SECRET)) ? "" : null;
}

/** 🔒 每把密鑰只能代表自己的 App，不然拿到其中一把的人就能冒充別的機器人。第一把是哪個 App，由 Router 記住後再比對一次。 */
export function claims(signer: string, claimed: unknown, env: { SLACK_SIGNING_SECRET: string }): claimed is string {
  return typeof claimed === "string" && APP.test(claimed) && (signer ? claimed === signer : !ownSecrets(env).has(claimed));
}
