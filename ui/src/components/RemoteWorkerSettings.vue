<!-- SPDX-License-Identifier: GPL-3.0-or-later -->
<!-- Remote worker on the NAS (core/remote): extraction and clean-up run next to
     the library instead of over this device's network. This device only. -->
<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { api, onWebviewReady, type RemoteWorkerSettingsInput, type RemoteWorkerTestResult } from "../services/api";
import { useSettingsRowVisibility } from "../utils/settingsVisibility";
import { useSaveStatus } from "../composables/useSaveStatus";
import SettingRow from "./settings/SettingRow.vue";
import SettingsGroup from "./settings/SettingsGroup.vue";

const settingsRowVisible = useSettingsRowVisibility();
// The token and fingerprint rows: filled in by the connection code, so shown
// only on request, or when a Settings search narrows this group to them.
const manual = ref(false);
const groupRows = ["remote-worker-enabled", "remote-worker-downloads", "remote-worker-mods", "remote-worker-background-local", "remote-worker-code", "remote-worker-address", "remote-worker-test"];
const searchNarrows = computed(() => groupRows.some(id => !settingsRowVisible(id)));
const manualRowVisible = (id: string) => settingsRowVisible(id) && (manual.value || searchNarrows.value);

const loaded = ref(false);
const enabled = ref(false);
const downloads = ref(true);
const mods = ref(true);
const backgroundLocal = ref(false);
const url = ref("");
const tokenSet = ref(false);
const tokenText = ref("");
const cert = ref("");
const codeText = ref("");
const testing = ref(false);
const testResult = ref<RemoteWorkerTestResult | null>(null);

const enabledSave = useSaveStatus();
const downloadsSave = useSaveStatus();
const { state: downloadsState, error: downloadsError } = downloadsSave;
const modsSave = useSaveStatus();
const { state: modsState, error: modsError } = modsSave;
const backgroundLocalSave = useSaveStatus();
const { state: backgroundLocalState, error: backgroundLocalError } = backgroundLocalSave;
const urlSave = useSaveStatus();
const tokenSave = useSaveStatus();
const certSave = useSaveStatus();
const codeSave = useSaveStatus();
const { state: codeState, error: codeError } = codeSave;
const { state: certState, error: certError } = certSave;
const { state: enabledState, error: enabledError } = enabledSave;
const { state: urlState, error: urlError } = urlSave;
const { state: tokenState, error: tokenError } = tokenSave;

const load = async () => {
  try {
    const data = await api.getRemoteWorker();
    if (!data.success) return;
    enabled.value = Boolean(data.enabled);
    downloads.value = data.downloads !== false;
    mods.value = data.mods !== false;
    backgroundLocal.value = data.background_local === true;
    url.value = data.url || "";
    tokenSet.value = Boolean(data.token_set);
    cert.value = data.cert_sha256 || "";
    loaded.value = true;
  } catch (error) {
    console.error("Could not load remote worker settings", error);
  }
};

const save = (rowStatus: ReturnType<typeof useSaveStatus>, payload: RemoteWorkerSettingsInput): Promise<boolean> => rowStatus.run(async () => {
  const result = await api.saveRemoteWorker(payload);
  if (!result.success) throw new Error(result.error || "Unknown error");
  enabled.value = Boolean(result.enabled);
  downloads.value = result.downloads !== false;
  mods.value = result.mods !== false;
  backgroundLocal.value = result.background_local === true;
  url.value = result.url || "";
  tokenSet.value = Boolean(result.token_set);
  cert.value = result.cert_sha256 || "";
});

const saveEnabled = async (event: Event) => {
  const input = event.target as HTMLInputElement;
  if (!(await save(enabledSave, { enabled: input.checked }))) input.checked = enabled.value;
};

const saveDownloads = async (event: Event) => {
  const input = event.target as HTMLInputElement;
  if (!(await save(downloadsSave, { downloads: input.checked }))) input.checked = downloads.value;
};

const saveMods = async (event: Event) => {
  const input = event.target as HTMLInputElement;
  if (!(await save(modsSave, { mods: input.checked }))) input.checked = mods.value;
};

const saveBackgroundLocal = async (event: Event) => {
  const input = event.target as HTMLInputElement;
  if (!(await save(backgroundLocalSave, { background_local: input.checked }))) input.checked = backgroundLocal.value;
};

const onUrlInput = (event: Event) => { url.value = (event.target as HTMLInputElement).value; };

