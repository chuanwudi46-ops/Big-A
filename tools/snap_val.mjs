/* 生成估值视图的静态快照页，供无头浏览器截图核验。
   headless 截图在 fetch 完成前就会拍，所以不能直接截 index.html：
   这里用与线上完全相同的 app.js + styles.css 渲染出 HTML，再嵌回 index.html 骨架。
   用法：node tools/snap_val.mjs <输出目录> */
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const OUTDIR = process.argv[2] || path.join(ROOT, 'web');
const DATA = path.join(ROOT, 'web', 'data');

let src = fs.readFileSync(path.join(ROOT, 'web', 'app.js'), 'utf8');
src = src.replace(/(^|\n)boot\(\)\s*;/, '$1/* boot disabled */');

const ctx = {
  console, JSON, Math, Array, Promise, Object, String, Number, Error, Date,
  setTimeout, clearTimeout, isNaN, parseFloat, parseInt,
  fetch: () => Promise.reject(new Error('offline')),
  document: {
    querySelector: () => null, querySelectorAll: () => [], addEventListener: () => {},
    createElement: () => ({ style: {}, classList: { toggle() {}, add() {} } }),
  },
  window: { addEventListener: () => {}, scrollTo: () => {} },
  localStorage: { getItem: () => null, setItem: () => {} },
  navigator: {},
};
vm.createContext(ctx);
vm.runInContext(src, ctx);

const val = JSON.parse(fs.readFileSync(path.join(DATA, 'valuation.json'), 'utf8'));
ctx.__val = val;
vm.runInContext('state.val = __val; state.valIdx = "沪深300";', ctx);
const html = vm.runInContext('renderValuation()', ctx);

let page = fs.readFileSync(path.join(ROOT, 'web', 'index.html'), 'utf8');
page = page.replace(/<div id="body">[\s\S]*?<\/div>\s*<\/main>/,
  `<div id="body">${html}</div>\n</main>`);
page = page.replace(/<script type="module" src="app.js"><\/script>/, '');
// 高亮「估值情绪」tab，让截图与用户点进去的观感一致
page = page.replace('<button data-view="val">', '<button data-view="val" class="on">')
           .replace('<button data-view="score" class="on">', '<button data-view="score">');
page = page.replace('<div class="macro" id="macro">加载中…</div>',
  `<div class="macro" id="macro"><b>估值情绪</b>
   <span class="ts">数据 ${val.updated} · ${val.mode === 'full' ? '完整档' : '情绪档'}</span></div>`);

fs.mkdirSync(OUTDIR, { recursive: true });
const fp = path.join(OUTDIR, 'snap.html');
fs.writeFileSync(fp, page, 'utf8');
console.log(`snapshot -> ${fp} (${(page.length / 1024).toFixed(0)} KB)`);
