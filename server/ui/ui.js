/* ==========================================================================
   随记 UI 框架 · 通用交互脚本（原生 ES，零依赖，可直接 <script src> 引入）
   --------------------------------------------------------------------------
   提供：esc / toast / modal / askText / askConfirm
        颜色工具：isHexColor / legibleFg / customColorVars / colorVars
        主题引擎：ThemeKit（白天 / 黑夜 / 跟随系统 / 定时切换）
   主题在「随记」中的完整实现（含飞牛宿主兼容）见 web/app.js 的
   fnosThemeHint / resolveTheme / applyTheme / startThemeWatcher。
   ========================================================================== */
'use strict';

/* ---------- 基础工具 ---------- */
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}
const $ = (sel, root) => (root || document).querySelector(sel);

/* ---------- 轻提示 ---------- */
let toastTimer = 0;
function toast(msg, kind) {
  const el = $('#toast');
  if (!el) return;
  el.textContent = msg;
  el.className = 'toast show' + (kind === 'err' ? ' err' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.className = 'toast'; }, 2200);
}

/* ---------- 弹窗：返回 Promise，确定得到 onOk 返回值（false 表示不关闭），取消 / 点遮罩得到 null ---------- */
function modal(opts) {
  const { title, body, okText = '确定', cancelText = '取消', wide = false, hideOk = false, onMount, onOk } = opts || {};
  return new Promise(resolve => {
    const root = $('#modal-root');
    root.innerHTML =
      '<div class="overlay"><div class="modal' + (wide ? ' modal-wide' : '') + '" role="dialog" aria-modal="true">' +
      '<h3>' + esc(title) + '</h3>' +
      '<div class="modal-body">' + body + '</div>' +
      '<div class="modal-foot">' +
      '<button class="btn ghost" data-m="cancel" type="button">' + esc(cancelText) + '</button>' +
      (hideOk ? '' : '<button class="btn" data-m="ok" type="button">' + esc(okText) + '</button>') +
      '</div></div></div>';
    const overlay = root.firstElementChild;
    let closed = false;
    const done = v => { if (closed) return; closed = true; root.innerHTML = ''; resolve(v); };
    overlay.addEventListener('click', e => { if (e.target === overlay) done(null); });
    root.querySelector('[data-m="cancel"]').addEventListener('click', () => done(null));
    const okBtn = root.querySelector('[data-m="ok"]');
    if (okBtn) okBtn.addEventListener('click', async () => {
      okBtn.disabled = true;
      try {
        const v = onOk ? await onOk(root) : true;
        if (v !== false) done(v === undefined ? true : v);
        else okBtn.disabled = false;
      } catch (err) {
        toast(err.message || '操作失败', 'err');
        okBtn.disabled = false;
      }
    });
    if (onMount) onMount(root);
    const inp = root.querySelector('input,textarea');
    if (inp) {
      inp.focus();
      if (okBtn) inp.addEventListener('keydown', e => {
        if (e.key === 'Enter' && inp.tagName === 'INPUT') { e.preventDefault(); okBtn.click(); }
      });
    }
  });
}
function askConfirm(title, text, okText) {
  return modal({ title, body: '<p class="muted">' + esc(text) + '</p>', okText: okText || '确定' }).then(v => v === true);
}

/* ---------- 颜色工具：色板 → CSS 变量；自定义 hex → 对比度安全的 --cl/--cd/--fl/--fd ---------- */
const HEX_COLOR = /^#[0-9a-fA-F]{6}$/;
function isHexColor(c) { return HEX_COLOR.test(String(c || '')); }
function rgbTuple(hex) { return [parseInt(hex.slice(1, 3), 16), parseInt(hex.slice(3, 5), 16), parseInt(hex.slice(5, 7), 16)]; }
function rgbToHex(rgb) { return '#' + rgb.map(v => Math.max(0, Math.min(255, Math.round(v))).toString(16).padStart(2, '0')).join(''); }
function mixRgb(a, b, t) { return a.map((v, i) => v * (1 - t) + b[i] * t); }
function relLum(rgb) {
  const c = rgb.map(v => { const s = v / 255; return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4); });
  return .2126 * c[0] + .7152 * c[1] + .0722 * c[2];
}
function contrastRatio(a, b) {
  const l1 = relLum(a), l2 = relLum(b);
  return (Math.max(l1, l2) + .05) / (Math.min(l1, l2) + .05);
}
/* 保留色相微调明暗，让前景色与背景色达到目标对比度（默认 4.2，约 WCAG AA 大号文字） */
function legibleFg(rgb, bg, target) {
  target = target || 4.2;
  if (contrastRatio(rgb, bg) >= target) return rgb;
  const to = relLum(bg) > .5 ? [0, 0, 0] : [255, 255, 255];
  for (let t = .05; t <= 1.0001; t += .05) {
    const c = mixRgb(rgb, to, t);
    if (contrastRatio(c, bg) >= target) return c;
  }
  return to;
}
/* 浅色主题混白 86% 做底、深色主题混面板色 82% 做底；搭配各自的可读前景 */
function customColorVars(hex, lightBg, darkBg) {
  const h = hex.toLowerCase();
  const rgb = rgbTuple(h);
  const lb = lightBg || [255, 255, 255], db = darkBg || [22, 30, 29];
  return '--cl:' + rgbToHex(mixRgb(rgb, lb, .86)) +
    ';--cd:' + rgbToHex(mixRgb(rgb, db, .82)) +
    ';--fl:' + rgbToHex(legibleFg(rgb, lb)) +
    ';--fd:' + rgbToHex(legibleFg(rgb, db));
}
/* 组件统一约定：--ib 作底色、--ifg 作前景（内置色板取 --c-*-bg / --c-*-fg） */
function colorVars(color) {
  if (isHexColor(color)) return customColorVars(color);
  return '--ib:var(--c-' + esc(color) + '-bg);--ifg:var(--c-' + esc(color) + '-fg)';
}

