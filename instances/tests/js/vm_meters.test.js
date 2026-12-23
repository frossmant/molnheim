const assert = require('node:assert/strict');
const {trend, totalRate, ramUse} = require(process.argv[2]);
assert.equal(totalRate([{data: [1, 2]}, {data: [3, 4]}]), 10);
assert.equal(totalRate([{data: [0, 0]}]), 0);
assert.equal(totalRate([{data: [null, 1]}]), null);
assert.equal(totalRate([]), null);
const points = [];
assert.equal(trend(points, 0, 10).peak, 10);
assert.match(trend(points, 5000, 5).path, /L239.0 26.0/);
trend(points, 10000, null);
assert.equal(trend(points, 15000, 0).path.split('M').length, 3);
assert.deepEqual(trend(points, 76000, 0), {peak: 0, path: 'M239.0 50.0l0 0'});
assert.equal(trend([], 0, 50, 100).path, 'M239.0 26.0l0 0');
assert.equal(trend([], 0, null).path, '');
// the guest's own figure when it reports one, else what the host holds
assert.deepEqual(ramUse({used: 2048000, total: 2097152, guest_used: 524288, guest_total: 1048576}),
    {source: 'guest', used: 512, total: 1024, rss: 2000});
assert.deepEqual(ramUse({used: 1048576, total: 2097152}), {source: 'host', used: 1024, total: 2048, rss: 1024});
assert.deepEqual(ramUse({used: 0, total: 0}), {source: null, used: null, total: null, rss: null});
assert.equal(trend([], 0, 1024, 2048).path, 'M239.0 26.0l0 0');
