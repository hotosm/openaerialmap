const PART_SIZE = 100 * 1024 * 1024; // 100 MiB
// Allow slow completion while bounding dead requests.
const REQUEST_TIMEOUT = 120000;
// A flaky part gets one more go, so a blip does not cost the whole upload.
const RETRY_DELAY_MS = 2000;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const byId = (id) => document.getElementById(id);

async function postJSON(url, body) {
  let resp;
  try {
    resp = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "include",
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(REQUEST_TIMEOUT),
    });
  } catch {
    throw new Error("Could not reach the server. Check your connection and try again.");
  }
  if (resp.status === 401) {
    // The page was rendered for a signed-in user, so the session has expired.
    throw new Error("Your session has expired. Sign in again, then start the upload.");
  }
  if (!resp.ok) {
    const err = await resp.json().catch(() => ({}));
    throw new Error(err.detail || `Request failed: ${resp.status}`);
  }
  return resp.json();
}

// A null fraction means "working, but no measurable progress yet".
function setProgress(fraction, label) {
  const wrap = byId("upload-progress");
  wrap.hidden = false;
  const bar = byId("progress-bar");
  // Attribute, not property: it survives the custom element upgrading late.
  bar.toggleAttribute("indeterminate", fraction == null);
  bar.value = fraction == null ? 0 : Math.round(fraction * 100);
  byId("progress-label").textContent = label;
}

// Freeze the bar where it stopped: an error is not progress, and a spinning
// indeterminate bar next to an error claims work that is no longer happening.
function haltProgress(label) {
  byId("progress-bar").removeAttribute("indeterminate");
  byId("progress-label").textContent = label;
}

function formatBytes(bytes) {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit++;
  }
  return `${value >= 10 || unit === 0 ? Math.round(value) : value.toFixed(1)} ${units[unit]}`;
}

// `retryable` marks a failure that a second attempt could get past.
function partError(message, retryable) {
  const err = new Error(message);
  err.retryable = retryable;
  return err;
}

// XHR, not fetch: only XHR reports bytes sent, so a 100 MiB part moves the bar.
function putPart(url, blob, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("PUT", url);
    xhr.upload.addEventListener("progress", (e) => {
      if (e.lengthComputable) onProgress(e.loaded);
    });
    xhr.addEventListener("load", () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(xhr.getResponseHeader("ETag"));
        return;
      }
      // A 4xx is a bad request and fails again - bar 403, a lapsed signature.
      const retryable = xhr.status === 403 || xhr.status === 429 || xhr.status >= 500;
      reject(partError(`Failed uploading part: ${xhr.status}`, retryable));
    });
    xhr.addEventListener("error", () =>
      reject(partError("Network error while uploading", true)),
    );
    xhr.addEventListener("abort", () => reject(partError("Upload cancelled", false)));
    xhr.send(blob);
  });
}

// Signed per attempt, so the retry cannot inherit a lapsed signature.
async function uploadPart(key, upload_id, n, blob, report) {
  const send = async () => {
    const { url } = await postJSON("/api/v1/s3/signedurl", {
      key,
      upload_id,
      part_number: n,
    });
    return putPart(url, blob, (loaded) => report("Uploading", n, loaded));
  };
  try {
    return await send();
  } catch (err) {
    if (!err.retryable) throw err;
    report("Retrying", n);
    await sleep(RETRY_DELAY_MS);
    return send();
  }
}

function fieldValue(form, name) {
  const el = form.querySelector(`[name="${name}"]`);
  return el && el.value != null ? el.value : "";
}

function isAnonymous(form) {
  const el = form.querySelector('[name="anonymous"]');
  return Boolean(el && el.checked);
}

// The organisation to publish for, or null for the signed-in account. An
// anonymous upload names nobody, so it cannot name an organisation either.
function ownerChoice(form) {
  return isAnonymous(form) ? null : fieldValue(form, "owner") || null;
}

// An anonymous upload has nobody to publish for, so the choice follows the box.
function wireOwnerControl(form) {
  const owner = byId("owner");
  const anonymous = form.querySelector('[name="anonymous"]');
  if (!owner || !anonymous) return;
  const sync = () => {
    owner.disabled = anonymous.checked;
  };
  sync();
  anonymous.addEventListener("change", sync);
}

function queuedMessage(form) {
  return isAnonymous(form)
    ? "Queued! Track progress in 'Anonymous uploads' below."
    : "Queued! Track progress in the Manage tab.";
}

// An anonymous upload has no owner, so only this browser knows it happened.
const ANON_STORE = "oam-anon-uploads";
const ANON_MAX = 20;
const ANON_POLL_MS = 5000;

