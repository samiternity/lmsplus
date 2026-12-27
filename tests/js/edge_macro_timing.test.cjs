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

  test(`${name} skip_cms_dashboard skips Dashboard.aspx and debug_hops emits sanitized hop_log`, async () => {
    const visited = [];
    const handle = proxy(source, request => {
      visited.push(request.url);
      if (request.url === `${cms}/Logins/Student/Login.aspx` && (request.method || 'GET') === 'GET') {
        return new Response(viewstateHtml, {
          status: 200,
          headers: {'set-cookie': 'ASP.NET_SessionId=cms-skip-1; path=/'}
        });
      }
      if (request.url === `${cms}/Logins/Student/Login.aspx` && request.method === 'POST') {
        return new Response('', {
          status: 302,
          headers: {location: '/Sys/PrepareSession.aspx', 'set-cookie': 'CMSAuth=ok; path=/'}
        });
      }
      if (request.url === `${cms}/Sys/PrepareSession.aspx`) {
        return new Response('', {
          status: 302,
          headers: {location: '/Sys/Student/Dashboard.aspx', 'set-cookie': 'SessionReady=1; path=/'}
        });
      }
      if (request.url.includes('Dashboard.aspx')) {
        assert.fail('Dashboard.aspx should have been skipped when skip_cms_dashboard=true');
      }
      if (request.url === `${cms}/Sys/Student/ClassAttendance/StudentWiseAttendance.aspx`) {
        return new Response('<html><table>Attendance OK</table></html>', {status: 200});
      }
      assert.fail(`Unexpected upstream URL: ${request.url}`);
    });

    const resp = await macroRequest(handle, {
      action: 'attendance',
      skip_cms_dashboard: true,
      debug_hops: true
    });

    assert.equal(resp.status, 200);
    assert.match(await resp.text(), /Attendance OK/);
    assert.ok(visited.some(u => u.includes('PrepareSession.aspx')));
    assert.ok(!visited.some(u => u.includes('Dashboard.aspx')));
    const timing = JSON.parse(resp.headers.get('X-Edge-Timing'));
    assert.equal(timing.skipped_cms_dashboard, true);
    assert.ok(Array.isArray(timing.hop_log) && timing.hop_log.length >= 3);
    // Ensure no query strings or secrets leaked into hop_log
    assert.ok(!JSON.stringify(timing.hop_log).includes('synthetic-password'));
    assert.ok(!JSON.stringify(timing.hop_log).includes('?'));
  });

  test(`${name} reuses ViewState from retry Login.aspx without an extra GET`, async () => {
    let loginGetCount = 0;
    let loginPostCount = 0;
    const retryViewstateHtml = ['__VIEWSTATE', '__VIEWSTATEGENERATOR', '__EVENTVALIDATION']
      .map(field => `<input name="${field}" value="retry-token">`).join('');

    const handle = proxy(source, request => {
      if (request.url === `${cms}/Logins/Student/Login.aspx` && (request.method || 'GET') === 'GET') {
        loginGetCount++;
        return new Response(loginGetCount === 1 ? viewstateHtml : retryViewstateHtml, {
          status: 200,
          headers: {'set-cookie': loginGetCount === 1 ? 'ASP.NET_SessionId=cms-first; path=/' : 'ASP.NET_SessionId=cms-retry; path=/'}
        });
      }
      if (request.url === `${cms}/Logins/Student/Login.aspx` && request.method === 'POST') {
        loginPostCount++;
        if (loginPostCount === 1) {
          return new Response('', {
            status: 302,
            headers: {location: '/Sys/Logoff.aspx'}
          });
        }
        assert.match(String(request.body || ''), /retry-token/);
        return new Response('', {
          status: 302,
          headers: {location: '/Sys/Student/Dashboard.aspx', 'set-cookie': 'CMSAuth=ok2; path=/'}
        });
      }
      if (request.url === `${cms}/Sys/Logoff.aspx`) {
        return new Response('', {
          status: 302,
          headers: {
            location: '/Logins/Student/Login.aspx',
            'set-cookie': 'StaleAuth=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/'
          }
        });
      }
      if (request.url === `${cms}/Sys/Student/ClassAttendance/StudentWiseAttendance.aspx`) {
        const cookieHeader = new Headers(request.headers).get('cookie') || '';
        assert.ok(!cookieHeader.includes('StaleAuth='));
        return new Response('<html>Attendance After Retry</html>', {status: 200});
      }
      assert.fail(`Unexpected upstream URL: ${request.url}`);
    });

    const resp = await macroRequest(handle, {
      action: 'attendance',
      skip_cms_dashboard: true
    });

    assert.equal(resp.status, 200);
    assert.match(await resp.text(), /Attendance After Retry/);
    // Only 1 initial GET + 1 GET from following Logoff.aspx -> Login.aspx; NO redundant fresh GET before POST #2!
    assert.equal(loginGetCount, 2);
    assert.equal(loginPostCount, 2);
    const timing = JSON.parse(resp.headers.get('X-Edge-Timing'));
    assert.equal(timing.retry_viewstate_reused, true);
  });

  test(`${name} lms_all_assignments reuses warm PHPSESSID and fetches courses with concurrency`, async () => {
    const visited = [];
    const optionsHtml = `
      <select id="semesterId"><option value="MjAyNjE%3D" selected>Spring 2026</option></select>
      <select id="courseId">
        <option value="">Select Course</option>
        <option value="QzE%3D">Networks</option>
        <option value="QzI%3D">Algorithms</option>
      </select>`;
    const handle = proxy(source, request => {
      visited.push(request.url);
      if (request.url.startsWith(cms)) {
        assert.fail('Warm LMS batch should not touch CMS when PHPSESSID is valid');
      }
      const headers = new Headers(request.headers);
      assert.match(headers.get('cookie') || '', /PHPSESSID=warm-php-1/);
      if (request.url === `${lms}/Student/Assignments.php`) {
        return new Response(optionsHtml, {status: 200});
      }
      if (request.url.includes('oc=QzE%3D')) {
        return new Response('<html><table><tr><th>Title</th><th>Deadline</th></tr></table><!-- C1 --></html>', {status: 200});
      }
      if (request.url.includes('oc=QzI%3D')) {
        return new Response('<html><table><tr><th>Title</th><th>Deadline</th></tr></table><!-- C2 --></html>', {status: 200});
      }
      assert.fail(`Unexpected URL: ${request.url}`);
    });

    const resp = await macroRequest(handle, {
      action: 'lms_all_assignments',
      lms_cookies: {PHPSESSID: 'warm-php-1'},
      concurrency: 2
    });
    assert.equal(resp.status, 200);
    const data = await resp.json();
    assert.equal(data.success, true);
    assert.equal(data.used_warm_lms, true);
    assert.equal(data.semester_code, 'MjAyNjE=');
    assert.equal(data.courses_html['QzE='].ok, true);
    assert.equal(data.courses_html['QzI='].ok, true);
    assert.match(data.courses_html['QzE='].html, /C1/);
    assert.match(data.courses_html['QzI='].html, /C2/);
    const timing = JSON.parse(resp.headers.get('X-Edge-Timing'));
    assert.equal(timing.used_warm_lms, true);
    assert.equal(timing.course_count, 2);
  });

  test(`${name} lms_all_assignments falls back to CMS login on expired warm cookie and retries 429 sequentially`, async () => {
    let c2Attempts = 0;
    const optionsHtml = `
      <select id="semesterId"><option value="MjAyNjE%3D" selected>Spring 2026</option></select>
      <select id="courseId">
        <option value="QzE%3D">Networks</option>
        <option value="QzI%3D">Algorithms</option>
      </select>`;
    const handle = proxy(source, request => {
      const headers = new Headers(request.headers);
      const cookie = headers.get('cookie') || '';
      if (request.url === `${lms}/Student/Assignments.php` && cookie.includes('expired-php')) {
        return new Response('', {status: 302, headers: {location: '/Login.php'}});
      }
      if (request.url === `${lms}/Login.php`) {
        return new Response('<html>Please Log In</html>', {status: 200});
      }
      if (request.url === `${cms}/Logins/Student/Login.aspx` && (request.method || 'GET') === 'GET') {
        return new Response(viewstateHtml, {
          status: 200,
          headers: {'set-cookie': 'ASP.NET_SessionId=cms-cold; path=/'}
        });
      }
      if (request.url === `${cms}/Logins/Student/Login.aspx` && request.method === 'POST') {
        return new Response('', {status: 302, headers: {location: '/Sys/Student/Dashboard.aspx'}});
      }
      if (request.url === `${cms}/Sys/Common/GoToLMS.aspx`) {
        return new Response('', {status: 302, headers: {location: `${lms}/Student/auth.php?t=1`}});
      }
      if (request.url === `${lms}/Student/auth.php?t=1`) {
        return new Response('', {
          status: 302,
          headers: {location: '/Student/Dashboard.php', 'set-cookie': 'PHPSESSID=fresh-php-2; path=/'}
        });
      }
      if (request.url === `${lms}/Student/Assignments.php` && cookie.includes('fresh-php-2')) {
        return new Response(optionsHtml, {status: 200});
      }
      if (request.url.includes('oc=QzE%3D')) {
        return new Response('<html><table><tr><th>Title</th><th>Deadline</th></tr></table><!-- C1-fresh --></html>', {status: 200});
      }
      if (request.url.includes('oc=QzI%3D')) {
        c2Attempts++;
        if (c2Attempts === 1) {
          return new Response('Too Many Requests', {status: 429});
        }
        return new Response('<html><table><tr><th>Title</th><th>Deadline</th></tr></table><!-- C2-retried --></html>', {status: 200});
      }
      assert.fail(`Unexpected URL: ${request.url}`);
    });

    const resp = await macroRequest(handle, {
      action: 'lms_all_assignments',
      lms_cookies: {PHPSESSID: 'expired-php'},
      skip_cms_dashboard: true,
      concurrency: 2
    });
    assert.equal(resp.status, 200);
    const data = await resp.json();
    assert.equal(data.success, true);
    assert.equal(data.used_warm_lms, false);
    assert.match(data.cookies, /PHPSESSID=fresh-php-2/);
    assert.equal(c2Attempts, 2);
    assert.equal(data.courses_html['QzI='].ok, true);
    assert.match(data.courses_html['QzI='].html, /C2-retried/);
    const timing = JSON.parse(resp.headers.get('X-Edge-Timing'));
    assert.equal(timing.downgraded_concurrency, true);
    assert.equal(timing.course_retries, 1);
  });

  test(`${name} lms_all_assignments propagates 409 survey block on cold gateway`, async () => {
    const handle = proxy(source, request => {
      if (request.url === `${cms}/Logins/Student/Login.aspx` && (request.method || 'GET') === 'GET') {
        return new Response(viewstateHtml, {
          status: 200,
          headers: {'set-cookie': 'ASP.NET_SessionId=cms-surv-batch; path=/'}
        });
      }
      if (request.url === `${cms}/Logins/Student/Login.aspx` && request.method === 'POST') {
        return new Response('', {status: 302, headers: {location: '/Sys/Student/Dashboard.aspx'}});
      }
      if (request.url === `${cms}/Sys/Common/GoToLMS.aspx`) {
        return new Response('<html>Surveys (Pending) - Complete/evaluate the surveys first</html>', {status: 200});
      }
      assert.fail(`Unexpected URL: ${request.url}`);
    });

    const resp = await macroRequest(handle, {
      action: 'lms_all_assignments',
      skip_cms_dashboard: true,
      concurrency: 2
    });
    assert.equal(resp.status, 409);
    assert.equal(resp.headers.get('X-CMS-Survey-Blocked'), 'true');
    const data = await resp.json();
    assert.equal(data.survey_blocked, true);
  });

  test(`${name} lms_all_assignments staggers workers, isolates cookies, handles fetch errors, and keeps sequential after 429`, async () => {
    const optionsHtml = `
      <select data-id="courseId"><option value="BAD">Wrong</option></select>
      <select id="semesterId"><option data-value="WRONG" value="MjAyNjE%3D" selected>Spring 2026</option></select>
      <select id="courseIdFilter"><option value="BAD2">Wrong2</option></select>
      <select id="courseId">
        <option value="QzE%3D">Course 1</option>
        <option value="QzI%3D">Course 2</option>
        <option value="QzM%3D">Course 3</option>
        <option value="QzQ%3D">Course 4</option>
      </select>`;

    const courseStartTimes = [];
    let activeCourses = 0;
    let peakAfter429 = 0;
    let saw429 = false;
    let c2Calls = 0;
    const seenCookies = [];

    const handle = proxy(source, async request => {
      const cookieHeader = new Headers(request.headers).get('cookie') || '';
      if (request.url === `${lms}/Student/Assignments.php`) {
        return new Response(optionsHtml, {status: 200});
      }
      seenCookies.push(cookieHeader);
      courseStartTimes.push(Date.now());
      activeCourses++;
      if (saw429) peakAfter429 = Math.max(peakAfter429, activeCourses);
      try {
        await new Promise(resolve => setTimeout(resolve, request.url.includes('oc=QzE%3D') ? 110 : 20));
        if (request.url.includes('oc=QzE%3D')) {
          return new Response('<html><table><tr><th>Title</th></tr></table><!-- C1 OK --></html>', {status: 200});
        }
        if (request.url.includes('oc=QzI%3D')) {
          c2Calls++;
          if (c2Calls === 1) {
            saw429 = true;
            // Even if a transient error emits a poisoned cookie, it must not leak to sibling courses or response cookies
            return new Response('Too Many Requests', {
              status: 429,
              headers: {'set-cookie': 'PHPSESSID=poisoned-cookie; path=/'}
            });
          }
          return new Response('<html><table><tr><th>Title</th></tr></table><!-- C2 OK --></html>', {status: 200});
        }
        if (request.url.includes('oc=QzM%3D')) {
          // Network failure on 1 course must NOT abort the whole batch
          throw new TypeError('network reset');
        }
        if (request.url.includes('oc=QzQ%3D')) {
          return new Response('<html><table><tr><th>Title</th></tr></table><!-- C4 OK --></html>', {status: 200});
        }
        assert.fail(`Unexpected URL: ${request.url}`);
      } finally {
        activeCourses--;
      }
    });

    const resp = await macroRequest(handle, {
      action: 'lms_all_assignments',
      lms_cookies: {PHPSESSID: 'warm-clean-1'},
      concurrency: 2,
      stagger_ms: 75,
      retry_backoff_ms: 10
    });
    assert.equal(resp.status, 200);
    const data = await resp.json();
    assert.equal(data.success, true);
    assert.equal(data.semester_code, 'MjAyNjE=');
    assert.equal(data.courses_html['QzE='].ok, true);
    assert.equal(data.courses_html['QzI='].ok, true);
    assert.equal(data.courses_html['QzM='].ok, false);
    assert.equal(data.courses_html['QzM='].status, 502);
    assert.equal(data.courses_html['QzQ='].ok, true);
    assert.ok(!String(data.cookies || '').includes('poisoned-cookie'));
    assert.ok(seenCookies.every(c => c.includes('warm-clean-1') && !c.includes('poisoned-cookie')));
    assert.ok(courseStartTimes.length >= 2 && (courseStartTimes[1] - courseStartTimes[0]) >= 50);
    assert.ok(peakAfter429 <= 1, `Expected max in-flight <= 1 after 429, got ${peakAfter429}`);
    const timing = JSON.parse(resp.headers.get('X-Edge-Timing'));
    assert.equal(timing.downgraded_concurrency, true);
    assert.ok(timing.target_ms <= timing.total_ms + 5, `target_ms (${timing.target_ms}) must not exceed total_ms (${timing.total_ms})`);
  });

  test(`${name} full_sync with include_lms_gateway captures PHPSESSID on the same CMS session`, async () => {
    const visited = [];
    const handle = proxy(source, request => {
      visited.push(request.url);
      if (request.url === `${cms}/Logins/Student/Login.aspx` && (request.method || 'GET') === 'GET') {
        return new Response(viewstateHtml, {
          status: 200,
          headers: {'set-cookie': 'ASP.NET_SessionId=cms-onboard; path=/'}
        });
      }
      if (request.url === `${cms}/Logins/Student/Login.aspx` && request.method === 'POST') {
        return new Response('', {status: 302, headers: {location: '/Sys/Student/Dashboard.aspx'}});
      }
      if (request.url.startsWith(`${cms}/Sys/Student/`)) {
        return new Response(`<html>Page ${request.url}</html>`, {status: 200});
      }
      if (request.url === `${cms}/Sys/Common/GoToLMS.aspx`) {
        return new Response('', {status: 302, headers: {location: `${lms}/Student/auth.php?t=onboard`}});
      }
      if (request.url === `${lms}/Student/auth.php?t=onboard`) {
        return new Response('', {
          status: 302,
          headers: {location: '/Student/Dashboard.php', 'set-cookie': 'PHPSESSID=onboard-lms-7; path=/'}
        });
      }
      assert.fail(`Unexpected URL: ${request.url}`);
    });

    const resp = await macroRequest(handle, {
      action: 'full_sync',
      skip_cms_dashboard: true,
      include_lms_gateway: true,
      jitter_ms: 0
    });
    assert.equal(resp.status, 200);
    const data = await resp.json();
    assert.equal(data.success, true);
    assert.equal(data.lms_session_established, true);
    assert.equal(data.survey_blocked, false);
    assert.match(data.cookies, /PHPSESSID=onboard-lms-7/);
    assert.ok(!visited.some(u => u.includes('Dashboard.aspx')));
    assert.ok(!visited.some(u => u.includes('Dashboard.php')));
  });
}
