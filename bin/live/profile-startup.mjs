import fs from 'node:fs';
import { chromium } from 'playwright';

const [runtime, artifactDir] = process.argv.slice(2);
const browser = await chromium.launch();
try {
	const page = await browser.newPage();
	const chunks = new Map();
	const chunkSize = 256 * 1024;
	const plan = JSON.parse(await (await page.request.get(new URL('startup-ranges.json', runtime).href)).text());
	const image = new URL(`artifacts/${plan.version}/archivebox.erofs`, runtime).href;
	page.on('response', response => {
		if (response.status() !== 206 || response.url() !== image) return;
		const match = /^bytes (\d+)-(\d+)\/(\d+)$/.exec(response.headers()['content-range']);
		if (!match) return;
		const [start, end, size] = match.slice(1).map(Number);
		if (size !== plan.imageSize || start % chunkSize || (end + 1 !== size && (end + 1) % chunkSize)) return;
		for (let offset = start; offset <= end; offset += chunkSize) {
			if (!chunks.has(offset)) chunks.set(offset, chunks.size);
		}
	});
	await page.goto(runtime, { waitUntil: 'domcontentloaded' });
	await page.frameLocator('#admin').locator('[aria-label="Account: demo"]').waitFor({ timeout: 240_000 });
	if (!chunks.size) throw new Error('No guest image ranges were observed during startup');

	// Prefetch in the order the guest needed each block, merging adjacent blocks
	// to avoid hundreds of individual requests on the public launcher.
	const runs = [];
	for (const offset of [...chunks.keys()].sort((left, right) => left - right)) {
		const last = runs.at(-1);
		const end = Math.min(offset + chunkSize, plan.imageSize);
		const order = chunks.get(offset);
		if (last?.[1] === offset && end - last[0] <= 4 * 1024 ** 2) {
			last[1] = end;
			last[2] = Math.min(last[2], order);
		} else runs.push([offset, end, order]);
	}
	plan.ranges = runs.sort((left, right) => left[2] - right[2]).map(([start, end]) => [start, end]);
	fs.writeFileSync(`${artifactDir}/startup-ranges.json`, JSON.stringify(plan) + '\n');
	console.log(`Signed in as demo after reading ${chunks.size} blocks in ${plan.ranges.length} ranges`);
} finally {
	await browser.close();
}
