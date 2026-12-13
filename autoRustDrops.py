import requests
from bs4 import BeautifulSoup
import webbrowser
import time
import json
import os
import re
import html
import threading
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
import notify

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
CLAIMED_PATH = os.path.join(BASE_DIR, "claimed.json")
DASHBOARD_PATH = os.path.join(BASE_DIR, "dashboard.html")
STYLE_PATH = os.path.join(BASE_DIR, "style.css")
LOGS_PATH = os.path.join(BASE_DIR, "logs.html")
VERSION_PATH = os.path.join(BASE_DIR, "VERSION")

# Single source of truth for the app version; bump it with bump.py.
try:
    with open(VERSION_PATH, "r", encoding="utf-8") as f:
        VERSION = f.read().strip()
except OSError:
    VERSION = "unknown"

PORT = 8787
LOG_HISTORY_LIMIT = 300
REQUEST_TIMEOUT = 10

# Reused across scrape calls so they share pooled connections instead of
# opening a fresh TCP+TLS handshake to facepunch/twitch on every poll.
HTTP_SESSION = requests.Session()

DEFAULT_CONFIG = {
    "recheck_interval_minutes": 30,   # how long to wait before rechecking when no one is eligible/online
    "no_progress_wait_minutes": 15,   # how long to watch a streamer with no drop progress info yet
    "page_refresh_seconds": 15,       # how often the dashboard page reloads itself
    "claimed_max_age_days": 21,       # Twitch claims older than this belong to past campaigns and are ignored
    "twitch_item_map": {},            # manual fixes: {"Twitch item name": "facepunch drop name", or "" to ignore}
    "prioritize_twitch_rivals": False,  # toggled from the Logs page - jump to the Twitch Rivals stream whenever it's live
}

# Matches the facepunch drop for the official Twitch Rivals broadcast
# ("Twitch Rivals Broadcast MP5") so it can be prioritized over everything else.
RIVALS_PATTERN = re.compile(r"rivals", re.IGNORECASE)

def _is_rivals_drop(drop_type):
    return bool(RIVALS_PATTERN.search(drop_type or ""))

# Twitch shortens some item names on the inventory page ("Rust Isles DB")
# compared to facepunch ("Double Barrel Shotgun") - these expand the short
# forms so both sides tokenize to the same words before being compared.
ITEM_TOKEN_ALIASES = {
    "db": ["double", "barrel", "shotgun"],
    "sar": ["semi", "automatic", "rifle"],
    "ar": ["assault", "rifle"],
    "sm": ["small"],
    "lg": ["large"],
    "wooden": ["wood"],
}

# Words too generic to identify a drop on their own ("Rustoria Med Box"
# shouldn't match "Small Box" just because both are boxes)
GENERIC_ITEM_TOKENS = {"box", "door", "rifle", "hat", "team", "rust", "drop", "the", "of"}

# Stale extension data gets flagged in the log after this long
TWITCH_STALE_SECONDS = 15 * 60

# How soon to try again after facepunch can't be reached
FETCH_RETRY_SECONDS = 60

# A drop last seen at least this far along that then disappears from the
# inventory's progress list is treated as finished
NEARLY_DONE_PERCENT = 90

# Shared state between the polling loop (main thread) and the HTTP handler
state_lock = threading.Lock()
state = {
    "claimed": set(),
    "watching": None,
    "watch_until": 0,
    "completed": set(),
    "in_progress": {},
    "streamers": [],
    "team_by_name": {},
    "members_by_team": {},
    "drop_types": {},
    "twitch_payload": None,   # last raw inventory snapshot from the browser extension
    "twitch_synced_at": 0,
    "twitch_stale_logged": False,
    "unmatched_logged": set(),
    "last_progress": {},      # {streamer: (percent, expected finish time)} - see find_vanished_drops
    "config": dict(DEFAULT_CONFIG),
    "session_claimed_count": 0,
    "log": deque(maxlen=LOG_HISTORY_LIMIT),
    "log_seq": 0,
    "run_state": "running",  # running | paused | stopped
    "dashboard_fragments": {},
    "opened_links": set(),   # stream links the watcher opened this session - the extension closes their tabs once done
    "tabs_opened": 0,
    "tabs_closed": 0,
    "stream_reloads": 0,
}

# Wakes poll_loop immediately when the run state changes, instead of it
# only noticing after its current sleep (which can be up to 30 min)
control_event = threading.Event()

# Records a line to both the console and the in-memory log the Logs page reads
def log_event(message):
    timestamp = datetime.now().strftime("%I:%M:%S %p").lstrip("0")
    with state_lock:
        state["log_seq"] += 1
        state["log"].append({"seq": state["log_seq"], "time": timestamp, "message": message})
    print(f"[{timestamp}] {message}")

# Applies a Start / Pause / Stop request from the Logs page
def request_control(action):
    state_by_action = {
        "start": "running",
        "pause": "paused",
        "stop": "stopped",
    }
    verb_by_action = {
        "start": "started",
        "pause": "paused",
        "stop": "stopped",
    }
    new_state = state_by_action.get(action)
    if new_state is None:
        return

    with state_lock:
        if state["run_state"] == new_state:
            return
        state["run_state"] = new_state
        if new_state == "stopped":
            state["watching"] = None
            state["watch_until"] = 0

    log_event(f"Watcher {verb_by_action[action]} by user")
    control_event.set()

# Load user config, filling in any missing keys with defaults - cached
# between calls so a poll cycle doesn't re-read+re-parse an unchanged file
_config_cache = {"mtime": None, "value": None}

def load_config():
    if not os.path.exists(CONFIG_PATH):
        config = dict(DEFAULT_CONFIG)
        with open(CONFIG_PATH, "w") as f:
            json.dump(config, f, indent=4)
        _config_cache["mtime"] = os.path.getmtime(CONFIG_PATH)
        _config_cache["value"] = config
        return dict(config)

    mtime = os.path.getmtime(CONFIG_PATH)
    if _config_cache["value"] is not None and _config_cache["mtime"] == mtime:
        return dict(_config_cache["value"])

    config = dict(DEFAULT_CONFIG)
    with open(CONFIG_PATH) as f:
        config.update(json.load(f))
    _config_cache["mtime"] = mtime
    _config_cache["value"] = config
    return dict(config)

# Flips the Twitch Rivals priority flag from the Logs page button and
# persists it to config.json so it survives a restart.
def set_rivals_priority(enabled):
    config = load_config()
    if config["prioritize_twitch_rivals"] == enabled:
        return
    config["prioritize_twitch_rivals"] = enabled
    with open(CONFIG_PATH, "w") as f:
        json.dump(config, f, indent=4)
    _config_cache["mtime"] = os.path.getmtime(CONFIG_PATH)
    _config_cache["value"] = config

    with state_lock:
        state["config"] = dict(config)

    log_event(f"Twitch Rivals priority {'enabled' if enabled else 'disabled'}")
    control_event.set()

# Load the set of streamers the user has manually marked as claimed
def load_claimed():
    if os.path.exists(CLAIMED_PATH):
        with open(CLAIMED_PATH) as f:
            return set(json.load(f))
    return set()

def save_claimed(claimed):
    with open(CLAIMED_PATH, "w") as f:
        json.dump(sorted(claimed), f, indent=4)

