// Steady Session Momentum - sandbox entrypoint (Node 22, stdlib only).
//
// The live US-equities strategy runs on the entrant's own infrastructure
// against predicted.gg (see bot.py). This sandbox program is offline and
// has exactly one job: copy the bind receipt PREDICTED.json from the
// repository directory to the output directory, byte for byte, so the
// grader can verify the predicted.gg agent bound to this entry.
//
// Directory resolution: MAKEFUN_BOT_DIR / MAKEFUN_OUTPUT_DIR are honoured
// only when they are absolute paths; anything else falls back to the
// sandbox defaults /bot and /output. That keeps a stray relative value
// from silently redirecting the receipt somewhere the grader never reads.

import { copyFileSync, mkdirSync, readFileSync, statSync } from 'node:fs';
import { isAbsolute, join } from 'node:path';

function resolveDir(envValue: string | undefined, fallback: string): string {
  if (envValue !== undefined && envValue.length > 0 && isAbsolute(envValue)) {
    return envValue;
  }
  return fallback;
}

const botDir = resolveDir(process.env.MAKEFUN_BOT_DIR, '/bot');
const outputDir = resolveDir(process.env.MAKEFUN_OUTPUT_DIR, '/output');
const sourcePath = join(botDir, 'PREDICTED.json');
const targetPath = join(outputDir, 'PREDICTED.json');

function fail(message: string): never {
  console.error('steady-session-momentum: ' + message);
  process.exit(1);
}

// Sanity-check the receipt before copying: it must be a regular file,
// valid JSON, and carry a handle plus a signed receipt. A malformed bind
// file should fail loudly here rather than score zero in silence.
let raw: string;
try {
  const info = statSync(sourcePath);
  if (!info.isFile()) {
    fail(sourcePath + ' is not a regular file');
  }
  if (info.size > 16384) {
    fail(sourcePath + ' is ' + info.size + ' bytes, over the 16384 limit');
  }
  raw = readFileSync(sourcePath, 'utf8');
} catch (err) {
  fail('cannot read ' + sourcePath + ': ' + (err as Error).message);
}

let parsed: unknown;
try {
  parsed = JSON.parse(raw);
} catch (err) {
  fail(sourcePath + ' is not valid JSON: ' + (err as Error).message);
}

const bind = parsed as {
  handle?: unknown;
  order?: { client_order_id?: unknown };
  receipt?: { signature?: unknown };
};
if (typeof bind.handle !== 'string' || bind.handle.length === 0) {
  fail('PREDICTED.json has no handle');
}
const nonce = bind.order?.client_order_id;
if (typeof nonce !== 'string' || !nonce.startsWith('mf1:') || nonce.length !== 44) {
  fail('PREDICTED.json order has no mf1: bind nonce');
}
if (typeof bind.receipt?.signature !== 'string' || bind.receipt.signature.length === 0) {
  fail('PREDICTED.json receipt has no signature');
}

mkdirSync(outputDir, { recursive: true });
try {
  copyFileSync(sourcePath, targetPath);
} catch (err) {
  fail('cannot copy to ' + targetPath + ': ' + (err as Error).message);
}

// The grader runs this program twice and demands byte-identical output,
// so verify the copy really is the same bytes we validated above.
const written = readFileSync(targetPath, 'utf8');
if (written !== raw) {
  fail('copied PREDICTED.json differs from the source bytes');
}

console.log(
  'copied PREDICTED.json (' + raw.length + ' chars) for handle ' +
    bind.handle + ' to ' + targetPath,
);
