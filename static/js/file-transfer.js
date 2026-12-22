/*
 * POST with a CSRF token the server will take.
 *
 * The token in the page works for as long as the session cookie it came with:
 * 30 minutes from sign-in. The terminals keep a page busy for hours without an
 * HTTP request that would renew either, and every upload then failed until a
 * reload. GET /api/auth/csrf renews both. It is asked again after CSRF_FRESH_MS
 * rather than before every file, or a folder would cost two requests a file.
 *
 * Signed out altogether, it throws an error to show, with `loginUrl`.
 */
const CSRF_FRESH_MS = 10 * 60 * 1000;
let csrfFetchedAt = -Infinity;

async function freshCsrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    if (Date.now() - csrfFetchedAt > CSRF_FRESH_MS) {
        const root = (document.querySelector('meta[name="app-root"]')?.content || '').replace(/\/$/, '');
        // Offline: the request itself says so. The page's token goes with it.
        const response = await fetch(`${root}/api/auth/csrf`, {
            credentials: 'same-origin', cache: 'no-store', headers: { Accept: 'application/json' },
        }).catch(() => null);
        if (response?.redirected && /\/login(\b|\?|#|$)/.test(response.url)) {
            throw Object.assign(new Error(window.i18n
                ? i18n.t('session.signInAgain') : 'Session expired. Sign in again.'),
            { loginUrl: response.url });
        }
        const data = response?.ok ? await response.json().catch(() => null) : null;
        if (data?.csrf_token) {
            meta?.setAttribute('content', data.csrf_token);
            csrfFetchedAt = Date.now();
        }
    }
    return meta?.content || '';
}

async function csrfFetch(url, init) {
    const token = await freshCsrfToken();
    const response = await fetch(url, {
        credentials: 'same-origin', ...init, headers: { ...init.headers, 'X-CSRFToken': token },
    });
    // Refused, perhaps for the token (signed in again in another tab): the
    // next request asks for a new one.
    if (response.status === 400) csrfFetchedAt = -Infinity;
    return response;
}

/*
 * A name that is taken at the destination: replace the file, or skip it?
 * Resolves 'replace' or 'skip'; Escape and a click outside skip.
 *
 * `batch` is one action of the user's, however many files it holds. `total` is
 * that number, and above one the answer can be given for all of them; it is
 * then kept in `batch.answer`. `texts` replaces the title, the warning or the
 * word on the Skip button (the file editor asks about a changed file).
 */
function askReplace(name, batch, texts = {}) {
    if (batch.answer) return Promise.resolve(batch.answer);
    const t = (key, fallback) => (window.i18n ? i18n.t(key) : fallback);
    const dialog = document.createElement('div');
    dialog.className = 'fm-conflict-dialog';
    dialog.innerHTML = `
        <div class="fm-conflict-content" role="alertdialog" aria-modal="true"
             aria-labelledby="fmConflictTitle" aria-describedby="fmConflictMessage">
            <h3 class="fm-conflict-title" id="fmConflictTitle"></h3>
            <p class="fm-conflict-message" id="fmConflictMessage">
                <span class="fm-conflict-filename" dir="auto"></span>
                <span class="fm-conflict-warning"></span>
            </p>
            ${batch.total > 1 ? `<label class="fm-conflict-checkbox">
                <input type="checkbox"><span></span></label>` : ''}
            <div class="fm-conflict-actions">
                <button type="button" class="btn btn-secondary" data-answer="skip"></button>
                <button type="button" class="btn btn-danger" data-answer="replace"></button>
            </div>
        </div>`;
    const put = (selector, text) => {
        const element = dialog.querySelector(selector);
        if (element) element.textContent = text;
    };
    put('.fm-conflict-title', texts.title || t('fm.fileExists', 'File already exists'));
    put('.fm-conflict-filename', name);
    put('.fm-conflict-warning', texts.warning || t('fm.overwriteWarning',
        'Overwriting it replaces what is on the server. This cannot be undone.'));
    put('.fm-conflict-checkbox span', t('fm.applyToAll', 'Apply to all'));
    put('[data-answer="skip"]', texts.skip || t('fm.skip', 'Skip'));
    put('[data-answer="replace"]', t('fm.overwrite', 'Overwrite'));

    return new Promise((resolve) => {
        const returnFocus = document.activeElement;
        const answer = (value) => {
            if (dialog.querySelector('input')?.checked) batch.answer = value;
            document.removeEventListener('keydown', onKey, true);
            dialog.remove();
            returnFocus?.focus?.({ preventScroll: true });
            resolve(value);
        };
        // Captured at the document: the window underneath closes on Escape and
        // moves between its own controls on Tab.
        const onKey = (event) => {
            if (event.key === 'Escape') {
                answer('skip');
            } else if (event.key === 'Tab') {
                const stops = [...dialog.querySelectorAll('input, button')];
                const at = stops.indexOf(document.activeElement) + (event.shiftKey ? -1 : 1);
                stops[(at + stops.length) % stops.length].focus();
            } else {
                if (!dialog.contains(event.target)) event.preventDefault();
                event.stopPropagation();
                return;
            }
            event.preventDefault();
            event.stopPropagation();
        };
        document.addEventListener('keydown', onKey, true);
        dialog.addEventListener('click', (event) => {
            const button = event.target.closest('[data-answer]');
            if (button) answer(button.dataset.answer);
            else if (event.target === dialog) answer('skip');
        });
        document.body.appendChild(dialog);
        dialog.querySelector('[data-answer="skip"]').focus();
    });
}

