/* PolarBear web — bundles the React AI islands into server/web/assets/ai.js.
   Output is committed-ready static file served same-origin; no CDN. */
import { build, context } from 'esbuild';
import { mkdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const root = dirname(fileURLToPath(import.meta.url));
const watch = process.argv.includes('--watch');

/** @type {import('esbuild').BuildOptions} */
const options = {
  entryPoints: [join(root, 'src', 'main.jsx')],
  bundle: true,
  minify: true,
  format: 'iife',
  target: ['es2020'],
  jsx: 'automatic',
  define: { 'process.env.NODE_ENV': '"production"' },
  outfile: join(root, 'ai.js'),
  logLevel: 'info'
};

mkdirSync(join(root, 'assets'), { recursive: true });

if (watch) {
  const ctx = await context(options);
  await ctx.watch();
  console.log('[polarbear-web] watching for changes…');
} else {
  await build(options);
}
