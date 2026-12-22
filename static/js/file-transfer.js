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

    _activeHttpUploads: null,
    _completedBySocket: null,

    uploadFile(sessionId, file, remotePath) {
        this._activeHttpUploads = this._activeHttpUploads || new Set();
        this._completedBySocket = this._completedBySocket || new Set();
        const key = `${sessionId}:${remotePath}:${file.name}`;
        this._activeHttpUploads.add(key);
        this._completedBySocket.delete(key);
        this.showUploadProgress(0);

        const formData = new FormData();
        formData.append('file', file);
        formData.append('file_size', String(file.size ?? 0));
        formData.append('session_id', sessionId);
        formData.append('remote_path', remotePath);
        if (window.socket && window.socket.id) {
            formData.append('socket_sid', window.socket.id);
        }

        const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content
            || document.querySelector('input[name="csrf_token"]')?.value;
        const headers = {};
        if (csrfToken) {
            headers['X-CSRFToken'] = csrfToken;
        }

        return fetch((window.APP_ROOT || '') + '/api/upload', {
            method: 'POST',
            body: formData,
            headers: headers,
            credentials: 'same-origin',
        })
        .then(async (response) => {
            let data = null;
            try {
                data = await response.json();
            } catch (_e) {
                data = null;
            }
            if (!response.ok || !data || !data.success) {
                const msg = (data && data.error) || `Upload failed (${response.status})`;
                throw new Error(msg);
            }
            this.hideUploadProgress();
            if (!this._completedBySocket.has(key) && !window._currentUploadBatchId) {
                window.showNotification(`Uploaded: ${file.name}`, 'success');
            }
            document.getElementById('uploadForm')?.reset();
            return data;
        })
        .catch((err) => {
            this.hideUploadProgress();
            window.showNotification(err?.message || 'Upload failed', 'error');
            return null;
        })
        .finally(() => {
            this._activeHttpUploads.delete(key);
            this._completedBySocket.delete(key);
        });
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

    handleTransferComplete(data) {
        if (data.type === 'upload') {
            this.hideUploadProgress();
            const key = `${data.session_id || ''}:${data.remote_path || ''}:${data.filename || ''}`;
            if (this._activeHttpUploads && this._activeHttpUploads.has(key)) {
                this._completedBySocket = this._completedBySocket || new Set();
                this._completedBySocket.add(key);
            }

            if (!window._currentUploadBatchId) {
                window.showNotification(`Uploaded: ${data.filename}`, 'success');
            }

            document.getElementById('uploadForm')?.reset();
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

document.addEventListener('DOMContentLoaded', () => {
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
