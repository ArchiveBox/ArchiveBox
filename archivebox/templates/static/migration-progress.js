// Advance the last server sample locally. Only a fresh page can confirm completion.
function showMigrationProgress(stage, data) {
    const done = Number(data.done), total = Number(data.total);
    const elapsed = data.start ? data.at - data.start : Number(data.elapsed);
    const rate = data.start ? Number(data.rate) : elapsed > 0 ? done / elapsed : 0;
    const bar = stage.querySelector('progress'), now = performance.now();
    // The badge estimates the plan. The bar times only its own work.
    const eta = bar ? (rate && total > done ? Math.max(1, Math.round((total - done) / rate)) : 0) : Number(data.eta);
    function duration(seconds, compact = false) {
        const s = Math.floor(seconds);
        if (compact) return s >= 3600 ? Math.round(s / 3600) + 'h' : s >= 60 ? Math.round(s / 60) + 'm' : s + 's';
        if (s >= 3600) return Math.floor(s / 3600) + 'h ' + Math.floor(s / 60) % 60 + 'm';
        return (s >= 60 ? Math.floor(s / 60) + 'm ' : '') + s % 60 + 's';
    }
    function bytes(n) {
        const unit = Math.min(4, Math.floor(Math.log(Math.max(1, n)) / Math.log(1024)));
        return Number((n / 1024 ** unit).toFixed(1)) + [' B', ' KiB', ' MiB', ' GiB', ' TiB'][unit];
    }
    function render() {
        const t = (performance.now() - now) / 1000;
        const remaining = Math.ceil(eta - t);
        if (!bar) {
            stage.textContent = remaining > 0 ? 'ETA: ~' + duration(remaining, true) : '';
            return;
        }
        // Never advance the step number while still showing the last measured migration name.
        const project = rate && data.unit !== 'migrations';
        const count = total && project ? Math.max(done, Math.min(total - 1, Math.floor(done + t * rate))) : done;
        const info = [];
        if (total > 0) {
            bar.value = Math.max(0, count / total);
            stage.querySelector('strong').textContent = (project ? '~' : '') + Math.floor(bar.value * 100) + '%';
            info.push(count.toLocaleString() + '/' + total.toLocaleString() + ' ' + data.unit);
            // The version index counts snapshots. Bytes are proportional estimates.
            if (+data.size) info.push('~' + bytes(data.size * bar.value) + '/' + bytes(+data.size));
        } else if (done) info.push(done.toLocaleString() + ' ' + data.unit);
        if (elapsed >= 0 && (!data.start || rate)) info.push(duration(elapsed + t));
        if (rate && remaining > 0) info.push('ETA ~' + duration(remaining));
        stage.querySelector('.abx-count').textContent = info.join(' · ');
    }
    render();
    if (!data.start || rate) return setInterval(render, 1000);
}

const servers = document.querySelector('#archivebox-migrations .abx-versions');
function showPeers(nodes) {
    const {node, version: current, owner, release} = servers.dataset;
    // The lock holder's release is newer evidence than a pre-upgrade sample.
    const peers = {...nodes};
    if (owner && owner !== 'this server') peers[owner] = release;
    delete peers[node];
    const summary = servers.closest('summary');
    summary.hidden = (!release || release === current) && Object.values(peers).every(version => version === current);
    if (summary.hidden) {
        // A rollout can finish while the user has collapsed the migration details.
        // Keep progress accessible when its disclosure control disappears.
        summary.closest('details').open = true;
        return;
    }
    document.getElementById('abx-peers').replaceChildren(...Object.entries(peers).map(([name, version]) => {
        const badge = document.createElement('span');
        badge.className = 'abx-chip';
        badge.textContent = name + (version ? '  v' + version : ' · version unknown');
        return badge;
    }));
}

function updatePeers({detail}) {
    if (detail.nodes) showPeers(detail.nodes);
}

if (servers) {
    showPeers(JSON.parse(document.getElementById('abx-node-versions').textContent));
    document.addEventListener('archivebox:collection', updatePeers);
}

for (const stage of document.querySelectorAll('#archivebox-migrations .abx-stage, #archivebox-migration-eta')) {
    const fs = stage.dataset.unit === 'snapshots';
    let at = Number(stage.dataset.at);
    let timer;
    if (!fs || at) timer = showMigrationProgress(stage, stage.dataset);
    if (fs && !document.getElementById('archivebox-system-warning-banner')?.matches('[role=status]')) {
        // Consume the existing progress feed, including the first sample
        // that can arrive after the initial HTML on a cold page.
        document.addEventListener('archivebox:collection', function updateLayout({detail}) {
            const sample = detail.migration;
            // Missing metrics and a projected 100% cannot confirm completion.
            if (sample === null && detail.sampled_at > at) {
                clearInterval(timer);
                document.removeEventListener('archivebox:collection', updateLayout);
                const details = stage.closest('details');
                stage.remove();
                // The server summary is only useful alongside a stage or upgrade action.
                if (details?.childElementCount === 1) {
                    document.removeEventListener('archivebox:collection', updatePeers);
                    details.closest('#archivebox-migrations').remove();
                }
                return;
            }
            if (!sample || sample.at <= at) return;
            at = sample.at;
            clearInterval(timer);
            const label = stage.querySelector('b');
            label.classList.toggle('running', Boolean(sample.rate));
            label.textContent = sample.rate ? 'FS is migrating' : 'FS pending';
            timer = showMigrationProgress(stage, {...sample, unit: 'snapshots', start: sample.started});
        });
    }
}
