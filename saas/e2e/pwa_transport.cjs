/* Test-only loopback transport for deterministic service-worker network failures. */
'use strict';
const http = require('node:http');

async function createPwaTransport(upstream) {
  const target = new URL(upstream);
  if (target.protocol !== 'http:' || target.hostname !== '127.0.0.1' ||
      !target.port || target.pathname !== '/' || target.search || target.hash ||
      target.username || target.password) throw Error('Refusing nonlocal PWA fixture');
  let offline = false;
  const dropped = [], forwarded = [];
  const server = http.createServer((req, res) => {
    // Drop actual TCP connections, not a synthetic HTTP status. This affects
    // service-worker fetches too, unlike tab-scoped CDP offline emulation.
    if (offline) {
      dropped.push({method:req.method, path:req.url});
      req.socket.destroy();
      return;
    }
    if (!req.url.startsWith('/') || req.url.startsWith('//')) {
      res.writeHead(400);res.end();return;
    }
    forwarded.push({method:req.method, path:req.url});
    const headers = {...req.headers, host:target.host, connection:'close'};
    delete headers['proxy-connection'];
    const upstreamReq = http.request({
      hostname:target.hostname, port:target.port, method:req.method,
      path:req.url, headers, agent:false,
    }, upstreamRes => {
      const responseHeaders = {...upstreamRes.headers, connection:'close'};
      if (typeof responseHeaders.location === 'string' &&
          responseHeaders.location.startsWith(target.origin+'/')) {
        responseHeaders.location = responseHeaders.location.slice(target.origin.length);
      }
      res.writeHead(upstreamRes.statusCode, responseHeaders);
      upstreamRes.pipe(res);
    });
    upstreamReq.on('error', () => {
      if (!res.headersSent) {res.writeHead(502);res.end('Fixture upstream unavailable');}
      else res.destroy();
    });
    res.on('close', () => upstreamReq.destroy());
    req.pipe(upstreamReq);
  });
  await new Promise((resolve,reject) => {
    server.once('error',reject);
    server.listen(0,'127.0.0.1',() => {
      server.removeListener('error',reject);resolve();
    });
  });
  return {
    origin:'http://127.0.0.1:'+server.address().port,
    setOffline(value) {
      offline = value;
      if (offline) server.closeAllConnections();
    },
    dropped, forwarded,
    async close() {
      server.closeAllConnections();
      await new Promise(resolve=>server.close(resolve));
    },
  };
}

module.exports = {createPwaTransport};
