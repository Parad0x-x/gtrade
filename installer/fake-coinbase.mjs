// Test only, never shipped. Loaded into the installed Node.js by e2e.py so no request reaches Coinbase's account API.
import { createPublicKey, verify } from 'node:crypto';
import { readFileSync } from 'node:fs';
const answers = {
  '/key_permissions': { can_view: true, can_trade: process.env.FAKE_TRADE === '1', can_transfer: false, portfolio_uuid: '11111111-2222-4333-8444-555555555555' },
  '/accounts': { has_next: false, accounts: [['BTC', '0.001'], ['ETH', '0.02'], ['USD', '50']].map(([currency, value]) => ({ currency, available_balance: { value } })) },
};
const real = globalThis.fetch;
globalThis.fetch = async (url, options = {}) => {
  const u = new URL(url);
  if (u.hostname !== 'api.coinbase.com') return real(url, options);
  const [head, claims, signature] = options.headers.Authorization.slice(7).split('.');
  const good = verify('sha256', Buffer.from(`${head}.${claims}`), { key: createPublicKey(readFileSync(process.env.FAKE_PUBLIC_KEY)), dsaEncoding: 'ieee-p1363' }, Buffer.from(signature, 'base64url'));
  const body = answers[u.pathname.replace('/api/v3/brokerage', '')];
  return new Response(JSON.stringify(body ?? {}), { status: !good ? 401 : body ? 200 : 404 });
};