let anonIds = [];
let anonTimer;

function loadAnonymous() {
  try {
    const saved = JSON.parse(localStorage.getItem(ANON_STORE) || "[]");
    if (Array.isArray(saved)) anonIds = saved.slice(0, ANON_MAX);
  } catch {
    // Unreadable storage only costs the ids from earlier sessions.
  }
}

function rememberAnonymous(uploadId) {
  if (!uploadId) return;
  anonIds = [uploadId, ...anonIds.filter((id) => id !== uploadId)].slice(0, ANON_MAX);
  try {
    localStorage.setItem(ANON_STORE, JSON.stringify(anonIds));
  } catch {
    // Unwritable storage costs the tracking after a reload, not this page.
  }
  refreshAnonymous();
}

// Reuse the server-rendered uploads table.
async function refreshAnonymous() {
  const section = byId("anon-uploads");
  if (!section) return;
  clearTimeout(anonTimer);
  if (!anonIds.length) {
    section.hidden = true;
    return;
  }
  let html;
  try {
    const resp = await fetch(`/uploads/anonymous?ids=${anonIds.join(",")}`, {
      credentials: "include",
      signal: AbortSignal.timeout(REQUEST_TIMEOUT),
    });
    if (!resp.ok) throw new Error(`Request failed: ${resp.status}`);
    html = await resp.text();
  } catch {
    // Retry rather than give up: an outage is temporary, the upload is not.
    anonTimer = setTimeout(refreshAnonymous, ANON_POLL_MS);
    return;
  }
  byId("anon-uploads-list").innerHTML = html;
  section.hidden = false;
  if (byId("anon-uploads-rows").dataset.pending === "true") {
    anonTimer = setTimeout(refreshAnonymous, ANON_POLL_MS);
  }
}

// Fields a prefill link may set. All of them are shown for confirmation first.
const PREFILL_FIELDS = [
  "title",
  "provider",
  "platform",
  "license",
  "acquisition_start",
  "acquisition_end",
  "sensor",
  "contact",
  "product_type",
  "external_id",
  "external_url",
  "source_url",
];

// Date inputs only hold YYYY-MM-DD, so a prefilled timestamp would lose its
// time. Keep the original and reuse it unless the user edits the date.
const DATE_FIELDS = ["acquisition_start", "acquisition_end"];

function setFieldValue(el, value) {
  // The attribute too: a custom element that has not upgraded yet would
  // otherwise overwrite the property during its own initialisation.
  el.setAttribute("value", value);
  el.value = value;
}

