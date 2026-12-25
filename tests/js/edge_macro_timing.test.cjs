const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {stripTypeScriptTypes} = require('node:module');
const vm = require('node:vm');
const {webcrypto} = require('node:crypto');

const cms = 'https://cms.bahria.edu.pk';
const lms = 'https://lms.bahria.edu.pk';
const key = Buffer.alloc(32, 0x42);
const serviceKey = Buffer.alloc(32, 0x61).toString('hex');
const serviceHeader = 'X-LMS-Proxy-Key';

const workerSource = readFileSync('cf_worker_merged.js', 'utf8')
  .replace('export default {', 'globalThis.worker = {');
const supabaseSource = stripTypeScriptTypes(
  readFileSync('supabase/functions/proxy/index.ts', 'utf8')
    .replace(/^import \{ serve \}[^\n]*\n/, '')
);

function proxy(source, fetchImpl, env = {LMS_PROXY_SERVICE_KEY: serviceKey, DOWNLOAD_ENCRYPTION_KEY: key.toString('hex')}) {
  let handle;
  const context = vm.createContext({
    Request, Response, Headers, URL, URLSearchParams, TextEncoder, TextDecoder,
    Blob, DecompressionStream, crypto: webcrypto, atob, setTimeout, clearTimeout,
    serve: fn => { handle = fn; },
    Deno: {env: {get: k => env[k]}},
    fetch: (input, init) => {
      assert.equal(init.redirect, 'manual');
      const request = typeof input === 'string' ? {url: input, ...init} : input;
      return fetchImpl(request);
    }
  });
  vm.runInContext(source, context);
  return handle || (request => context.worker.fetch(request, env));
}

function macroRequest(handle, payload) {
  return handle(new Request('https://proxy.example.test/?macro=true', {
    method: 'POST',
    headers: {[serviceHeader]: serviceKey},
    body: JSON.stringify({username: 'synthetic-user', password: 'synthetic-password', ...payload})
  }));
}

const viewstateHtml = ['__VIEWSTATE', '__VIEWSTATEGENERATOR', '__EVENTVALIDATION']
  .map(field => `<input name="${field}" value="fixture">`).join('');