/* ---------- 主题引擎 ---------- */
const ThemeKit = (function () {
  const MODES = { system: '跟随系统', light: '白天', dark: '黑夜', schedule: '定时切换' };
  const cfg = { key: 'app_theme', defaultMode: 'system', from: '19:00', to: '07:00', metaLight: '#f1f5f4', metaDark: '#0e1413' };
  let prefs = { mode: 'system', from: cfg.from, to: cfg.to };
  let current = 'light';
  let timer = 0;

  function configure(o) {
    Object.assign(cfg, o || {});
    if (o && o.from) prefs.from = o.from;
    if (o && o.to) prefs.to = o.to;
  }
  function normalizeHm(v, fallback) {
    const m = /^([01]?\d|2[0-3]):([0-5]\d)$/.exec(String(v == null ? '' : v).trim());
    return m ? (String(Number(m[1])).padStart(2, '0') + ':' + m[2]) : (fallback || '');
  }
  /* 是否落在夜间时段内（支持跨午夜；起止相同视为未启用） */
  function inDarkSchedule(from, to, now) {
    const a = normalizeHm(from, cfg.from), b = normalizeHm(to, cfg.to);
    const d = now || new Date();
    const cur = d.getHours() * 60 + d.getMinutes();
    const s = Number(a.slice(0, 2)) * 60 + Number(a.slice(3, 5));
    const e = Number(b.slice(0, 2)) * 60 + Number(b.slice(3, 5));
    if (s === e) return false;
    return s < e ? (cur >= s && cur < e) : (cur >= s || cur < e);
  }
  function systemDark() {
    try { return !!(window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches); } catch (e) { return false; }
  }
  function resolve(mode, now) {
    if (mode === 'dark') return 'dark';
    if (mode === 'light') return 'light';
    if (mode === 'schedule') return inDarkSchedule(prefs.from, prefs.to, now) ? 'dark' : 'light';
    return systemDark() ? 'dark' : 'light';
  }
  function apply(theme) {
    current = theme;
    const root = document.documentElement;
    root.setAttribute('data-theme', theme);
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute('content', theme === 'dark' ? cfg.metaDark : cfg.metaLight);
  }
  function save() {
    try { localStorage.setItem(cfg.key, JSON.stringify({ mode: prefs.mode, from: prefs.from, to: prefs.to })); } catch (e) {}
  }
  /* 设置模式：立即生效并写入 localStorage；返回解析后的 theme */
  function setMode(mode) {
    if (!MODES[mode]) return current;
    prefs.mode = mode;
    save();
    apply(resolve(mode));
    return current;
  }
  function setRange(from, to) {
    prefs.from = normalizeHm(from, cfg.from);
    prefs.to = normalizeHm(to, cfg.to);
    save();
    apply(resolve(prefs.mode));
  }
  function tick() { const next = resolve(prefs.mode); if (next !== current) apply(next); }
  /* 启动：读缓存 → 应用 → 监听系统主题变化 / 跨标签页 storage / 页面可见性 / 30s 轮询（覆盖定时切换） */
  function init() {
    try {
      const p = JSON.parse(localStorage.getItem(cfg.key) || '{}');
      prefs = {
        mode: MODES[p.mode] ? p.mode : cfg.defaultMode,
        from: normalizeHm(p.from, cfg.from),
        to: normalizeHm(p.to, cfg.to),
      };
    } catch (e) { /* 缓存损坏时用默认值 */ }
    apply(resolve(prefs.mode));
    if (timer) clearInterval(timer);
    timer = setInterval(tick, 30000);
    try {
      const mq = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)');
      if (mq && mq.addEventListener) mq.addEventListener('change', tick);
      else if (mq && mq.addListener) mq.addListener(tick);
    } catch (e) {}
    try { window.addEventListener('storage', tick); } catch (e) {}
    try { document.addEventListener('visibilitychange', tick); } catch (e) {}
  }
  return {
    MODES, configure, init, setMode, setRange, resolve, inDarkSchedule, normalizeHm,
    get mode() { return prefs.mode; },
    get theme() { return current; },
  };
})();
