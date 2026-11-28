// Keep polling while the server still has a refresh in progress.
(function () {
    const pollDelay = 3000;
    const rateLimitDelay = 30000;

    function retryDelay(header) {
        if (header === null || header.trim() === '') return rateLimitDelay;
        const seconds = Number(header);
        const milliseconds = Number.isFinite(seconds) ? seconds * 1000 : Date.parse(header) - Date.now();
        return Number.isFinite(milliseconds) ? Math.max(pollDelay, milliseconds) : rateLimitDelay;
    }

    window.createSyncStatusPoller = function (onStatus, onError) {
        let controller = null;
        let timer = null;

        function stop() {
            controller?.abort();
            controller = null;
            clearTimeout(timer);
        }

        async function poll(signal) {
            let delay = pollDelay;
            try {
                const response = await fetch('/api/sync/status', {cache: 'no-store', signal});
                if (signal.aborted) return;
                if (!response.ok) {
                    if (response.status === 429) delay = retryDelay(response.headers.get('Retry-After'));
                    onError(response.status);
                    return;
                }
                const status = await response.json();
                if (signal.aborted) return;
                if (typeof status?.is_syncing === 'boolean') onStatus(status);
                else onError();
            } catch (error) {
                if (!signal.aborted) onError();
            } finally {
                if (!signal.aborted) timer = setTimeout(() => poll(signal), delay);
            }
        }

        return {
            start() {
                stop();
                controller = new AbortController();
                poll(controller.signal);
            },
            stop,
        };
    };
})();
