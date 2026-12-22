// SPDX-License-Identifier: GPL-3.0-or-later
// Installs that run while no dialog shows them: one whose dialog was closed
// ("Continue in background"), and NAS installs that go on after wLib slept,
// closed or lost the worker. The Downloads page lists them and the sidebar
// marks them (useBackgroundInstalls).
import type {BackgroundInstall} from '../services/api';

/** Stages whose done/total count bytes, as in the install dialog. */
const BYTE_STAGES = new Set(['extracting', 'copying to the NAS']);

export const BACKGROUND_ACTIVE_POLL_MS = 2_000;
export const BACKGROUND_IDLE_POLL_MS = 15_000;

export function backgroundPollMs(count: number): number {
  return count ? BACKGROUND_ACTIVE_POLL_MS : BACKGROUND_IDLE_POLL_MS;
}

/** Whole percent of the stage's bytes, or null while it is not known. */
export function backgroundInstallPercent(install: Pick<BackgroundInstall, 'stage' | 'done' | 'total'>): number | null {
  if (!BYTE_STAGES.has(install.stage) || !(install.total > 0)) return null;
  return Math.min(99, Math.floor((install.done / install.total) * 100));
}

/** "On the NAS · Extracting 42%", "On this device · Fixing permissions". */
export function backgroundInstallText(install: BackgroundInstall): string {
  const where = install.on_nas ? 'On the NAS' : 'On this device';
  if (install.waiting) return `${where} · ${install.reason || 'Waiting for the NAS to answer'}`;
  if (!install.stage) return `${where} · Installing`;
  const percent = backgroundInstallPercent(install);
  const stage = install.stage.charAt(0).toUpperCase() + install.stage.slice(1);
  return `${where} · ${stage}${percent === null ? '' : ` ${percent}%`}`;
}

export function backgroundInstallsLabel(count: number): string {
  return count === 1 ? '1 install running' : `${count} installs running`;
}
