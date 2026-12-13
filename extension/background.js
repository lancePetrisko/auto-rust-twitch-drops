// Relays inventory snapshots from inventory.js to the local watcher server.
// The fetch has to happen here, not in the content script: a content script
// fetch runs as twitch.tv and gets blocked by CORS / Chrome's local network
// rules, while the service worker runs as the extension itself.
const SERVER_URL = "http://127.0.0.1:8787/api/twitch-status";
const TABS_URL = "http://127.0.0.1:8787/api/tabs";
const TABS_CLOSED_URL = "http://127.0.0.1:8787/api/tabs-closed";
const STREAM_HEALTH_URL = "http://127.0.0.1:8787/api/stream-health";
const INVENTORY_URL = "https://www.twitch.tv/drops/inventory*";
const RELOAD_ALARM = "reload-inventory";
const RELOAD_MINUTES = 2;
const CLOSE_TABS_ALARM = "close-finished-tabs";
const CLOSE_TABS_MINUTES = 0.5;

function channelOf(url) {
    try {
        return new URL(url).pathname.split("/")[1].toLowerCase();
    } catch {
        return "";
    }
}

// Twitch top-level paths that look like a single-segment "channel" but
// aren't one, so a pile of settings/directory tabs never gets treated as
// duplicate streamer tabs.
const NON_CHANNEL_PATHS = new Set([
    "directory", "drops", "subscriptions", "wallet", "store", "settings",
    "friends", "inbox", "jobs", "turbo", "prime", "bits", "p", "downloads",
    "search", "videos", "clips", "following", "popout",
]);

// Stricter than channelOf() - only matches an actual channel's live page
// (one path segment, not a known non-channel route), for scanning whatever
// tabs happen to be open rather than matching against a known stream link.
function channelFromUrl(url) {
    let pathname;
    try {
        pathname = new URL(url).pathname;
    } catch {
        return null;
    }
    const m = pathname.match(/^\/([A-Za-z0-9_]{2,25})\/?$/);
    if (!m) return null;
    const name = m[1].toLowerCase();
    return NON_CHANNEL_PATHS.has(name) ? null : name;
}

// The watcher opens a new stream tab every time it switches streamer, so
// without this they pile up overnight. Closes tabs for any stream the watcher
// opened that it's no longer watching, and reports them for the logs.
async function closeFinishedTabs() {
    let tabState;
    try {
        tabState = await (await fetch(TABS_URL)).json();
    } catch {
        return; // watcher isn't running
    }

    const keep = tabState.watching ? channelOf(tabState.watching) : null;
    const finished = new Set(tabState.opened.map(channelOf).filter((c) => c && c !== keep));
    if (!finished.size) return;

    const tabs = await chrome.tabs.query({ url: "https://www.twitch.tv/*" });
    const toClose = tabs.filter((tab) => finished.has(channelOf(tab.url)));
    if (!toClose.length) return;

    await chrome.tabs.remove(toClose.map((tab) => tab.id));
    fetch(TABS_CLOSED_URL, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ channels: toClose.map((tab) => channelOf(tab.url)) }),
    }).catch(() => {});
}

// True if this is the stream the watcher is farming right now. Mutes the tab
// first, so farm-tab.js can turn the player's volume on without you hearing it.
async function prepareFarmTab(tab) {
    let tabState;
    try {
        tabState = await (await fetch(TABS_URL)).json();
    } catch {
        return false; // watcher isn't running
    }
    if (!tabState.watching || channelOf(tab.url) !== channelOf(tabState.watching)) return false;
    await chrome.tabs.update(tab.id, { muted: true });
    return true;
}

function tabScore(tab) {
    // Highest score wins the "keep" slot: prefer the tab currently focused,
    // then whichever was looked at most recently.
    return (tab.active ? Number.MAX_SAFE_INTEGER : 0) + (tab.lastAccessed || 0);
}

// Pure grouping/picking logic, no chrome.* calls - takes whatever tabs are
// open and returns the ones to close: every tab past the best one (active,
// then most recently accessed) in each channel that has more than one tab.
function pickDuplicateTabsToClose(tabs) {
    const byChannel = new Map();
    for (const tab of tabs) {
        const channel = channelFromUrl(tab.url);
        if (!channel) continue;
        if (!byChannel.has(channel)) byChannel.set(channel, []);
        byChannel.get(channel).push(tab);
    }

    const toClose = [];
    for (const group of byChannel.values()) {
        if (group.length < 2) continue;
        group.sort((a, b) => tabScore(b) - tabScore(a));
        toClose.push(...group.slice(1));
    }
    return toClose;
}

// Same channel open in more than one tab (e.g. a reload that landed on a
// fresh tab instead of the old one, or a double-switch race) just burns RAM
// for no extra drop progress - keep the best tab, close the rest.
async function closeDuplicateTabs() {
    const tabs = await chrome.tabs.query({ url: "https://www.twitch.tv/*" });
    const toClose = pickDuplicateTabsToClose(tabs);
    if (!toClose.length) return;

    await chrome.tabs.remove(toClose.map((tab) => tab.id));
    fetch(TABS_CLOSED_URL, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ channels: toClose.map((tab) => channelFromUrl(tab.url)), reason: "duplicate" }),
    }).catch(() => {});
}

function tabMaintenance() {
    closeFinishedTabs();
    closeDuplicateTabs();
}

// `chrome` only exists in the browser - this keeps the file requireable
// from plain Node for the unit tests below without registering anything.
if (typeof chrome !== "undefined") {
    chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
        if (message.type === "farm-tab-check") {
            prepareFarmTab(sender.tab).then((farming) => sendResponse({ farming }), () => sendResponse({ farming: false }));
            return true; // reply is sent asynchronously
        }
        if (message.type === "twitch-status") {
            fetch(SERVER_URL, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(message.payload),
            }).catch(() => {
                // Watcher isn't running - the next inventory reload will resend.
            });
            tabMaintenance();
        } else if (message.type === "stream-stall") {
            fetch(STREAM_HEALTH_URL, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ channel: message.channel, reason: message.reason, action: message.action }),
            }).catch(() => {});
        }
    });

    // Twitch doesn't live-update drop progress on the inventory page, so the
    // open inventory tab gets reloaded on a timer to pick up new percentages.
    // Only created if missing or on an old interval, so each service worker
    // wake-up doesn't reset it.
    chrome.alarms.get(RELOAD_ALARM, (alarm) => {
        if (alarm?.periodInMinutes !== RELOAD_MINUTES) {
            chrome.alarms.create(RELOAD_ALARM, { periodInMinutes: RELOAD_MINUTES });
        }
    });
    chrome.alarms.get(CLOSE_TABS_ALARM, (alarm) => {
        if (!alarm) chrome.alarms.create(CLOSE_TABS_ALARM, { periodInMinutes: CLOSE_TABS_MINUTES });
    });

    chrome.alarms.onAlarm.addListener(async (alarm) => {
        if (alarm.name === CLOSE_TABS_ALARM) return tabMaintenance();
        if (alarm.name !== RELOAD_ALARM) return;
        const tabs = await chrome.tabs.query({ url: INVENTORY_URL });
        for (const tab of tabs) chrome.tabs.reload(tab.id);
    });
}

// Exposed for the Node unit tests - inert in the browser (module is undefined there).
if (typeof module !== "undefined") {
    module.exports = { channelFromUrl, pickDuplicateTabsToClose };
}
