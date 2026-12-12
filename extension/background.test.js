// Run with: node --test extension/background.test.js
const test = require("node:test");
const assert = require("node:assert/strict");
const { channelFromUrl, pickDuplicateTabsToClose } = require("./background.js");

test("channelFromUrl: matches a bare channel page", () => {
    assert.equal(channelFromUrl("https://www.twitch.tv/shroud"), "shroud");
    assert.equal(channelFromUrl("https://www.twitch.tv/Shroud/"), "shroud");
});

test("channelFromUrl: rejects known non-channel routes", () => {
    assert.equal(channelFromUrl("https://www.twitch.tv/drops/inventory"), null);
    assert.equal(channelFromUrl("https://www.twitch.tv/directory"), null);
    assert.equal(channelFromUrl("https://www.twitch.tv/settings"), null);
});

test("channelFromUrl: rejects malformed urls instead of throwing", () => {
    assert.equal(channelFromUrl("not a url"), null);
});

test("pickDuplicateTabsToClose: single tab per channel closes nothing", () => {
    const tabs = [
        { id: 1, url: "https://www.twitch.tv/alice", active: false, lastAccessed: 100 },
        { id: 2, url: "https://www.twitch.tv/bob", active: false, lastAccessed: 200 },
    ];
    assert.deepEqual(pickDuplicateTabsToClose(tabs), []);
});

test("pickDuplicateTabsToClose: two tabs for the same channel keep one, close the other", () => {
    const tabs = [
        { id: 1, url: "https://www.twitch.tv/alice", active: false, lastAccessed: 100 },
        { id: 2, url: "https://www.twitch.tv/alice", active: false, lastAccessed: 200 },
    ];
    const toClose = pickDuplicateTabsToClose(tabs);
    assert.equal(toClose.length, 1);
    assert.equal(toClose[0].id, 1); // older lastAccessed loses
});

test("pickDuplicateTabsToClose: the active tab is always kept even if accessed longer ago", () => {
    const tabs = [
        { id: 1, url: "https://www.twitch.tv/alice", active: true, lastAccessed: 100 },
        { id: 2, url: "https://www.twitch.tv/alice", active: false, lastAccessed: 999999 },
    ];
    const toClose = pickDuplicateTabsToClose(tabs);
    assert.deepEqual(toClose.map((t) => t.id), [2]);
});

test("pickDuplicateTabsToClose: three duplicate tabs close down to one", () => {
    const tabs = [
        { id: 1, url: "https://www.twitch.tv/alice", active: false, lastAccessed: 100 },
        { id: 2, url: "https://www.twitch.tv/alice", active: false, lastAccessed: 300 },
        { id: 3, url: "https://www.twitch.tv/alice", active: false, lastAccessed: 200 },
    ];
    const toClose = pickDuplicateTabsToClose(tabs);
    assert.deepEqual(new Set(toClose.map((t) => t.id)), new Set([1, 3]));
});

test("pickDuplicateTabsToClose: different channels don't interfere with each other", () => {
    const tabs = [
        { id: 1, url: "https://www.twitch.tv/alice", active: false, lastAccessed: 100 },
        { id: 2, url: "https://www.twitch.tv/alice", active: false, lastAccessed: 200 },
        { id: 3, url: "https://www.twitch.tv/bob", active: false, lastAccessed: 50 },
    ];
    const toClose = pickDuplicateTabsToClose(tabs);
    assert.deepEqual(toClose.map((t) => t.id), [1]);
});

test("pickDuplicateTabsToClose: non-channel tabs (directory, settings) are never touched", () => {
    const tabs = [
        { id: 1, url: "https://www.twitch.tv/directory", active: false, lastAccessed: 100 },
        { id: 2, url: "https://www.twitch.tv/directory", active: false, lastAccessed: 200 },
    ];
    assert.deepEqual(pickDuplicateTabsToClose(tabs), []);
});
