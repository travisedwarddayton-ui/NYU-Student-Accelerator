const puppeteer = require('puppeteer-core');
const fs = require('fs');

(async () => {
  const dashboardHtml = fs.readFileSync(
    '/mnt/projects/dev/pac-student-platform/app/templates/dashboard.html',
    'utf8');

  function pullFn(name) {
    const re = new RegExp('\\bfunction\\s+' + name + '\\s*\\(', 'g');
    const m = re.exec(dashboardHtml);
    if (!m) throw new Error('cannot find function ' + name);
    let i = m.index;
    while (dashboardHtml[i] !== '{') i++;
    let depth = 0;
    for (let j = i; j < dashboardHtml.length; j++) {
      if (dashboardHtml[j] === '{') depth++;
      else if (dashboardHtml[j] === '}') {
        depth--;
        if (depth === 0) return dashboardHtml.slice(m.index, j + 1);
      }
    }
    throw new Error('unterminated function ' + name);
  }

  // String of helpers to inject into the page context.
  const helpers = `
    window.dio = { chatHistory: {} };
    const DIO_HISTORY_TTL_MS = 7 * 24 * 60 * 60 * 1000;
    const DIO_HISTORY_MAX_TURNS = 60;
    function esc(s){
      const d=document.createElement('div');d.textContent=s||'';
      return d.innerHTML;
    }
    function chatBubbleHtml(role, label, html){
      return '<div class="chat-msg ' + role + '">' +
             '<div class="ch-from">' + label + '</div>' +
             '<div class="ch-bubble">' + html + '</div></div>';
    }
    function renderAgentMarkdown(s){
      return (s||'').split(/\\n{2,}/).map(p => '<p>' + esc(p) + '</p>').join('');
    }
    function _threadKey(kind, id){
      return (kind === 'today' || kind === 'week') ? kind : kind+':'+id;
    }
    ${pullFn('_threadKeyFromId')}
    ${pullFn('_historyStorageKey')}
    ${pullFn('loadHistoryFromStorage')}
    ${pullFn('saveHistoryToStorage')}
    ${pullFn('rehydrateChatBody')}
    // expose to page scope explicitly
    window.__t = {
      _threadKey, _threadKeyFromId,
      _historyStorageKey, loadHistoryFromStorage, saveHistoryToStorage,
      rehydrateChatBody,
      chatBubbleHtml, renderAgentMarkdown, esc,
      DIO_HISTORY_TTL_MS, DIO_HISTORY_MAX_TURNS,
    };
  `;

  const browser = await puppeteer.connect({
    browserURL: 'http://172.18.0.5:9222',
    defaultViewport: null,
  });
  const page = await browser.newPage();

  // Use http://agents:9876/test.html then build the DOM + helpers programmatically —
  // bypasses CSP restrictions on data: URLs.
  await page.goto('http://agents:9876/test.html');
  await page.evaluate(helpers);

  const result = await page.evaluate(() => {
    const t = window.__t;
    const out = [];
    const A = (name, cond, detail) =>
      out.push({ name, ok: !!cond, detail: cond ? '' : (detail || '') });

    // Clear state for a fresh run
    localStorage.clear();
    window.dio.chatHistory = {};

    // 1. save/load round-trip
    const tkey = 'today';
    const turns = [
      { role: 'user', content: 'what should I focus on?' },
      { role: 'assistant', content: 'Identity reflection.\n\nGrounding.\n\nNext step.' },
      { role: 'user', content: 'why?' },
      { role: 'assistant', content: 'Because of X.\n\nAnd Y.' },
    ];
    t.saveHistoryToStorage(tkey, turns);
    const loaded = t.loadHistoryFromStorage(tkey);
    A('round-trip preserves all 4 turns', loaded.length === 4, 'got ' + loaded.length);
    A('round-trip preserves content fidelity',
      loaded[0].content === 'what should I focus on?' &&
      loaded[3].content === 'Because of X.\n\nAnd Y.');

    // 2. TTL eviction
    const expiredWrap = {
      savedAt: Date.now() - (8 * 24 * 60 * 60 * 1000),
      turns: [{ role: 'user', content: 'old' }],
    };
    localStorage.setItem('dio.chat.expired', JSON.stringify(expiredWrap));
    const expiredLoaded = t.loadHistoryFromStorage('expired');
    A('TTL evicts >7d entries', expiredLoaded.length === 0);
    A('TTL eviction removes key from storage',
      localStorage.getItem('dio.chat.expired') === null);

    // 3. 60-turn cap on save
    const bigTurns = [];
    for (let i = 0; i < 100; i++)
      bigTurns.push({ role: i % 2 ? 'assistant' : 'user', content: 'turn ' + i });
    t.saveHistoryToStorage('big', bigTurns);
    const bigLoaded = t.loadHistoryFromStorage('big');
    A('60-turn cap enforced on save', bigLoaded.length === 60, 'got ' + bigLoaded.length);
    A('60-turn cap keeps tail (most recent)',
      bigLoaded[0].content === 'turn 40' && bigLoaded[59].content === 'turn 99');

    // 4. rehydrate fills empty body
    const cb = document.getElementById('cb');
    cb.innerHTML = '';
    t.rehydrateChatBody(cb, tkey);
    const msgs = cb.querySelectorAll('.chat-msg');
    A('rehydrate renders 4 bubbles into empty body', msgs.length === 4, 'got ' + msgs.length);
    A('rehydrate produces 2 user + 2 agent bubbles',
      cb.querySelectorAll('.chat-msg.user').length === 2 &&
      cb.querySelectorAll('.chat-msg.agent').length === 2);
    A('rehydrate mirrors back to window.dio.chatHistory',
      window.dio.chatHistory[tkey] && window.dio.chatHistory[tkey].length === 4);

    // 5. rehydrate is idempotent on populated body
    const beforeHtml = cb.innerHTML;
    t.rehydrateChatBody(cb, tkey);
    A('rehydrate is idempotent (no double-render)', cb.innerHTML === beforeHtml);

    // 6. Scroll bug closes: sh > ch when content exists
    const tallTurns = [];
    for (let i = 0; i < 12; i++) {
      tallTurns.push({ role: 'user', content: 'turn ' + i });
      tallTurns.push({ role: 'assistant',
        content: 'paragraph 1\n\nparagraph 2\n\nparagraph 3' });
    }
    t.saveHistoryToStorage('scroll', tallTurns);
    cb.innerHTML = '';
    t.rehydrateChatBody(cb, 'scroll');
    A('rehydrated content overflows the 300px body (sh > ch)',
      cb.scrollHeight > cb.clientHeight,
      'sh=' + cb.scrollHeight + ' ch=' + cb.clientHeight);
    A('overflow-y is scroll (CSS in effect)',
      getComputedStyle(cb).overflowY === 'scroll',
      getComputedStyle(cb).overflowY);

    // 7. _threadKeyFromId mapping
    A('today-chat-body → today', t._threadKeyFromId('today-chat-body') === 'today');
    A('week-chat-body  → week',  t._threadKeyFromId('week-chat-body') === 'week');
    A('unknown id → null', t._threadKeyFromId('whatever') === null);

    return out;
  });

  console.log('\n──── chat persistence verification ────\n');
  let pass = 0, fail = 0;
  for (const a of result) {
    const tag = a.ok ? '\x1b[32m✓\x1b[0m' : '\x1b[31m✗\x1b[0m';
    console.log(`  ${tag} ${a.name}${a.detail ? '  →  ' + a.detail : ''}`);
    a.ok ? pass++ : fail++;
  }
  console.log(`\n  ${pass}/${pass+fail} passed\n`);

  await page.close();
  await browser.disconnect();
  process.exit(fail === 0 ? 0 : 1);
})().catch(e => {
  console.error('HARNESS CRASHED:', e);
  process.exit(2);
});
