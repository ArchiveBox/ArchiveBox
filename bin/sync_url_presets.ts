// Run from archivebox-browser-extension with pnpm exec tsx ../new/archivebox/bin/sync_url_presets.ts.
// Export the extension's actual rules so Django and the browser need no network or Node at runtime.
import {execFileSync} from 'node:child_process';
import {readFileSync, writeFileSync} from 'node:fs';
import {resolve} from 'node:path';
import {pathToFileURL} from 'node:url';

async function sync() {
    const {urlPresets, defaultInclusions, defaultExclusions} = await import(pathToFileURL(resolve('src/lib/urlPresets.ts')).href);
    const {google} = await import(pathToFileURL(resolve('src/lib/urlPresetDomains.ts')).href);
    const {presetSources} = await import(pathToFileURL(resolve('scripts/urlPresetSources.ts')).href);
    // ArchiveBox can sync a preset change before the next extension release.
    // Pin to the last edit of these files so unrelated releases don't move the links.
    const revision = execFileSync('git', ['log', '-1', '--format=%H', '--', 'src/lib/urlPresets.ts', 'src/lib/urlPresetDomains.ts'], {encoding: 'utf8'}).trim();
    const data = {
        source: `https://github.com/ArchiveBox/archivebox-browser-extension/blob/${revision}/src/lib/urlPresets.ts`,
        license: readFileSync('public/assets/url-presets-LICENSE.txt', 'utf8'),
        defaultInclusions, defaultExclusions, google, presetSources: presetSources(revision), urlPresets,
    };
    const json = JSON.stringify(data, (key, value) => {
        if (value instanceof Set) return [...value];
        if (value instanceof RegExp) return {source: value.source, flags: value.flags};
        return value;
    }, 2);
    writeFileSync(resolve(__dirname, '../archivebox/templates/static/url-presets.json'), json + '\n');
}
sync();