# Wipes every claimed streamer (claimed.json and memory), e.g. after a new
# campaign starts and old names linger. Drops the Twitch inventory still
# lists as claimed are re-added straight away from the last snapshot.
def reset_claimed():
    with state_lock:
        cleared = len(state["claimed"])
        state["claimed"] = set()
        state["completed"] = set()
        state["last_progress"] = {}
        state["session_claimed_count"] = 0
        save_claimed(state["claimed"])
    log_event(f"Reset claimed list — cleared {cleared} streamer(s)")

    with state_lock:
        has_payload = state["twitch_payload"] is not None
    if has_payload:
        apply_twitch_payload()
    else:
        with state_lock:
            streamers = list(state["streamers"])
            in_progress = dict(state["in_progress"])
            watching = state["watching"]
            config = dict(state["config"])
        render_dashboard(streamers, set(), in_progress, watching, set(), config)
    control_event.set()

# Turns a facepunch drop length ("2 Hours", "90 Minutes") into minutes
def _drop_minutes(card):
    tag = card.select_one(".drop-box-footer .drop-time")
    m = re.search(r"(\d+(?:\.\d+)?)\s*(hour|minute|min)", tag.get_text(" ", strip=True).lower()) if tag else None
    if not m:
        return None
    return round(float(m.group(1)) * (60 if m.group(2) == "hour" else 1))

# Reads one facepunch drop box: (drop name, image url, words to match it by, minutes)
def _read_drop_box(card):
    drop_type_tag = card.select_one(".drop-box-footer .drop-type")
    drop_type = drop_type_tag.get_text(strip=True) if drop_type_tag else ""

    image_tag = card.select_one(".drop-box-body img")
    drop_image = image_tag["src"] if image_tag and image_tag.has_attr("src") else ""
    source_tag = card.select_one(".drop-box-body source")
    media_url = drop_image or (source_tag["src"] if source_tag and source_tag.has_attr("src") else "")

    # Team drops are labelled "Team X" rather than by item, so the item name
    # Twitch shows ("Rocket Launcher") is taken from the media file name.
    item_hint = ""
    if media_url:
        item_hint = re.sub(r"[-_]+", " ", os.path.splitext(media_url.rsplit("/", 1)[-1])[0])
        item_hint = re.sub(r"(\s+\d+)+$", "", item_hint)  # "python-2" is a file variant, not part of the name
    return drop_type, drop_image, f"{drop_type} {item_hint}".strip(), _drop_minutes(card)

def _login_of(link):
    return link.rstrip("/").rsplit("/", 1)[-1]

# Scrapes twitch.facepunch.com. The page has three kinds of drops:
#   - general drops: no streamer, earned on any drops-enabled Rust stream
#   - streamer drops: one box per streamer (or a co-hosted pair)
#   - team drops: a "Team X" section listing every member as a tag, next to
#     one shared drop box. Watching any live member advances the same drop.
# Returns (streamers, drop_types): streamers is a list of
# (name, link, status, team_id, drop_type, drop_image) and drop_types maps
# every drop name to {"match": text to match Twitch item names, "minutes": length}.
def get_streamer_links():
    url = "https://twitch.facepunch.com/"
    response = HTTP_SESSION.get(url, timeout=REQUEST_TIMEOUT, headers={"User-Agent": "Mozilla/5.0"})
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")

    streamers = []
    drop_types = {}
    seen_names = set()
    team_id = 0

    def add_drop(card):
        drop_type, drop_image, match_text, minutes = _read_drop_box(card)
        if drop_type:
            drop_types[drop_type] = {"match": match_text, "minutes": minutes}
        return drop_type, drop_image

    def add_team(members, drop_type, drop_image):
        nonlocal team_id
        members = [m for m in members if m[0].lower() not in seen_names]
        if not members:
            return
        for name, link, status in members:
            seen_names.add(name.lower())
            streamers.append((name, link, status, team_id, drop_type, drop_image))
        team_id += 1

    # Team sections: header column with member tags, drop column beside it
    team_cards = set()
    for header in soup.select(".section-header.team-header"):
        grid = header.find_parent(class_="grid") or header.parent
        cards = grid.select(".drop-box")
        if not cards:
            continue
        card = cards[0]
        team_cards.add(id(card))
        drop_type, drop_image = add_drop(card)
        if not drop_type:
            title = header.select_one(".title")
            drop_type = title.get_text(strip=True) if title else "Team Drop"
        members = []
        for tag in header.select("a.tag"):
            name_tag = tag.select_one(".username")
            if not name_tag or not tag.has_attr("href"):
                continue
            status = "ONLINE" if "is-live" in tag.get("class", []) else "OFFLINE"
            members.append((name_tag.get_text(strip=True), tag["href"], status))
        add_team(members, drop_type, drop_image)

    # Every other box: general drops (no streamer) and per-streamer drops
    for card in soup.select(".drop-box"):
        if id(card) in team_cards:
            continue
        drop_type, drop_image = add_drop(card)
        is_live_card = "is-live" in card.get("class", [])

        # A card can pair two streamers (co-hosted drop). Only the one
        # matching the drop-box-body link is actually live.
        body_tag = card.select_one(".drop-box-body")
        target_link = body_tag.get("href") or None if body_tag else None

        members = []
        for info_tag in card.select(".drop-box-header a.streamer-info"):
            name_tag = info_tag.select_one(".streamer-name")
            if not name_tag or not info_tag.has_attr("href"):
                continue
            link = info_tag["href"]
            if not is_live_card:
                status = "OFFLINE"
            elif target_link is None or _login_of(link).lower() == _login_of(target_link).lower():
                status = "ONLINE"
            else:
                status = "PAIRED"
            members.append((name_tag.get_text(strip=True), link, status))
        add_team(members, drop_type, drop_image)

    if not streamers and not drop_types:
        raise ValueError("facepunch page layout not recognised - no drops found")

    return streamers, drop_types

def _item_tokens(name):
    tokens = set()
    for word in re.findall(r"[a-z0-9]+", name.lower()):
        tokens.update(ITEM_TOKEN_ALIASES.get(word, [word]))
    return tokens

# Picks the facepunch drop a Twitch item name refers to by shared words,
# preferring the drop with the fewest extra words. Returns None when there's
# no confident match (nothing specific shared, or a tie).
def match_drop_type(item, drop_types, item_map):
    if item in item_map:
        return item_map[item] or None

    item_tokens = _item_tokens(item)
    best, best_score, tied = None, None, False
    for drop_type, info in drop_types.items():
        drop_tokens = _item_tokens(info.get("match") or drop_type)
        shared = item_tokens & drop_tokens
        if not shared - GENERIC_ITEM_TOKENS:
            continue
        score = (len(shared), -len(drop_tokens - item_tokens))
        if best_score is None or score > best_score:
            best, best_score, tied = drop_type, score, False
        elif score == best_score:
            tied = True
    return None if tied else best

# Turns a relative Twitch time ("11 hours ago", "yesterday", "2 months ago")
# into days. Returns None if it can't be read, so the item is kept.
def _claimed_age_days(text):
    text = text.lower()
    if "yesterday" in text:
        return 1
    if re.search(r"\b(second|minute|hour)s?\b", text) or "today" in text:
        return 0
    m = re.search(r"\b(\d+|an?)\s+(day|week|month|year)s?\b", text)
    if not m:
        return None
    count = 1 if m.group(1) in ("a", "an") else int(m.group(1))
    return count * {"day": 1, "week": 7, "month": 30, "year": 365}[m.group(2)]

