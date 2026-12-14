#!/usr/bin/env python3
"""Regenerate the music card shown in README.md.

Reads the YouTube Music playlist that README.md links to and writes
assets/music-picks-{light,dark}.svg: the first four tracks of the playlist,
each with its cover, title and artist. Standard library only:

    python3 scripts/update_music.py [playlist id or URL] [output dir]

To change what the card shows, reorder the playlist, or point the README link
at another one. Tracks saved as songs come with their album cover; tracks saved
as videos show the middle of the video thumbnail instead.

Three sources, tried in this order:
  1. the YouTube Data API, when YOUTUBE_API_KEY is set;
  2. YouTube's playlist feed, which needs no key but answers 503 at times,
     so it is retried for about a minute;
  3. the playlist's web page for the order, plus oEmbed for each new track.
     This one only learns the channel a track is on, so tracks that are
     already on the card keep the title and artist recorded there.
If none works the script exits non-zero and leaves the existing card untouched.
"""
import base64
import html
import json
import os
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from update_activity import ASSETS, PAD, THEMES, WIDTH, Tile, measure

README = Path(__file__).resolve().parent.parent / "README.md"
API = "https://www.googleapis.com/youtube/v3/playlistItems?part=snippet&maxResults=15&playlistId={}&key={}"
FEED = "https://www.youtube.com/feeds/videos.xml?playlist_id={}"
PAGE = "https://www.youtube.com/playlist?list={}"
OEMBED = "https://www.youtube.com/oembed?format=json&url=https://www.youtube.com/watch?v={}"
FEED_WAITS = (3, 8, 15, 30)
NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015", "media": "http://search.yahoo.com/mrss/"}
COUNT, SIZE, GAP, TOP, HEIGHT = 4, 83, 10, 66, 214
# Titles can be in any script, so they are set in the reader's own fonts rather than the Inter outlines.
FONTS = "Inter,Pretendard,-apple-system,BlinkMacSystemFont,'Segoe UI','Apple SD Gothic Neo','Malgun Gothic','Noto Sans KR',sans-serif"

# What uploaders add around a song title: "[MV]", "(Official Video)", "M/V" and the like.
NOISE = r"official|m/?v\b|video|audio|lyrics?|visuali[sz]er|performance|live\b|가사|뮤직비디오|뮤비"
LEAD = re.compile(rf"^\s*[\[【(][^\]】)]*(?:{NOISE})[^\]】)]*[\]】)]\s*", re.I)
TAIL_GROUP = re.compile(rf"\s*[\[【(][^\[\]【】()]*(?:{NOISE})[^\[\]【】()]*[\]】)]\s*$", re.I)
TAIL_WORDS = re.compile(r"\s+(?:official\s+)?(?:music\s+video|lyric\s+video|m/?v|video|audio|visuali[sz]er)\s*$", re.I)
QUOTED = re.compile(r"^(.+?)\s*['‘“\"「『](.+)['’”\"」』]$")
OPEN_QUOTES, CLOSE_QUOTES = "'‘“\"「『", "'’”\"」』"


# ---------------------------------------------------------------- data

def fetch(url, waits=(2, 5)):
    """GET `url`, trying again after each pause in `waits` (seconds) before giving up."""
    for pause in (*waits, None):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "profile-music-card"})
            with urllib.request.urlopen(req, timeout=30) as res:
                return res.read()
        except Exception as exc:  # noqa: BLE001 - retried, then reported by the caller
            if pause is None:
                raise
            print(f"retrying in {pause}s: {exc}", file=sys.stderr)
            time.sleep(pause)


def playlist_id(argument=""):
    """The playlist to draw: the command-line argument (an id or a URL) if given, else the one README.md links to."""
    if re.fullmatch(r"[\w-]+", argument.strip()):
        return argument.strip()
    pattern = r"[?&]list=([\w-]+)" if argument else r"music\.youtube\.com/playlist\?list=([\w-]+)"
    m = re.search(pattern, argument or README.read_text(encoding="utf-8"))
    if not m:
        sys.exit("error: no music.youtube.com/playlist?list=... link found; card left unchanged")
    return m.group(1)


def clean(text):
    return re.sub(r"\s+", " ", re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text or "")).strip()


def unquote(text):
    if len(text) > 2 and text[0] in OPEN_QUOTES and text[-1] in CLOSE_QUOTES:
        return text[1:-1].strip()
    return text


