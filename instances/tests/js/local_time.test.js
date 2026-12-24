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

const {saidTime} = require(process.argv[2]), names = {yesterday: "igår", tomorrow: "i morgon"};
const said = (time, now) => saidTime(new Date(time), new Date(now), names).join(" ");
assert.equal(said("2026-12-24T13:53:00Z", "2026-12-24T15:00:00Z"), "14:53");
assert.equal(said("2026-12-23T22:05:00Z", "2026-12-23T23:30:00Z"), "igår 23:05");  // past midnight here, not in UTC
assert.equal(said("2026-12-25T01:00:00Z", "2026-12-24T15:00:00Z"), "i morgon 02:00");
assert.equal(said("2026-12-22T13:53:00Z", "2026-12-24T15:00:00Z"), "2026-12-22 14:53");
assert.equal(said("2027-12-24T13:53:00Z", "2026-12-24T15:00:00Z"), "2027-12-24 14:53");
assert.equal(said("2026-10-24T22:30:00Z", "2026-10-25T22:30:00Z"), "00:30");  // the 25 hours of the day the clocks go back
assert.equal(said("2026-12-31T20:00:00Z", "2027-01-01T11:00:00Z"), "igår 21:00");
