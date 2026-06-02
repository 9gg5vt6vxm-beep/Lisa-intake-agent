import { readFileSync } from 'fs';
import { fileURLToPath } from 'url';
import { dirname, join } from 'path';

// Laad .env handmatig (geen extra packages nodig)
const __dir = dirname(fileURLToPath(import.meta.url));
const env = readFileSync(join(__dir, '.env'), 'utf8');
env.split('\n').forEach(line => {
  const [key, ...val] = line.split('=');
  if (key && !key.startsWith('#') && val.length) {
    process.env[key.trim()] = val.join('=').trim();
  }
});

const API_KEY = process.env.ANTHROPIC_API_KEY;
if (!API_KEY || API_KEY.includes('xxx')) {
  console.error('Geen geldige ANTHROPIC_API_KEY gevonden in .env');
  process.exit(1);
}

console.log('Verbinding testen met Anthropic API...\n');

const response = await fetch('https://api.anthropic.com/v1/messages', {
  method: 'POST',
  headers: {
    'x-api-key': API_KEY,
    'anthropic-version': '2023-06-01',
    'content-type': 'application/json'
  },
  body: JSON.stringify({
    model: 'claude-sonnet-4-6',
    max_tokens: 100,
    messages: [{ role: 'user', content: 'Zeg alleen: "Verbinding met Univé Lisa-agent geslaagd!"' }]
  })
});

if (!response.ok) {
  const err = await response.json();
  console.error('API-fout:', err.error?.message || response.statusText);
  process.exit(1);
}

const data = await response.json();
console.log('Status:  OK');
console.log('Model:  ', data.model);
console.log('Respons:', data.content[0].text);
