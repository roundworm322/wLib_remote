// SPDX-License-Identifier: GPL-3.0-or-later
// Run with playwright-cli run-code --filename tests/background_installs_ui_check.js.
// Installs running in the background (`?mock-installs`): the sidebar marks
// Downloads, the Downloads page lists each with where it runs and how far it
// is, and the end of a NAS install shows a toast.
async page => {
  const check = (value, message) => { if (!value) throw new Error(message); };
  const previousUrl = page.url();
  const errors = [];
  page.on('pageerror', error => errors.push(String(error)));
  try {
    await page.evaluate(() => { delete window.pywebview; localStorage.setItem('wlib-ui-motion', 'off'); });
    await page.goto(new URL('/?mock-installs#/downloads', previousUrl).toString());
    await page.reload();
    const rows = page.getByTestId('background-install');
    await rows.first().waitFor();
    check(await rows.count() === 2, 'both installs are listed');
    const states = await page.getByTestId('background-install-state').allInnerTexts();
    check(states[0] === 'On this device · Extracting 42%', `the device install shows its stage (${states[0]})`);
    check(states[1] === 'On the NAS · Waiting for the NAS to answer', `the NAS install says it waits (${states[1]})`);
    check(await page.getByTestId('downloads-empty').count() === 0, 'the page is not shown as empty');
    await page.getByTestId('installs-running').waitFor();
    const navTitle = await page.locator('a[href="#/downloads"]').getAttribute('title');
    check((navTitle || '').includes('2 installs running'), `the sidebar says so (${navTitle})`);

    await page.evaluate(() => window.dispatchEvent(new CustomEvent('wlib-background-install', {
      detail: {title: 'Saga', ok: false, message: 'The disk is full.'},
    })));
    await page.getByText('Saga was not installed').waitFor();
    await page.getByText('The disk is full.').waitFor();

    await page.goto(new URL('/#/downloads', previousUrl).toString());
    await page.reload();
    await page.getByTestId('downloads-empty').waitFor();
    check(await page.getByTestId('installs-running').count() === 0, 'no mark without installs');
    check(!errors.length, `no page errors (${errors.join('; ')})`);
  } finally {
    await page.evaluate(() => localStorage.removeItem('wlib-ui-motion'));
    await page.goto(previousUrl);
  }
}
