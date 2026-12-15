<!-- SPDX-License-Identifier: GPL-3.0-or-later -->
<!-- Install worker on the NAS (core/remote): extraction and clean-up run next to
     the library instead of over this device's network. This device only. -->
<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { api, onWebviewReady, type RemoteWorkerSettingsInput, type RemoteWorkerTestResult } from "../services/api";
import { useSettingsRowVisibility } from "../utils/settingsVisibility";
import { useSaveStatus } from "../composables/useSaveStatus";
import SettingRow from "./settings/SettingRow.vue";
import SettingsGroup from "./settings/SettingsGroup.vue";

const settingsRowVisible = useSettingsRowVisibility();

const loaded = ref(false);
const enabled = ref(false);
const downloads = ref(true);
const mods = ref(true);
const url = ref("");
const tokenSet = ref(false);
const tokenText = ref("");
const cert = ref("");
const testing = ref(false);
const testResult = ref<RemoteWorkerTestResult | null>(null);

const enabledSave = useSaveStatus();
const downloadsSave = useSaveStatus();
const { state: downloadsState, error: downloadsError } = downloadsSave;
const modsSave = useSaveStatus();
const { state: modsState, error: modsError } = modsSave;
const urlSave = useSaveStatus();
const tokenSave = useSaveStatus();
const certSave = useSaveStatus();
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
    url.value = data.url || "";
    tokenSet.value = Boolean(data.token_set);
    cert.value = data.cert_sha256 || "";
    loaded.value = true;
  } catch (error) {
    console.error("Could not load install worker settings", error);
  }
};

