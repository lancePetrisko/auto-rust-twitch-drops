// Run with: node --test extension/stream-health.test.js
const test = require("node:test");
const assert = require("node:assert/strict");
const { detectStall, shouldAttemptReload, channelFromPath } = require("./stream-health.js");

test("detectStall: healthy playback is not stalled", () => {
    const { stalled } = detectStall({
        hasVideo: true, paused: false, currentTime: 42, prevCurrentTime: 10,
        msSincePrevCheck: 5000, msSinceLoad: 60000, errorOverlay: false, adOverlayMs: null,
    });
    assert.equal(stalled, false);
});

test("detectStall: player error overlay always counts as stalled", () => {
    const { stalled, reason } = detectStall({
        hasVideo: true, paused: false, currentTime: 5, prevCurrentTime: 5,
        msSincePrevCheck: 1000, msSinceLoad: 1000, errorOverlay: true, adOverlayMs: null,
    });
    assert.equal(stalled, true);
    assert.match(reason, /error/i);
});

test("detectStall: no video element is given a grace period before counting as stalled", () => {
    const early = detectStall({
        hasVideo: false, paused: true, currentTime: 0, prevCurrentTime: null,
        msSincePrevCheck: 0, msSinceLoad: 5000, errorOverlay: false, adOverlayMs: null,
    });
    assert.equal(early.stalled, false);

    const late = detectStall({
        hasVideo: false, paused: true, currentTime: 0, prevCurrentTime: null,
        msSincePrevCheck: 0, msSinceLoad: 30000, errorOverlay: false, adOverlayMs: null,
    });
    assert.equal(late.stalled, true);
    assert.match(late.reason, /no video/i);
});

test("detectStall: a stream that never leaves paused is stalled after the start grace period", () => {
    const early = detectStall({
        hasVideo: true, paused: true, currentTime: 0, prevCurrentTime: null,
        msSincePrevCheck: 0, msSinceLoad: 5000, errorOverlay: false, adOverlayMs: null,
    });
    assert.equal(early.stalled, false);

    const late = detectStall({
        hasVideo: true, paused: true, currentTime: 0, prevCurrentTime: null,
        msSincePrevCheck: 0, msSinceLoad: 20000, errorOverlay: false, adOverlayMs: null,
    });
    assert.equal(late.stalled, true);
    assert.match(late.reason, /never started/i);
});

test("detectStall: playing but currentTime frozen for the stall grace period is buffering", () => {
    const stillWarming = detectStall({
        hasVideo: true, paused: false, currentTime: 10, prevCurrentTime: 10,
        msSincePrevCheck: 5000, msSinceLoad: 60000, errorOverlay: false, adOverlayMs: null,
    });
    assert.equal(stillWarming.stalled, false, "shorter freezes shouldn't trip it yet");

    const stuck = detectStall({
        hasVideo: true, paused: false, currentTime: 10, prevCurrentTime: 10,
        msSincePrevCheck: 20000, msSinceLoad: 60000, errorOverlay: false, adOverlayMs: null,
    });
    assert.equal(stuck.stalled, true);
    assert.match(stuck.reason, /buffering/i);
});

test("detectStall: currentTime moving forward clears a buffering suspicion", () => {
    const { stalled } = detectStall({
        hasVideo: true, paused: false, currentTime: 11, prevCurrentTime: 10,
        msSincePrevCheck: 20000, msSinceLoad: 60000, errorOverlay: false, adOverlayMs: null,
    });
    assert.equal(stalled, false);
});

test("detectStall: an ad overlay up for a short while is not stalled", () => {
    // Ad is actively playing (currentTime advancing), overlay just started.
    const { stalled } = detectStall({
        hasVideo: true, paused: false, currentTime: 5, prevCurrentTime: 2,
        msSincePrevCheck: 5000, msSinceLoad: 60000, errorOverlay: false, adOverlayMs: 10000,
    });
    assert.equal(stalled, false);
});

test("detectStall: an ad overlay stuck past the ad-stuck threshold is stalled", () => {
    const { stalled, reason } = detectStall({
        hasVideo: true, paused: false, currentTime: 5, prevCurrentTime: 2,
        msSincePrevCheck: 5000, msSinceLoad: 200000, errorOverlay: false, adOverlayMs: 101000,
    });
    assert.equal(stalled, true);
    assert.match(reason, /ad break/i);
});

test("detectStall: a stuck ad is caught even though the ad's own video is progressing fine", () => {
    // This is the real-world bug report: the ad itself plays/progresses,
    // the player just never returns to the actual stream.
    const { stalled, reason } = detectStall({
        hasVideo: true, paused: false, currentTime: 90, prevCurrentTime: 85,
        msSincePrevCheck: 5000, msSinceLoad: 300000, errorOverlay: false, adOverlayMs: 150000,
    });
    assert.equal(stalled, true);
    assert.match(reason, /ad break/i);
});

test("shouldAttemptReload: allows a reload when history is empty", () => {
    assert.equal(shouldAttemptReload([], 1_000_000), true);
});

test("shouldAttemptReload: enforces a cooldown right after a reload", () => {
    const now = 1_000_000;
    assert.equal(shouldAttemptReload([now - 5000], now), false);
    assert.equal(shouldAttemptReload([now - 30000], now), true);
});

test("shouldAttemptReload: caps attempts within the rolling window", () => {
    const now = 1_000_000;
    const history = [now - 500000, now - 400000, now - 300000, now - 200000];
    assert.equal(shouldAttemptReload(history, now), false);
});

test("shouldAttemptReload: old reloads outside the window don't count against the cap", () => {
    const now = 1_000_000;
    const history = [now - 20 * 60 * 1000, now - 19 * 60 * 1000, now - 18 * 60 * 1000, now - 17 * 60 * 1000];
    assert.equal(shouldAttemptReload(history, now), true);
});

test("channelFromPath: accepts a bare channel path", () => {
    assert.equal(channelFromPath("/shroud"), "shroud");
    assert.equal(channelFromPath("/Shroud/"), "shroud");
});

test("channelFromPath: rejects non-channel paths", () => {
    assert.equal(channelFromPath("/drops/inventory"), null);
    assert.equal(channelFromPath("/directory/game/Rust"), null);
    assert.equal(channelFromPath("/"), null);
    assert.equal(channelFromPath("/videos/123456"), null);
});