# Maps the extension's raw inventory snapshot onto facepunch streamers.
# In-progress drops name the channel directly; claimed ones only name the
# item, so they're matched to a drop and mark that whole drop's streamers.
def match_twitch_payload(payload, streamers, drop_types, config):
    completed = set()      # 100% watched, still needs a claim on Twitch
    auto_claimed = set()   # Twitch's inventory lists the reward as claimed
    in_progress = {}       # {streamer: ("45%", minutes_remaining)}
    unmatched = set()

    members_by_drop = {}
    name_by_login = {}
    drop_of = {}
    for name, link, _status, _team_id, drop_type, _image in streamers:
        drop_of[name] = drop_type
        members_by_drop.setdefault(drop_type, set()).add(name)
        name_by_login[link.rstrip("/").rsplit("/", 1)[-1].lower()] = name
        name_by_login.setdefault(name.lower(), name)

    def streamers_for(item):
        drop_type = match_drop_type(item, drop_types, config["twitch_item_map"])
        if drop_type is None:
            unmatched.add(item)
            return set()
        return members_by_drop.get(drop_type, set())

    for drop in payload.get("in_progress", []):
        channel = drop.get("channel", "").lower()
        names = {name_by_login[channel]} if channel in name_by_login else streamers_for(drop.get("item", ""))
        percent = int(drop.get("percent", 0))
        if percent >= 100 or drop.get("claimable"):
            completed |= names
        else:
            drop_minutes = next(
                (drop_types.get(drop_of.get(n), {}).get("minutes") for n in names if drop_of.get(n) in drop_types),
                None,
            )
            total_minutes = drop.get("total_minutes") or drop_minutes or 120
            remaining = int(total_minutes * (100 - percent) / 100)
            for name in names:
                in_progress[name] = (f"{percent}%", remaining)

    # Teammates on one facepunch card share a reward, so watching any online
    # teammate advances the same drop - give them the same progress entry.
    members_by_team = {}
    for name, _link, _status, team_id, _drop_type, _image in streamers:
        members_by_team.setdefault(team_id, []).append(name)
    team_of = {s[0]: s[3] for s in streamers}
    for name, progress in list(in_progress.items()):
        for teammate in members_by_team.get(team_of.get(name), []):
            in_progress.setdefault(teammate, progress)
    # Same for a finished drop: once it hits 100% on one member's stream,
    # the rest of the team has nothing left to give.
    for name in list(completed):
        completed.update(members_by_team.get(team_of.get(name), []))
    for name in completed:
        in_progress.pop(name, None)

    max_age = config["claimed_max_age_days"]
    for drop in payload.get("claimed", []):
        age = _claimed_age_days(drop.get("age", ""))
        if age is not None and age > max_age:
            continue
        auto_claimed |= streamers_for(drop.get("item", ""))

    return completed, in_progress, auto_claimed, unmatched

# The inventory page doesn't always show a finished drop in a form the
# extension can read - it can just drop out of the progress list. So a nearly
# done drop that goes missing, after the time it needed has passed, is ready to
# claim. The wait keeps a half-loaded page from counting. Call with state_lock held.
def find_vanished_drops(completed, in_progress, claimed, now):
    last = state["last_progress"]
    for name, (percent, remaining) in in_progress.items():
        last[name] = (int(percent.rstrip("%")), state["twitch_synced_at"] + remaining * 60)
    for name in list(last):
        if name in claimed or name in completed:
            del last[name]
    return {
        name for name, (percent, done_at) in last.items()
        if name not in in_progress and percent >= NEARLY_DONE_PERCENT and now >= done_at
    }

# Folds one matched Twitch snapshot into state and logs what changed.
# Adds any vanished-but-finished drops to `completed` in place.
# Returns True if a drop newly completed or got claimed.
def merge_twitch_status(completed, in_progress, auto_claimed, unmatched):
    with state_lock:
        newly_claimed = auto_claimed - state["claimed"]
        if newly_claimed:
            state["claimed"] |= newly_claimed
            state["session_claimed_count"] += len(newly_claimed)
            save_claimed(state["claimed"])
        # Without a facepunch list nothing can be matched, so nothing has "vanished"
        if state["twitch_payload"] is not None and state["streamers"]:
            completed |= find_vanished_drops(completed, in_progress, state["claimed"], time.time())
        newly_completed = (completed - state["claimed"]) - state["completed"]
        state["completed"] = set(completed)
        state["in_progress"] = dict(in_progress)
        # Non-Rust rewards (other games' drops) are expected not to match
        new_unmatched = {i for i in unmatched if "rust" in i.lower()} - state["unmatched_logged"]
        state["unmatched_logged"] |= new_unmatched
        synced = state["twitch_payload"] is not None
        claimed = set(state["claimed"])
        streamers = list(state["streamers"])

    # Before the first snapshot there's nothing real to report
    if synced:
        notify.update(
            {n: p for n, p in in_progress.items() if n not in claimed},
            completed - claimed,
            streamers,
            log_event,
        )

    for name in sorted(newly_claimed):
        log_event(f"Twitch inventory shows {name} as claimed")
    for name in sorted(newly_completed):
        log_event(f"{name}'s drop hit 100% — ready to claim")
    for item in sorted(new_unmatched):
        log_event(f"Couldn't match Twitch item '{item}' to a facepunch drop — add it to twitch_item_map in config.json")

    return bool(newly_claimed or newly_completed)

# Re-matches the last extension snapshot against current facepunch data and
# re-renders. Used when a new snapshot arrives and by the Re-check button.
def apply_twitch_payload():
    with state_lock:
        payload = state["twitch_payload"]
        streamers = list(state["streamers"])
        drop_types = dict(state["drop_types"])
        config = dict(state["config"])

    if payload is None:
        return False

    completed, in_progress, auto_claimed, unmatched = match_twitch_payload(payload, streamers, drop_types, config)
    changed = merge_twitch_status(completed, in_progress, auto_claimed, unmatched)

    with state_lock:
        claimed = set(state["claimed"])
        watching = state["watching"]
    render_dashboard(streamers, completed, in_progress, watching, claimed, config)
    return changed

# Tracks the last content actually written to dashboard.html, so unchanged
# renders (e.g. nothing moved while paused) skip the disk write entirely
_last_render_signature = None

