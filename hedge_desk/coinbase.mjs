// One signed Coinbase request. Reads {name, privateKey, method, path, query, body} on stdin, prints {status, body}.
// Node is used only because Python's standard library cannot sign ES256. The key never appears in arguments or output.
import { createPrivateKey, randomBytes, sign } from 'node:crypto';

const HOST = 'api.coinbase.com', API = '/api/v3/brokerage';
// Everything the desk may ever call. Nothing here can withdraw or transfer.
const ALLOWED = [/^GET \/key_permissions$/, /^GET \/accounts$/, /^GET \/orders\/historical\/(batch|[\w-]{1,64})$/, /^POST \/orders(\/preview)?$/];
const MAX_ORDER = 10.5; // Dollars. Second lock behind the $10 cap in trade.py.

let input = '';
for await (const chunk of process.stdin) input += chunk;
const { name, privateKey, method = 'GET', path, query = '', body: order } = JSON.parse(input);
if (!ALLOWED.some(r => r.test(`${method} ${path}`))) throw new Error('not allowed');
// Only the account and order lists take a query, and only plain parameters.
if (query && (!['/accounts', '/orders/historical/batch'].includes(path) || !/^\?[\w=&:.,-]{1,300}$/.test(query))) throw new Error('query not allowed');
if (method === 'POST') {
  const config = order.order_configuration, limit = config.sor_limit_ioc;
  const keys = (o, ...allowed) => Object.keys(o).every(k => allowed.includes(k));
  if (!keys(order, 'product_id', 'side', 'order_configuration', 'client_order_id') || !keys(limit, 'base_size', 'limit_price')
    || !/^[A-Z0-9]{1,16}-USDC$/.test(order.product_id) || !['BUY', 'SELL'].includes(order.side) || Object.keys(config).join() !== 'sor_limit_ioc'
    || !(limit.base_size * limit.limit_price > 0) || limit.base_size * limit.limit_price > MAX_ORDER) throw new Error('order not allowed');
}

const b64 = v => Buffer.from(JSON.stringify(v)).toString('base64url');
const now = Math.floor(Date.now() / 1000);
const head = b64({ alg: 'ES256', typ: 'JWT', kid: name, nonce: randomBytes(16).toString('hex') });
const claims = b64({ sub: name, iss: 'cdp', nbf: now, exp: now + 120, uri: `${method} ${HOST}${API}${path}` });
let signature;
try {
  signature = sign('sha256', Buffer.from(`${head}.${claims}`), { key: createPrivateKey(privateKey), dsaEncoding: 'ieee-p1363' });
} catch { console.log(JSON.stringify({ status: 0, body: null })); process.exit(0); }
const r = await fetch(`https://${HOST}${API}${path}${query}`, {
  method, body: order && JSON.stringify(order), redirect: 'error', signal: AbortSignal.timeout(15000),
  headers: { Authorization: `Bearer ${head}.${claims}.${signature.toString('base64url')}`, 'Content-Type': 'application/json' },
});
console.log(JSON.stringify({ status: r.status, body: r.ok ? await r.json() : null }));
