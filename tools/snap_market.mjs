/* 生成「大盘」视图的静态快照页（levels.json → renderLevels），供 390px 截图核验。
   用法：node tools/snap_market.mjs <输出目录> [指数下标 0/1] [输出文件名]
   与 snap_val.mjs 同思路：不启动浏览器、不依赖网络，直接复用线上 app.js + styles.css。 */
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const OUTDIR = process.argv[2] || path.join(ROOT, 'web');
const SEL = Number(process.argv[3] || 0);
const NAME = process.argv[4] || `snap_m${SEL}.html`;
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

const lv = JSON.parse(fs.readFileSync(path.join(DATA, 'levels.json'), 'utf8'));
ctx.__lv = lv;
vm.runInContext(`state.levels = __lv; state.idxSel = ${SEL};`, ctx);
const html = vm.runInContext(`renderLevels(__lv, ${SEL})`, ctx);

let page = fs.readFileSync(path.join(ROOT, 'web', 'index.html'), 'utf8');
page = page.replace(/<div id="lvCard" hidden><\/div>/, `<div id="lvCard">${html}</div>`);
page = page.replace(/<div id="body">[\s\S]*?<\/div>\s*<\/main>/, '<div id="body"></div>\n</main>');
page = page.replace(/<script type="module" src="app.js"><\/script>/, '');
page = page.replace('<button data-view="market">', '<button data-view="market" class="on">')
           .replace('<button data-view="score" class="on">', '<button data-view="score">');
const I = lv.indices[SEL] || lv.indices[0];
page = page.replace('<div class="macro" id="macro">加载中…</div>',
  `<div class="macro" id="macro"><b>大盘 · ${I.name}</b>
   <span class="ts">数据 ${lv.updated} · ${I.date} 收盘 ${I.close}</span></div>`);

fs.mkdirSync(OUTDIR, { recursive: true });
const fp = path.join(OUTDIR, NAME);
fs.writeFileSync(fp, page, 'utf8');
console.log(`snapshot -> ${fp} (${(page.length / 1024).toFixed(0)} KB)`);