# Renders the dashboard to dashboard.html
def render_dashboard(streamers, completed, in_progress, watching, claimed, config):
    # Claimed streamers drop off the main watch list entirely.
    visible_streamers = [s for s in streamers if s[0] not in claimed]
    online = [s for s in visible_streamers if s[2] == "ONLINE"]

    # Group streamers back into the teams they share a drop-box with.
    teams = {}
    for name, link, status, team_id, drop_type, drop_image in visible_streamers:
        teams.setdefault(team_id, {"members": [], "drop_type": drop_type, "drop_image": drop_image})
        teams[team_id]["members"].append((name, link, status))

    # Then group those teams by the item they're giving drops for, so every
    # streamer handing out the same item lands together on the dashboard.
    groups = {}
    for team_id in sorted(teams):
        drop_type = teams[team_id]["drop_type"] or "Unknown Drop"
        group = groups.setdefault(drop_type, {"image": teams[team_id]["drop_image"], "team_ids": []})
        group["team_ids"].append(team_id)

    if watching:
        status_html = f'<div class="status status-online">● WATCHING {html.escape(watching)}</div>'
    elif online:
        status_html = '<div class="status status-online">● STREAMERS ONLINE</div>'
    else:
        status_html = '<div class="status status-offline">● NO ELIGIBLE STREAMERS</div>'

    badge_by_status = {
        "ONLINE": ("badge-online", "ONLINE"),
        "PAIRED": ("badge-hosted", "HOSTED"),
        "OFFLINE": ("badge-offline", "OFFLINE"),
    }

    rows = []
    for drop_type, group in groups.items():
        image_html = (
            f'<img src="{html.escape(group["image"])}" alt="{html.escape(drop_type)}" class="drop-thumb">'
            if group["image"] else ""
        )
        rows.append(
            f'<tr class="drop-group-header"><td colspan="4">'
            f'{image_html}<span class="drop-group-title">{html.escape(drop_type)}</span>'
            f'</td></tr>'
        )
        for team_id in group["team_ids"]:
            members = teams[team_id]["members"]
            group_class = "team-group" if len(members) > 1 else ""
            # Teams with more than this many streamers bury the claimed/ready
            # status that matters under a wall of rows, so the extras start
            # collapsed behind a toggle instead.
            collapse_after = 4
            collapsible = len(members) > collapse_after
            for i, (name, link, status) in enumerate(members):
                badge_class, badge_text = badge_by_status[status]
                extra = collapsible and i >= collapse_after
                classes = " ".join(
                    c for c in (group_class, "team-start" if i == 0 else "", "team-extra team-hidden" if extra else "") if c
                )
                rows.append(
                    f'<tr class="{classes}" data-status="{status}" data-team-id="{team_id}"><td>{html.escape(name)}</td>'
                    f'<td><a href="{html.escape(link)}" target="_blank">{html.escape(link)}</a></td>'
                    f'<td><span class="badge {badge_class}">{badge_text}</span></td>'
                    f'<td class="done-cell">'
                    f'<form method="POST" action="/claim">'
                    f'<input type="hidden" name="name" value="{html.escape(name)}">'
                    f'<input type="checkbox" title="Mark done" onchange="submitClaimForm(this.form)">'
                    f'</form></td></tr>'
                )
                if collapsible and i == collapse_after - 1:
                    hidden_members = members[collapse_after:]
                    hidden_online = sum(1 for _, _, s in hidden_members if s == "ONLINE")
                    online_note = f", {hidden_online} online" if hidden_online else ""
                    show_label = f"Show {len(hidden_members)} more streamer(s){online_note} ▾"
                    hide_label = f"Hide {len(hidden_members)} streamer(s) ▴"
                    rows.append(
                        f'<tr class="team-toggle-row" data-team-id="{team_id}" data-expanded="0"><td colspan="4">'
                        f'<button type="button" class="team-toggle" '
                        f'data-expand-label="{html.escape(show_label)}" data-collapse-label="{html.escape(hide_label)}" '
                        f'onclick="toggleTeamRows(this)">{html.escape(show_label)}</button>'
                        f'</td></tr>'
                    )
    streamer_rows = "\n".join(rows) or '<tr><td colspan="4">No streamers found.</td></tr>'

    progress_rows = []
    for name, (percent, minutes) in in_progress.items():
        if name in claimed:
            continue
        pct = int(percent.rstrip("%"))
        progress_rows.append(f'''
        <div class="progress-item">
            <div class="progress-label"><span>{html.escape(name)}</span><span>{percent} — {minutes} min left</span></div>
            <div class="progress-bar"><div class="progress-fill" style="width:{pct}%;"></div></div>
        </div>''')

    for name in completed:
        if name in claimed:
            continue
        progress_rows.append(f'''
        <div class="progress-item claim-pending">
            <span>{html.escape(name)} — drop complete, ready to claim</span>
            <form method="POST" action="/claim">
                <input type="hidden" name="name" value="{html.escape(name)}">
                <button type="submit">Mark Claimed</button>
            </form>
        </div>''')

    progress_html = "\n".join(progress_rows) or '<p class="muted">No drop progress yet.</p>'

    # Group claimed streamers the same way as the main table - by the team/
    # drop-box they came from - so the claimed list also shows what skin
    # each one was for, picture included.
    all_teams = {}
    for name, link, status, team_id, drop_type, drop_image in streamers:
        all_teams.setdefault(team_id, {"members": [], "drop_type": drop_type, "drop_image": drop_image})
        all_teams[team_id]["members"].append(name)

    claimed_groups = {}
    known_claimed_names = set()
    for team_id in sorted(all_teams):
        team_members = all_teams[team_id]["members"]
        known_claimed_names.update(team_members)
        claimed_members = [n for n in team_members if n in claimed]
        if not claimed_members:
            continue
        drop_type = all_teams[team_id]["drop_type"] or "Unknown Drop"
        group = claimed_groups.setdefault(drop_type, {"image": all_teams[team_id]["drop_image"], "members": []})
        group["members"].extend(claimed_members)

    # Claimed streamers no longer on the live page (drop rotated out) still
    # need to show up somewhere, just without a known skin/picture.
    orphan_claimed = sorted(n for n in claimed if n not in known_claimed_names)
    if orphan_claimed:
        group = claimed_groups.setdefault("Unknown Drop", {"image": "", "members": []})
        group["members"].extend(orphan_claimed)

    claimed_rows = []
    for claimed_id, (drop_type, group) in enumerate(claimed_groups.items()):
        image_html = (
            f'<img src="{html.escape(group["image"])}" alt="{html.escape(drop_type)}" class="drop-thumb">'
            if group["image"] else ""
        )
        names_html = ", ".join(html.escape(name) for name in group["members"])
        members_html = "".join(f'''
        <div class="progress-item completed">
            <span>✓ {html.escape(name)}</span>
            <form method="POST" action="/unclaim">
                <input type="hidden" name="name" value="{html.escape(name)}">
                <button type="submit" class="undo">Undo</button>
            </form>
        </div>''' for name in group["members"])
        show_label = f"{len(group['members'])} streamer(s) ▾"
        hide_label = "Hide ▴"
        claimed_rows.append(f'''
        <div class="claimed-group">
            <div class="claimed-group-header">{image_html}<span class="drop-group-title">{html.escape(drop_type)}</span></div>
            <div class="claimed-names">{names_html}</div>
            <button type="button" class="claimed-toggle" data-claimed-id="{claimed_id}" data-expanded="0"
                data-expand-label="{html.escape(show_label)}" data-collapse-label="{html.escape(hide_label)}"
                onclick="toggleClaimedGroup(this)">{html.escape(show_label)}</button>
            <div class="claimed-detail claimed-hidden" data-claimed-id="{claimed_id}">{members_html}</div>
        </div>''')
    claimed_html = "\n".join(claimed_rows) or '<p class="muted">Nothing claimed yet.</p>'

    refresh_seconds = config["page_refresh_seconds"]
    updated = datetime.now().strftime("%I:%M:%S %p").lstrip("0")

    with state_lock:
        synced_at = state["twitch_synced_at"]
    if synced_at:
        synced = datetime.fromtimestamp(synced_at).strftime("%I:%M %p").lstrip("0")
        sync_html = f'<span class="py-dot"></span>Twitch synced {synced}'
    else:
        sync_html = '<span class="py-dot py-dot-off"></span>Extension not connected'

    rivals_class = " active" if config["prioritize_twitch_rivals"] else ""
    rivals_label = "Rivals Priority: " + ("ON" if config["prioritize_twitch_rivals"] else "OFF")
    rivals_html = f'<button type="button" class="btn-control btn-rivals{rivals_class}" onclick="toggleRivals()">{rivals_label}</button>'

    with state_lock:
        state["dashboard_fragments"] = {
            "status_html": status_html,
            "progress_html": progress_html,
            "claimed_html": claimed_html,
            "streamer_rows": streamer_rows,
            "sync_html": sync_html,
            "rivals_html": rivals_html,
            "updated": updated,
        }

    # The full page is only rewritten to disk when the actual content
    # differs from last time - live tabs get updates via /api/dashboard
    # instead, so a static (e.g. paused) state doesn't churn the disk.
    global _last_render_signature
    signature = (status_html, progress_html, claimed_html, streamer_rows, sync_html, rivals_html, refresh_seconds)
    if signature == _last_render_signature:
        return
    _last_render_signature = signature

    html_doc = f'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>Rust Twitch Drops Watcher</title>
