#!/usr/bin/env python3
"""Poll an Untappd RSS feed and cross-post new checkins to Pixelfed."""
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import feedparser
import requests
from bs4 import BeautifulSoup

STATE_FILE = Path("state.json")
MAX_HISTORY = 100  # how many processed ids to remember, to avoid duplicate posts

UNTAPPD_RSS_URL = os.environ["UNTAPPD_RSS_URL"]
PIXELFED_INSTANCE = os.environ["PIXELFED_INSTANCE"].rstrip("/")
PIXELFED_TOKEN = os.environ["PIXELFED_TOKEN"]
VISIBILITY = os.environ.get("PIXELFED_VISIBILITY", "public")


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"seen_ids": []}


def checkin_num(entry_id):
    # checkin ids are monotonically increasing, so they double as a chronological sort key
    try:
        return int(entry_id.rstrip("/").rsplit("/", 1)[-1])
    except ValueError:
        return 0


def save_state(state):
    # sets are unordered, so a plain [-N:] slice would drop random ids, including
    # ones still in the feed (which then get reposted). Sort by id and drop the oldest.
    ids = sorted(set(state["seen_ids"]), key=checkin_num)
    state["seen_ids"] = ids[-MAX_HISTORY:]
    STATE_FILE.write_text(json.dumps(state, indent=2))


def extract_image_url(entry):
    if "media_content" in entry and entry.media_content:
        return entry.media_content[0]["url"]
    if "enclosures" in entry and entry.enclosures:
        return entry.enclosures[0]["href"]

    soup = BeautifulSoup(entry.get("summary", ""), "html.parser")
    img = soup.find("img")
    if not img or not img.get("src"):
        return None

    thumb_url = img["src"]
    # Untappd wraps the full-res image in a thumbnail cropper's url= param — unwrap it
    parsed = urlparse(thumb_url)
    qs = parse_qs(parsed.query)
    if "url" in qs:
        return qs["url"][0]
    return thumb_url


def clean_text(entry):
    raw_title = entry.get("title", "")
    match = re.match(r"^.*?is drinking an? (.+?) by\s+(.+?)(?: at (.+))?$", raw_title)

    if match:
        beer, brewery, location = match.groups()
        line = f"{beer.strip()} by {brewery.strip()}"
        if location and location.strip() != "Untappd at Home":
            line += f" at {location.strip()}"
    else:
        line = raw_title.strip()  # fallback if the title doesn't match the usual pattern

    link = entry.get("link", "")
    parts = [line]
    if link:
        parts.append(link)
        parts.append("🍻 #beer #untappd")
        
    return "\n".join(parts)


class PostUncertain(Exception):
    """The status request may have reached Pixelfed, so retrying could post twice."""


def post_to_pixelfed(image_url, status_text):
    headers = {"Authorization": f"Bearer {PIXELFED_TOKEN}"}

    img_resp = requests.get(image_url, timeout=30)
    img_resp.raise_for_status()

    media_resp = requests.post(
        f"{PIXELFED_INSTANCE}/api/v1/media",
        headers=headers,
        files={"file": ("checkin.jpg", img_resp.content)},
        timeout=60,
    )
    media_resp.raise_for_status()
    media_id = media_resp.json()["id"]

    try:
        status_resp = requests.post(
            f"{PIXELFED_INSTANCE}/api/v1/statuses",
            headers=headers,
            data={
                "status": status_text,
                "media_ids[]": media_id,
                "visibility": VISIBILITY,
            },
            timeout=30,
        )
        status_resp.raise_for_status()
    except requests.ConnectTimeout:
        raise  # never connected, so nothing was posted
    except requests.HTTPError as e:
        if e.response.status_code < 500:
            raise  # Pixelfed rejected it, so nothing was posted
        raise PostUncertain(e) from e
    except requests.RequestException as e:
        raise PostUncertain(e) from e


def main():
    state = load_state()
    seen = set(state["seen_ids"])

    feed = feedparser.parse(UNTAPPD_RSS_URL)
    if feed.bozo:
        print(f"Feed parse warning: {feed.bozo_exception}", file=sys.stderr)

    # no state file means a fresh setup: remember what's already there, post nothing
    if not STATE_FILE.exists():
        ids = [e.get("id", e.get("link")) for e in feed.entries]
        if ids:  # an empty or failed feed must not count as the first run
            save_state({"seen_ids": ids})
        print(f"First run: recorded {len(ids)} existing checkins, posted nothing.")
        return

    # deleting a checkin lets an older one slide back into the feed, so ignore
    # anything older than the oldest id we remember
    oldest = min(filter(None, map(checkin_num, seen)), default=0)

    # process oldest-first so posts land on Pixelfed in the right order
    new_entries = []
    for e in feed.entries:
        entry_id = e.get("id", e.get("link"))
        if entry_id not in seen and not 0 < checkin_num(entry_id) < oldest:
            new_entries.append(e)
    new_entries.reverse()

    if not new_entries:
        print("No new checkins.")
        return

    uncertain = False
    for entry in new_entries:
        entry_id = entry.get("id", entry.get("link"))
        image_url = extract_image_url(entry)
        text = clean_text(entry)

        if not image_url:
            print(f"Skipping (no image found): {text[:60]}")
            seen.add(entry_id)
            state["seen_ids"] = list(seen)
            save_state(state)
            continue

        try:
            post_to_pixelfed(image_url, text)
            print(f"Posted: {text[:60]}")
        except PostUncertain as e:
            # marked seen below: a missed post is better than a duplicate
            uncertain = True
            print(f"Unconfirmed, not retrying. Check Pixelfed for '{text[:60]}': {e}", file=sys.stderr)
        except requests.RequestException as e:
            print(f"Failed to post '{text[:60]}': {e}", file=sys.stderr)
            continue  # leave it unmarked so we retry next run

        # save right away, so a crash on a later entry can't lose this post's record
        seen.add(entry_id)
        state["seen_ids"] = list(seen)
        save_state(state)

    if uncertain:
        sys.exit(1)  # fail the run so it gets noticed


if __name__ == "__main__":
    main()