// Prefer the fragment: it never reaches the server, so a presigned source_url
// stays out of access and ingress logs. A query string still works.
function handoffParams() {
  const fragment = window.location.hash.replace(/^#\/?/, "");
  const fromFragment = new URLSearchParams(fragment);
  if (PREFILL_FIELDS.some((name) => fromFragment.get(name))) return fromFragment;
  return new URLSearchParams(window.location.search);
}

// Leaving source_url in the address bar leaves it in history and bookmarks.
function scrubHandoffUrl() {
  if (!window.location.search && !window.location.hash) return;
  window.history.replaceState(null, "", window.location.pathname);
}

function applyPrefill(form) {
  const params = handoffParams();
  for (const name of PREFILL_FIELDS) {
    const raw = params.get(name);
    if (raw == null || raw === "") continue;
    const el = form.querySelector(`[name="${name}"]`);
    if (!el) continue;
    if (DATE_FIELDS.includes(name)) {
      const datePart = raw.slice(0, 10);
      // Keep the full value so an untouched field does not lose its time.
      el.dataset.prefillIso = raw;
      el.dataset.prefillDate = datePart;
      setFieldValue(el, datePart);
    } else {
      setFieldValue(el, raw);
    }
  }
  const sourceUrl = params.get("source_url") || "";
  scrubHandoffUrl();
  return sourceUrl;
}

// Restore a prefilled timestamp when the user left the date alone.
function dateFieldValue(form, name) {
  const el = form.querySelector(`[name="${name}"]`);
  if (!el) return "";
  const current = el.value || "";
  if (el.dataset.prefillIso && current === el.dataset.prefillDate) {
    return el.dataset.prefillIso;
  }
  return current;
}

function collectMetadata(form) {
  return {
    title: fieldValue(form, "title").trim(),
    provider: fieldValue(form, "provider").trim(),
    platform: fieldValue(form, "platform"),
    product_type: fieldValue(form, "product_type"),
    license: fieldValue(form, "license"),
    acquisition_start: dateFieldValue(form, "acquisition_start"),
    acquisition_end: dateFieldValue(form, "acquisition_end"),
    sensor: fieldValue(form, "sensor").trim(),
    contact: fieldValue(form, "contact").trim(),
  };
}

function externalLink(form) {
  return {
    external_id: fieldValue(form, "external_id").trim() || null,
    external_url: fieldValue(form, "external_url").trim() || null,
  };
}

// Advisory only: the server decides, in `app/uploads/source_links.py`. Keep these
// hosts in step with it so the form never promises a rewrite it will not do.
const DRIVE_HOSTS = ["drive.google.com", "docs.google.com", "drive.usercontent.google.com"];
const DROPBOX_HOSTS = ["www.dropbox.com", "dropbox.com"];
const ONEDRIVE_HOSTS = ["1drv.ms", "onedrive.live.com"];
const ODM_ASSET_PATH = /^\/task\/[\w-]+\/download\/([^/]+)$/;
const WEBODM_ASSET_PATH = /^\/api\/projects\/\d+\/tasks\/[^/]+\/download\/([^/]+)\/?$/;

function sourceHint(raw) {
  const value = raw.trim();
  if (!value) return "";
  let parsed;
  try {
    parsed = new URL(value);
  } catch {
    return "";
  }
  if (parsed.protocol !== "https:") {
    return "The link has to start with https:// to be imported.";
  }
  const host = parsed.hostname.toLowerCase();
  if (DRIVE_HOSTS.includes(host)) {
    return (
      "Google Drive link. We will rewrite it to Drive's download endpoint. " +
      "If Drive refuses to serve the file, upload it instead."
    );
  }
  if (DROPBOX_HOSTS.includes(host)) {
    return "Dropbox link. We will switch it to a direct download.";
  }
  if (ONEDRIVE_HOSTS.includes(host) || host.endsWith(".sharepoint.com")) {
    return "OneDrive link. We will switch it to a direct download.";
  }
  const webodmAsset = parsed.pathname.match(WEBODM_ASSET_PATH);
  if (webodmAsset) {
    const asset = webodmAsset[1].toLowerCase();
    if (asset === "orthophoto.tif") return "Public WebODM orthophoto link.";
    if (asset === "all.zip") {
      return "Public WebODM assets archive. We will safely extract only the orthophoto.";
    }
    return `We cannot use '${webodmAsset[1]}'. Link to orthophoto.tif or all.zip instead.`;
  }
  const asset = parsed.pathname.match(ODM_ASSET_PATH);
  if (asset) {
    const name = asset[1].toLowerCase();
    if (name === "orthophoto.tif" || name === "all.zip") {
      return "NodeODM link. We will download all.zip and safely extract only the orthophoto.";
    }
    return `We can only read the orthophoto, not '${asset[1]}'. Use the all.zip download link.`;
  }
  return "";
}

// Big uploads are slow and fail more often, so suggest /optimize for them.
const OPTIMISE_HINT_BYTES = 2 * 1024 ** 3;

function showOptimiseHint() {
  const file = byId("file-input").files[0];
  byId("optimise-hint").hidden = !file || file.size < OPTIMISE_HINT_BYTES;
  byId("optimise-hint-size").textContent = file ? formatBytes(file.size) : "";
}

// Locking the source while a submission runs keeps applySourceMode from
// relabelling the button under a running upload.
function setSourceControlsDisabled(disabled) {
  for (const id of ["source-choice", "file-input", "source-url"]) {
    const el = byId(id);
    if (el) el.disabled = disabled;
  }
}

function currentMode(form) {
  const picked = form.querySelector('input[name="source_mode"]:checked');
  return picked ? picked.value : "file";
}

// Validate here so empty source fields get a visible error.
function applySourceMode(form) {
  const mode = currentMode(form);
  byId("file-picker").hidden = mode !== "file";
  byId("url-picker").hidden = mode !== "url";
  const submit = byId("submit-btn");
  if (submit) submit.textContent = mode === "url" ? "Import imagery" : "Start upload";
}

function wireSourceControls(form) {
  applySourceMode(form);
  for (const radio of form.querySelectorAll('input[name="source_mode"]')) {
    radio.addEventListener("change", () => applySourceMode(form));
  }
  const urlInput = byId("source-url");
  const note = byId("source-url-note");
  if (!urlInput || !note) return;
  const showHint = () => {
    const hint = sourceHint(urlInput.value || "");
    note.textContent = hint;
    note.hidden = !hint;
  };
  // Which event a wa-input re-emits varies by version; the handler is idempotent.
  for (const name of ["input", "wa-input", "change"]) {
    urlInput.addEventListener(name, showHint);
  }
}

// Switch the form from "pick a file" to "confirm this source".
function enterRemoteSourceMode(sourceUrl) {
  // The source is already decided, so the choice would only be misleading.
  for (const id of ["source-choice", "file-picker", "url-picker"]) {
    const el = byId(id);
    if (el) el.hidden = true;
  }

  let host = sourceUrl;
  try {
    host = new URL(sourceUrl).host;
  } catch {
    // Leave the raw value; the server rejects anything unfetchable anyway.
  }
  const panel = byId("remote-source");
  const detail = byId("remote-source-detail");
  // textContent, not innerHTML: this string comes from the query string.
  if (detail) {
    detail.textContent = `OpenAerialMap will download the imagery from ${host} after you confirm. You do not need to upload a file.`;
  }
  if (panel) panel.hidden = false;
  const submit = byId("submit-btn");
  if (submit) submit.textContent = "Create OAM record";
}

async function submitRemoteSource(form, sourceUrl) {
  const metadata = collectMetadata(form);
  setProgress(null, "Registering the dataset…");
  const result = await postJSON("/api/v1/uploads", {
    source_url: sourceUrl,
    title: metadata.title,
    metadata,
    anonymous: isAnonymous(form),
    owner: ownerChoice(form),
    ...externalLink(form),
  });
  // One request creates the row and queues it, so there is no earlier id.
  if (isAnonymous(form)) rememberAnonymous(result.upload_id);
  setProgress(1, queuedMessage(form));
  return result;
}

// Use a stable hash so the same upload can resume after a reload.
function hash(s) {
  let h = 5381;
  for (let i = 0; i < s.length; i++) h = (h * 33) ^ s.charCodeAt(i);
  return (h >>> 0).toString(36);
}

// Metadata is included so edited details start a new upload session.
function sessionKey(file, metadata) {
  return `oam-upload:${file.name}:${file.size}:${file.lastModified}:${hash(JSON.stringify(metadata))}`;
}

async function uploadFile(form, file) {
  const metadata = collectMetadata(form);
  const anonymous = isAnonymous(form);
  const owner = ownerChoice(form);
  const title = metadata.title;
  const totalParts = Math.ceil(file.size / PART_SIZE);
  const totalLabel = formatBytes(file.size);

  // The first part takes minutes to land, so say so before any request goes out.
  setProgress(null, `Preparing upload - 0/${totalParts} parts of ${totalLabel}`);

  // Reuse a session for the same file + metadata across reloads.
  const store = sessionKey(file, { ...metadata, anonymous, owner });
  let key, upload_id, existing;
  const saved = JSON.parse(localStorage.getItem(store) || "null");
  if (saved) {
    try {
      existing = await postJSON("/api/v1/s3/listparts", saved);
      ({ key, upload_id } = saved);
    } catch {
      localStorage.removeItem(store);
    }
  }
  if (!key) {
    const created = await postJSON("/api/v1/s3/createmultipart", {
      filename: file.name,
      title,
      content_type: file.type || "image/tiff",
      size_bytes: file.size,
      metadata,
      anonymous,
      owner,
      ...externalLink(form),
    });
    ({ key, upload_id } = created);
    // Before any bytes move: a lost completion reply must not lose the id.
    if (anonymous) rememberAnonymous(created.id);
    localStorage.setItem(store, JSON.stringify({ key, upload_id }));
    existing = await postJSON("/api/v1/s3/listparts", { key, upload_id });
  }

  // Skip parts already stored by the resumed session.
  const doneByNumber = new Map(existing.map((p) => [p.PartNumber, p.ETag]));

  const parts = [];
  let sentBytes = 0;
  // `loaded` is the in-flight part's bytes, which are not in sentBytes yet.
  const report = (verb, n, loaded = 0) =>
    setProgress(
      (sentBytes + loaded) / file.size,
      `${verb} part ${n}/${totalParts} - ${formatBytes(sentBytes + loaded)} of ${totalLabel}`,
    );

  for (let n = 1; n <= totalParts; n++) {
    const blob = file.slice((n - 1) * PART_SIZE, n * PART_SIZE);
    if (doneByNumber.has(n)) {
      parts.push({ ETag: doneByNumber.get(n), PartNumber: n });
      sentBytes += blob.size;
      report("Resumed", n);
      continue;
    }
    report("Uploading", n);
    const etag = await uploadPart(key, upload_id, n, blob, report);
    parts.push({ ETag: etag, PartNumber: n });
    sentBytes += blob.size;
    report("Uploaded", n);
  }

  setProgress(null, "Finalising and queueing for processing…");
  await postJSON("/api/v1/s3/completemultipart", { key, upload_id, parts });
  localStorage.removeItem(store);
  setProgress(1, queuedMessage(form));
  refreshAnonymous();
}

// The submission is now listed in the Manage tab, so clear the form
function clearImageFields(form) {
  const fileInput = byId("file-input");
  if (fileInput) {
    fileInput.value = "";
    showOptimiseHint();
  }
  const urlInput = byId("source-url");
  if (urlInput) setFieldValue(urlInput, "");
  const title = form.querySelector('[name="title"]');
  if (title) setFieldValue(title, "");
}

function lockRemoteForm() {
  const submit = byId("submit-btn");
  if (submit) {
    submit.disabled = true;
    submit.textContent = "Submitted";
  }
  const another = byId("upload-another");
  if (another) another.hidden = false;
}

function exitRemoteSourceMode(form) {
  for (const id of ["remote-source", "upload-another", "upload-progress"]) {
    const el = byId(id);
    if (el) el.hidden = true;
  }
  for (const name of ["external_id", "external_url", "source_url"]) {
    const el = form.querySelector(`[name="${name}"]`);
    if (el) setFieldValue(el, "");
  }
  const choice = byId("source-choice");
  if (choice) choice.hidden = false;
  clearImageFields(form);
  clearError();
  applySourceMode(form);
  const submit = byId("submit-btn");
  if (submit) submit.disabled = false;
}

function clearError() {
  byId("upload-error").innerHTML = "";
}

// `offerSupport` is for a real failure; a prompt to fill the form in is not one.
function showError(message, offerSupport = false) {
  const errBox = byId("upload-error");
  errBox.innerHTML = '<wa-callout variant="danger"><span></span></wa-callout>';
  // textContent prevents server messages from injecting HTML.
  errBox.querySelector("span").textContent = message;
  const support = byId("support-line");
  if (offerSupport && support) {
    // Cloned from the server-rendered copy, so the URLs live in one place.
    errBox.querySelector("wa-callout").appendChild(support.content.cloneNode(true));
  }
}

document.addEventListener("DOMContentLoaded", () => {
  loadAnonymous();
  refreshAnonymous();

  const form = byId("upload-form");
  if (!form) return;
  wireSourceControls(form);
  wireOwnerControl(form);
  byId("file-input").addEventListener("change", showOptimiseHint);
  showOptimiseHint();
  let prefilledUrl = applyPrefill(form);
  if (prefilledUrl) enterRemoteSourceMode(prefilledUrl);

  const another = byId("upload-another-btn");
  if (another) {
    another.addEventListener("click", () => {
      prefilledUrl = "";
      exitRemoteSourceMode(form);
    });
  }

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const submit = byId("submit-btn");
    clearError();
    const urlInput = byId("source-url");
    const typedUrl = urlInput && !prefilledUrl ? (urlInput.value || "").trim() : "";
    const remoteMode = Boolean(prefilledUrl) || currentMode(form) === "url";
    const sourceUrl = prefilledUrl || typedUrl;
    const file = remoteMode ? null : byId("file-input").files[0];

    if (remoteMode && !sourceUrl) {
      showError("Paste a link to the orthophoto, or upload a file instead.");
      return;
    }
    if (!remoteMode && !file) {
      // Browsers cannot restore file handles after discarding an idle tab.
      showError("Choose a GeoTIFF to upload - the file picker is empty.");
      return;
    }

    submit.disabled = true;
    setSourceControlsDisabled(true);
    const submitLabel = submit.textContent;
    submit.textContent = remoteMode ? "Registering…" : "Uploading…";
    // Show the bar before the first request so the click never looks ignored.
    setProgress(null, remoteMode ? "Starting…" : "Preparing upload…");
    // Read before the upload: Manage follows it only if it was not anonymous.
    const anonymous = isAnonymous(form);
    let submitted = false;
    try {
      if (remoteMode) {
        await submitRemoteSource(form, sourceUrl);
      } else {
        await uploadFile(form, file);
      }
      submitted = true;
    } catch (err) {
      showError(err.message, true);
      // Completed parts survive in the upload session, so a retry picks them up.
      haltProgress(remoteMode ? "Stopped." : "Stopped. Start the upload again to resume it.");
    }
    // Manage lists it from now on; an anonymous upload is only listed here.
    // The form stays locked on the way, so it cannot be sent twice.
    if (submitted && !anonymous) {
      window.location.assign("/imagery");
      return;
    }
    submit.textContent = submitLabel;
    setSourceControlsDisabled(false);
    if (submitted && prefilledUrl) {
      lockRemoteForm();
    } else {
      submit.disabled = false;
      if (submitted) clearImageFields(form);
    }
  });
});
