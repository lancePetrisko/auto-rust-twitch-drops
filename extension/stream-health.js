// Watches the Twitch player on a channel's live page and reloads the tab
// when it's stuck - never started playing, stalled mid-stream (buffering
// with no progress), Twitch's own player error overlay showed up, or an ad
// break has been sitting there for way longer than any real ad pod runs.
// Without this a stalled stream (or a hung ad) just sits there "watched"
// forever without actually advancing the drop.
const CHECK_INTERVAL_MS = 5000;
const START_GRACE_MS = 15000;      // time to give the player to start before "never started" counts
const STALL_GRACE_MS = 20000;      // currentTime must stay put this long (while playing) to count as buffering
const AD_STUCK_MS = 100000;        // an ad overlay showing continuously this long is a hung ad break, not a normal pod
const RELOAD_COOLDOWN_MS = 25000;  // don't reload again this soon after the last one
const RELOAD_WINDOW_MS = 10 * 60 * 1000;
const MAX_RELOADS_PER_WINDOW = 4;  // past this, stop reloading and just report it
const HISTORY_KEY = "rustDropsReloadHistory";

// Pure decision: is the player stuck, and why? `state` is a plain snapshot
// so this has no DOM/timer dependency and can be unit tested directly.
function detectStall(state) {
    const {
        hasVideo,
        paused,
        currentTime,
        prevCurrentTime,
        msSincePrevCheck,
        msSinceLoad,
        errorOverlay,
        adOverlayMs,
    } = state;

    if (errorOverlay) {
        return { stalled: true, reason: "player error overlay" };
    }
    // An ad break's own video plays/progresses just fine while it's stuck -
    // it's the *return to stream* that never happens - so this has to be
    // judged by how long the ad UI has been up, not by currentTime at all.
    if (adOverlayMs !== null && adOverlayMs > AD_STUCK_MS) {
        return { stalled: true, reason: "ad break stuck" };
    }
    if (!hasVideo) {
        return msSinceLoad > START_GRACE_MS
            ? { stalled: true, reason: "no video element" }
            : { stalled: false, reason: null };
    }
    if (paused) {
        return msSinceLoad > START_GRACE_MS
            ? { stalled: true, reason: "never started playing" }
            : { stalled: false, reason: null };
    }
    // Playing, but currentTime hasn't moved in a while - buffering/stuck.
    if (prevCurrentTime !== null && currentTime <= prevCurrentTime && msSincePrevCheck >= STALL_GRACE_MS) {
        return { stalled: true, reason: "buffering - no playback progress" };
    }
    return { stalled: false, reason: null };
}

// Pure decision: given past reload timestamps (ms epoch), should we reload
// again right now? Keeps a rolling window so a genuinely bad stream doesn't
// get reload-spammed forever.
function shouldAttemptReload(history, nowMs) {
    const recent = history.filter((t) => nowMs - t < RELOAD_WINDOW_MS);
    if (recent.length >= MAX_RELOADS_PER_WINDOW) return false;
    const last = recent[recent.length - 1];
    if (last !== undefined && nowMs - last < RELOAD_COOLDOWN_MS) return false;
    return true;
}

function channelFromPath(pathname) {
    const m = pathname.match(/^\/([A-Za-z0-9_]{2,25})\/?$/);
    return m ? m[1].toLowerCase() : null;
}

function readHistory() {
    try {
        return JSON.parse(sessionStorage.getItem(HISTORY_KEY) || "[]");
    } catch {
        return [];
    }
}

function writeHistory(history) {
    sessionStorage.setItem(HISTORY_KEY, JSON.stringify(history));
}

function hasErrorOverlay() {
    return [...document.querySelectorAll("button")].some((b) => /^(try again|reload player|refresh)$/i.test(b.textContent.trim()));
}

// Climbs a bounded number of levels from <video> so the text-based ad check
// below only scans the player region (overlays, countdown, etc.) instead of
// the whole page - chat alone can be thousands of nodes.
function adScanRoot() {
    const video = document.querySelector("video");
    if (!video) return null;
    let root = video;
    for (let i = 0; i < 6 && root.parentElement; i++) root = root.parentElement;
    return root;
}

// Twitch's ad UI hashes its CSS classes like everything else, so this keys
// off data-a-target (Twitch's own stable test-hook attribute, same strategy
// inventory.js uses) with a text-based fallback ("Ad 1 of 2") in case the
// attributes change. Best-effort - may need new selectors if Twitch reworks
// the ad player again, but the point is any one signal is enough to count.
function hasAdOverlay() {
    if (document.querySelector('[data-a-target*="ad-" i], [data-a-target="video-ad-label"]')) {
        return true;
    }
    const root = adScanRoot();
    if (!root) return false;
    return [...root.querySelectorAll("div, p, span")].some(
        (el) => el.children.length === 0 && /\bad\s+\d+\s+of\s+\d+\b/i.test(el.textContent.trim())
    );
}

function report(channel, reason, action) {
    chrome.runtime.sendMessage({ type: "stream-stall", channel, reason, action });
}

function monitorChannel(channel) {
    const pageLoadedAt = Date.now();
    let prevCurrentTime = null;
    let prevCheckAt = pageLoadedAt;
    let adStartedAt = null;
    let gaveUpLogged = false;

    setInterval(() => {
        const video = document.querySelector("video");
        const now = Date.now();

        const adVisible = hasAdOverlay();
        if (adVisible) {
            if (adStartedAt === null) adStartedAt = now;
        } else {
            adStartedAt = null;
        }

        const state = {
            hasVideo: Boolean(video),
            paused: video ? video.paused : true,
            currentTime: video ? video.currentTime : 0,
            prevCurrentTime,
            msSincePrevCheck: now - prevCheckAt,
            msSinceLoad: now - pageLoadedAt,
            errorOverlay: hasErrorOverlay(),
            adOverlayMs: adVisible ? now - adStartedAt : null,
        };

        const { stalled, reason } = detectStall(state);

        if (video) {
            prevCurrentTime = video.currentTime;
            prevCheckAt = now;
        }

        if (!stalled) {
            gaveUpLogged = false;
            return;
        }

        const history = readHistory();
        if (shouldAttemptReload(history, now)) {
            history.push(now);
            writeHistory(history);
            report(channel, reason, "reload");
            location.reload();
        } else if (!gaveUpLogged) {
            gaveUpLogged = true;
            report(channel, reason, "give-up");
        }
    }, CHECK_INTERVAL_MS);
}

// `location` only exists in the browser - this keeps the file requireable
// from plain Node for the unit tests below without starting the monitor.
if (typeof location !== "undefined") {
    const channel = channelFromPath(location.pathname);
    if (channel) monitorChannel(channel);
}

// Exposed for the Node unit tests - inert in the browser (module is undefined there).
if (typeof module !== "undefined") {
    module.exports = { detectStall, shouldAttemptReload, channelFromPath };
}
