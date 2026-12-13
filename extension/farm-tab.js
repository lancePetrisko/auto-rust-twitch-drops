// Sets up the stream tab the watcher is farming: tab muted, player left on at
// 1% volume (a muted player may not earn drop progress), lowest video quality.
// background.js says which tab that is, so your other Twitch tabs are left alone.
const FARM_CHECK_MS = 10000;
const FARM_VOLUME = 0.01;

// Unmutes the player at a barely audible level. If Chrome's autoplay rules
// pause the video for that, goes back to muted so playback keeps running.
async function applyFarmVolume(video) {
    if (!video.muted && video.volume === FARM_VOLUME && !video.paused) return true;
    video.volume = FARM_VOLUME;
    video.muted = false;
    try {
        await video.play();
        return true;
    } catch {
        video.muted = true;
        video.play().catch(() => {});
        return false;
    }
}

const farmQuery = (target) => document.querySelector(`[data-a-target="${target}"]`);
const farmPause = () => new Promise((resolve) => setTimeout(resolve, 500));

// Picks the last (lowest) option in the player's quality menu. Returns false
// if the menu isn't available yet (player still loading, ad playing).
async function setLowestQuality() {
    const settings = farmQuery("player-settings-button");
    if (!settings) return false;
    settings.click();
    await farmPause();
    farmQuery("player-settings-menu-item-quality")?.click();
    await farmPause();
    const options = document.querySelectorAll('[data-a-target="player-settings-submenu-quality-option"] input');
    const lowest = options[options.length - 1];
    lowest?.click();
    await farmPause();
    settings.click(); // close the menu
    return Boolean(lowest);
}

// `chrome` only exists in the browser - this keeps the file requireable
// from plain Node for the unit tests without starting anything.
if (typeof chrome !== "undefined") {
    let qualitySet = false;
    let busy = false;

    setInterval(async () => {
        if (busy) return;
        busy = true;
        try {
            const reply = await chrome.runtime.sendMessage({ type: "farm-tab-check" });
            const video = document.querySelector("video");
            if (!reply?.farming || !video) return;
            await applyFarmVolume(video);
            if (!qualitySet) qualitySet = await setLowestQuality();
        } finally {
            busy = false;
        }
    }, FARM_CHECK_MS);
}

// Exposed for the Node unit tests - inert in the browser.
if (typeof module !== "undefined") {
    module.exports = { applyFarmVolume, FARM_VOLUME };
}