const save = (rowStatus: ReturnType<typeof useSaveStatus>, payload: RemoteWorkerSettingsInput): Promise<boolean> => rowStatus.run(async () => {
  const result = await api.saveRemoteWorker(payload);
  if (!result.success) throw new Error(result.error || "Unknown error");
  enabled.value = Boolean(result.enabled);
  downloads.value = result.downloads !== false;
  mods.value = result.mods !== false;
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
  <SettingsGroup id="install-worker" title="Install worker">

    <SettingRow data-settings-row="install-worker-enabled" data-keywords="install worker nas server remote extract network share" data-settings-bound v-show="settingsRowVisible('install-worker-enabled')"
      label="Install on the NAS" control-id="install-worker-enabled"
      help="Extraction, updates and clean-up of games in a library folder the worker serves run on the NAS, so the game files never cross this device's network. Other installs run here as before. This device only."
      :save-state="enabledState" :save-error="enabledError">
      <label class="relative inline-flex items-center cursor-pointer shrink-0">
        <input id="install-worker-enabled" type="checkbox" role="switch" :checked="enabled" :disabled="!loaded" class="sr-only peer" aria-label="Install on the NAS" @change="saveEnabled" />
        <span class="ui-toggle"></span>
      </label>
    </SettingRow>

    <SettingRow data-settings-row="install-worker-downloads" data-keywords="install worker nas download pixeldrain mega buzzheavier rpdl torrent" data-settings-bound v-show="settingsRowVisible('install-worker-downloads')"
      label="Download on the NAS by default" control-id="install-worker-downloads"
      help="New Pixeldrain, MEGA, Buzzheavier and RPDL downloads start on the NAS and finish even when wLib is closed here. The download dialog still lets you pick this device each time."
      :save-state="downloadsState" :save-error="downloadsError">
      <label class="relative inline-flex items-center cursor-pointer shrink-0">
        <input id="install-worker-downloads" type="checkbox" role="switch" :checked="downloads" :disabled="!loaded || !enabled" class="sr-only peer" aria-label="Download on the NAS by default" @change="saveDownloads" />
        <span class="ui-toggle"></span>
      </label>
    </SettingRow>

    <SettingRow data-settings-row="install-worker-mods" data-keywords="install worker nas mods mod remote" data-settings-bound v-show="settingsRowVisible('install-worker-mods')"
      label="Change mods on the NAS" control-id="install-worker-mods"
      help="Adding, turning on or off and removing mods runs on the NAS for games in a library folder the worker serves. Mods of games on this device are always changed here."
      :save-state="modsState" :save-error="modsError">
      <label class="relative inline-flex items-center cursor-pointer shrink-0">
        <input id="install-worker-mods" type="checkbox" role="switch" :checked="mods" :disabled="!loaded || !enabled" class="sr-only peer" aria-label="Change mods on the NAS" @change="saveMods" />
        <span class="ui-toggle"></span>
      </label>
    </SettingRow>

    <SettingRow data-settings-row="install-worker-address" data-keywords="install worker address url host port" data-settings-bound v-show="settingsRowVisible('install-worker-address')"
      layout="stacked" label="Worker address" control-id="install-worker-url" help="The worker's address on your network, with its port (7841 unless you changed it)."
      :save-state="urlState" :save-error="urlError">
      <input id="install-worker-url" :value="url" class="settings-input w-full" placeholder="https://nas.lan:7841" spellcheck="false" autocomplete="off" :disabled="!loaded" @input="onUrlInput" @change="commitUrl" />
      <p v-if="plainHttp" class="text-xs mt-1" style="color:var(--warning-text)" data-testid="install-worker-plain-http">Plain http: the token and archive passwords cross your network unencrypted. Use it only on a network you trust, or give the worker a certificate and use https.</p>
    </SettingRow>

    <SettingRow data-settings-row="install-worker-certificate" data-keywords="install worker certificate fingerprint https tls ssl self-signed" data-settings-bound v-show="settingsRowVisible('install-worker-certificate')"
      layout="stacked" label="Certificate fingerprint" control-id="install-worker-cert" help="For a worker with a self-signed certificate: the SHA-256 fingerprint it logs at startup. Leave empty for plain http, or for a certificate this device already trusts."
      :save-state="certState" :save-error="certError">
      <input id="install-worker-cert" :value="cert" class="settings-input w-full font-mono" placeholder="AB:CD:…" spellcheck="false" autocomplete="off" :disabled="!loaded" @input="onCertInput" @change="commitCert" />
    </SettingRow>

    <SettingRow data-settings-row="install-worker-token" data-keywords="install worker token password secret" data-settings-bound v-show="settingsRowVisible('install-worker-token')"
      layout="stacked" label="Worker token" control-id="install-worker-token" help="The token from the worker's secret file. It is kept on this device only and never shown again."
      :save-state="tokenState" :save-error="tokenError">
      <div class="flex flex-wrap gap-2">
        <input id="install-worker-token" v-model="tokenText" type="password" class="settings-input flex-1 min-w-0" :placeholder="tokenSet ? 'Saved. Enter a new one to replace it.' : 'Not set'" spellcheck="false" autocomplete="off" :disabled="!loaded" @change="commitToken" />
        <button v-if="tokenSet" class="ui-card-btn" :disabled="!loaded" @click="clearToken">Clear</button>
      </div>
    </SettingRow>

    <SettingRow data-settings-row="install-worker-test" data-keywords="install worker test connection check version" data-settings-bound v-show="settingsRowVisible('install-worker-test')"
      layout="stacked" label="Connection" help="Checks the address and token, that the worker runs the same wLib build, and which of your library folders it serves.">
      <div class="space-y-2">
        <button class="ui-card-btn" :disabled="!canTest" data-testid="install-worker-test" @click="test">{{ testing ? "Testing…" : "Test connection" }}</button>
        <div v-if="testResult" class="text-xs space-y-1" role="status" data-testid="install-worker-result">
          <template v-if="testResult.success">
            <p style="color:var(--text-primary)">Connected to wLib {{ testResult.version }}{{ testResult.commit ? ` (${testResult.commit.slice(0, 12)})` : "" }}.</p>
            <p v-if="!enabled" style="color:var(--warning-text)" data-testid="install-worker-off">Install on the NAS is off: installs, downloads and mods still run on this device. Turn it on above to use the worker.</p>
            <p v-if="testResult.library_folders_served?.length" style="color:var(--text-muted)">Installs on the NAS: {{ testResult.library_folders_served.join(", ") }}</p>
            <p v-else style="color:var(--warning-text)">The worker serves none of your library folders ({{ (testResult.served_folders || []).join(", ") || "none" }}). Mount the library at the same path on this device.</p>
            <p v-if="testResult.library_folders_local?.length" style="color:var(--text-muted)">Installs here: {{ testResult.library_folders_local.join(", ") }}</p>
            <p v-for="folder in testResult.library_folders_renamed ?? []" :key="folder.here" style="color:var(--text-muted)" data-testid="install-worker-renamed">{{ folder.here }} is {{ folder.there }} on the NAS.</p>
            <p v-if="testResult.downloads" style="color:var(--text-muted)" data-testid="install-worker-downloads-offer">{{ testResult.downloads.folder ? `Downloads on the NAS go into ${testResult.downloads.folder}${testResult.downloads.torrents ? "" : " (no torrents)"}` : "The worker has no downloads folder, so downloads run on this device." }}</p>
            <p v-for="gap in testResult.archive_gaps ?? []" :key="gap" style="color:var(--warning-text)" data-testid="install-worker-archive-gap">The worker cannot extract {{ gap }} Those installs fail on the NAS until its image has the tool.</p>
            <p v-if="testResult.unavailable_folders?.length" style="color:var(--warning-text)" data-testid="install-worker-unavailable">Not available on the NAS right now: {{ testResult.unavailable_folders.join(", ") }}</p>
          </template>
          <template v-else>
            <p class="save-status-error">{{ testResult.error || "The worker could not be reached." }}</p>
            <p v-if="testResult.fingerprint" style="color:var(--text-muted)" data-testid="install-worker-presented">This address presents the certificate <span class="font-mono break-all">{{ testResult.fingerprint }}</span>. Enter it above only if it matches the fingerprint in the worker's log.</p>
          </template>
        </div>
      </div>
    </SettingRow>
  </SettingsGroup>
</template>
