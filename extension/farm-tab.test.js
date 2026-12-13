const test = require("node:test");
const assert = require("node:assert");
const { applyFarmVolume, FARM_VOLUME } = require("./farm-tab.js");

test("unmutes the player at 1% volume", async () => {
    const video = { muted: true, volume: 1, paused: false, play: async () => {} };
    assert.strictEqual(await applyFarmVolume(video), true);
    assert.strictEqual(video.muted, false);
    assert.strictEqual(video.volume, FARM_VOLUME);
});

test("stays muted and playing when autoplay blocks unmuting", async () => {
    let plays = 0;
    const video = {
        muted: true,
        volume: 1,
        paused: false,
        play: async () => {
            plays += 1;
            if (!video.muted) throw new Error("NotAllowedError");
        },
    };
    assert.strictEqual(await applyFarmVolume(video), false);
    assert.strictEqual(video.muted, true);
    assert.strictEqual(plays, 2);
});
