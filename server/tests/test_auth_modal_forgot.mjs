// 登录弹窗「忘记密码」入口回归守卫（2026-12-18 用户截图反馈：登录框只有「没有账号？注册」）
//
// 需求：网页版登录弹窗要有「忘记密码？」入口。后端 /api/auth/reset-code + /api/auth/reset
//       与个人中心那套重置流程早已存在，本改动只在弹窗补入口 + 内嵌一份轻量重置表单。
// 本测试抽 index.html / app.js / auth.py / styles.css 真源码断言，杜绝「测试全绿但线上没生效」。
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = join(dirname(fileURLToPath(import.meta.url)), '..', '..');
const indexHtml = readFileSync(join(root, 'web', 'index.html'), 'utf8');
const appJs = readFileSync(join(root, 'web', 'app.js'), 'utf8');
const stylesCss = readFileSync(join(root, 'web', 'styles.css'), 'utf8');
const authPy = readFileSync(join(root, 'server', 'routers', 'auth.py'), 'utf8');

// ---- ① 弹窗 HTML 切片 ----
const s = indexHtml.indexOf('<dialog id="authModal"');
assert.ok(s > 0, '找不到 #authModal');
const e = indexHtml.indexOf('</dialog>', s);
const dlg = indexHtml.slice(s, e);

// 忘记密码按钮必须存在，且与「注册」入口同在按钮区
assert.ok(/id="amForgotBtn"[^>]*>\s*忘记密码/.test(dlg),
  '登录弹窗缺少「忘记密码？」按钮（#amForgotBtn）');
assert.ok(/id="amSwitch"[^>]*>没有账号？注册/.test(dlg), '注册入口不应被顺手删掉');
assert.ok(dlg.indexOf('amForgotBtn') > dlg.indexOf('amSwitch'),
  '「忘记密码」应排在「没有账号？注册」之后');

// 内嵌重置表单：三个字段 + 发送/重置/返回 + 默认隐藏
for (const id of ['amResetBox', 'amResetIdent', 'amResetCode', 'amResetPw',
                  'amResetSendBtn', 'amResetSubmit', 'amResetBack']) {
  assert.ok(dlg.includes(`id="${id}"`), `弹窗缺少重置表单节点 #${id}`);
}
assert.ok(/id="amResetBox"[^>]*\bhidden\b/.test(dlg),
  '#amResetBox 必须默认 hidden（打开弹窗先看到登录，不是重置）');
assert.ok(/id="amLoginForm"/.test(dlg) && /id="amLoginActions"/.test(dlg),
  '登录表单/按钮区需带 id，amShowReset 才能切换显隐');

// ---- ② CSS：hidden 必须在 flex/grid 容器上生效 ----
assert.ok(/#authModal\s+\[hidden\]\s*\{[^}]*display:\s*none/.test(stylesCss),
  'styles.css 缺少 #authModal [hidden]{display:none} —— .uc-form/.uc-bulk-actions 的 display 会盖掉 hidden 属性，导致两套表单同屏');

// ---- ③ app.js：节点登记 + 行为接线 ----
for (const id of ['amForgotBtn', 'amResetBox', 'amResetIdent', 'amResetCode', 'amResetPw',
                  'amResetSendBtn', 'amResetSubmit', 'amResetBack']) {
  assert.ok(new RegExp(`${id}\\s*:\\s*\\$\\('${id}'\\)`).test(appJs),
    `app.js 的 el 表未登记 #${id}`);
}
assert.ok(/el\.amForgotBtn\.addEventListener\('click',\s*\(\)\s*=>\s*amShowReset\(true\)\)/.test(appJs),
  '「忘记密码」按钮未接到 amShowReset(true)');
assert.ok(/el\.amResetBack\.addEventListener\('click',\s*\(\)\s*=>\s*amShowReset\(false\)\)/.test(appJs),
  '「返回登录」未接回 amShowReset(false)');
// 打开弹窗时回到登录态，防止上次停在重置页
assert.ok(/amShowReset\(false\)[\s\S]{0,120}el\.authModal\.showModal\(\)/.test(appJs),
  '打开弹窗前未重置为登录态（会残留上次的「找回密码」页）');
// 显隐切换必须三处都做：重置框显示、登录表单隐藏、登录按钮区隐藏
const showStart = appJs.indexOf('const amShowReset = (show) => {');
assert.ok(showStart > 0, '找不到 amShowReset 函数体');
const showFn = appJs.slice(showStart, appJs.indexOf("if (el.amForgotBtn)", showStart));
assert.ok(showFn.includes('el.amResetBox.hidden'), 'amShowReset 切片失败');
assert.ok(/el\.amResetBox\.hidden = !show/.test(showFn), 'amShowReset 未切换 #amResetBox');
assert.ok(/el\.amLoginForm\.hidden = !!show/.test(showFn), 'amShowReset 未隐藏登录表单');
assert.ok(/el\.amLoginActions\.hidden = !!show/.test(showFn), 'amShowReset 未隐藏登录按钮区');
// 邮箱预填：从登录框带过去，少让用户重输
assert.ok(/el\.amResetIdent\.value = el\.amIdentifier\.value\.trim\(\)/.test(showFn),
  '未把登录框里的邮箱预填到重置表单');

// ---- ④ 接口调用真实存在（复用后端，不另造轮子）----
assert.ok(/request\('\/api\/auth\/reset-code'/.test(appJs),
  'app.js 未调用 /api/auth/reset-code 发送验证码');
assert.ok(/request\('\/api\/auth\/reset'/.test(appJs),
  'app.js 未调用 /api/auth/reset 完成重置');
assert.ok(/@router\.post\(['"]\/api\/auth\/reset-code['"]\)/.test(authPy),
  '后端缺 /api/auth/reset-code 端点（前端会拿 404）');
assert.ok(/@router\.post\(['"]\/api\/auth\/reset['"]\)/.test(authPy),
  '后端缺 /api/auth/reset 端点（前端会拿 404）');

// 校验必须在前端做，不能把非法邮箱发给后端
assert.ok(/_EMAIL_OK_RE\.test\(ident\)/.test(appJs),
  '发送验证码前未用 _EMAIL_OK_RE 校验邮箱');
assert.ok(/pw\.length < 6/.test(appJs), '重置时未校验新密码至少 6 位');

console.log('✅ 登录弹窗「忘记密码」入口守卫通过（按钮/表单/显隐/接口/校验全链路）');
