import { bindings, defineConfig } from 'cf/config';

function required(name: string): string {
  const value = process.env[name];
  if (!value || value.trim() !== value) throw new Error(`Required configuration missing: ${name}`);
  return value;
}

const origin = required('ROOMS_ORIGIN');
const url = new URL(origin);
if (url.protocol !== 'https:' || url.origin !== origin) throw new Error('Only an exact HTTPS room origin is permitted');
const dbId = required('ROOMS_D1_ID');
if (!/^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i.test(dbId)) throw new Error('Exact existing D1 database ID required');

export default defineConfig({
  worker: {
    name: 'heidiai-rooms',
    entrypoint: './worker.mjs',
    compatibilityDate: '2026-12-29',
    domains: [url.hostname],
    workersDev: false,
    previewUrls: false,
    // Do not record callback URLs or private conversation data in this pilot.
    observability: { enabled: false },
    env: {
      ROOM_DB: bindings.d1({ id: dbId }),
      ORIGIN: bindings.text(origin),
      GITHUB_CLIENT_ID: bindings.text(required('ROOMS_GITHUB_CLIENT_ID')),
      GITHUB_CLIENT_SECRET: bindings.secret(),
      SESSION_KEY: bindings.secret(),
      REPO_ID: bindings.text(required('ROOMS_REPO_ID')),
      OWNER_ID: bindings.text(required('ROOMS_OWNER_ID')),
      OWNER_LOGIN: bindings.text(required('ROOMS_OWNER_LOGIN')),
      REPO_NAME: bindings.text(required('ROOMS_REPO_NAME')),
    },
  },
});
