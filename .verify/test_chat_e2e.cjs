// End-to-end browser test of the chat persistence flow against the
// REAL running dashboard.  Drives Chromium via puppeteer-core through
// the actual /dashboard route with a signed session cookie minted
// from the web container.
//
// Flow:
//   1. Plant the session cookie + navigate to /dashboard.
//   2. Wait for today view to render.
//   3. Read initial diagnostic state (st/sh/ch).
//   4. Type a question into the today chat input, submit, wait for
//      the agent bubble to land.
//   5. Inspect chat-body: expect >=2 bubbles (user + agent), then
//      record scrollHeight, clientHeight, scrollable status.
//   6. Read localStorage.dio.chat.today directly — verify the turns
//      were actually persisted.
//   7. Reload the page (simulating the user's hard-refresh).
//   8. Wait for rehydration to fire.
//   9. Re-inspect chat-body: expect SAME bubbles back (the test that
//      the user's "I cannot see the initial message" complaint is
//      actually fixed).
//   10. Re-record sh/ch — expect sh >= clientHeight (overflow exists).
//
// Exit code: 0 = full pipeline green.

const puppeteer = require('puppeteer-core');

const DASHBOARD_URL = 'http://web:8000/dashboard';
const SESSION_COOKIE_NAME = 'session';

const SESSION_COOKIE = process.env.SESSION_COOKIE;
if (!SESSION_COOKIE) {
  console.error('Set SESSION_COOKIE env var');
  process.exit(2);
}

const sleep = ms => new Promise(r => setTimeout(r, ms));

(async () => {
  const browser = await puppeteer.connect({
    browserURL: 'http://172.18.0.5:9222',
    defaultViewport: {width: 1280, height: 900},
  });
  const page = await browser.newPage();
  // Plant the cookie BEFORE navigation.
  await page.setCookie({
    name: SESSION_COOKIE_NAME,
    value: SESSION_COOKIE,
    domain: 'web',
    path: '/',
    httpOnly: false,
    secure: false,
  });

  console.log('[1] navigating to', DASHBOARD_URL);
  const resp = await page.goto(DASHBOARD_URL, { waitUntil: 'networkidle2', timeout: 30000 });
  console.log('   HTTP', resp.status());

  // Wait for today-chat-body
  await page.waitForSelector('#today-chat-body', { timeout: 15000 });
  console.log('[2] today-chat-body present');

  // Read initial state
  const state0 = await page.evaluate(() => {
    const cb = document.getElementById('today-chat-body');
    const cs = getComputedStyle(cb);
    return {
      msgCount: cb.querySelectorAll('.chat-msg').length,
      sh: cb.scrollHeight, ch: cb.clientHeight,
      oy: cs.overflowY,
      localStorageBefore: localStorage.getItem('dio.chat.today'),
    };
  });
  console.log('[3] initial:', JSON.stringify(state0));

  // Clear any prior history (so this test runs deterministic)
  await page.evaluate(() => {
    localStorage.removeItem('dio.chat.today');
    document.getElementById('today-chat-body').innerHTML = '';
  });

  // Send a question
  console.log('[4] typing question + submitting');
  await page.focus('#today-chat-input');
  await page.keyboard.type('Test ping: respond briefly with two paragraphs.');
  await page.keyboard.press('Enter');

  // Wait for agent response — pending bubble disappears and
  // there are at least 2 messages
  const waitForReply = async (timeoutMs) => {
    const t0 = Date.now();
    while (Date.now() - t0 < timeoutMs) {
      const got = await page.evaluate(() => {
        const cb = document.getElementById('today-chat-body');
        const msgs = cb.querySelectorAll('.chat-msg');
        const pending = cb.querySelector('[id^=pending-]');
        const agentBubble = cb.querySelector('.chat-msg.agent .ch-bubble');
        return {
          count: msgs.length,
          pending: !!pending,
          agentText: agentBubble ? agentBubble.textContent.slice(0, 80) : '',
        };
      });
      if (got.count >= 2 && !got.pending && got.agentText) return got;
      await sleep(500);
    }
    return null;
  };
  const after = await waitForReply(60000);
  if (!after) throw new Error('agent reply timed out after 60s');
  console.log('[5] after reply: count=' + after.count + ' agent="' + after.agentText + '..."');

  // Inspect state + localStorage
  const state1 = await page.evaluate(() => {
    const cb = document.getElementById('today-chat-body');
    const raw = localStorage.getItem('dio.chat.today');
    return {
      msgCount: cb.querySelectorAll('.chat-msg').length,
      sh: cb.scrollHeight, ch: cb.clientHeight,
      canScroll: cb.scrollHeight > cb.clientHeight,
      ls: raw,
      lsTurns: raw ? JSON.parse(raw).turns.length : 0,
    };
  });
  console.log('[6] post-reply:', JSON.stringify({
    msgCount: state1.msgCount, sh: state1.sh, ch: state1.ch,
    canScroll: state1.canScroll, lsTurns: state1.lsTurns,
  }));

  // Reload
  console.log('[7] reloading page...');
  await page.reload({ waitUntil: 'networkidle2' });
  await page.waitForSelector('#today-chat-body', { timeout: 15000 });
  // Give rehydration a moment
  await sleep(1500);

  const state2 = await page.evaluate(() => {
    const cb = document.getElementById('today-chat-body');
    const cs = getComputedStyle(cb);
    return {
      msgCount: cb.querySelectorAll('.chat-msg').length,
      userCount: cb.querySelectorAll('.chat-msg.user').length,
      agentCount: cb.querySelectorAll('.chat-msg.agent').length,
      sh: cb.scrollHeight, ch: cb.clientHeight,
      canScroll: cb.scrollHeight > cb.clientHeight,
      oy: cs.overflowY,
      historyMirrored: !!(window.dio && window.dio.chatHistory && window.dio.chatHistory.today),
      historyLen: (window.dio && window.dio.chatHistory && window.dio.chatHistory.today)
                  ? window.dio.chatHistory.today.length : 0,
    };
  });
  console.log('[8] post-reload:', JSON.stringify(state2));

  // Assertions
  const assertions = [
    ['session minted, dashboard reachable',      resp.status() === 200],
    ['typed message produced 2+ bubbles',        after.count >= 2],
    ['localStorage populated after reply',       state1.lsTurns >= 2],
    ['REHYDRATION renders prior bubbles',        state2.msgCount >= 2],
    ['rehydration has user AND agent',           state2.userCount >= 1 && state2.agentCount >= 1],
    ['window.dio.chatHistory mirrored after reload', state2.historyMirrored],
    ['mirror has 2+ turns after reload',         state2.historyLen >= 2],
    ['CSS overflow-y is scroll',                 state2.oy === 'scroll'],
  ];

  console.log('\n──── BROWSER E2E ASSERTIONS ────\n');
  let pass = 0, fail = 0;
  for (const [name, ok] of assertions) {
    const tag = ok ? '\x1b[32m✓\x1b[0m' : '\x1b[31m✗\x1b[0m';
    console.log('  ' + tag + ' ' + name);
    ok ? pass++ : fail++;
  }
  console.log('\n  ' + pass + '/' + (pass+fail) + ' passed\n');

  await page.close();
  await browser.disconnect();
  process.exit(fail === 0 ? 0 : 1);
})().catch(e => {
  console.error('E2E HARNESS CRASHED:', e);
  process.exit(2);
});
