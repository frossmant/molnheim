process.env.TZ = "Europe/Stockholm";
const assert = require("assert");
const {localTime, utcOf} = require(process.argv[2]);
const at = new Date("2026-12-23T15:07:05Z");
assert.equal(localTime(at, "m"), "2026-12-23 16:07");
assert.equal(localTime(at, "s"), "2026-12-23 16:07:05");
assert.equal(localTime(at, "t"), "16:07:05");
assert.equal(utcOf("2026-12-24T00:30"), "2026-12-23T23:30");
assert.equal(utcOf("2026-07-01T00:30"), "2026-06-30T22:30");  // summer time
assert.equal(utcOf(""), "");

const day = {}, clock = {};
require(process.argv[2]).restartFields(day, clock, new Date("2026-12-23T16:13:29Z"));
assert.equal(day.value, "2026-12-23");
assert.equal(clock.value, "17:13");
assert.equal(utcOf(day.value + "T" + clock.value), "2026-12-23T16:13");