/*
 * Put one file on the server. Resolves 'uploaded', or 'skipped' when the name
 * is taken and the user keeps the file that has it; throws with the reason
 * otherwise. `batch` is as in askReplace.
 */
async function postUpload(file, remotePath, sessionId, batch = { total: 1 }) {
    const send = async (overwrite) => {
        const body = new FormData();
        body.append('file', file);
        body.append('file_size', String(file.size ?? 0));
        body.append('session_id', sessionId);
        body.append('remote_path', remotePath);
        if (window.socket?.id) body.append('socket_sid', window.socket.id);
        if (overwrite) body.append('overwrite', '1');
        const response = await csrfFetch((window.APP_ROOT || '') + '/api/upload',
            { method: 'POST', body });
        return { status: response.status, ok: response.ok,
            data: await response.json().catch(() => null) };
    };
    let reply = await send(batch.answer === 'replace');
    if (reply.status === 409) {
        if (await askReplace(file.name, batch) === 'skip') return 'skipped';
        reply = await send(true);
    }
    if (!reply.ok || !reply.data?.success) {
        throw new Error(reply.data?.error
            || `${window.i18n ? i18n.t('files.uploadFailed') : 'Upload failed'} (${reply.status})`);
    }
    return 'uploaded';
}

const FileTransferManager = {
    updateSessionSelects() {
        const uploadSelect = document.getElementById('uploadSessionSelect');
        const downloadSelect = document.getElementById('downloadSessionSelect');

        if (!uploadSelect || !downloadSelect) return;

        uploadSelect.innerHTML = '<option value="">-- Select Active Session --</option>';
        downloadSelect.innerHTML = '<option value="">-- Select Active Session --</option>';

        const sessions = SessionManager.getAllSessions();

        sessions.forEach(session => {
            if (session.connected) {
                const label = `${session.username}@${session.host}:${session.port}`;

                const uploadOption = document.createElement('option');
                uploadOption.value = session.id;
                uploadOption.textContent = label;
                uploadSelect.appendChild(uploadOption);

                const downloadOption = document.createElement('option');
                downloadOption.value = session.id;
                downloadOption.textContent = label;
                downloadSelect.appendChild(downloadOption);
            }
        });
    },

    // Resolves true once the file is on the server.
    async uploadFile(sessionId, file, remotePath) {
        this.showUploadProgress(0);
        try {
            if (await postUpload(file, remotePath, sessionId) === 'skipped') return false;
            window.showNotification(
                `${file.name} ${window.i18n ? i18n.t('fm.uploaded') : 'uploaded'}`, 'success');
            window.sftpFileManager?.refreshOpenPanes();
            return true;
        } catch (err) {
            window.showNotification(err.message, 'error');
            return false;
        } finally {
            this.hideUploadProgress();
        }
    },

    /* ------------------------------------------------------------------------
     * DOWNLOADS. Every surface that downloads goes through download().
     *
     * The socket only prepares one: `request_download` answers with a
     * single-use link, or with the reason there is none. The bytes come over
     * HTTP, so the browser saves them itself and the terminals keep the socket.
     * How it goes (download_progress) and how it ended (download_ended) are
     * told on the socket, by the link's token.
     * --------------------------------------------------------------------- */
    DOWNLOADS_AT_ONCE: 2,
    // A folder is listed in full before the link is given out.
    DOWNLOAD_PREPARE_MS: 120000,
    // The link is good for 60 s: past that, the browser never followed it.
    DOWNLOAD_START_MS: 65000,
    _downloading: 0,
    _downloadsWaiting: [],
    _downloads: new Map(),

    downloadUrl(link) {
        return `${window.APP_ROOT || ''}/api/files/download/${link.token}`;
    },

    /* Resolves to {token, filename, size}; rejects with the reason. */
    requestDownload(sessionId, remotePath) {
        return new Promise((resolve, reject) => {
            const refuse = (reason) => reject(new Error(
                reason || i18n.t('fm.downloadNoAnswer')));
            const timer = setTimeout(refuse, this.DOWNLOAD_PREPARE_MS);
            window.socket.emit('request_download', {
                session_id: sessionId,
                remote_path: remotePath,
            }, (reply) => {
                clearTimeout(timer);
                if (reply?.success) resolve(reply);
                else refuse(reply?.error);
            });
        });
    },

    /*
     * Download a file, or a folder as a ZIP. Resolves to the download_ended
     * payload -- status 'complete' or 'cancelled' -- and rejects with the
     * reason when it failed. `save(link)` takes the bytes somewhere other than
     * the browser's own downloads.
     */
    async download(sessionId, remotePath, { onStart, onProgress, save } = {}) {
        while (this._downloading >= this.DOWNLOADS_AT_ONCE) {
            await new Promise(resolve => this._downloadsWaiting.push(resolve));
        }
        this._downloading++;
        try {
            onStart?.();
            const link = await this.requestDownload(sessionId, remotePath);
            const ended = this._watchDownload(link.token, onProgress);
            // Not awaited first: when the server fails, its reason is the better one.
            const saved = Promise.resolve((save || this._saveWithBrowser).call(this, link))
                .then(() => null, error => error);
            const outcome = await ended;
            const saveError = await saved;
            if (saveError) throw saveError;
            return outcome;
        } finally {
            this._downloading--;
            this._downloadsWaiting.shift()?.();
        }
    },

    _saveWithBrowser(link) {
        const a = document.createElement('a');
        a.href = this.downloadUrl(link);
        a.download = link.filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
    },

    _watchDownload(token, onProgress) {
        return new Promise((resolve, reject) => {
            const timer = setTimeout(() => this.handleDownloadEnded({
                token, status: 'failed', error: i18n.t('fm.downloadNotStarted'),
            }), this.DOWNLOAD_START_MS);
            this._downloads.set(token, { resolve, reject, onProgress, timer });
        });
    },

    handleDownloadProgress(data) {
        const download = this._downloads.get(data.token);
        if (!download) return;
        clearTimeout(download.timer);
        download.onProgress?.(data.percent);
    },

    handleDownloadEnded(data) {
        const download = this._downloads.get(data.token);
        if (!download) return;
        this._downloads.delete(data.token);
        clearTimeout(download.timer);
        if (data.status === 'failed') download.reject(new Error(data.error));
        else download.resolve(data);
    },

    /* The socket has a new id, and what was sent to the old one is lost. */
    followDownloads() {
        if (this._downloads.size) {
            window.socket.emit('follow_downloads', { tokens: [...this._downloads.keys()] });
        }
    },

    /* What to tell the reader about a download that did not fail. */
    downloadNotice(outcome) {
        if (outcome.status === 'cancelled') {
            return [`${i18n.t('fm.cancelled')}: ${outcome.filename}`, 'info'];
        }
        if (outcome.skipped) {
            return [i18n.t('fm.downloadSkipped')
                .replace('{name}', outcome.filename)
                .replace('{count}', outcome.skipped), 'warning'];
        }
        return [`${i18n.t('fm.downloaded')}: ${outcome.filename}`, 'success'];
    },

    async downloadFile(sessionId, remotePath) {
        this.showDownloadProgress(0);
        try {
            const outcome = await this.download(sessionId, remotePath, {
                onProgress: percent => this.showDownloadProgress(percent),
            });
            window.showNotification(...this.downloadNotice(outcome));
        } catch (error) {
            window.showNotification(
                `${i18n.t('fm.transferFailed')}: ${error.message}`, 'error');
        } finally {
            this.hideDownloadProgress();
        }
    },

    showUploadProgress(percent) {
        const container = document.getElementById('uploadProgress');
        const fill = document.getElementById('uploadProgressFill');
        const text = document.getElementById('uploadProgressText');

        if (container) container.classList.remove('hidden');
        if (fill) fill.style.width = percent + '%';
        if (text) text.textContent = percent + '%';
    },

    hideUploadProgress() {
        const container = document.getElementById('uploadProgress');
        if (container) {
            container.classList.add('hidden');
        }
    },

    showDownloadProgress(percent) {
        const container = document.getElementById('downloadProgress');
        const fill = document.getElementById('downloadProgressFill');
        const text = document.getElementById('downloadProgressText');

        if (container) container.classList.remove('hidden');
        if (fill) fill.style.width = percent + '%';
        if (text) text.textContent = percent + '%';
    },

    hideDownloadProgress() {
        const container = document.getElementById('downloadProgress');
        if (container) {
            container.classList.add('hidden');
        }
    },

    updateProgress(data) {
        if (data.type === 'upload') {
            this.showUploadProgress(data.percent);
        }
    },

    // The HTTP reply announces an upload. This event only follows the last
    // file_progress, which would otherwise leave the bar on screen.
    handleTransferComplete(data) {
        if (data.type === 'upload') {
            this.hideUploadProgress();
        }
    },

    /* ------------------------------------------------------------------------
     * The BROWSER <-> SERVER Upload/Download modal's own open/close/toggle.
     *
     * This modal moves bytes
     * between THIS BROWSER and one connected SSH session: an <input type=file>
     * up, a remote path down. It has one session picker per direction and no
     * concept of a second host, so it structurally cannot express "server A to
     * server B" -- which is what the owner means by File Transfer.
     *
     * It was therefore WRONGLY bound to the global #fileTransferOpenBtn menu
     * item. That binding is gone: the menu item now opens the
     * dual-pane server-to-server surface (sftp-file-manager.js), and this modal
     * is reached from the per-session file tooling as "Upload / Download",
     * which is what it actually does. Distinct feature, distinct label, one
     * host each.
     *
     * It stays a toggle like the other openers, and refreshes the session
     * selects on open so the list reflects sessions connected since page load.
     * --------------------------------------------------------------------- */
    isOpen() {
        return !!document.getElementById('fileTransferModal')
            ?.classList.contains('show');
    },

    openModal() {
        const modal = document.getElementById('fileTransferModal');
        if (!modal) {
            return;
        }
        this.updateSessionSelects();
        window.ModalManager?.open(modal);
    },

    closeModal() {
        const modal = document.getElementById('fileTransferModal');
        if (!modal) {
            return;
        }
        window.ModalManager?.close(modal);
    },

    toggleModal() {
        if (this.isOpen()) {
            this.closeModal();
            return;
        }
        this.openModal();
    },
};