const commitUrl = (event: Event) => {
  void save(urlSave, { url: (event.target as HTMLInputElement).value });
};

const commitToken = async () => {
  if (!tokenText.value.trim()) return;
  if (await save(tokenSave, { token: tokenText.value })) tokenText.value = "";
};

const clearToken = () => { void save(tokenSave, { clear_token: true }); };

const onCertInput = (event: Event) => { cert.value = (event.target as HTMLInputElement).value; };

const commitCert = (event: Event) => {
  void save(certSave, { cert_sha256: (event.target as HTMLInputElement).value });
};

// A pasted code fills in the address, token and fingerprint, then checks
// them; a code that connects turns the worker on, which is why it was pasted.
const commitCode = async () => {
  if (!codeText.value.trim()) return;
  if (!(await save(codeSave, { code: codeText.value }))) return;
  codeText.value = "";
  if (!url.value.trim()) return;
  await test();
  if (testResult.value?.success && !enabled.value) await save(enabledSave, { enabled: true });
};

const plainHttp = computed(() => /^http:\/\//i.test(url.value.trim()));

const canTest = computed(() => loaded.value && !testing.value && Boolean(url.value.trim()) && (tokenSet.value || Boolean(tokenText.value.trim())));

const test = async () => {
  testing.value = true;
  testResult.value = null;
  try {
    testResult.value = await api.testRemoteWorker({ url: url.value, token: tokenText.value, cert_sha256: cert.value });
  } catch (error) {
    testResult.value = { success: false, error: error instanceof Error ? error.message : String(error) };
  } finally {
    testing.value = false;
  }
};

onMounted(() => onWebviewReady(() => { void load(); }));
</script>

<template>
  <SettingsGroup id="remote-worker" title="Remote worker">

    <SettingRow data-settings-row="remote-worker-enabled" data-keywords="remote worker nas server remote extract network share" data-settings-bound v-show="settingsRowVisible('remote-worker-enabled')"
      label="Use the remote worker" control-id="remote-worker-enabled"
      help="Installs, updates and clean-up of games in a library folder the worker serves run on the NAS, so the game files never cross this device's network; the switches below send downloads and mods there too. Off: everything runs on this device, as in wLib without a worker. Turns on when a pasted connection code connects. This device only."
      :save-state="enabledState" :save-error="enabledError">
      <label class="relative inline-flex items-center cursor-pointer shrink-0">
        <input id="remote-worker-enabled" type="checkbox" role="switch" :checked="enabled" :disabled="!loaded" class="sr-only peer" aria-label="Use the remote worker" @change="saveEnabled" />
        <span class="ui-toggle"></span>
      </label>
    </SettingRow>

    <SettingRow data-settings-row="remote-worker-downloads" data-keywords="remote worker nas download pixeldrain mega buzzheavier rpdl torrent" data-settings-bound v-show="settingsRowVisible('remote-worker-downloads')"
      label="Let the NAS download by default" control-id="remote-worker-downloads"
      help="The NAS downloads new Pixeldrain, MEGA, Buzzheavier and RPDL downloads into its own downloads folder and finishes them even when wLib is closed here; torrents seed there. The download dialog still lets you pick this device each time."
      :save-state="downloadsState" :save-error="downloadsError">
      <label class="relative inline-flex items-center cursor-pointer shrink-0">
        <input id="remote-worker-downloads" type="checkbox" role="switch" :checked="downloads" :disabled="!loaded || !enabled" class="sr-only peer" aria-label="Let the NAS download by default" @change="saveDownloads" />
        <span class="ui-toggle"></span>
      </label>
    </SettingRow>

    <SettingRow data-settings-row="remote-worker-mods" data-keywords="remote worker nas mods mod remote" data-settings-bound v-show="settingsRowVisible('remote-worker-mods')"
      label="Change mods on the NAS" control-id="remote-worker-mods"
      help="Adding, turning on or off and removing mods runs on the NAS for games in a library folder the worker serves. Mods of games on this device are always changed here."
      :save-state="modsState" :save-error="modsError">
      <label class="relative inline-flex items-center cursor-pointer shrink-0">
        <input id="remote-worker-mods" type="checkbox" role="switch" :checked="mods" :disabled="!loaded || !enabled" class="sr-only peer" aria-label="Change mods on the NAS" @change="saveMods" />
        <span class="ui-toggle"></span>
      </label>
    </SettingRow>

    <SettingRow data-settings-row="remote-worker-background-local" data-keywords="continue in background install this device local background installs" data-settings-bound v-show="settingsRowVisible('remote-worker-background-local')"
      label="Continue in background for installs on this device" control-id="remote-worker-background-local"
      help="The install dialog always offers Continue in background for an install on the NAS, which goes on also if wLib is closed. With this on, it offers it for installs on this device too; keep wLib open until such an install is done. This device only."
      :save-state="backgroundLocalState" :save-error="backgroundLocalError">
      <label class="relative inline-flex items-center cursor-pointer shrink-0">
        <input id="remote-worker-background-local" type="checkbox" role="switch" :checked="backgroundLocal" :disabled="!loaded" class="sr-only peer" aria-label="Continue in background for installs on this device" @change="saveBackgroundLocal" />
        <span class="ui-toggle"></span>
      </label>
    </SettingRow>

    <SettingRow data-settings-row="remote-worker-code" data-keywords="remote worker connection code pair token certificate fingerprint" data-settings-bound v-show="settingsRowVisible('remote-worker-code')"
      layout="stacked" label="Connection code" control-id="remote-worker-code" help="The worker logs it on first start (docker compose logs), and 'python -m worker code' on the worker prints it again. It fills in the address, token and certificate. Kept on this device only."
      :save-state="codeState" :save-error="codeError">
      <div class="flex flex-wrap gap-2">
        <input id="remote-worker-code" v-model="codeText" type="password" class="settings-input flex-1 min-w-0" :placeholder="tokenSet ? 'Connected. Paste a new code to replace it.' : 'wlib-worker:…'" spellcheck="false" autocomplete="off" :disabled="!loaded" @change="commitCode" />
        <button type="button" class="ui-card-btn" :aria-expanded="manual" aria-controls="remote-worker-cert remote-worker-token" data-testid="remote-worker-manual" @click="manual = !manual">{{ manual ? "Hide token and certificate" : "Enter by hand" }}</button>
      </div>
    </SettingRow>

    <SettingRow data-settings-row="remote-worker-address" data-keywords="remote worker address url host port" data-settings-bound v-show="settingsRowVisible('remote-worker-address')"
      layout="stacked" label="Worker address" control-id="remote-worker-url" help="Filled in by the connection code. The worker's address on your network, with its port (7841 unless you changed it)."
      :save-state="urlState" :save-error="urlError">
      <input id="remote-worker-url" :value="url" class="settings-input w-full" placeholder="https://nas.lan:7841" spellcheck="false" autocomplete="off" :disabled="!loaded" @input="onUrlInput" @change="commitUrl" />
      <p v-if="plainHttp" class="text-xs mt-1" style="color:var(--warning-text)" data-testid="remote-worker-plain-http">Plain http: the token and archive passwords cross your network unencrypted. Use it only on a network you trust, or let the worker serve https (set WLIB_WORKER_STATE on it, then paste its new connection code).</p>
    </SettingRow>

    <SettingRow data-settings-row="remote-worker-certificate" data-keywords="remote worker certificate fingerprint https tls ssl self-signed" data-settings-bound v-show="manualRowVisible('remote-worker-certificate')"
      layout="stacked" label="Certificate fingerprint" control-id="remote-worker-cert" help="Filled in by the connection code. By hand: the SHA-256 fingerprint of the worker's self-signed certificate, which it logs at startup. Empty for plain http, or for a certificate this device already trusts."
      :save-state="certState" :save-error="certError">
      <input id="remote-worker-cert" :value="cert" class="settings-input w-full font-mono" placeholder="AB:CD:…" spellcheck="false" autocomplete="off" :disabled="!loaded" @input="onCertInput" @change="commitCert" />
    </SettingRow>

    <SettingRow data-settings-row="remote-worker-token" data-keywords="remote worker token password secret" data-settings-bound v-show="manualRowVisible('remote-worker-token')"
      layout="stacked" label="Worker token" control-id="remote-worker-token" help="Filled in by the connection code. By hand: the token from the worker's token file. Kept on this device only and never shown again."
      :save-state="tokenState" :save-error="tokenError">
      <div class="flex flex-wrap gap-2">
        <input id="remote-worker-token" v-model="tokenText" type="password" class="settings-input flex-1 min-w-0" :placeholder="tokenSet ? 'Saved. Enter a new one to replace it.' : 'Not set'" spellcheck="false" autocomplete="off" :disabled="!loaded" @change="commitToken" />
        <button v-if="tokenSet" class="ui-card-btn" :disabled="!loaded" @click="clearToken">Clear</button>
      </div>
    </SettingRow>

    <SettingRow data-settings-row="remote-worker-test" data-keywords="remote worker test connection check version" data-settings-bound v-show="settingsRowVisible('remote-worker-test')"
      layout="stacked" label="Connection" help="Checks the address and token, that the worker runs the same wLib build, and which of your library folders it serves.">
      <div class="space-y-2">
        <button class="ui-card-btn" :disabled="!canTest" data-testid="remote-worker-test" @click="test">{{ testing ? "Testing…" : "Test connection" }}</button>
        <div v-if="testResult" class="text-xs space-y-1" role="status" data-testid="remote-worker-result">
          <template v-if="testResult.success">
            <p style="color:var(--text-primary)">Connected to wLib {{ testResult.version }}{{ testResult.commit ? ` (${testResult.commit.slice(0, 12)})` : "" }}.</p>
            <p v-if="testResult.build_note" style="color:var(--text-muted)" data-testid="remote-worker-build-note">The worker runs {{ testResult.build_note }}. They work together; update the worker when you can.</p>
            <p v-if="!enabled" style="color:var(--warning-text)" data-testid="remote-worker-off">Use the remote worker is off: installs, downloads and mods still run on this device. Turn it on above to use the worker.</p>
            <p v-if="testResult.library_folders_served?.length" style="color:var(--text-muted)">Installs on the NAS: {{ testResult.library_folders_served.join(", ") }}</p>
            <p v-else style="color:var(--warning-text)">The worker serves none of your library folders ({{ (testResult.served_folders || []).join(", ") || "none" }}). Check that this device mounts the share the worker serves and can write to it: wLib finds the worker's folders by putting a small marker file in them.</p>
            <p v-if="testResult.slow_close_folders?.length" style="color:var(--warning-text)" data-testid="remote-worker-slow-close">Mount {{ testResult.slow_close_folders.join(", ") }} with the option closetimeo=0. Without it this device can read the old version of a file for a moment after an update on the NAS.</p>
            <p v-if="testResult.library_folders_local?.length" style="color:var(--text-muted)">Installs here: {{ testResult.library_folders_local.join(", ") }}</p>
            <p v-for="folder in testResult.library_folders_renamed ?? []" :key="folder.here" style="color:var(--text-muted)" data-testid="remote-worker-renamed">{{ folder.here }} is {{ folder.there }} on the NAS.</p>
            <p v-if="testResult.downloads" style="color:var(--text-muted)" data-testid="remote-worker-downloads-offer">{{ testResult.downloads.folder ? `Downloads on the NAS go into ${testResult.downloads.folder}${testResult.downloads.torrents ? "" : " (no torrents)"}` : "The worker has no downloads folder, so downloads run on this device." }}</p>
            <p v-for="gap in testResult.archive_gaps ?? []" :key="gap" style="color:var(--warning-text)" data-testid="remote-worker-archive-gap">The worker cannot extract {{ gap }} Those installs fail on the NAS until its image has the tool.</p>
            <p v-for="folder in testResult.unwritable_folders ?? []" :key="folder.folder" style="color:var(--warning-text)" data-testid="remote-worker-unwritable">The worker cannot create files in {{ folder.here || folder.folder }}{{ folder.here && folder.here !== folder.folder ? ` (${folder.folder} on the NAS)` : "" }}: {{ folder.reason }}. Installs there fail until WLIB_WORKER_UID and WLIB_WORKER_GID in the worker's .env match the folder's owner.</p>
            <p v-if="testResult.unavailable_folders?.length" style="color:var(--warning-text)" data-testid="remote-worker-unavailable">Not available on the NAS right now: {{ testResult.unavailable_folders.join(", ") }}</p>
          </template>
          <template v-else>
            <p class="save-status-error">{{ testResult.error || "The worker could not be reached." }}</p>
            <p v-if="testResult.fingerprint" style="color:var(--text-muted)" data-testid="remote-worker-presented">This address presents the certificate <span class="font-mono break-all">{{ testResult.fingerprint }}</span>. If the worker was set up again, paste its new connection code; otherwise check that the address is the worker's.</p>
          </template>
        </div>
      </div>
    </SettingRow>
  </SettingsGroup>
</template>
