// SPDX-License-Identifier: GPL-3.0-or-later
// The one app-wide poller for installs running in the background (see
// utils/backgroundInstalls.ts). App.vue starts it; the sidebar and the
// Downloads page read it. It polls often while an install runs and seldom
// otherwise, and at once when a background install ends.
import {ref} from 'vue';
import {api, type BackgroundInstall} from '../services/api';
import {startPoller, type Poller} from '../utils/polling';
import {backgroundPollMs} from '../utils/backgroundInstalls';
import {sameJsonData} from '../utils/sameData';

const installs = ref<BackgroundInstall[]>([]);
let poller: Poller | null = null;

async function load(): Promise<void> {
  const result = await api.getBackgroundInstalls();
  if (!result?.success) return;
  const next = Array.isArray(result.installs) ? result.installs : [];
  if (!sameJsonData(installs.value, next)) installs.value = next;
}

export function useBackgroundInstalls() {
  return {
    installs,
    start(): void {
      poller ??= startPoller(load, () => backgroundPollMs(installs.value.length));
      poller.runNow();
    },
    stop(): void {
      poller?.stop();
      poller = null;
    },
    /** Look again now: an install was sent to the background or ended. */
    refresh(): void {
      if (poller) poller.runNow();
      else void load().catch(() => {});
    },
  };
}