<link rel="stylesheet" href="style.css">
</head>
<body>
<div class="container">
    <h1>Rust Twitch Drops Watcher</h1>
    <div class="nav"><a href="/" class="active">Dashboard</a><a href="/logs.html">Logs</a></div>
    <div class="header-row">
        <div class="py-status"><span class="py-dot"></span>Python watcher running</div>
        <div class="py-status" id="twitch-sync">{sync_html}</div>
        <span id="rivals-toggle">{rivals_html}</span>
        <a class="btn-open-twitch" href="https://www.twitch.tv/drops/inventory" target="_blank">Open Twitch Drops Inventory</a>
    </div>
    <div id="dashboard-status">{status_html}</div>
    <p class="muted">Last updated <span id="last-updated">{updated}</span> &middot; refreshes every {refresh_seconds}s &middot; edit config.json to change timing</p>

    <div class="panel">
        <h2>Drop Progress</h2>
        <div id="progress-content">{progress_html}</div>
    </div>

    <div class="panel">
        <div class="panel-header">
            <h2>Claimed</h2>
            <div class="panel-actions">
                <form method="POST" action="/refresh-claimed"><button type="submit" class="btn-sort">Re-check Twitch</button></form>
                <form method="POST" action="/reset-claimed" onsubmit="return confirm('Clear every claimed streamer? Drops your Twitch inventory still shows as claimed will be added back.')"><button type="submit" class="btn-sort btn-danger">Reset Claimed</button></form>
            </div>
        </div>
        <div id="claimed-content">{claimed_html}</div>
    </div>

    <div class="panel">
        <div class="panel-header">
            <h2>Streamers</h2>
            <button id="sort-online-btn" class="btn-sort" onclick="toggleSortOnline()">Sort: Online First</button>
        </div>
        <table class="streamer-table">
            <thead><tr><th>Name</th><th>Link</th><th>Status</th><th>Done</th></tr></thead>
            <tbody id="streamer-rows">{streamer_rows}</tbody>
        </table>
    </div>
    <p class="credit">v{VERSION} &middot; Developed and maintained by <a href="https://lancepetrisko.com" target="_blank" rel="noopener">Lance Petrisko</a></p>
</div>
<script>
function statusPriority(s) {{
    return s === "ONLINE" ? 0 : s === "PAIRED" ? 1 : 2;
}}

function collectBlocks(tbody) {{
    const rows = Array.from(tbody.querySelectorAll("tr"));
    const blocks = [];
    let current = null;
    rows.forEach((row) => {{
        if (row.classList.contains("drop-group-header")) {{
            current = {{ header: row, members: [] }};
            blocks.push(current);
        }} else if (current) {{
            current.members.push(row);
        }}
    }});
    return blocks;
}}

function applySort() {{
    const tbody = document.getElementById("streamer-rows");
    if (!tbody) return;
    const sortOnline = localStorage.getItem("rustDropsSortOnline") === "1";
    const blocks = collectBlocks(tbody);
    blocks.forEach((b, i) => {{ b.originalIndex = i; }});
    const ordered = sortOnline
        ? blocks.slice().sort((a, b) => {{
              const pa = Math.min(...a.members.map((m) => statusPriority(m.dataset.status)));
              const pb = Math.min(...b.members.map((m) => statusPriority(m.dataset.status)));
              return pa - pb || a.originalIndex - b.originalIndex;
          }})
        : blocks;
    ordered.forEach((b) => {{
        tbody.appendChild(b.header);
        b.members.forEach((m) => tbody.appendChild(m));
    }});
    const btn = document.getElementById("sort-online-btn");
    if (btn) {{
        btn.textContent = sortOnline ? "Sort: Drop Order" : "Sort: Online First";
        btn.classList.toggle("active", sortOnline);
    }}
}}

function toggleSortOnline() {{
    const sortOnline = localStorage.getItem("rustDropsSortOnline") === "1";
    localStorage.setItem("rustDropsSortOnline", sortOnline ? "0" : "1");
    applySort();
}}

let rivalsToggleBusy = false;

function toggleRivals() {{
    if (rivalsToggleBusy) return;
    rivalsToggleBusy = true;
    const enabling = !document.querySelector("#rivals-toggle .btn-rivals").classList.contains("active");
    fetch("/control/" + (enabling ? "rivals-on" : "rivals-off"), {{ method: "POST" }})
        .then(refreshDashboard)
        .catch(() => {{}})
        .finally(() => {{ rivalsToggleBusy = false; }});
}}

// Large teams start with their extra streamers collapsed behind a toggle
// row so a long roster doesn't bury whether a drop is claimed/ready.
function toggleTeamRows(btn) {{
    const toggleRow = btn.closest("tr");
    const teamId = toggleRow.dataset.teamId;
    const expand = toggleRow.dataset.expanded !== "1";
    document.querySelectorAll('tr.team-extra[data-team-id="' + teamId + '"]').forEach((row) => {{
        row.classList.toggle("team-hidden", !expand);
    }});
    toggleRow.dataset.expanded = expand ? "1" : "0";
    btn.textContent = expand ? btn.dataset.collapseLabel : btn.dataset.expandLabel;
}}

function collectExpandedTeamIds() {{
    return Array.from(document.querySelectorAll('tr.team-toggle-row[data-expanded="1"]')).map((row) => row.dataset.teamId);
}}

// Dashboard refreshes patch the streamer table's HTML wholesale, which would
// otherwise re-collapse any team the user had expanded - put it back open.
function restoreExpandedTeamIds(teamIds) {{
    teamIds.forEach((teamId) => {{
        const toggleRow = document.querySelector('tr.team-toggle-row[data-team-id="' + teamId + '"]');
        const btn = toggleRow && toggleRow.querySelector(".team-toggle");
        if (btn && toggleRow.dataset.expanded !== "1") toggleTeamRows(btn);
    }});
}}

// Claimed section: each drop just shows a name list by default, with the
// full per-streamer Undo list behind this toggle.
function toggleClaimedGroup(btn) {{
    const claimedId = btn.dataset.claimedId;
    const expand = btn.dataset.expanded !== "1";
    const detail = document.querySelector('.claimed-detail[data-claimed-id="' + claimedId + '"]');
    if (detail) detail.classList.toggle("claimed-hidden", !expand);
    btn.dataset.expanded = expand ? "1" : "0";
    btn.textContent = expand ? btn.dataset.collapseLabel : btn.dataset.expandLabel;
}}

