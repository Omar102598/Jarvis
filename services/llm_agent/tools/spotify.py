"""Spotify control tool for JARVIS — play/pause/skip/search/volume via Web API,
with DEVICE TARGETING so music can be sent to a specific room's speaker.

Any Spotify Connect device (the Mac app, Sonos speakers, TVs…) shows up in
GET /me/player/devices by name — so "play jazz in the living room" resolves the
device by fuzzy name match and targets playback there. This is the multi-room
path: when Sonos speakers arrive they appear here automatically, no new code.

Requires a Spotify app and a stored refresh token (playback control needs
Spotify Premium):
    SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, SPOTIFY_REFRESH_TOKEN
"""

import base64
import os
from typing import Optional

import aiohttp
from langchain_core.tools import tool

CLIENT_ID = os.environ.get("SPOTIFY_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET", "")
REFRESH_TOKEN = os.environ.get("SPOTIFY_REFRESH_TOKEN", "")

_API = "https://api.spotify.com/v1"


def _set_media_flag(playing: bool) -> None:
    """Track that music is playing (jarvis:media:playing) so the STT skips the
    open-mic follow-up window — otherwise the mic hears the speakers, Whisper
    transcribes lyrics as commands, and Jarvis talks to the music in a loop.
    Wake word still works during playback. Never raises."""
    try:
        import redis as _redis_mod
        r = _redis_mod.Redis(host=os.environ.get("REDIS_HOST", "redis"),
                             decode_responses=True)
        if playing:
            r.set("jarvis:media:playing", "spotify", ex=3 * 3600)
        else:
            r.delete("jarvis:media:playing")
    except Exception:
        pass


async def _access_token(session: aiohttp.ClientSession) -> Optional[str]:
    auth = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    async with session.post(
        "https://accounts.spotify.com/api/token",
        headers={"Authorization": f"Basic {auth}"},
        data={"grant_type": "refresh_token", "refresh_token": REFRESH_TOKEN},
    ) as resp:
        if resp.status != 200:
            return None
        return (await resp.json()).get("access_token")


async def _get_devices(session, headers) -> list[dict]:
    """All Spotify Connect devices visible to the account (Mac, Sonos, TV…)."""
    try:
        async with session.get(f"{_API}/me/player/devices", headers=headers) as resp:
            if resp.status != 200:
                return []
            return (await resp.json()).get("devices", []) or []
    except Exception:
        return []


def _match_device(devices: list[dict], name: str) -> Optional[dict]:
    """Fuzzy-match a device by name ('living room' → 'Living Room Era 100')."""
    n = name.lower().strip()
    if not n:
        return None
    for d in devices:
        if d.get("name", "").lower() == n:
            return d
    for d in devices:
        if n in d.get("name", "").lower():
            return d
    # loose word-overlap ("living room speaker" matches "Living Room")
    words = set(n.split())
    for d in devices:
        if words & set(d.get("name", "").lower().split()):
            return d
    return None


_WRAPPED_WORDS = ("wrapped", "top songs", "top tracks")


def _is_playlist_query(query: str) -> bool:
    q = query.lower()
    return "playlist" in q or any(w in q for w in _WRAPPED_WORDS)


def _playlist_name(query: str) -> tuple[str, bool]:
    """The playlist name to look for, and whether it's a Wrapped request.

    Spotify names the Wrapped playlist "Your Top Songs <year>"; nobody says
    that, they say "my 2026 Wrapped". No year means this year's.
    """
    import re
    from datetime import datetime
    q = query.lower()
    if any(w in q for w in _WRAPPED_WORDS):
        m = re.search(r"\b(20\d\d)\b", q)
        return f"your top songs {m.group(1) if m else datetime.now().year}", True
    q = re.sub(r"\b(my|the|playlist|on shuffle|shuffled?)\b", " ", q)
    return " ".join(q.split()) or query, False


async def _library_playlists(session, headers) -> Optional[list[dict]]:
    """The user's own and followed playlists. None if the token lacks the
    playlist-read scope (403) — then re-run scripts/spotify_auth.py."""
    out, url = [], f"{_API}/me/playlists?limit=50"
    while url and len(out) < 500:
        async with session.get(url, headers=headers) as resp:
            if resp.status != 200:
                return None if not out else out
            data = await resp.json()
        out += [p for p in data.get("items", []) if p]
        url = data.get("next")
    return out