def split_video_title(title, channel):
    """Best guess at (title, artist) for a track saved as a video, e.g. "[MV] Artist - Song (Official Video)"."""
    text = LEAD.sub("", title)
    while True:
        shorter = TAIL_WORDS.sub("", TAIL_GROUP.sub("", text))
        if shorter == text or not shorter:
            break
        text = shorter
    for sep in (" - ", " – ", " — ", " _ ", " | "):
        artist, found, song = text.partition(sep)
        if found and artist.strip() and song.strip():
            return unquote(song.strip()), artist.strip()
    m = QUOTED.match(text)
    if m:
        return m.group(2).strip(), m.group(1).strip()
    return text or title, re.sub(r"\s*(?:- Topic|VEVO|Official)$", "", channel).strip()


def describe(video, title, channel, about):
    """(video id, title, artist) from what both sources report about a playlist entry."""
    video, title, channel = clean(video), clean(title), clean(channel)
    about = about or ""
    credits = clean(about.split("\n\n")[1]) if about.startswith("Provided to YouTube by") and "\n\n" in about else ""
    if credits.startswith(title + " · "):  # a song: the second paragraph reads "Title · Artist · Artist"
        return video, title, credits[len(title) + 3:].split(" · ")[0]  # the caption has room for the lead artist only
    if channel.endswith(" - Topic"):
        return video, title, channel[:-8]
    return (video, *split_video_title(title, channel))


def parse_feed(xml_bytes):
    """Tracks in playlist order from the Atom feed."""
    return [describe(e.findtext("yt:videoId", "", NS), e.findtext("a:title", "", NS), e.findtext("a:author/a:name", "", NS),
                     e.findtext("media:group/media:description", "", NS))
            for e in ET.fromstring(xml_bytes).findall("a:entry", NS)]


def parse_api(payload):
    """Tracks in playlist order from a playlistItems response; private and deleted entries have no owner and are skipped."""
    snippets = [item.get("snippet", {}) for item in payload.get("items", [])]
    return [describe(s.get("resourceId", {}).get("videoId"), s.get("title"), s["videoOwnerChannelTitle"], s.get("description"))
            for s in snippets if s.get("videoOwnerChannelTitle")]


def parse_page(page):
    """Video ids in playlist order from the playlist's web page."""
    data = json.loads(re.search(r"var ytInitialData = (\{.*?\});</script>", page, re.S).group(1))
    videos = []

    def walk(node):
        if isinstance(node, dict):
            lockup, legacy = node.get("lockupViewModel"), node.get("playlistVideoRenderer")
            if isinstance(lockup, dict) and lockup.get("contentType") == "LOCKUP_CONTENT_TYPE_VIDEO":
                videos.append(lockup.get("contentId"))
            elif isinstance(legacy, dict):
                videos.append(legacy.get("videoId"))
            else:
                for child in node.values():
                    walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(data.get("contents"))
    return [video for video in videos if video]


def from_page(playlist, known):
    tracks = []
    for video in parse_page(fetch(PAGE.format(playlist)).decode("utf-8", "replace")):
        if len(tracks) == COUNT:
            break
        try:
            if video in known:
                tracks.append((video, *known[video]))
            else:
                about = json.loads(fetch(OEMBED.format(video)))
                tracks.append(describe(video, about["title"], about["author_name"], ""))
        except Exception as exc:  # noqa: BLE001 - a private or deleted entry: take the next one
            print(f"warning: skipping {video}: {exc}", file=sys.stderr)
    return tracks


def known_tracks(card):
    """{video id: (title, artist)} as recorded in the <metadata> of an existing card."""
    try:
        found = re.search(r"<metadata>(.*?)</metadata>", card.read_text(encoding="utf-8"), re.S)
        return {video: (title, artist) for video, title, artist in json.loads(html.unescape(found.group(1)))}
    except Exception:  # noqa: BLE001 - no card yet, or one from before the record was kept
        return {}


def load_tracks(playlist, known):
    key = os.environ.get("YOUTUBE_API_KEY")
    sources = [("YouTube Data API", lambda: parse_api(json.loads(fetch(API.format(playlist, key)))))] if key else []
    sources.append(("playlist feed", lambda: parse_feed(fetch(FEED.format(playlist), FEED_WAITS))))
    sources.append(("playlist page", lambda: from_page(playlist, known)))
    for name, load in sources:
        try:
            tracks = [t for t in load() if t[0] and t[1]]
            if not tracks:
                raise ValueError("no tracks listed")
            print(f"playlist: read from the {name}")
            return tracks[:COUNT]
        except Exception as exc:  # noqa: BLE001 - any failure means "try the next source"
            print(f"warning: {name} failed: {exc}", file=sys.stderr)
    sys.exit(f"error: could not read playlist {playlist}; card left unchanged")