function collectExpandedClaimedIds() {{
    return Array.from(document.querySelectorAll('.claimed-toggle[data-expanded="1"]')).map((btn) => btn.dataset.claimedId);
}}

function restoreExpandedClaimedIds(claimedIds) {{
    claimedIds.forEach((claimedId) => {{
        const btn = document.querySelector('.claimed-toggle[data-claimed-id="' + claimedId + '"]');
        if (btn && btn.dataset.expanded !== "1") toggleClaimedGroup(btn);
    }});
}}

// Claim/unclaim happen against a background fetch so the row disappears
// instantly instead of waiting on a full page reload (which used to also
// re-fetch every drop image and felt like a big lag spike).
function showToast(message) {{
    const toast = document.createElement("div");
    toast.className = "toast";
    toast.textContent = message;
    document.body.appendChild(toast);
    requestAnimationFrame(() => toast.classList.add("show"));
    setTimeout(() => {{
        toast.classList.remove("show");
        setTimeout(() => toast.remove(), 300);
    }}, 2500);
}}

function fadeAndRemove(el) {{
    el.style.transition = "opacity 0.15s ease";
    el.style.opacity = "0.3";
    el.style.pointerEvents = "none";
    setTimeout(() => el.remove(), 200);
}}

function submitClaimForm(form) {{
    const action = form.getAttribute("action");
    const nameInput = form.querySelector('input[name="name"]');
    const name = nameInput ? nameInput.value : "";
    const row = form.closest("tr");
    const container = row || form.closest(".progress-item");

    if (container) {{
        fadeAndRemove(container);
    }}

    // Claiming one member auto-claims the whole team server-side, so fade
    // out the rest of their team's rows too instead of leaving them stale.
    if (action === "/claim" && row && row.dataset.teamId !== undefined) {{
        document.querySelectorAll('tr[data-team-id="' + row.dataset.teamId + '"]').forEach((teamRow) => {{
            if (teamRow !== row) fadeAndRemove(teamRow);
        }});
    }}

    if (action === "/claim") {{
        showToast("Claimed! The Claimed section will update shortly.");
    }}

    fetch(action, {{
        method: "POST",
        headers: {{ "Content-Type": "application/x-www-form-urlencoded" }},
        body: "name=" + encodeURIComponent(name),
    }}).catch(() => {{}});
}}

function bindClaimForms() {{
    document.querySelectorAll('form[action="/claim"], form[action="/unclaim"]').forEach((form) => {{
        form.addEventListener("submit", (e) => {{
            e.preventDefault();
            submitClaimForm(form);
        }});
    }});
}}

// Polls the pre-rendered fragments instead of the old <meta refresh>, which
// used to force a full page navigation (and a full style.css/image re-fetch)
// every {refresh_seconds}s just to show a percentage tick over.
async function refreshDashboard() {{
    let data;
    try {{
        const res = await fetch("/api/dashboard");
        data = await res.json();
    }} catch (e) {{
        return;
    }}

    const patch = (id, html) => {{
        if (html === undefined) return;
        const el = document.getElementById(id);
        if (el) el.innerHTML = html;
    }};

    const expandedTeamIds = collectExpandedTeamIds();
    const expandedClaimedIds = collectExpandedClaimedIds();

    patch("dashboard-status", data.status_html);
    patch("progress-content", data.progress_html);
    patch("claimed-content", data.claimed_html);
    patch("streamer-rows", data.streamer_rows);
    patch("twitch-sync", data.sync_html);
    patch("rivals-toggle", data.rivals_html);

    const updatedEl = document.getElementById("last-updated");
    if (updatedEl && data.updated !== undefined) updatedEl.textContent = data.updated;

    applySort();
    restoreExpandedTeamIds(expandedTeamIds);
    restoreExpandedClaimedIds(expandedClaimedIds);
    bindClaimForms();
}}

