// One ephemeral browser, no HTTP debug port. Never log CDP data, page text, or URLs.
import { spawn } from "node:child_process"
import { readFileSync } from "node:fs"
import { setTimeout as pause } from "node:timers/promises"

const options = JSON.parse(readFileSync(0, "utf8"))
const portal = "https://xsrz.fudan.edu.cn"
const idp = "https://id.fudan.edu.cn"
const libDir = process.env.SCHOLAR_FETCH_LIB_DIR || "helper/usr/lib/x86_64-linux-gnu"
const browser = spawn(options.chromium, [
  "--remote-debugging-pipe", "--disable-gpu", "--disable-background-networking",
  "--no-first-run", "--no-default-browser-check", "--no-proxy-server", "--disable-quic",
  "--disable-sync", "--disable-extensions", "--disable-breakpad", "--disable-crash-reporter",
  "--incognito", "--user-data-dir=" + process.cwd() + "/browser",
  "--host-resolver-rules=MAP xsrz.fudan.edu.cn " + options.portal +
    ", MAP id.fudan.edu.cn " + options.idp + ", MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
  portal + "/srun_portal_sso"
], {stdio: ["ignore","ignore","ignore","pipe","pipe"],
    env: {...process.env, LD_LIBRARY_PATH: process.cwd() + "/" + libDir}})
let pending = new Map(), sequence = 0, buffer = "", sessionId, submitted = false
browser.on("error", () => finish("browser_unavailable"))
browser.stdio[3].on("error", () => {})
browser.stdio[4].setEncoding("utf8")
browser.stdio[4].on("data", chunk => {
  buffer += chunk
  for (let n; (n = buffer.indexOf("\0")) >= 0;) {
    const message = JSON.parse(buffer.slice(0, n))
    buffer = buffer.slice(n + 1)
    pending.get(message.id)?.(message.result)
    pending.delete(message.id)
  }
})

function call(method, params = {}, sid) {
  const id = ++sequence
  return new Promise(resolve => {
    pending.set(id, resolve)
    browser.stdio[3].write(JSON.stringify({id, method, params, sessionId: sid}) + "\0")
  })
}
async function evaluate(expression) {
  const r = await call("Runtime.evaluate", {expression,returnByValue: true}, sessionId)
  return r?.result?.value
}
function inspect() {
  // Origin is checked again in the page, including just before each field is filled.
  if (location.origin === "https://xsrz.fudan.edu.cn") {
    return /登录成功|认证成功/.test(document.body?.innerText) ? "success" : "portal"
  }
  if (location.origin !== "https://id.fudan.edu.cn") return "redirect"
  const text = document.body?.innerText ?? ""
  if (/密码错误|用户名或密码不正确|密码不正确|账号已锁定/.test(text)) return "rejected"
  if (/请输入验证码|二次验证|扫码确认|多因素认证/.test(text)) return "manual_verification"
  const user = document.getElementById("login-username")
  const password = document.getElementById("login-password")
  const button = document.querySelector("button.content_submit")
  return user && password?.type === "password" && button ? "form_ready" : "idp"
}
function fill(account, password) {
  if (location.origin !== "https://id.fudan.edu.cn" || window !== top) return false
  const user = document.getElementById("login-username")
  const secret = document.getElementById("login-password")
  const button = document.querySelector("button.content_submit")
  if (!user || secret?.type !== "password" || !button) return false
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value").set
  for (const [field, value] of [[user,account],[secret,password]]) {
    field.focus()
    setter.call(field,value)
    field.dispatchEvent(new Event("input", {bubbles:true}))
    field.dispatchEvent(new Event("change", {bubbles:true}))
    field.blur()
  }
  return true
}
async function run() {
  let state = "starting"
  for (let i = 0; i < 110; i++) {
    await pause(400)
    const tabs = (await call("Target.getTargets"))?.targetInfos || []
    const page = tabs.find(t => t.type === "page" && (t.url.startsWith(portal+"/") || t.url.startsWith(idp+"/")))
    if (!page) continue
    if (!sessionId) sessionId = (await call("Target.attachToTarget", {targetId: page.targetId, flatten:true}))?.sessionId
    if (!sessionId) continue
    const frame = (await call("Page.getFrameTree", {}, sessionId))?.frameTree?.frame
    if (!frame?.url.startsWith(portal + "/") && !frame?.url.startsWith(idp + "/")) continue
    state = await evaluate("(" + inspect.toString() + ")()") ?? "redirect"
    if (["success","rejected","manual_verification"].includes(state)) return state
    if (state !== "form_ready" || submitted) continue
    if (!options.credentials) return state
    if (!frame.url.startsWith(idp+"/")) return "origin_changed"
    const {account, password} = options.credentials
    submitted = true
    const ok = await evaluate("(" + fill.toString() + ")(" + JSON.stringify(account) + "," + JSON.stringify(password) + ")")
    if (!ok) return "form_changed"
    await pause(250)
    await evaluate('location.origin === "https://id.fudan.edu.cn" && document.querySelector("button.content_submit")?.click()')
  }
  return submitted ? "no_confirmation" : "timeout_" + state
}
let done = false
function finish(state) {
  if (done) return
  done = true
  console.log(JSON.stringify({state, submitted}))
  browser.kill("SIGTERM")
  setTimeout(() => { browser.kill("SIGKILL"); process.exit(0) }, 1500).unref()
  clearTimeout(timer)
}
const timer = setTimeout(() => finish("browser_timeout"), 55000)
process.on("SIGTERM", () => finish("interrupted"))
run().then(finish, () => finish("browser_error"))
