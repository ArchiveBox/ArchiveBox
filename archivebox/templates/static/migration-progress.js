// Advance the last server sample locally. Only a fresh page can confirm completion.
for (const stage of document.querySelectorAll('#archivebox-migrations .abx-stage')) {
    const data = stage.dataset, done = Number(data.done), total = Number(data.total);
    const elapsed = data.start ? data.at - data.start : Number(data.elapsed);
    const rate = data.start ? Number(data.rate) : elapsed > 0 ? done / elapsed : 0;
    const bar = stage.querySelector('progress'), now = performance.now();
    function duration(seconds) {
        const s = Math.floor(seconds);
        if (s >= 3600) return Math.floor(s / 3600) + 'h ' + Math.floor(s / 60) % 60 + 'm';
        return (s >= 60 ? Math.floor(s / 60) + 'm ' : '') + s % 60 + 's';
    }
    function bytes(n) {
        const unit = Math.min(4, Math.floor(Math.log(Math.max(1, n)) / Math.log(1024)));
        return Number((n / 1024 ** unit).toFixed(1)) + [' B', ' KiB', ' MiB', ' GiB', ' TiB'][unit];
    }
    function render() {
        const t = (performance.now() - now) / 1000;
        const count = total ? Math.max(done, Math.min(total - 1, Math.floor(done + t * rate))) : done;
        const info = [];
        if (total > 0) {
            bar.value = Math.max(0, count / total);
            stage.querySelector('strong').textContent = (rate ? '~' : '') + Math.floor(bar.value * 100) + '%';
            info.push(count.toLocaleString() + '/' + total.toLocaleString() + ' ' + data.unit);
            // The version index counts snapshots. Bytes are proportional estimates.
            if (+data.size) info.push('~' + bytes(data.size * bar.value) + '/' + bytes(+data.size));
        } else if (done) info.push(done.toLocaleString() + ' ' + data.unit);
        if (elapsed >= 0 && (!data.start || rate)) info.push(duration(elapsed + t));
        if (rate && t * rate < total - done) info.push('ETA ~' + duration((total - done) / rate - t));
        stage.querySelector('span').textContent = info.join(' · ');
    }
    render();
    setInterval(render, 1000);
}
