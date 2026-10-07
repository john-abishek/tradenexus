// Starts the live service (python -m tradenexus serve) with the repo's
// virtualenv, from the repo root so it finds .env and custom_strategies/.
//   npm start                 -> http://localhost:8765
//   npm start -- --port 9000  -> extra arguments go to the service
import { spawn } from 'node:child_process';
import { existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('../', import.meta.url));
const python = ['.venv/Scripts/python.exe', '.venv/bin/python']
  .map((p) => fileURLToPath(new URL(p, new URL('../', import.meta.url))))
  .find(existsSync);
if (!python) {
  console.error('No .venv found. Create it first: python -m venv .venv && pip install -e ".[dev]"');
  process.exit(1);
}
const child = spawn(python, ['-m', 'tradenexus', 'serve', ...process.argv.slice(2)], { cwd: root, stdio: 'inherit' });
for (const sig of ['SIGINT', 'SIGTERM']) process.on(sig, () => child.kill(sig));
child.on('exit', (code) => process.exit(code ?? 0));