window.FileTransferManager = FileTransferManager;

document.addEventListener('DOMContentLoaded', () => {
    document.getElementById('uploadForm')?.addEventListener('submit', async (event) => {
        event.preventDefault();
        const form = event.target;
        const file = document.getElementById('uploadFileInput').files[0];
        let path = document.getElementById('uploadRemotePathInput').value.trim();
        if (path.endsWith('/')) path += file.name;
        const button = form.querySelector('[type="submit"]');
        button.disabled = true;
        const done = await FileTransferManager.uploadFile(
            document.getElementById('uploadSessionSelect').value, file, path);
        button.disabled = false;
        if (done) form.reset();
    });
    document.getElementById('downloadForm')?.addEventListener('submit', (event) => {
        event.preventDefault();
        window.FileTransferManager.downloadFile(
            document.getElementById('downloadSessionSelect').value,
            document.getElementById('downloadRemotePathInput').value.trim());
    });

    /*
     * #fileTransferOpenBtn is deliberately NOT bound here. It is the GLOBAL
     * File Transfer menu item and belongs to the server-to-server dual-pane
     * surface (sftp-file-manager.js). Binding this browser<->server modal to it
     * is the exact defect the owner.
     *
     * The opener for THIS modal is #fmUploadDownloadBtn, created inside the
     * per-session file tooling (the inline SFTP inspector) and labelled
     * files.uploadDownload. It is delegated from document because that panel is
     * rendered lazily, after this listener runs.
     */
    document.addEventListener('click', (event) => {
        if (event.target.closest?.('#fmUploadDownloadBtn')) {
            FileTransferManager.toggleModal();
        }
    });
    document.getElementById('closeFileTransferModal')
        ?.addEventListener('click', () => FileTransferManager.closeModal());
});
