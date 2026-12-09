// File-pane actions: streamed uploads with progress (the File object is the raw request body, so
// multi-gigabyte uploads never sit in page memory), folder creation, new Claude session in the
// current folder, and download links. The server picks a free name when a file already exists.

const STRINGS = Object.freeze({
  uploadButton: '＋',
  uploadTitle: '上传到当前文件夹',
  folderButton: '新建文件夹',
  folderPlaceholder: '文件夹名称',
  folderCreate: '创建',
  folderCancel: '取消',
  sessionButton: '新建会话',
  sessionTitle: '在当前目录新建会话',
  uploadedAll: (n) => `已上传 ${n} 个文件`,
  uploadedSome: (n, bad, names) => `${n} 个已上传，${bad} 个失败：${names}`,
  folderCreated: (name) => `已创建文件夹：${name}`,
  folderFailed: (detail) => `未能确认创建文件夹：${detail}`,
  sessionFailed: (detail) => `未能新建会话${detail ? `：${detail}` : ''}`,
  why: Object.freeze({
    missing: '服务端尚未加载该接口',
    exists: '该目录中已有同名条目',
    bad_name: '请输入有效的单个文件夹名称（最多 255 字节）',
    name_too_long: '名称过长',
    bad_parent: '无法在该目录中创建',
    bad_project: '目标目录不可用',
    unsafe_project: '目标目录名称不受终端启动器支持',
    network: '网络中断，请先在文件栏确认是否已创建',
    auth: '请重新登录',
    retry: '请稍后重试',
  }),
});

/** Download URL for a docs-relative file; the server streams it as an attachment. */
export function fileDownloadUrl(rel) {
  return `/api/file?${new URLSearchParams({ path: String(rel ?? '') })}&dl=1`;
}

/** POST one File to /api/upload?path=<dir>&name=<name> with upload progress (0-100). */
export function uploadFileStream({ file, dir, xhrFactory = () => new XMLHttpRequest(), onProgress } = {}) {
  return new Promise((resolve) => {
    const xhr = xhrFactory();
    xhr.open('POST', `/api/upload?${new URLSearchParams({ path: String(dir ?? ''), name: String(file?.name ?? '') })}`);
    if (xhr.upload) {
      xhr.upload.onprogress = (event) => {
        if (event.lengthComputable && event.total > 0) onProgress?.(Math.round((100 * event.loaded) / event.total));
      };
    }
    xhr.onload = () => {
      let data = null;
      try { data = JSON.parse(xhr.responseText || '{}'); } catch { data = null; }
      resolve({ ok: xhr.status === 200 && Boolean(data?.ok), data, status: xhr.status });
    };
    xhr.onerror = () => resolve({ ok: false, data: null, status: 0 });
    xhr.onabort = () => resolve({ ok: false, data: null, status: 0 });
    xhr.send(file);
  });
}

/** Upload files one at a time; returns a summary message and reloads the folder if still current. */
export async function uploadFiles({ files, dir, upload = uploadFileStream, onProgress, isCurrentDir = () => true, reload } = {}) {
  const list = Array.from(files ?? []);
  if (!list.length) return { ok: true, uploaded: 0, failed: [], message: '' };
  let uploaded = 0;
  const failed = [];
  try {
    for (const file of list) {
      const res = await upload({ file, dir, onProgress });
      if (res.ok) uploaded += 1;
      else failed.push(`${file.name}${res.data?.error ? ` (${res.data.error})` : res.status ? ` (HTTP ${res.status})` : ''}`);
    }
  } finally {
    onProgress?.(null);
  }
  if (isCurrentDir(dir)) await reload?.(dir);
  const message = failed.length
    ? STRINGS.uploadedSome(uploaded, failed.length, failed.slice(0, 3).join('、'))
    : STRINGS.uploadedAll(uploaded);
  return { ok: failed.length === 0, uploaded, failed, message };
}

