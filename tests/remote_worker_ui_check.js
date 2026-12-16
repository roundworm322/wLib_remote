// SPDX-License-Identifier: GPL-3.0-or-later
// Run with playwright-cli run-code --filename tests/remote_worker_ui_check.js.
// Settings, Remote worker: each switch turns when its visible track is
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
    await page.goto(new URL('/?mock-worker#/settings#remote-worker', previousUrl).toString());
    await page.reload();
    const enabled = page.locator('#remote-worker-enabled');
    await track('remote-worker-enabled').waitFor();
    await page.waitForFunction(() => !document.querySelector('#remote-worker-enabled').disabled);
    check(await enabled.isChecked(), 'the worker starts turned on');

    // The track itself, the part a user sees and clicks.
    await track('remote-worker-enabled').click();
    await waitSaved('enabled', false);
    check(!await enabled.isChecked(), 'a click on the track turns the worker off');
    check(await page.locator('#remote-worker-downloads').isDisabled(), 'downloads wait for the worker switch');

    await page.getByTestId('remote-worker-test').click();
    await page.getByTestId('remote-worker-result').waitFor();
    await page.getByTestId('remote-worker-off').waitFor();
    check((await page.getByTestId('remote-worker-off').innerText()).includes('Use the remote worker is off'),
      'a test with the worker off says so');

    await track('remote-worker-enabled').click();
    await waitSaved('enabled', true);
    check(await enabled.isChecked(), 'a second click turns it on again');
    await page.getByTestId('remote-worker-test').click();
    await page.getByTestId('remote-worker-result').waitFor();
    check(await page.getByTestId('remote-worker-off').count() === 0, 'the note goes once the worker is on');

    for (const [id, key] of [['remote-worker-downloads', 'downloads'], ['remote-worker-mods', 'mods']]) {
      await page.waitForFunction(id => !document.getElementById(id).disabled, id);
      await track(id).click();
      await waitSaved(key, false);
      check(!await page.locator(`#${id}`).isChecked(), `a click on the ${key} track turns it off`);
      await track(id).click();
      await waitSaved(key, true);
    }
    check((await saved()).enabled === true, 'the settings end as they began');
    check(await page.getByTestId('remote-worker-archive-gap').count() === 0, 'a worker with every tool shows no gap');

    // A pasted code that connects turns the worker on.
    await track('remote-worker-enabled').click();
    await waitSaved('enabled', false);
    const code = 'wlib-worker:' + btoa(JSON.stringify({v: 1, url: 'https://192.168.1.5:7841', token: 't'.repeat(43), cert: 'AB'.repeat(32)})).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
    await page.fill('#remote-worker-code', code);
    await page.locator('#remote-worker-code').dispatchEvent('change');
    await waitSaved('enabled', true);
    check(await enabled.isChecked(), 'a code that connects turns the worker on');

    // A worker that cannot write to the library says how to fix it.
    await page.goto(new URL('/?mock-worker=read-only#/settings#remote-worker', previousUrl).toString());
    await page.reload();
    await page.getByTestId('remote-worker-test').click();
    await page.getByTestId('remote-worker-result').waitFor();
    const unwritable = await page.getByTestId('remote-worker-unwritable').innerText();
    check(unwritable.includes('/mnt/nas/games') && unwritable.includes('WLIB_WORKER_UID'), `the test names the folder and the fix (${unwritable})`);

    // A worker image without unrar or the RAR codec says so in the test.
    await page.goto(new URL('/?mock-worker=no-rar#/settings#remote-worker', previousUrl).toString());
    await page.reload();
    await page.getByTestId('remote-worker-test').click();
    await page.getByTestId('remote-worker-result').waitFor();
    const gap = await page.getByTestId('remote-worker-archive-gap').innerText();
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
    check(text.includes('This device downloads it') && text.includes('did not answer'), `the picker names the reason (${text})`);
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