bindClaimForms();
applySort();
refreshDashboard();
setInterval(refreshDashboard, {refresh_seconds * 1000});
</script>
</body>
</html>'''

    with open(DASHBOARD_PATH, "w", encoding="utf-8") as f:
        f.write(html_doc)

# Builds the JSON payload the Logs page polls for live stats + console lines
def build_state_snapshot(since_seq=None):
    with state_lock:
        watching = state["watching"]
        watch_until = state["watch_until"]
        claimed = set(state["claimed"])
        completed = set(state["completed"])
        in_progress_count = len(state["in_progress"])
        session_claimed_count = state["session_claimed_count"]
        tabs_opened = state["tabs_opened"]
        tabs_closed = state["tabs_closed"]
        stream_reloads = state["stream_reloads"]
        run_state = state["run_state"]
        log_seq = state["log_seq"]
        if since_seq is None:
            logs = list(state["log"])
        else:
            logs = [entry for entry in state["log"] if entry["seq"] > since_seq]

    remaining = max(0, int(watch_until - time.time())) if watching else 0

    return {
        "logs": logs,
        "log_seq": log_seq,
        "watching": watching,
        "watch_remaining_seconds": remaining,
        "ready_to_claim": len(completed - claimed),
        "in_progress_count": in_progress_count,
        "session_claimed_count": session_claimed_count,
        "tabs_opened": tabs_opened,
        "tabs_closed": tabs_closed,
        "stream_reloads": stream_reloads,
        "run_state": run_state,
        "version": VERSION,
    }

# Tells the extension which stream tab to keep and which opened ones are done
def build_tab_snapshot():
    with state_lock:
        watching = state["watching"]
        watching_link = next((s[1] for s in state["streamers"] if s[0] == watching), None) if watching else None
        return {
            "watching": watching_link,
            "opened": sorted(state["opened_links"]),
        }

# Returns the last-rendered dashboard fragments the dashboard page polls,
# so /api/dashboard can serve them without re-running any render logic.
def build_dashboard_fragments():
    with state_lock:
        return dict(state["dashboard_fragments"])

# In-memory cache for static files (style.css, logs.html) keyed by path,
# holding (mtime, bytes) so unchanged files aren't re-read from disk per request
_static_file_cache = {}

# Serves the dashboard and handles Claim / Undo form submissions
class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # keep the console quiet

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/dashboard.html"):
            self._serve_file(DASHBOARD_PATH, "text/html")
        elif path == "/logs.html":
            self._serve_file(LOGS_PATH, "text/html", cache_seconds=30)
        elif path == "/style.css":
            self._serve_file(STYLE_PATH, "text/css", cache_seconds=30)
        elif path == "/api/state":
            since_raw = parse_qs(parsed.query).get("since", [None])[0]
            since_seq = int(since_raw) if since_raw not in (None, "") else None
            self._serve_json(build_state_snapshot(since_seq))
        elif path == "/api/dashboard":
            self._serve_json(build_dashboard_fragments())
        elif path == "/api/tabs":
            self._serve_json(build_tab_snapshot())
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path in ("/claim", "/unclaim"):
            self._handle_claim()
        elif self.path in ("/control/start", "/control/pause", "/control/stop"):
            self._handle_control()
        elif self.path in ("/control/rivals-on", "/control/rivals-off"):
            self._handle_rivals_toggle()
        elif self.path == "/refresh-claimed":
            self._handle_refresh_claimed()
        elif self.path == "/reset-claimed":
            self._handle_reset_claimed()
        elif self.path == "/api/twitch-status":
            self._handle_twitch_status()
        elif self.path == "/api/tabs-closed":
            self._handle_tabs_closed()
        elif self.path == "/api/stream-health":
            self._handle_stream_health()
        else:
            self.send_response(404)
            self.end_headers()

    def _handle_claim(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length).decode("utf-8")
        name = parse_qs(body).get("name", [""])[0]

        newly_claimed = []
        removed = False
        with state_lock:
            if self.path == "/claim":
                if name not in state["claimed"]:
                    team_id = state["team_by_name"].get(name)
                    teammates = state["members_by_team"].get(team_id, {name}) if team_id is not None else {name}
                    for teammate in teammates:
                        if teammate not in state["claimed"]:
                            state["claimed"].add(teammate)
                            newly_claimed.append(teammate)
                    state["session_claimed_count"] += len(newly_claimed)
            else:
                if name in state["claimed"]:
                    state["claimed"].discard(name)
                    state["session_claimed_count"] = max(0, state["session_claimed_count"] - 1)
                    removed = True
            save_claimed(state["claimed"])

        if newly_claimed:
            teammates = [n for n in newly_claimed if n != name]
            if teammates:
                log_event(f"Marked {name} as claimed (manual) — auto-claimed teammate(s): {', '.join(sorted(teammates))}")
            else:
                log_event(f"Marked {name} as claimed (manual)")
        elif removed:
            log_event(f"Unmarked {name} as claimed")

        self.send_response(303)
        self.send_header("Location", "/")
        self.end_headers()

    def _handle_refresh_claimed(self):
        if apply_twitch_payload():
            control_event.set()
        else:
            with state_lock:
                has_payload = state["twitch_payload"] is not None
            if has_payload:
                log_event("Re-checked Twitch inventory data — no changes")
            else:
                log_event("No data from the browser extension yet — open the Twitch Drops Inventory tab")

        self.send_response(303)
        self.send_header("Location", "/")
        self.end_headers()

    def _handle_reset_claimed(self):
        reset_claimed()
        self.send_response(303)
        self.send_header("Location", "/")
        self.end_headers()

    # Receives inventory snapshots from the browser extension. Browsers
    # always attach an Origin header websites can't fake, so requiring a
    # chrome-extension:// origin stops any open webpage from posting here.
    def _handle_twitch_status(self):
        if not self.headers.get("Origin", "").startswith("chrome-extension://"):
            self.send_response(403)
            self.end_headers()
            return

        length = int(self.headers.get("Content-Length", 0))
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            self.send_response(400)
            self.end_headers()
            return

        with state_lock:
            first = state["twitch_payload"] is None
            state["twitch_payload"] = payload
            state["twitch_synced_at"] = time.time()
            state["twitch_stale_logged"] = False

        if first:
            log_event("Browser extension connected — receiving Twitch drop inventory")

        # Wake the poll loop so it can switch streams right away instead of
        # waiting out its sleep (up to recheck_interval_minutes)
        if apply_twitch_payload() or first:
            control_event.set()

        self.send_response(204)
        self.end_headers()

    # The extension reports which leftover stream tabs it closed
    def _handle_tabs_closed(self):
        if not self.headers.get("Origin", "").startswith("chrome-extension://"):
            self.send_response(403)
            self.end_headers()
            return

        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            closed = body.get("channels", [])
            reason = body.get("reason") or "finished"
        except (ValueError, AttributeError):
            self.send_response(400)
            self.end_headers()
            return

        if closed:
            with state_lock:
                state["tabs_closed"] += len(closed)
                opened, total_closed = state["tabs_opened"], state["tabs_closed"]
            label = "duplicate" if reason == "duplicate" else "finished"
            log_event(
                f"Closed {len(closed)} {label} stream tab(s): {', '.join(closed)} "
                f"(tabs this session: {opened} opened, {total_closed} closed)"
            )

        self.send_response(204)
        self.end_headers()

    # The extension reports a stuck/buffering stream tab it reloaded (or
    # gave up reloading after too many attempts in a short window).
    def _handle_stream_health(self):
        if not self.headers.get("Origin", "").startswith("chrome-extension://"):
            self.send_response(403)
            self.end_headers()
            return

        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            channel = body["channel"]
            reason = body.get("reason") or "unknown"
            action = body["action"]
        except (ValueError, KeyError, AttributeError):
            self.send_response(400)
            self.end_headers()
            return

        record_stream_health_event(channel, reason, action)

        self.send_response(204)
        self.end_headers()

    def _handle_control(self):
        action = self.path.rsplit("/", 1)[-1]
        request_control(action)

        self.send_response(303)
        self.send_header("Location", self.headers.get("Referer", "/logs.html"))
        self.end_headers()

    def _handle_rivals_toggle(self):
        set_rivals_priority(self.path.endswith("rivals-on"))

        self.send_response(303)
        self.send_header("Location", self.headers.get("Referer", "/logs.html"))
        self.end_headers()

    def _serve_file(self, path, content_type, cache_seconds=None):
        try:
            mtime = os.path.getmtime(path)
        except FileNotFoundError:
            self.send_response(404)
            self.end_headers()
            return

        cached = _static_file_cache.get(path)
        if cached is not None and cached[0] == mtime:
            data = cached[1]
        else:
            with open(path, "rb") as f:
                data = f.read()
            _static_file_cache[path] = (mtime, data)

        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if cache_seconds:
            self.send_header("Cache-Control", f"max-age={cache_seconds}")
        self.end_headers()
        self.wfile.write(data)

    def _serve_json(self, data):
        body = json.dumps(data).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

# Picks who to watch: drops already in progress first (fewest minutes left
# wins, so a 98% drop gets finished before a fresh one is started), then
# unstarted drops in facepunch page order. Returns (name, link, minutes) or None.
def pick_best_streamer(streamers, completed, claimed, in_progress, config):
    best, best_key = None, None
    for index, (name, link, status, _team_id, _drop_type, _image) in enumerate(streamers):
        if status != "ONLINE" or name in completed or name in claimed:
            continue
        if name in in_progress:
            minutes = in_progress[name][1]
            key = (0, minutes, index)
        else:
            minutes = config["no_progress_wait_minutes"]
            key = (1, 0, index)
        if best_key is None or key < best_key:
            best, best_key = (name, link, minutes), key
    return best

# Finds the live Twitch Rivals broadcast, if any, so it can jump the queue
# ahead of whatever else is being watched. Returns (name, link) or None.
def pick_rivals_streamer(streamers, completed, claimed):
    for name, link, status, _team_id, drop_type, _image in streamers:
        if status == "ONLINE" and name not in completed and name not in claimed and _is_rivals_drop(drop_type):
            return name, link
    return None

# Folds a stuck/buffering stream report from the extension into state and
# logs it. Split out from the HTTP handler so it's testable without a server.
def record_stream_health_event(channel, reason, action):
    if action == "reload":
        with state_lock:
            state["stream_reloads"] += 1
            reloads = state["stream_reloads"]
        log_event(f"Stream tab for {channel} looked stuck ({reason}) — reloaded it (reloads this session: {reloads})")
    elif action == "give-up":
        log_event(f"Stream tab for {channel} still stuck ({reason}) after repeated reloads — leaving it, will recheck on next drop switch")

# Opens a streamer's tab and records it for the extension's tab cleanup
def _open_stream(name, link):
    webbrowser.open(link)
    with state_lock:
        state["opened_links"].add(link)
        state["tabs_opened"] += 1
        opened, closed = state["tabs_opened"], state["tabs_closed"]
    log_event(f"Opened stream tab for {name} (tabs this session: {opened} opened, {closed} closed)")

# Scrapes, auto-opens eligible streams, and keeps the dashboard updated
# Runs one scrape+render cycle and returns how long to sleep before the next
def run_poll_cycle():
        config = load_config()

        fetch_failed = False
        try:
            streamers, drop_types = get_streamer_links()
        except Exception as e:
            log_event(f"ERROR fetching streamer data from facepunch, retrying in {FETCH_RETRY_SECONDS}s: {e}")
            fetch_failed = True
            # Keep the last good list so one timeout doesn't empty the dashboard
            # or drop the stream being watched
            with state_lock:
                streamers, drop_types = list(state["streamers"]), dict(state["drop_types"])

        # Precomputed once per cycle so claim requests can do O(1) lookups
        # instead of scanning the full streamer list while holding the lock.
        team_by_name = {}
        members_by_team = {}
        for s in streamers:
            name_, team_id_ = s[0], s[3]
            team_by_name[name_] = team_id_
            members_by_team.setdefault(team_id_, set()).add(name_)

        with state_lock:
            state["streamers"] = list(streamers)
            state["drop_types"] = dict(drop_types)
            state["team_by_name"] = team_by_name
            state["members_by_team"] = members_by_team
            state["config"] = dict(config)
            payload = state["twitch_payload"]
            sync_age = time.time() - state["twitch_synced_at"]
            stale_logged = state["twitch_stale_logged"]
            if payload is not None and sync_age > TWITCH_STALE_SECONDS:
                state["twitch_stale_logged"] = True

        if payload is None:
            log_event("No Twitch inventory data yet — open the Twitch Drops Inventory tab with the browser extension installed")
        elif sync_age > TWITCH_STALE_SECONDS and not stale_logged:
            log_event(f"Twitch inventory data is {int(sync_age // 60)} min old — is the inventory tab still open?")

        completed, in_progress, auto_claimed, unmatched = match_twitch_payload(payload or {}, streamers, drop_types, config)
        merge_twitch_status(completed, in_progress, auto_claimed, unmatched)

        with state_lock:
            claimed = set(state["claimed"])
            watching = state["watching"]
            watch_until = state["watch_until"]

        just_elapsed = None
        if watching:
            # They may have gone offline (or gotten claimed elsewhere) well
            # before the watch timer runs out - drop the "watching" state
            # immediately instead of showing a stale status until it expires.
            current_status = next((s[2] for s in streamers if s[0] == watching), None)
            if current_status != "ONLINE" or watching in completed or watching in claimed:
                log_event(f"{watching} is no longer eligible (offline or claimed) — not watching anyone")
                watching = None
            elif time.time() >= watch_until:
                log_event(f"Done watching {watching} — watch window elapsed")
                just_elapsed = watching
                watching = None

        # Without inventory data every drop looks unclaimed, so hold off
        # opening streams until the extension's first snapshot arrives.
        if payload is not None:
            best = pick_best_streamer(streamers, completed, claimed, in_progress, config)
            rivals = pick_rivals_streamer(streamers, completed, claimed) if config["prioritize_twitch_rivals"] else None

            if rivals and rivals[0] != watching:
                # Twitch Rivals priority overrides whatever else is being
                # watched - it drops back to normal picking on its own once
                # the Rivals stream goes offline or its drop completes.
                name, link = rivals
                minutes = in_progress[name][1] if name in in_progress else config["no_progress_wait_minutes"]
                from_clause = f" from {watching}" if watching else ""
                log_event(f"Switching{from_clause} to {name} — Twitch Rivals is live, prioritizing ({link})")
                _open_stream(name, link)
                watching = name
                watch_until = time.time() + minutes * 60
            elif rivals:
                pass  # already watching the prioritized Rivals stream
            elif watching:
                # Drop a fresh drop for one that's already partway done - but
                # never hop between two partial drops, to avoid thrashing.
                if best and best[0] != watching and watching not in in_progress and best[0] in in_progress:
                    name, link, minutes = best
                    log_event(
                        f"Switching from {watching} to {name} — {name}'s drop is at "
                        f"{in_progress[name][0]} ({minutes} min left) ({link})"
                    )
                    _open_stream(name, link)
                    watching = name
                    watch_until = time.time() + minutes * 60
            elif best:
                name, link, minutes = best
                if name == just_elapsed:
                    # Still the best pick right after its own watch window ran
                    # out (e.g. a drop that's nearly done) - extend the same
                    # tab instead of opening a fresh one for the same channel.
                    log_event(f"Still best option — extending {name} for {minutes} more min ({link})")
                    watching = name
                    watch_until = time.time() + minutes * 60
                else:
                    progress = f"{in_progress[name][0]} done, " if name in in_progress else ""
                    log_event(f"Switching to {name} — {progress}watching for {minutes} min ({link})")
                    _open_stream(name, link)
                    watching = name
                    watch_until = time.time() + minutes * 60
            else:
                log_event("No eligible streamers online — waiting to recheck")

        with state_lock:
            state["watching"] = watching
            state["watch_until"] = watch_until
            claimed = set(state["claimed"])

        render_dashboard(streamers, completed, in_progress, watching, claimed, config)

        if fetch_failed:
            return FETCH_RETRY_SECONDS
        return 60 if watching else config["recheck_interval_minutes"] * 60

# Repeatedly runs poll cycles, respecting the Start/Pause/Stop controls
def poll_loop():
    while True:
        with state_lock:
            run_state = state["run_state"]

        if run_state != "running":
            # No timeout - request_control() already wakes us via
            # control_event.set() on any real Start/Pause/Stop transition.
            control_event.wait()
            control_event.clear()
            continue

        sleep_seconds = run_poll_cycle()
        control_event.wait(timeout=sleep_seconds)
        control_event.clear()


def main():
    log_event(f"Starting Rust Twitch Drops Watcher v{VERSION}...")

    try:
        config = load_config()
        log_event(
            f"Loaded config.json (recheck every {config['recheck_interval_minutes']}m, "
            f"no-progress wait {config['no_progress_wait_minutes']}m)"
        )
    except Exception as e:
        log_event(f"ERROR loading config.json, using defaults: {e}")
        config = dict(DEFAULT_CONFIG)

    try:
        loaded_claimed = load_claimed()
        claimed_error = None
    except Exception as e:
        loaded_claimed = set()
        claimed_error = e

    with state_lock:
        state["claimed"] = loaded_claimed
        claimed = set(state["claimed"])

    if claimed_error is not None:
        log_event(f"ERROR loading claimed.json, starting empty: {claimed_error}")
    else:
        log_event(f"Loaded {len(claimed)} previously claimed streamer(s)")

    log_event("Rendering initial dashboard...")
    render_dashboard([], set(), {}, None, claimed, config)

    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), DashboardHandler)
    except OSError as e:
        log_event(f"ERROR starting HTTP server on port {PORT}: {e}")
        raise
    threading.Thread(target=server.serve_forever, daemon=True).start()

    url = f"http://127.0.0.1:{PORT}/"
    log_event(f"Dashboard server listening at {url}")

    log_event("Running initial refresh before opening dashboard...")
    run_poll_cycle()

    webbrowser.open(url)
    log_event("Watcher started")

    poll_loop()


if __name__ == "__main__":
    main()
