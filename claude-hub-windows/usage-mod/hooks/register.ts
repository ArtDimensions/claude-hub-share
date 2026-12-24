import { startWake } from './wake'

/**
 * 把週用量交給 claude-hub，讓 Slack 用量閘門知道現在用了多少。
 * 🎯 讀的是引擎手上最後一次 API 回應本來就帶的數字：不多送請求、不用模型、不碰登入資料。
 * 🔧 session.measure 目前不在官方文件裡；之後若失效，只會停止更新用量，
 *    閘門判斷成「不知道」就照常放行，不影響收信。
 * 🔒 失敗一律吞掉，不能讓 session 因此出錯。
 */
const CLI = '__CLAUDE_HUB_EXE__' // 安裝程式會換成實際路徑

let lastWritten = ''
let writtenAt = 0

async function write($: any, windows: readonly any[]) {
  const week = windows?.find((w: any) => w.kind === 'seven_day')
  if (!week?.resetsAt) return
  const key = `${week.percentUsed}@${week.resetsAt}`
  // 🔧 數字沒變也每小時寫一次：不寫的話會被當成太久沒更新，回覆就不帶用量
  const now = await $.clock.now()
  if (key === lastWritten && now - writtenAt < 3_600_000) return
  const r = await $.process.run(
    [CLI, 'usage-write', '--percent', String(week.percentUsed), '--resets-at', week.resetsAt],
    { timeoutMs: 5_000 },
  )
  if (r.exitCode === 0) {
    lastWritten = key
    writtenAt = now
  }
}

export const register = (on: any) => {
  on('session.start', async ($: any, e: any, next: any) => {
    const result = await next(e)
    startWake($)
    await $.session.usage().then((u: any) => write($, u.rateLimits)).catch(() => undefined)
    return result
  })
  on('session.measure', async ($: any, e: any, next: any) => {
    await write($, e.rateLimits).catch(() => undefined)
    return next(e)
  })
}
