const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const vm = require('node:vm');

const source = readFileSync('app/static/js/sync-status.js', 'utf8');
const settle = () => new Promise(setImmediate);

function setup(fetch) {
    let timer;
    const window = {};
    const statuses = [];
    const errors = [];
    vm.runInNewContext(source, {
        window, AbortController, fetch,
        setTimeout: (run, delay) => { timer = {run, delay}; return timer; },
        clearTimeout: handle => { if (timer === handle) timer = undefined; },
    });
    const poller = window.createSyncStatusPoller(status => statuses.push(status), error => errors.push(error));
    return {poller, statuses, errors, get timer() { return timer; }};
}

test('a rate-limited response backs off and preserves the last valid sync status', async () => {
    const responses = [
        Response.json({is_syncing: true}),
        Response.json({error: 'Too many requests'}, {status: 429, headers: {'Retry-After': '12'}}),
        Response.json({is_syncing: false, failed_steps: []}),
    ];
    const run = setup(async () => responses.shift());
    run.poller.start();
    await settle();
    assert.equal(run.timer.delay, 3000);
    run.timer.run();
    await settle();
    assert.equal(run.timer.delay, 12000);
    assert.deepEqual(run.errors, [429]);
    assert.deepEqual(run.statuses, [{is_syncing: true}]);
    run.timer.run();
    await settle();
    assert.deepEqual(run.statuses.at(-1), {is_syncing: false, failed_steps: []});
    run.poller.stop();
    assert.equal(run.timer, undefined);
});

test('a 429 without Retry-After waits thirty seconds', async () => {
    const run = setup(async () => Response.json({error: 'Too many requests'}, {status: 429}));
    run.poller.start();
    await settle();
    assert.equal(run.timer.delay, 30000);
    assert.deepEqual(run.statuses, []);
});

test('polls are sequential and stopped requests cannot report completion', async () => {
    let complete;
    const run = setup(() => new Promise(resolve => { complete = resolve; }));
    run.poller.start();
    await settle();
    assert.equal(run.timer, undefined);
    run.poller.stop();
    complete(Response.json({is_syncing: false}));
    await settle();
    assert.equal(run.timer, undefined);
    assert.deepEqual(run.statuses, []);
});
