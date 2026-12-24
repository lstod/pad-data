// node spike/wasm/check.mjs MODULE_MJS SPIKE.wasm: calls the spike export and prints "spike wasm ok".
import { readFile } from 'node:fs/promises';
import { pathToFileURL } from 'node:url';

const { load } = await import(pathToFileURL(process.argv[2]).href);
const { exports } = await load(await readFile(process.argv[3]));
const sum = exports.spike_add(19, 23);
const refused = exports.spike_add(200, 100) >>> 0;
if (sum !== 42 || refused !== 0xffffffff) {
  console.error(`spike wasm failed: spike_add(19, 23) = ${sum}, spike_add(200, 100) = ${refused}`);
  process.exit(1);
}
console.log('spike wasm ok');
