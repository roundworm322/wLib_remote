// SPDX-License-Identifier: GPL-3.0-or-later
// Run with playwright-cli run-code --filename tests/install_worker_ui_check.js.
// Settings, Install worker: each switch turns when its visible track is
// clicked (not only its row title), and Test connection says when "Install on
// the NAS" is off. The download picker names the reason when the worker is set
// up but cannot take a download (`?mock-worker=away`), and Test connection
// names archives the worker's image cannot extract (`?mock-worker=no-rar`).
async page => {
  const check = (value, message) => { if (!value) throw new Error(message); };
  const previousUrl = page.url();
  const keys = ['wlib-mock-worker', 'wlib-mock-games', 'wlib-mock-platform', 'wlib-ui-motion', 'wlib-mock-last-update-check'];
  const previous = await page.evaluate(keys => keys.map(key => [key, localStorage.getItem(key)]), keys);
  const errors = [];
  page.on('pageerror', error => errors.push(String(error)));
  const saved = () => page.evaluate(() => JSON.parse(localStorage.getItem('wlib-mock-worker') || '{}'));
  const track = id => page.locator(`#${id} + .ui-toggle`);
  const waitSaved = (key, value) => page.waitForFunction(
    ({key, value}) => JSON.parse(localStorage.getItem('wlib-mock-worker') || '{}')[key] === value,
    {key, value},
  );
  try {
    await page.evaluate(() => {
      delete window.pywebview;
      localStorage.removeItem('wlib-mock-worker');
      localStorage.setItem('wlib-mock-platform', 'linux');
      localStorage.setItem('wlib-ui-motion', 'off');
    });
    await page.goto(new URL('/?mock-worker#/settings#install-worker', previousUrl).toString());
    await page.reload();
    const enabled = page.locator('#install-worker-enabled');
    await track('install-worker-enabled').waitFor();
    await page.waitForFunction(() => !document.querySelector('#install-worker-enabled').disabled);
    check(await enabled.isChecked(), 'the worker starts turned on');

    // The track itself, the part a user sees and clicks.
    await track('install-worker-enabled').click();
    await waitSaved('enabled', false);
    check(!await enabled.isChecked(), 'a click on the track turns the worker off');
    check(await page.locator('#install-worker-downloads').isDisabled(), 'downloads wait for the worker switch');

    await page.getByTestId('install-worker-test').click();
    await page.getByTestId('install-worker-result').waitFor();
    await page.getByTestId('install-worker-off').waitFor();
    check((await page.getByTestId('install-worker-off').innerText()).includes('Install on the NAS is off'),
      'a test with the worker off says so');

    await track('install-worker-enabled').click();
    await waitSaved('enabled', true);
    check(await enabled.isChecked(), 'a second click turns it on again');
    await page.getByTestId('install-worker-test').click();
    await page.getByTestId('install-worker-result').waitFor();
    check(await page.getByTestId('install-worker-off').count() === 0, 'the note goes once the worker is on');

    for (const [id, key] of [['install-worker-downloads', 'downloads'], ['install-worker-mods', 'mods']]) {
      await page.waitForFunction(id => !document.getElementById(id).disabled, id);
      await track(id).click();
      await waitSaved(key, false);
      check(!await page.locator(`#${id}`).isChecked(), `a click on the ${key} track turns it off`);
      await track(id).click();
      await waitSaved(key, true);
    }
    check((await saved()).enabled === true, 'the settings end as they began');
    check(await page.getByTestId('install-worker-archive-gap').count() === 0, 'a worker with every tool shows no gap');

    // A worker image without unrar or the RAR codec says so in the test.
    await page.goto(new URL('/?mock-worker=no-rar#/settings#install-worker', previousUrl).toString());
    await page.reload();
    await page.getByTestId('install-worker-test').click();
    await page.getByTestId('install-worker-result').waitFor();
    const gap = await page.getByTestId('install-worker-archive-gap').innerText();
    check(gap.includes('cannot extract .rar archives') && gap.includes('unrar'), `the test names the missing tool (${gap})`);

    // The download picker with a worker that does not answer.
    await page.evaluate(() => {
      localStorage.setItem('wlib-mock-games', JSON.stringify([
        {id: 81, title: 'Worker fixture', exe_path: '/fixture/game.sh', version: '1.0', latest_version: '2.0', f95_url: 'https://f95zone.to/threads/81/'},
      ]));
      localStorage.setItem('wlib-mock-last-update-check', '2026-11-20T10:00:00');
    });
    await page.goto(new URL('/?mock-worker=away#/updates', previousUrl).toString());
    await page.reload();
    await page.getByRole('button', {name: 'Download update', exact: true}).first().click();
    const picker = page.getByRole('dialog', {name: 'Download update'});
    await picker.getByRole('button', {name: 'Download', exact: true}).waitFor();
    const reason = picker.getByTestId('download-place-unavailable');
    await reason.waitFor();
    const text = await reason.innerText();
    check(text.includes('Download on this device') && text.includes('did not answer'), `the picker names the reason (${text})`);
    check(await picker.getByTestId('download-place').count() === 0, 'no NAS choice is offered');
    await picker.getByTestId('update-download-footer').getByRole('button', {name: 'Close', exact: true}).click();
    check(errors.length === 0, `no page errors: ${errors.join('; ')}`);
  } finally {
    await page.evaluate(previous => {
      for (const [key, value] of previous) {
        if (value === null) localStorage.removeItem(key);
        else localStorage.setItem(key, value);
      }
    }, previous);
    await page.goto(previousUrl);
  }
}
