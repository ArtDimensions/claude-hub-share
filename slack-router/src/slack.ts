const MAX_BODY = 1024 * 1024;
const MAX_SKEW_SECONDS = 300; // Slack 文件建議值，擋重放

/** 讀原始內容；沒有 content-length 的請求也不會超過上限。 */
export async function readBody(request: Request): Promise<Uint8Array | null> {
  if (Number(request.headers.get("content-length") ?? 0) > MAX_BODY) return null;
  if (!request.body) return new Uint8Array();
  const chunks: Uint8Array[] = [];
  let size = 0;
  for await (const chunk of request.body as ReadableStream<Uint8Array>) {
    size += chunk.byteLength;
    if (size > MAX_BODY) return null;
    chunks.push(chunk);
  }
  const out = new Uint8Array(size);
  let at = 0;
  for (const c of chunks) {
    out.set(c, at);
    at += c.byteLength;
  }
  return out;
}

export const hex = (buf: ArrayBuffer) =>
  [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");

/** 🔒 固定時間比對，不讓人從回應快慢猜出內容。 */
export function safeEqual(a: string, b: string): boolean {
  const enc = new TextEncoder();
  const [x, y] = [enc.encode(a), enc.encode(b)];
  return x.byteLength === y.byteLength && crypto.subtle.timingSafeEqual(x, y);
}

/** 🔒 Slack 簽章：對「v0:時間:原始內容」做 HMAC-SHA256。內容要用原始位元組，不能先解析。 */
export async function verifySlack(request: Request, body: Uint8Array, secret: string): Promise<boolean> {
  const stamp = request.headers.get("x-slack-request-timestamp") ?? "";
  const given = request.headers.get("x-slack-signature") ?? "";
  if (!secret || !/^\d{1,12}$/.test(stamp)) return false;
  if (Math.abs(Date.now() / 1000 - Number(stamp)) > MAX_SKEW_SECONDS) return false;
  const enc = new TextEncoder();
  const head = enc.encode(`v0:${stamp}:`);
  const data = new Uint8Array(head.byteLength + body.byteLength);
  data.set(head);
  data.set(body, head.byteLength);
  const key = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return safeEqual(`v0=${hex(await crypto.subtle.sign("HMAC", key, data))}`, given);
}

/** 「@機器人 pc: …」開頭指定電腦。一定要冒號，否則「mac 版的圖跑掉了」會被誤認。 */
export function namedMachine(text: string): string | null {
  return /^\s*(?:<@[^>]+>\s*)+([a-z0-9_-]{1,32})\s*[:：]/i.exec(text)?.[1]?.toLowerCase() ?? null;
}