function describeFailure(res) {
  const why = res?.data?.why;
  if (res?.status === 404 && !why) return STRINGS.why.missing;
  if (why && STRINGS.why[why]) return STRINGS.why[why];
  if (res?.kind === 'network') return STRINGS.why.network;
  if (res?.kind === 'auth') return STRINGS.why.auth;
  return why ? String(why) : STRINGS.why.retry;
}

export async function createFolder(api, rel, name) {
  const res = await api.postJson('/api/folders', { rel, name });
  if (res?.ok && res.data?.ok) return { ok: true, message: STRINGS.folderCreated(name) };
  return { ok: false, message: STRINGS.folderFailed(describeFailure(res)) };
}

export async function createSessionInFolder(api, rel) {
  const res = await api.postJson('/api/sessions/new', { rel });
  if (res?.ok && res.data?.ok) return { ok: true, index: res.data.i ?? null };
  return { ok: false, message: STRINGS.sessionFailed(describeFailure(res)) };
}

/**
 * Mount the file-pane action bar (upload with progress, drag-and-drop, new folder form, new
 * session, refresh). `getDir()` returns the current docs-relative folder.
 */
export function mountFileActions({
  container,
  dropTarget = null,
  document: doc = container?.ownerDocument ?? globalThis.document,
  api,
  getDir,
  reload,
  notify = () => {},
  onSessionCreated = null,
  upload = uploadFileStream,
} = {}) {
  if (!container || !doc || !api || typeof getDir !== 'function') throw new TypeError('Expected container, api and getDir.');
  const offs = [];
  const on = (target, type, fn) => {
    target.addEventListener(type, fn);
    offs.push(() => target.removeEventListener(type, fn));
  };
  const el = (tag, cls, text) => {
    const node = doc.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const root = el('div', 'ws-file-actions-wrap');
  const bar = el('div', 'ws-file-actions');
  bar.setAttribute('id', 'fileactions');
  bar.setAttribute('role', 'group');
  bar.setAttribute('aria-label', '当前文件夹的快捷操作');
  const folderBtn = el('button', 'ws-btn ctl-sm', STRINGS.folderButton);
  folderBtn.setAttribute('type', 'button');
  folderBtn.setAttribute('data-action', 'new-folder');
  folderBtn.setAttribute('aria-expanded', 'false');
  const sessionBtn = el('button', 'ws-btn ctl-sm', STRINGS.sessionButton);
  sessionBtn.setAttribute('type', 'button');
  sessionBtn.setAttribute('title', STRINGS.sessionTitle);
  sessionBtn.setAttribute('data-action', 'new-session');
  const tools = el('div', 'ws-file-tools');
  tools.setAttribute('id', 'filetools');
  const uploadBtn = el('button', 'ws-btn ctl-sm ws-icon-btn ws-upload-btn', STRINGS.uploadButton);
  uploadBtn.setAttribute('type', 'button');
  uploadBtn.setAttribute('id', 'upbtn');
  uploadBtn.setAttribute('title', STRINGS.uploadTitle);
  uploadBtn.setAttribute('aria-label', STRINGS.uploadTitle);
  uploadBtn.setAttribute('data-action', 'upload');
  const fileInput = el('input', 'ws-visually-hidden');
  fileInput.setAttribute('type', 'file');
  fileInput.setAttribute('multiple', '');
  tools.appendChild(uploadBtn);
  bar.append(folderBtn, sessionBtn, tools, fileInput);
  const form = el('form', 'ws-folder-form');
  form.hidden = true;
  const nameInput = el('input', 'ws-input ctl-sm');
  nameInput.setAttribute('placeholder', STRINGS.folderPlaceholder);
  nameInput.setAttribute('data-role', 'folder-name');
  const submitBtn = el('button', 'ws-btn ctl-sm', STRINGS.folderCreate);
  submitBtn.setAttribute('type', 'submit');
  const cancelBtn = el('button', 'ws-btn ctl-sm', STRINGS.folderCancel);
  cancelBtn.setAttribute('type', 'button');
  form.append(nameInput, submitBtn, cancelBtn);
  root.append(bar, form);
  container.appendChild(root);

  let uploading = false;
  let folderBusy = false;
  let sessionBusy = false;
  const setProgress = (pct) => {
    if (pct === null || pct === undefined) {
      uploadBtn.classList.remove('is-busy');
      uploadBtn.style.removeProperty?.('--up');
      uploadBtn.removeAttribute('aria-valuenow');
      return;
    }
    const clamped = Math.max(0, Math.min(100, pct));
    uploadBtn.classList.add('is-busy');
    uploadBtn.style.setProperty?.('--up', `${clamped}%`);
    uploadBtn.setAttribute('aria-valuenow', String(clamped));
  };

  async function runUpload(files) {
    if (uploading || !files?.length) return null;
    uploading = true;
    const dir = getDir();
    try {
      const summary = await uploadFiles({
        files, dir, upload, onProgress: setProgress, isCurrentDir: (d) => d === getDir(), reload,
      });
      if (summary.message) notify(summary.message);
      return summary;
    } finally {
      uploading = false;
    }
  }

  const closeForm = () => {
    form.hidden = true;
    nameInput.value = '';
    folderBtn.setAttribute('aria-expanded', 'false');
  };
  on(uploadBtn, 'click', () => { if (!uploading) fileInput.click?.(); });
  on(fileInput, 'change', () => {
    const files = Array.from(fileInput.files ?? []);
    fileInput.value = '';
    void runUpload(files);
  });
  on(folderBtn, 'click', () => {
    form.hidden = false;
    folderBtn.setAttribute('aria-expanded', 'true');
    nameInput.focus?.();
  });
  on(cancelBtn, 'click', () => { if (!folderBusy) closeForm(); });
  on(form, 'keydown', (event) => {
    if (event.key === 'Escape' && !event.isComposing && !folderBusy) {
      event.preventDefault?.();
      closeForm();
    }
  });
  on(form, 'submit', async (event) => {
    event.preventDefault?.();
    if (folderBusy) return;
    const rel = getDir();
    const name = String(nameInput.value ?? '');
    folderBusy = true;
    submitBtn.disabled = true;
    try {
      const res = await createFolder(api, rel, name);
      if (res.ok) {
        closeForm();
        if (rel === getDir()) await reload?.(rel);
      }
      notify(res.message);
    } finally {
      folderBusy = false;
      submitBtn.disabled = false;
    }
  });
  on(sessionBtn, 'click', async () => {
    if (sessionBusy) return;
    sessionBusy = true;
    sessionBtn.disabled = true;
    try {
      const res = await createSessionInFolder(api, getDir());
      if (res.ok) onSessionCreated?.(res.index);
      else notify(res.message);
    } finally {
      sessionBusy = false;
      sessionBtn.disabled = false;
    }
  });

  if (dropTarget && typeof dropTarget.addEventListener === 'function') {
    let depth = 0;
    on(dropTarget, 'dragover', (e) => e.preventDefault?.());
    on(dropTarget, 'dragenter', (e) => {
      e.preventDefault?.();
      depth += 1;
      dropTarget.classList.add('is-dragging');
    });
    on(dropTarget, 'dragleave', () => {
      depth = Math.max(0, depth - 1);
      if (!depth) dropTarget.classList.remove('is-dragging');
    });
    on(dropTarget, 'drop', (e) => {
      e.preventDefault?.();
      depth = 0;
      dropTarget.classList.remove('is-dragging');
      const files = Array.from(e.dataTransfer?.files ?? []);
      if (files.length) void runUpload(files);
    });
  }

  return {
    root,
    bar,
    tools,
    uploadBtn,
    runUpload,
    dispose() {
      for (const off of offs.splice(0)) off();
      root.remove?.();
    },
  };
}
