const puppeteer = require('puppeteer-core');
(async () => {
  const browser = await puppeteer.connect({
    browserURL: 'http://172.18.0.5:9222',
    defaultViewport: {width: 1280, height: 900},
  });
  const page = await browser.newPage();
  await page.setCookie({
    name: 'session', value: process.env.SESSION_COOKIE,
    domain: 'web', path: '/', httpOnly: false, secure: false,
  });
  const resp = await page.goto('http://web:8000/dashboard', { waitUntil: 'networkidle2' });
  console.log('status:', resp.status());
  console.log('final url:', page.url());
  const meta = await page.evaluate(() => ({
    title: document.title,
    bodyChild0: document.body.firstElementChild ? document.body.firstElementChild.outerHTML.slice(0, 200) : '(empty body)',
    hasTodayBody: !!document.getElementById('today-chat-body'),
    bodyLen: document.body.innerHTML.length,
  }));
  console.log('meta:', JSON.stringify(meta));
  await page.close();
  await browser.disconnect();
})().catch(e => { console.error(e); process.exit(1); });
