// 檢查 frontend/index.html 內所有 <script> 區塊是否有 JS 語法錯誤
// （原本只檢查第一個區塊；區網共用的檢視者程式放在最前面後，主程式就不會被檢查）
// 各區塊分開檢查（只檢查語法；區塊之間互相引用的變數不影響語法檢查）
// 用法（任意目錄皆可）：node scripts/dev/check_ui_syntax.js
const fs = require('fs');
const path = require('path');
const { Script } = require('vm');

const uiPath = path.join(__dirname, '..', '..', 'frontend', 'index.html');
const code = fs.readFileSync(uiPath, 'utf8');
const blocks = [...code.matchAll(/<script\b(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/gi)].map(m => m[1]);
let failed = false;
blocks.forEach((content, i) => {
    try {
        new Script(content);
    } catch (e) {
        failed = true;
        console.error(`第 ${i + 1} 個 <script> 區塊：${e.message}`);
        const m = e.stack.match(/evalmachine\.<anonymous>:(\d+):/);
        if (m) console.error('區塊內第 ' + m[1] + ' 行');
    }
});
if (failed) {
    process.exitCode = 1;
} else {
    console.log(`OK: ${path.relative(process.cwd(), uiPath)}（${blocks.length} 個 <script> 區塊）`);
}
