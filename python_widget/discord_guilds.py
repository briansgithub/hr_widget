"""Persistence and discovery helpers for per-server BPMsworth Discord settings.

Stores enabled guild IDs as a JSON array of string IDs in ``guild_settings.json``
so the file stays compatible with existing desktop and Android guild ID sets.
When the settings file does not exist yet, all discovered servers default to
enabled; once saved (including an empty ``[]`` list), only listed server IDs
receive live BPM nickname updates and all others stay named ``BPMsworth``.
"""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

DEFAULT_GUILD_SETTINGS_PATH = Path(__file__).resolve().parent / "guild_settings.json"
DISCORD_GUILDS_API_URL = "https://discord.com/api/v10/users/@me/guilds"
DEFAULT_NICKNAME = "BPMsworth"


@dataclass(frozen=True)
class DiscordGuildEntry:
    id: str
    name: str
    enabled: bool
    discovered: bool = True


def _normalize_guild_id(guild_id) -> str:
    text = str(guild_id).strip()
    return text


def is_valid_guild_id(guild_id) -> bool:
    text = _normalize_guild_id(guild_id)
    return text.isdigit() and 15 <= len(text) <= 22


class DiscordGuildSettings:
    """Thread-safe store for enabled Discord guild IDs and discovered server names."""

    def __init__(
        self,
        path: Path | str = DEFAULT_GUILD_SETTINGS_PATH,
        *,
        device_name: str | None = None,
    ):
        self.path = Path(path)
        self.meta_path = self.path.with_suffix(".meta.json")
        self._default_source = (device_name or socket.gethostname() or "desktop").strip() or "desktop"
        self._lock = threading.RLock()
        self._configured = False
        self._enabled_ids: set[str] = set()
        self._known_guilds: dict[str, str] = {}
        self._revision: int = 0
        self._source: str = ""
        self.load()

    @property
    def configured(self) -> bool:
        with self._lock:
            return self._configured

    @property
    def enabled_ids(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._enabled_ids)

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    @property
    def source(self) -> str:
        with self._lock:
            return self._source

    def _atomic_write_text(self, target: Path, payload: str) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=str(target.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _load_meta_locked(self) -> tuple[int, str] | None:
        if not self.meta_path.is_file():
            return None
        try:
            raw = json.loads(self.meta_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(raw, dict):
            return None
        rev = raw.get("revision")
        src = raw.get("source")
        if type(rev) is int and rev >= 0 and isinstance(src, str):
            return (rev, src)
        return None

    def _save_meta_locked(self) -> None:
        payload = json.dumps(
            {"revision": self._revision, "source": self._source},
            indent=2,
        ) + "\n"
        try:
            self._atomic_write_text(self.meta_path, payload)
        except Exception as exc:
            print(f"[discord guilds] Failed to write {self.meta_path.name}: {exc}")

    def _bump_revision_locked(self) -> None:
        now_ms = int(time.time() * 1000)
        self._revision = max(now_ms, self._revision + 1)
        self._source = self._default_source

    def load(self) -> None:
        with self._lock:
            if not self.path.is_file():
                self._configured = False
                self._enabled_ids = set()
                self._revision = 0
                self._source = ""
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception as exc:
                print(f"[discord guilds] Failed to read {self.path.name}: {exc}")
                self._configured = False
                self._enabled_ids = set()
                self._revision = 0
                self._source = ""
                return

            if not isinstance(raw, list):
                print(
                    f"[discord guilds] Ignoring unexpected format in {self.path.name} "
                    f"(expected JSON list, got {type(raw).__name__})"
                )
                self._configured = False
                self._enabled_ids = set()
                self._revision = 0
                self._source = ""
                return

            self._enabled_ids = {
                normalized
                for item in raw
                if (normalized := _normalize_guild_id(item))
            }
            self._configured = True
            meta = self._load_meta_locked()
            if meta is not None:
                self._revision, self._source = meta
            else:
                try:
                    mtime_ms = int(self.path.stat().st_mtime * 1000)
                except OSError:
                    mtime_ms = 1
                self._revision = max(1, mtime_ms)
                self._source = self._default_source

    def save(self) -> None:
        with self._lock:
            payload = json.dumps(sorted(self._enabled_ids), indent=2) + "\n"
            self._atomic_write_text(self.path, payload)
            self._save_meta_locked()

    def sync_snapshot(self) -> dict:
        with self._lock:
            return {
                "configured": self._configured,
                "enabled_ids": sorted(self._enabled_ids),
                "revision": self._revision,
                "source": self._source,
            }

    def apply_remote_sync(
        self,
        configured: bool,
        enabled_ids: Iterable[str],
        revision: int,
        source: str,
    ) -> bool:
        """Apply a newer guild setting received from a linked peer.

        Returns ``True`` when the incoming version supersedes local state.
        """
        if type(revision) is not int or revision < 0 or not isinstance(source, str):
            return False
        normalized_ids = {
            normalized
            for item in enabled_ids
            if isinstance(item, str) and (normalized := _normalize_guild_id(item))
        }
        with self._lock:
            if (revision, source) <= (self._revision, self._source):
                return False
            self._configured = bool(configured)
            self._enabled_ids = normalized_ids if self._configured else set()
            self._revision = revision
            self._source = source
            if self._configured:
                self.save()
            else:
                self._save_meta_locked()
            return True

    def is_enabled(self, guild_id) -> bool:
        gid = _normalize_guild_id(guild_id)
        if not gid:
            return False
        with self._lock:
            if not self._configured:
                return True
            return gid in self._enabled_ids

    def desired_nickname(self, guild_id, bpm: int) -> str:
        if bpm > 0 and self.is_enabled(guild_id):
            return f"{int(bpm)} BPM"
        return DEFAULT_NICKNAME

    def update_known_guilds(self, guilds: Iterable, *, replace: bool = True) -> None:
        parsed: dict[str, str] = {}
        for item in guilds:
            if isinstance(item, tuple) and len(item) == 2:
                gid, name = item
            elif isinstance(item, dict):
                gid, name = item.get("id", ""), item.get("name", "")
            else:
                gid = getattr(item, "id", "")
                name = getattr(item, "name", "")
            gid_str = _normalize_guild_id(gid)
            if not gid_str:
                continue
            name_str = str(name).strip() or f"Server {gid_str}"
            parsed[gid_str] = name_str

        with self._lock:
            if replace:
                self._known_guilds = parsed
            else:
                self._known_guilds.update(parsed)

    def set_enabled(self, guild_id, enabled: bool) -> bool:
        gid = _normalize_guild_id(guild_id)
        if not gid:
            raise ValueError("guild_id must be non-empty")
        enabled_bool = bool(enabled)
        with self._lock:
            if not self._configured:
                # Preserve default-on behavior for every other already-discovered server
                # when the user toggles a single server for the first time.
                self._enabled_ids = set(self._known_guilds.keys())
                self._configured = True
            if enabled_bool:
                self._enabled_ids.add(gid)
            else:
                self._enabled_ids.discard(gid)
            self._bump_revision_locked()
            self.save()
            return enabled_bool

    def set_all(self, enabled: bool, guild_ids: Sequence[str] | None = None) -> None:
        enabled_bool = bool(enabled)
        with self._lock:
            if guild_ids is not None:
                target_ids = {
                    normalized
                    for item in guild_ids
                    if (normalized := _normalize_guild_id(item))
                }
            else:
                target_ids = set(self._known_guilds.keys()) | set(self._enabled_ids)

            self._configured = True
            if enabled_bool:
                self._enabled_ids.update(target_ids)
            else:
                self._enabled_ids.difference_update(target_ids)
            self._bump_revision_locked()
            self.save()

    def remove_saved_id(self, guild_id) -> None:
        gid = _normalize_guild_id(guild_id)
        with self._lock:
            if not self._configured:
                self._enabled_ids = set(self._known_guilds.keys())
                self._configured = True
            self._enabled_ids.discard(gid)
            self._bump_revision_locked()
            self.save()

    def list_entries(self) -> list[DiscordGuildEntry]:
        with self._lock:
            all_ids = set(self._known_guilds.keys()) | set(self._enabled_ids)
            entries = []
            for gid in all_ids:
                discovered = gid in self._known_guilds
                name = self._known_guilds.get(gid) or f"Server {gid}"
                enabled = True if not self._configured else (gid in self._enabled_ids)
                entries.append(
                    DiscordGuildEntry(
                        id=gid,
                        name=name,
                        enabled=enabled,
                        discovered=discovered,
                    )
                )
            entries.sort(key=lambda entry: (not entry.discovered, entry.name.casefold(), entry.id))
            return entries

    def summary_counts(self) -> tuple[int, int | None]:
        """Return ``(enabled_count, total_known_count)``.

        ``total_known_count`` is ``None`` when no servers have been discovered yet.
        """
        with self._lock:
            if self._known_guilds:
                total = len(self._known_guilds)
                if not self._configured:
                    return (total, total)
                enabled = sum(1 for gid in self._known_guilds if gid in self._enabled_ids)
                return (enabled, total)
            if self._configured:
                return (len(self._enabled_ids), None)
            return (0, None)


def fetch_discord_guilds_rest(token: str | None, timeout: float = 8.0) -> list[tuple[str, str]]:
    """Fetch the bot's joined Discord guilds via REST without opening a gateway session."""
    if not token or token == "YOUR_BOT_TOKEN_HERE":
        return []
    req = urllib.request.Request(
        DISCORD_GUILDS_API_URL,
        headers={
            "Authorization": f"Bot {token.strip()}",
            "User-Agent": "BPMsworth-HR-Widget/1.0",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, list):
        return []
    guilds: list[tuple[str, str]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        gid = _normalize_guild_id(item.get("id", ""))
        name = str(item.get("name", "")).strip()
        if gid:
            guilds.append((gid, name or f"Server {gid}"))
    return guilds