for (const [name, source] of [['Worker', workerSource], ['Supabase', supabaseSource]]) {
  test(`${name} lms_fetch skips Dashboard.php and fetches target_url in one call with timing headers`, async () => {
    const visited = [];
    const handle = proxy(source, request => {
      visited.push(request.url);
      const headers = new Headers(request.headers);

      if (request.url === `${cms}/Logins/Student/Login.aspx` && (request.method || 'GET') === 'GET') {
        return new Response(viewstateHtml, {
          status: 200,
          headers: {'set-cookie': 'ASP.NET_SessionId=cms-sess-1; path=/'}
        });
      }
      if (request.url === `${cms}/Logins/Student/Login.aspx` && request.method === 'POST') {
        return new Response('', {
          status: 302,
          headers: {
            location: '/Sys/Student/Dashboard.aspx',
            'set-cookie': 'CMSAuth=ok; path=/'
          }
        });
      }
      if (request.url === `${cms}/Sys/Student/Dashboard.aspx`) {
        return new Response('<html>CMS Dashboard</html>', {status: 200});
      }
      if (request.url === `${cms}/Sys/Common/GoToLMS.aspx`) {
        return new Response('', {
          status: 302,
          headers: {location: `${lms}/Student/auth.php?token=abc`}
        });
      }
      if (request.url === `${lms}/Student/auth.php?token=abc`) {
        return new Response('', {
          status: 302,
          headers: {
            location: '/Student/Dashboard.php',
            'set-cookie': 'PHPSESSID=lms-sess-999; path=/'
          }
        });
      }
      if (request.url.includes('Dashboard.php')) {
        assert.fail('Dashboard.php should have been skipped once PHPSESSID was captured');
      }
      if (request.url === `${lms}/Student/Assignments.php?oc=CS101`) {
        assert.match(headers.get('cookie') || '', /PHPSESSID=lms-sess-999/);
        return new Response('<html><table>Assignments</table></html>', {status: 200});
      }
      assert.fail(`Unexpected upstream URL: ${request.url}`);
    });

    const resp = await macroRequest(handle, {
      action: 'lms_fetch',
      target_url: `${lms}/Student/Assignments.php?oc=CS101`
    });

    assert.equal(resp.status, 200);
    assert.match(await resp.text(), /Assignments/);
    assert.equal(resp.headers.get('X-Final-Url'), `${lms}/Student/Assignments.php?oc=CS101`);
    assert.match(resp.headers.get('X-Proxy-Set-Cookie') || '', /PHPSESSID=lms-sess-999/);

    const timingRaw = resp.headers.get('X-Edge-Timing');
    assert.ok(timingRaw, 'X-Edge-Timing header should be present');
    const timing = JSON.parse(timingRaw);
    assert.equal(typeof timing.total_ms, 'number');
    assert.equal(typeof timing.target_ms, 'number');
    assert.ok(resp.headers.get('Server-Timing'), 'Server-Timing header should be present');
    assert.ok(!visited.some(u => u.includes('Dashboard.php')));
  });

  test(`${name} lms_fetch rejects missing, non-LMS, or off-list target_url before touching CMS`, async () => {
    const visited = [];
    const handle = proxy(source, request => {
      visited.push(request.url);
      return new Response('should not reach upstream');
    });

    const missingResp = await macroRequest(handle, {action: 'lms_fetch'});
    assert.equal(missingResp.status, 400);

    for (const badUrl of [
      'https://outside.example.test/steal',
      `${cms}/Sys/Student/Dashboard.aspx`,
      'http://lms.bahria.edu.pk/Student/Assignments.php',
      'https://lms.bahria.edu.pk.evil.test/Student/Assignments.php'
    ]) {
      const resp = await macroRequest(handle, {action: 'lms_fetch', target_url: badUrl});
      assert.equal(resp.status, 403, `Expected 403 for ${badUrl}`);
    }
    assert.deepEqual(visited, []);
  });

  test(`${name} lms_gateway with skip_dashboard_body skips Dashboard.php and preserves 409 survey detection`, async () => {
    const visited = [];
    const handle = proxy(source, request => {
      visited.push(request.url);
      if (request.url === `${cms}/Logins/Student/Login.aspx` && (request.method || 'GET') === 'GET') {
        return new Response(viewstateHtml, {
          status: 200,
          headers: {'set-cookie': 'ASP.NET_SessionId=cms-2; path=/'}
        });
      }
      if (request.url === `${cms}/Logins/Student/Login.aspx` && request.method === 'POST') {
        return new Response('', {status: 302, headers: {location: '/Sys/Student/Dashboard.aspx'}});
      }
      if (request.url === `${cms}/Sys/Student/Dashboard.aspx`) {
        return new Response('<html>CMS Dashboard</html>', {status: 200});
      }
      if (request.url === `${cms}/Sys/Common/GoToLMS.aspx`) {
        return new Response('', {
          status: 302,
          headers: {location: `${cms}/Sys/Student/QualityAssurance/CourseEvaluation.aspx`}
        });
      }
      return new Response('unexpected', {status: 200});
    });

    const surveyResp = await macroRequest(handle, {
      action: 'lms_gateway',
      skip_dashboard_body: true
    });
    assert.equal(surveyResp.status, 409);
    assert.equal(surveyResp.headers.get('X-CMS-Survey-Blocked'), 'true');
    assert.ok(surveyResp.headers.get('X-Edge-Timing'));
    assert.ok(!visited.some(u => u.includes('Dashboard.php')));
  });

  test(`${name} transparent proxy emits X-Edge-Timing without leaking cookies`, async () => {
    const handle = proxy(source, () => new Response('hello', {status: 200}));
    const url = new URL('https://proxy.example.test/');
    url.searchParams.set('url', `${lms}/Student/Assignments.php`);
    const resp = await handle(new Request(url, {
      headers: {Cookie: 'PHPSESSID=secret-val', [serviceHeader]: serviceKey}
    }));

    assert.equal(resp.status, 200);
    const timingHeader = resp.headers.get('X-Edge-Timing');
    assert.ok(timingHeader);
    assert.ok(!timingHeader.includes('secret-val'));
    const parsed = JSON.parse(timingHeader);
    assert.equal(typeof parsed.target_ms, 'number');
    assert.equal(parsed.hops, 1);
  });
}
