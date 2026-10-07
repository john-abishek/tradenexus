// Runs dashboard/export.py with the repo's virtualenv Python, passing any
// extra arguments through:  npm run data -- --years 3
import { spawn } from 'node:child_process';
import { existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const root = new URL('../', import.meta.url);
const python = ['.venv/Scripts/python.exe', '.venv/bin/python']
  .map((p) => fileURLToPath(new URL(p, root)))
  .find(existsSync);
if (!python) {
  console.error('No .venv found. Create it first: python -m venv .venv && pip install -e ".[dev]"');
  process.exit(1);
}
const script = fileURLToPath(new URL('./export.py', import.meta.url));
spawn(python, [script, ...process.argv.slice(2)], { stdio: 'inherit' }).on('exit', (code) => process.exit(code ?? 1));