async def _find_playlist(session, headers, query: str) -> tuple[Optional[dict], str]:
    """(playlist, note). Looks in the user's library first; search is only a
    fallback, and never for Wrapped: search returns other users' look-alikes
    ("Your top songs 2026 (Predictions)") and played one instead."""
    name, wrapped = _playlist_name(query)
    lib = await _library_playlists(session, headers)
    if lib:
        for exact in (True, False):
            for p in lib:
                pn = (p.get("name") or "").lower()
                if (pn == name) if exact else (name in pn):
                    return p, ""
    if wrapped:
        if lib is None:
            return None, ("I can't read your playlists yet: Jarvis's Spotify "
                          "sign-in lacks the playlist permission. Re-run "
                          "scripts/spotify_auth.py on the Mac to add it.")
        return None, (f"'{name.title()}' isn't in your Spotify library. Open "
                      "Wrapped in the Spotify app and save that playlist, then ask again.")
    async with session.get(f"{_API}/search", headers=headers,
                           params={"q": name, "type": "playlist", "limit": 5}) as resp:
        data = await resp.json()
    items = [i for i in data.get("playlists", {}).get("items", []) if i]
    return (items[0], "") if items else (None, f"Couldn't find a playlist for '{query}'.")


async def _set_shuffle(session, headers, on: bool, dev_params: dict) -> bool:
    async with session.put(f"{_API}/me/player/shuffle", headers=headers,
                           params={"state": "true" if on else "false", **dev_params}) as resp:
        return resp.status in (200, 204)


def _fmt_devices(devices: list[dict]) -> str:
    if not devices:
        return ("No Spotify Connect devices found — open Spotify on a device "
                "(or power on a speaker) so it registers.")
    lines = []
    for d in devices:
        mark = "▶" if d.get("is_active") else "•"
        vol = d.get("volume_percent")
        lines.append(f"{mark} {d.get('name','?')} ({d.get('type','?').lower()}"
                     + (f", vol {vol}%" if vol is not None else "") + ")")
    return "Spotify devices:\n" + "\n".join(lines)


