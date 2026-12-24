/**
 * 自動叫醒：有 Slack 訊息在等、負責收信的 session 卻沒開時，請 Claude App 打開它。
 * 🎯 直接呼叫 App 的傳話工具，不經過模型：不花額度，也不會插進這個 session 正在做的事。
 *    （試過請另一個 session 的模型代傳，連續幾次它就懷疑是迴圈而停手。）
 * 🔒 能不能叫、叫誰、多久一次、傳什麼字，都由 claude-hub wake-claim 決定，這裡只負責傳。
 * 🔧 每個開著的 session 都會載入，同一筆只有一個領得到。平常每兩秒只讀一個小檔，沒有工作時不啟動任何程式。
 * 🔒 失敗一律吞掉，不能讓 session 因此出錯；信照舊排隊，管理頁會顯示叫醒失敗。
 */
const CLI = ['__CLAUDE_HUB_EXE__'] // install.ps1 會換成實際路徑
const FLAG = '__CLAUDE_HUB_HOME__/wake.json.waiting'
const SERVER = 'ccd_session_mgmt' // Claude App 內建；終端機開的 session 沒有，就不去領

let started = false
// 🔧 領取出錯（設定檔壞了、磁碟滿了）就隔越來越久再試，免得每個 session 一直啟動程式
let resting = 0
let failures = 0

async function tick($: any) {
  // 旗標寫的是「幾時到幾時可以領」
  const due = async () => {
    const [from, to] = String(await $.fs.read(FLAG).catch(() => '')).split(' ').map(Number)
    const now = (await $.clock.now()) / 1000
    return from > 0 && now >= from && now <= to
  }
  if ((await $.clock.now()) < resting || !(await due())) return
  // 🎯 錯開：不要每個 session 同時啟動一個程式去搶
  await $.clock.sleep(Math.random() * 1500)
  if (!(await due())) return
  if (!(await $.mcp.connect(SERVER)).isConnected) return
  const got = await $.process.run([...CLI, 'wake-claim'], { timeoutMs: 20_000 }).catch(() => ({ exitCode: -1, stdout: '' }))
  if (got.exitCode !== 0) {
    resting = (await $.clock.now()) + 10_000 * 2 ** Math.min(failures++, 6)
    return
  }
  failures = 0
  if (!got.stdout.trim()) return
  const job = JSON.parse(got.stdout)
  const ok = await $.mcp
    .call(SERVER, 'send_message', { session_id: job.session, message: job.text })
    .then((r: any) => !r.isError, () => false)
  await $.process.run([...CLI, 'wake-done', job.id, ok ? 'ok' : 'failed'], { timeoutMs: 20_000 })
}

/** 由 register.ts 在 session.start 呼叫（同一個事件一個外掛只能掛一次）。 */
export function startWake($: any) {
  if (started) return
  started = true
  let busy = false
  $.clock.every(2000, () => {
    if (busy) return
    busy = true
    tick($).catch(() => undefined).then(() => { busy = false })
  })
}
