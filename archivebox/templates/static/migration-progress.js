// Advance the last server sample locally. Only a fresh page can confirm completion.
for (const stage of document.querySelectorAll('#archivebox-migrations .abx-stage, #archivebox-migration-eta')) {
    const data = stage.dataset, done = Number(data.done), total = Number(data.total);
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
        stage.querySelector('span').textContent = info.join(' · ');
    }
    render();
    setInterval(render, 1000);
}