@tool
async def spotify_control(action: str, query: str = "", device: str = "",
                          shuffle: bool = False) -> str:
    """Control Spotify playback, optionally on a specific device/room speaker.

    Args:
        action: 'play', 'pause', 'next', 'previous', 'search_play', 'devices'
            (list available speakers/devices), 'transfer' (move current playback
            to a device), 'volume' (set volume; put the percent in query),
            'shuffle' (put 'on' or 'off' in query), or 'repeat' (put 'track',
            'context' or 'off' in query -- 'track' loops the current song,
            which is what sleep mode uses).
        query: For 'search_play': what to play — a track/artist ('Daft Punk'),
            or include the word 'playlist' for one of the user's playlists
            ('workout playlist'). "My Wrapped" / "my 2026 Wrapped" / "my top
            songs" plays the user's Wrapped playlist (Your Top Songs <year>).
            For 'volume': the percent, e.g. '40'.
        device: Optional device/room name to target ('living room', 'Mac',
            'kitchen') — fuzzy-matched against available Spotify Connect
            devices. Empty = whatever device is currently active.
        shuffle: For 'search_play' of a playlist: True to play it shuffled
            ("on shuffle"), starting from a random track.
    """
    if not (CLIENT_ID and CLIENT_SECRET and REFRESH_TOKEN):
        return "Spotify is not configured. Set SPOTIFY_CLIENT_ID/SECRET/REFRESH_TOKEN."

    action = action.lower().strip()
    async with aiohttp.ClientSession() as session:
        token = await _access_token(session)
        if not token:
            return "Could not authenticate with Spotify (check refresh token)."
        headers = {"Authorization": f"Bearer {token}"}

        # Resolve the target device once, if one was named.
        target = None
        if device.strip() or action in ("devices", "transfer"):
            devices = await _get_devices(session, headers)
            if action == "devices":
                return _fmt_devices(devices)
            if device.strip():
                target = _match_device(devices, device)
                if target is None:
                    names = ", ".join(d.get("name", "?") for d in devices) or "none"
                    return (f"No Spotify device matching '{device}'. "
                            f"Available: {names}.")
        dev_params = {"device_id": target["id"]} if target else {}

        try:
            if action == "transfer":
                if not target:
                    return "Which device should I move the music to?"
                async with session.put(
                    f"{_API}/me/player", headers=headers,
                    json={"device_ids": [target["id"]], "play": True},
                ) as resp:
                    if resp.status in (200, 204):
                        _set_media_flag(True)
                        return f"Moved playback to {target['name']}."
                    return f"Couldn't transfer playback ({resp.status})."

            if action == "repeat":
                mode = (query or "track").strip().lower()
                if mode not in ("track", "context", "off"):
                    return "Repeat mode must be 'track', 'context' or 'off'."
                async with session.put(
                    f"{_API}/me/player/repeat", headers=headers,
                    params={"state": mode, **dev_params},
                ) as resp:
                    if resp.status in (200, 204):
                        return f"Repeat set to {mode}."
                    return f"Couldn't set repeat ({resp.status}) — is a device active?"

            if action == "shuffle":
                on = (query or "on").strip().lower() not in ("off", "false", "no")
                if await _set_shuffle(session, headers, on, dev_params):
                    return f"Shuffle {'on' if on else 'off'}."
                return "Couldn't change shuffle — is a device active?"

            if action == "volume":
                try:
                    pct = max(0, min(100, int(float(query.strip().rstrip("%")))))
                except (ValueError, AttributeError):
                    return "Give me a volume percent, e.g. '40'."
                async with session.put(
                    f"{_API}/me/player/volume", headers=headers,
                    params={"volume_percent": pct, **dev_params},
                ) as resp:
                    if resp.status in (200, 204):
                        where = f" on {target['name']}" if target else ""
                        return f"Volume set to {pct}%{where}."
                    return f"Couldn't set volume ({resp.status})."

            if action == "play":
                async with session.put(f"{_API}/me/player/play", headers=headers,
                                       params=dev_params) as resp:
                    where = f" on {target['name']}" if target else ""
                    if resp.status in (200, 204):
                        _set_media_flag(True)
                        return f"Resumed playback{where}."
                    return f"Couldn't resume ({resp.status}) — is a device active?"
            if action == "pause":
                await session.put(f"{_API}/me/player/pause", headers=headers,
                                  params=dev_params)
                _set_media_flag(False)
                return "Paused."
            if action == "next":
                await session.post(f"{_API}/me/player/next", headers=headers,
                                   params=dev_params)
                return "Skipped to next track."
            if action == "previous":
                await session.post(f"{_API}/me/player/previous", headers=headers,
                                   params=dev_params)
                return "Went to previous track."

            if action == "search_play":
                if not query:
                    return "What should I play?"
                want_playlist = _is_playlist_query(query)
                if want_playlist:
                    item, note = await _find_playlist(session, headers, query)
                    if not item:
                        return note
                    body = {"context_uri": item["uri"]}
                    total = ((item.get("tracks") or item.get("items") or {}).get("total") or 0)
                    if shuffle and total > 1:
                        import random
                        body["offset"] = {"position": random.randrange(total)}
                else:
                    async with session.get(
                        f"{_API}/search", headers=headers,
                        params={"q": query, "type": "track", "limit": 3},
                    ) as resp:
                        data = await resp.json()
                    items = [i for i in data.get("tracks", {}).get("items", []) if i]
                    if not items:
                        return f"Couldn't find anything for '{query}'."
                    item = items[0]
                    body = {"uris": [item["uri"]]}
                async with session.put(
                    f"{_API}/me/player/play", headers=headers,
                    params=dev_params, json=body,
                ) as resp:
                    if resp.status in (200, 204):
                        _set_media_flag(True)
                        where = f" on {target['name']}" if target else ""
                        if want_playlist:
                            # After play: shuffle needs a device that's active.
                            shuf = ""
                            if shuffle:
                                ok = await _set_shuffle(session, headers, True, dev_params)
                                shuf = " on shuffle" if ok else " (couldn't turn shuffle on)"
                            return f"Playing the playlist {item['name']}{where}{shuf}."
                        artist = item["artists"][0]["name"]
                        return f"Playing {item['name']} by {artist}{where}."
                    if resp.status == 404:
                        return ("Found it, but no active device — say the room "
                                "name ('…in the living room') or open Spotify "
                                "somewhere first.")
                    return f"Found it, but playback failed ({resp.status})."

            return (f"Unknown action '{action}'. Use play, pause, next, previous, "
                    "search_play, devices, transfer, volume, shuffle, repeat.")
        except Exception as exc:
            return f"Spotify control failed: {exc}"