def load_cover(video):
    """The 320x180 thumbnail as a data URI; a song's cover is the square in its middle."""
    try:
        data = fetch(f"https://i.ytimg.com/vi/{video}/mqdefault.jpg")
        if data[:2] != b"\xff\xd8":
            raise ValueError("not a JPEG")
        return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")
    except Exception as exc:  # noqa: BLE001 - the card still draws, with an empty sleeve
        print(f"warning: no cover for {video}: {exc}", file=sys.stderr)
        return ""


# ---------------------------------------------------------------- drawing

class MusicTile(Tile):
    CSS = Tile.CSS + (".rise{animation:rise .9s cubic-bezier(.16,1,.3,1) backwards}"
                      "@keyframes rise{from{opacity:0;transform:translateY(10px)}}"
                      ".cap{animation:fade .7s ease-out backwards}")


def render(tracks, theme, dark):
    listing = "; ".join(f"{title} by {artist}" if artist else title for _, title, artist, _ in tracks)
    note = "YouTube Music"
    tile = MusicTile(theme, HEIGHT, "Music picks", f"Tracks I recommend: {listing}.", "Music picks", note)
    mark = WIDTH - PAD - measure(note, "text", 13) - 13
    tile.add(f'<path d="M{mark:.2f} 33.8v9l7.5-4.5z" fill="{theme["accent"]}"/>')
    # A long caption fades out just past its cover, well short of the next caption.
    tile.clips.append('<linearGradient id="fd"><stop offset="0" stop-color="#fff"/><stop offset=".84" stop-color="#fff"/>'
                      '<stop offset="1" stop-color="#000"/></linearGradient>'
                      '<filter id="sh" x="-40%" y="-40%" width="180%" height="180%"><feGaussianBlur stdDeviation="5"/></filter>')
    for i, (_, title, artist, cover) in enumerate(tracks):
        x, y = PAD + i * (SIZE + GAP), TOP
        tile.clips.append(f'<clipPath id="c{i}"><rect x="{x}" y="{y}" width="{SIZE}" height="{SIZE}" rx="12"/></clipPath>'
                          f'<mask id="m{i}" maskUnits="userSpaceOnUse" x="{x}" y="{y + SIZE}" width="{SIZE + 5}" height="48">'
                          f'<rect x="{x}" y="{y + SIZE}" width="{SIZE + 5}" height="48" fill="url(#fd)"/></mask>')
        art = (f'<image href="{cover}" x="{x}" y="{y}" width="{SIZE}" height="{SIZE}" preserveAspectRatio="xMidYMid slice" '
               f'clip-path="url(#c{i})"/>' if cover else
               f'<rect x="{x}" y="{y}" width="{SIZE}" height="{SIZE}" rx="12" fill="{theme["hair"]}"/>')
        tile.add(f'<g class="rise" style="animation-delay:{i * 90}ms">'
                 f'<rect x="{x + 3}" y="{y + 7}" width="{SIZE - 6}" height="{SIZE - 6}" rx="12" fill="#000" '
                 f'opacity="{0.5 if dark else 0.2}" filter="url(#sh)"/>{art}'
                 f'<rect x="{x + 0.5}" y="{y + 0.5}" width="{SIZE - 1}" height="{SIZE - 1}" rx="11.5" fill="none" '
                 f'stroke="{theme["ink"]}" stroke-opacity=".1"/></g>')
        tile.add(f'<g class="cap" style="animation-delay:{i * 90 + 300}ms" mask="url(#m{i})" font-family="{FONTS}">'
                 f'<text x="{x}" y="{y + SIZE + 20}" font-size="12.5" font-weight="600" fill="{theme["ink"]}">{html.escape(title)}</text>'
                 f'<text x="{x}" y="{y + SIZE + 37}" font-size="11.5" fill="{theme["mute"]}">{html.escape(artist)}</text></g>')
    # Kept for the next run: the page source cannot tell the artist as well as the others (see known_tracks).
    record = html.escape(json.dumps([[video, title, artist] for video, title, artist, _ in tracks], ensure_ascii=False))
    return tile.svg().replace("</desc>", f"</desc><metadata>{record}</metadata>", 1)


def main():
    playlist = playlist_id(sys.argv[1] if len(sys.argv) > 1 else "")
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else ASSETS
    known = known_tracks(out / "music-picks-light.svg")
    tracks = [(video, title, artist, load_cover(video)) for video, title, artist in load_tracks(playlist, known)]
    out.mkdir(parents=True, exist_ok=True)
    for name, theme in THEMES.items():
        (out / f"music-picks-{name}.svg").write_text(render(tracks, theme, name == "dark"), encoding="utf-8", newline="\n")
    for _, title, artist, cover in tracks:
        print(f'{title} - {artist}{"" if cover else " (no cover)"}')


if __name__ == "__main__":
    main()
