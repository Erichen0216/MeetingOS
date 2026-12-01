// 檢查 frontend/index.html 內第一個 <script> 區塊是否有 JS 語法錯誤
// 用法（任意目錄皆可）：node scripts/dev/check_ui_syntax.js
const fs = require('fs');
const path = require('path');
const { Script } = require('vm');

const uiPath = path.join(__dirname, '..', '..', 'frontend', 'index.html');
const code = fs.readFileSync(uiPath, 'utf8');
const scripts = code.match(/<script\b[^>]*>([\s\S]*?)<\/script>/gi);
const content = scripts[0].replace(/<script\b[^>]*>|<\/script>/gi, '');
try {
    new Script(content);
    console.log('OK: ' + path.relative(process.cwd(), uiPath));
} catch(e) {
    console.error(e.message);
    const m = e.stack.match(/evalmachine\.<anonymous>:(\d+):/);
    if(m) console.error('Line: ' + m[1]);
    process.exitCode = 1;
}
