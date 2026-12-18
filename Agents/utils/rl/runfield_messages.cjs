// Run inside the sandbox using the Node runtime from the Claude Code Toolkit.
const fs = require('node:fs');
const http = require('node:http');
const { setTimeout: sleep } = require('node:timers/promises');
const [base, prefix, timeoutMs, textOnly] = process.argv.slice(2);
const endpoint = new URL(base);
const methods = new Set(['/v1/messages', '/v1/messages/count_tokens']);
let sequence = 0;

function replaceMedia(blocks) {
  if (!Array.isArray(blocks)) return;
  for (const [i, block] of blocks.entries()) {
    if (block?.type === 'tool_result') replaceMedia(block.content);
    if (block?.type === 'image' || block?.type === 'document') {
      blocks[i] = { type: 'text', text: 'This text-only session cannot display the tool\'s ' +
        block.type + '. Use Bash or Python to inspect the original file and return text.' };
    }
  }
}

http.createServer(async (req, res) => {
  const path = req.url.split('?')[0];
  if (req.method !== 'POST' || !methods.has(path)) {
    res.writeHead(404).end();
    return;
  }
  let timer;
  try {
    let raw = '';
    req.setEncoding('utf8');
    for await (const chunk of req) {
      raw += chunk;
      if (raw.length > 32 * 1024 * 1024) throw new Error('oversize input');
    }
    const body = JSON.parse(raw);
    if (textOnly === '1') {
      for (const message of body.messages ?? []) {
        if (message.role === 'user') replaceMedia(message.content);
      }
    }
    const msg = JSON.stringify({ path, body });
    if (Buffer.byteLength(msg) > 1 << 20) throw new Error('oversize request');
    const stem = prefix + '-' + sequence;
    fs.writeFileSync(stem + '.temp', msg, { flag: 'wx', mode: 0o600 });
    fs.renameSync(stem + '.temp', stem + '.request');
    sequence++;
    const deadline = Date.now() + Number(timeoutMs);
    // Never mask a non-streaming response or an upstream HTTP error with a 200.
    if (body.stream) {
      timer = setInterval(() => {
        if (res.destroyed || !fs.existsSync(stem + '.stream')) return;
        if (!res.headersSent) res.writeHead(200, { 'Content-Type': 'text/event-stream' });
        res.write(': keepalive\n\n');
      }, 20000);
    }
    while (!fs.existsSync(stem + '.reply')) {
      if (Date.now() > deadline) throw new Error('timeout');
      if (res.destroyed) return;
      await sleep(50);
    }
    const reply = JSON.parse(fs.readFileSync(stem + '.reply', 'utf8'));
    if (!res.headersSent) res.writeHead(reply.status, { 'Content-Type': reply.type });
    else if (reply.status !== 200) throw new Error('stream failed');
    res.end(reply.body);
  } catch {
    const error = JSON.stringify({ type: 'error', error: { type: 'api_error', message: 'Messages relay failed' } });
    if (res.headersSent) res.end('event: error\ndata: ' + error + '\n\n');
    else res.writeHead(502, { 'Content-Type': 'application/json' }).end(error);
  } finally {
    clearInterval(timer);
  }
}).listen(Number(endpoint.port), '127.0.0.1', () => fs.writeFileSync(prefix + '.ready', '1'));
