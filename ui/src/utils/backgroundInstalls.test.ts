// SPDX-License-Identifier: GPL-3.0-or-later
import assert from "node:assert/strict";
import test from "node:test";
import type { BackgroundInstall } from "../services/api.ts";
import {
  BACKGROUND_ACTIVE_POLL_MS,
  BACKGROUND_IDLE_POLL_MS,
  backgroundInstallPercent,
  backgroundInstallText,
  backgroundInstallsLabel,
  backgroundPollMs,
} from "./backgroundInstalls.ts";

const install = (fields: Partial<BackgroundInstall> = {}): BackgroundInstall => ({
  id: "device", title: "Demo", game_id: 1, on_nas: false, stage: "", done: 0, total: 0, waiting: false, ...fields,
});

test("the percent counts bytes only in byte stages", () => {
  assert.equal(backgroundInstallPercent(install({ stage: "extracting", done: 420, total: 1000 })), 42);
  assert.equal(backgroundInstallPercent(install({ stage: "copying to the NAS", done: 1, total: 4 })), 25);
  assert.equal(backgroundInstallPercent(install({ stage: "extracting", done: 1000, total: 1000 })), 99);
  assert.equal(backgroundInstallPercent(install({ stage: "extracting", done: 5, total: 0 })), null);
  assert.equal(backgroundInstallPercent(install({ stage: "fixing permissions", done: 5, total: 10 })), null);
});

test("the state names where the install runs and how far it is", () => {
  assert.equal(backgroundInstallText(install({ stage: "extracting", done: 1, total: 2 })), "On this device · Extracting 50%");
  assert.equal(backgroundInstallText(install({ on_nas: true, stage: "moving into place" })), "On the NAS · Moving into place");
  assert.equal(backgroundInstallText(install({ on_nas: true })), "On the NAS · Installing");
  assert.equal(
    backgroundInstallText(install({ on_nas: true, waiting: true, reason: "This device does not see /g." })),
    "On the NAS · This device does not see /g.",
  );
  assert.equal(
    backgroundInstallText(install({ on_nas: true, stage: "extracting", waiting: true })),
    "On the NAS · Waiting for the NAS to answer",
  );
});

test("the sidebar label and the poll interval follow the count", () => {
  assert.equal(backgroundInstallsLabel(1), "1 install running");
  assert.equal(backgroundInstallsLabel(3), "3 installs running");
  assert.equal(backgroundPollMs(0), BACKGROUND_IDLE_POLL_MS);
  assert.equal(backgroundPollMs(2), BACKGROUND_ACTIVE_POLL_MS);
});
