"""Local-network and Tailscale sync link between this desktop widget and a
companion device (e.g. the Android app), so both can share one Fitbit's live
heart rate.

The Fitbit only accepts one active BLE GATT subscriber at a time, so instead
of both apps racing to connect over Bluetooth, whichever app actually holds
the live connection ("HOST") relays BPM readings to the other ("MIRROR")
over Wi-Fi/LAN or Tailscale. Peers are found via mDNS (across all active LAN
interfaces), Tailscale peer discovery, and remembered peer endpoints exchanged
during handshake; the actual data channel is a small JSON-over-WebSocket
protocol.

Only one peer link is supported at a time (this is a pairwise phone<->laptop
feature, not a general fan-out).
"""
import asyncio
import ipaddress
import json
import os
import secrets
import shutil
import socket
import subprocess
import time

import ifaddr
from zeroconf import InterfaceChoice, ServiceInfo, ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf
import websockets
from websockets.exceptions import ConnectionClosed

SERVICE_TYPE = "_hrsync._tcp.local."
DEFAULT_PORT = 18765
LINK_SEARCH_TIMEOUT = 8.0
PROBE_CONNECT_TIMEOUT = 3.0
RECONNECT_DELAY = 3.0
INTERFACE_REFRESH_INTERVAL = 30.0
MAX_KNOWN_PEERS = 24
TOKEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sync_token.txt")
PEERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sync_peers.json")

ROLE_UNLINKED = "UNLINKED"
ROLE_HOST = "HOST"
ROLE_MIRROR = "MIRROR"

_TAILSCALE_IPV4_NET = ipaddress.IPv4Network("100.64.0.0/10")
_TAILSCALE_MAGIC_DNS_IP = "100.100.100.100"
_VIRTUAL_ADAPTER_MARKERS = (
    "hyper-v",
    "vethernet",
    "wsl",
    "vmware",
    "virtualbox",
    "docker",
    "loopback",
    "bluetooth",
    "wi-fi direct",
    "npcap",
    "teredo",
    "isatap",
)


# --- SYNC LINK PROTOCOL ---
def _dbg(msg):
    print(f"[sync_link] {msg}", flush=True)


def load_or_create_token(prompt_fn=None):
    """Returns the shared pairing token, generating one on first run.

    prompt_fn, if given, is called with the freshly-generated token so the
    caller can show it to the user (they'll need to enter the same token on
    the other device). Not called if a token already exists on disk.
    """
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as f:
            existing = f.read().strip()
            if existing:
                return existing
    except FileNotFoundError:
        pass

    token = secrets.token_hex(4)
    with open(TOKEN_FILE, "w", encoding="utf-8") as f:
        f.write(token)
    if prompt_fn:
        prompt_fn(token)
    return token


def save_token(token):
    """Overwrite the stored pairing token (e.g. to match a code shown on the
    other device)."""
    token = token.strip()
    with open(TOKEN_FILE, "w", encoding="utf-8") as f:
        f.write(token)
    return token


def _local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def is_tailscale_ipv4(ip):
    """True if ``ip`` is a Tailscale CGNAT IPv4 peer address (excluding MagicDNS)."""
    if not isinstance(ip, str) or ip == _TAILSCALE_MAGIC_DNS_IP:
        return False
    try:
        addr = ipaddress.IPv4Address(ip)
    except ValueError:
        return False
    return addr in _TAILSCALE_IPV4_NET


def is_usable_ipv4(ip):
    """True if ``ip`` is a routable unicast IPv4 address suitable for sync."""
    if not isinstance(ip, str) or ip == _TAILSCALE_MAGIC_DNS_IP:
        return False
    try:
        addr = ipaddress.IPv4Address(ip)
    except ValueError:
        return False
    return not (addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_multicast)


def is_usable_endpoint_host(host):
    """True if ``host`` is a usable IPv4, non-link-local IPv6, or hostname."""
    if not isinstance(host, str):
        return False
    host = host.strip().rstrip(".")
    if not host or any(ch.isspace() or ch in "/\\@?" for ch in host):
        return False
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if "%" in host:
        # Scoped link-local IPv6 addresses are interface-dependent and brittle across peers.
        return False
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        return host.lower() != "localhost"
    if isinstance(ip_obj, ipaddress.IPv4Address):
        return is_usable_ipv4(str(ip_obj))
    return not (ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_unspecified or ip_obj.is_multicast)


def normalize_endpoint(entry, default_port=DEFAULT_PORT):
    """Parse ``"host"``, ``"host:port"``, ``"[ipv6]:port"``, or dict into ``(host, port)``."""
    port = default_port
    if isinstance(entry, dict):
        host = entry.get("host")
        raw_port = entry.get("port", default_port)
        if type(raw_port) is int and 1 <= raw_port <= 65535:
            port = raw_port
        else:
            return None
    elif isinstance(entry, (tuple, list)) and len(entry) == 2:
        host, raw_port = entry
        if type(raw_port) is int and 1 <= raw_port <= 65535:
            port = raw_port
        else:
            return None
    elif isinstance(entry, str):
        raw = entry.strip()
        if raw.startswith("ws://"):
            raw = raw[5:]
        elif raw.startswith("wss://"):
            raw = raw[6:]
        raw = raw.split("/", 1)[0]
        if not raw:
            return None
        if raw.startswith("["):
            end = raw.find("]")
            if end < 0:
                return None
            host = raw[1:end]
            rest = raw[end + 1:]
            if rest.startswith(":"):
                try:
                    port = int(rest[1:])
                except ValueError:
                    return None
        elif raw.count(":") == 1:
            host_part, port_part = raw.rsplit(":", 1)
            try:
                parsed_port = int(port_part)
            except ValueError:
                return None
            host = host_part
            port = parsed_port
        else:
            host = raw
    else:
        return None

    if not isinstance(host, str):
        return None
    host = host.strip().rstrip(".")
    if not (1 <= port <= 65535) or not is_usable_endpoint_host(host):
        return None
    return (host, port)


def format_ws_uri(host, port):
    """Build a valid WebSocket URI for IPv4, IPv6, or hostname."""
    try:
        ip_obj = ipaddress.ip_address(host)
        if isinstance(ip_obj, ipaddress.IPv6Address):
            return f"ws://[{host}]:{port}"
    except ValueError:
        pass
    return f"ws://{host}:{port}"


def _is_virtual_adapter_name(name):
    lowered = (name or "").lower()
    return any(marker in lowered for marker in _VIRTUAL_ADAPTER_MARKERS)


def get_local_network_info():
    """Inspect local network adapters and classify IPv4 addresses.

    Returns ``(lan_ipv4s, tailscale_ipv4s, all_local_ips)``:
    - ``lan_ipv4s``: active physical LAN/Wi-Fi IPv4s, ordered with the default-route
      IP first so single-address legacy resolvers get the active network first.
    - ``tailscale_ipv4s``: local Tailscale 100.64.0.0/10 IPv4 addresses.
    - ``all_local_ips``: set of all local IPv4/IPv6 strings (to avoid self-dialing).
    """
    lan_ipv4s = []
    fallback_virtual_ipv4s = []
    tailscale_ipv4s = []
    all_local_ips = {"127.0.0.1", "::1"}

    try:
        adapters = ifaddr.get_adapters()
    except Exception:
        adapters = []

    for adapter in adapters:
        adapter_name = f"{getattr(adapter, 'nice_name', '')} {getattr(adapter, 'name', '')}"
        is_virtual = _is_virtual_adapter_name(adapter_name)
        for ip_info in getattr(adapter, "ips", ()):
            raw_ip = ip_info.ip
            if isinstance(raw_ip, tuple):
                # IPv6 tuple: (addr, flowinfo, scope_id)
                if raw_ip and isinstance(raw_ip[0], str):
                    all_local_ips.add(raw_ip[0])
                continue
            if not isinstance(raw_ip, str):
                continue
            all_local_ips.add(raw_ip)
            if not is_usable_ipv4(raw_ip):
                continue
            if is_tailscale_ipv4(raw_ip) or "tailscale" in adapter_name.lower():
                if raw_ip not in tailscale_ipv4s:
                    tailscale_ipv4s.append(raw_ip)
            elif is_virtual:
                if raw_ip not in fallback_virtual_ipv4s:
                    fallback_virtual_ipv4s.append(raw_ip)
            else:
                if raw_ip not in lan_ipv4s:
                    lan_ipv4s.append(raw_ip)

    default_ip = _local_ip()
    if is_usable_ipv4(default_ip):
        all_local_ips.add(default_ip)
        if default_ip in lan_ipv4s:
            lan_ipv4s.remove(default_ip)
            lan_ipv4s.insert(0, default_ip)
        elif not is_tailscale_ipv4(default_ip) and default_ip not in lan_ipv4s:
            lan_ipv4s.insert(0, default_ip)

    if not lan_ipv4s and fallback_virtual_ipv4s:
        lan_ipv4s.extend(fallback_virtual_ipv4s)

    return lan_ipv4s, tailscale_ipv4s, all_local_ips


def get_advertised_ipv4s():
    """All local IPv4 addresses to advertise in mDNS (LAN first, then Tailscale)."""
    lan_ipv4s, tailscale_ipv4s, _ = get_local_network_info()
    combined = []
    for ip in lan_ipv4s + tailscale_ipv4s:
        if ip not in combined:
            combined.append(ip)
    if not combined:
        fallback = _local_ip()
        if fallback:
            combined.append(fallback)
    return combined


def get_mdns_interfaces():
    """Active LAN IPv4 interfaces for AsyncZeroconf multicast sockets."""
    lan_ipv4s, _, _ = get_local_network_info()
    return tuple(lan_ipv4s) if lan_ipv4s else InterfaceChoice.All


def parse_tailscale_status_json(raw_json):
    """Extract ``(self_endpoints, peer_ipv4s)`` from ``tailscale status --json``.

    Online Android peers are placed first so phone discovery wins immediately,
    followed by other online peers. Offline peers and MagicDNS IPs are skipped.
    """
    try:
        data = json.loads(raw_json)
    except (json.JSONDecodeError, TypeError):
        return [], []
    if not isinstance(data, dict):
        return [], []

    self_endpoints = []
    self_info = data.get("Self")
    if isinstance(self_info, dict):
        for ip in self_info.get("TailscaleIPs") or ():
            if isinstance(ip, str) and is_usable_ipv4(ip) and ip not in self_endpoints:
                self_endpoints.append(ip)
        dns_name = (self_info.get("DNSName") or "").strip().rstrip(".")
        if dns_name and is_usable_endpoint_host(dns_name) and dns_name not in self_endpoints:
            self_endpoints.append(dns_name)

    android_peers = []
    other_peers = []
    peers = data.get("Peer")
    if isinstance(peers, dict):
        for peer in peers.values():
            if not isinstance(peer, dict) or not peer.get("Online"):
                continue
            target = android_peers if (peer.get("OS") or "").lower() == "android" else other_peers
            for ip in peer.get("TailscaleIPs") or ():
                if isinstance(ip, str) and is_usable_ipv4(ip) and ip not in target:
                    target.append(ip)

    peer_ipv4s = []
    for ip in android_peers + other_peers:
        if ip not in peer_ipv4s and ip not in self_endpoints:
            peer_ipv4s.append(ip)
    return self_endpoints, peer_ipv4s


def _find_tailscale_binary():
    found = shutil.which("tailscale")
    if found:
        return found
    for candidate in (
        r"C:\Program Files\Tailscale\tailscale.exe",
        r"C:\Program Files (x86)\Tailscale\tailscale.exe",
    ):
        if os.path.isfile(candidate):
            return candidate
    return None


async def discover_tailscale_info(timeout=2.0):
    """Query the local Tailscale daemon for self endpoints and online peer IPs."""
    binary = _find_tailscale_binary()
    if not binary:
        return [], []
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            binary,
            "status",
            "--json",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            **kwargs,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        if proc.returncode != 0 or not stdout:
            return [], []
        return parse_tailscale_status_json(stdout.decode("utf-8", errors="replace"))
    except Exception:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
        return [], []


def load_known_peers(path=PEERS_FILE, default_port=DEFAULT_PORT):
    """Load persisted ``(host, port)`` peer endpoints from disk."""
    if not path:
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []
    if not isinstance(raw, list):
        return []
    result = []
    for item in raw:
        ep = normalize_endpoint(item, default_port=default_port)
        if ep and ep not in result:
            result.append(ep)
    return result[:MAX_KNOWN_PEERS]


def save_known_peers(endpoints, path=PEERS_FILE):
    """Persist deduplicated ``(host, port)`` peer endpoints to disk."""
    if not path:
        return
    cleaned = []
    for item in endpoints:
        ep = normalize_endpoint(item)
        if ep and ep not in cleaned:
            cleaned.append(ep)
        if len(cleaned) >= MAX_KNOWN_PEERS:
            break
    payload = [{"host": host, "port": port} for host, port in cleaned]
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
    except OSError as e:
        _dbg(f"Could not persist known peers: {e}")


def should_keep_new_connection(local_node_id, remote_node_id, new_is_outbound, existing_is_outbound):
    """Deterministic tie-breaker when both peers dial each other simultaneously.

    The peer with the lexicographically smaller ``node_id`` keeps its outbound
    (client) connection; the peer with the larger ``node_id`` keeps its inbound
    (server) connection. Both sides therefore converge on the same socket.
    """
    if new_is_outbound == existing_is_outbound:
        return False
    if not local_node_id or not remote_node_id or local_node_id == remote_node_id:
        return False
    prefer_outbound = local_node_id < remote_node_id
    return new_is_outbound == prefer_outbound


def _prioritize_addresses(addresses):
    """Filter unusable addresses and order IPv4 LAN, then Tailscale IPv4, then other."""
    lan = []
    tailscale = []
    other = []
    for addr in addresses:
        if not isinstance(addr, str) or not is_usable_endpoint_host(addr):
            continue
        if is_tailscale_ipv4(addr):
            if addr not in tailscale:
                tailscale.append(addr)
        elif is_usable_ipv4(addr):
            if addr not in lan:
                lan.append(addr)
        else:
            if addr not in other:
                other.append(addr)
    return lan + tailscale + other


class SyncLink:
    """Owns the mDNS advertisement/discovery, Tailscale peer discovery, and the
    single active WebSocket peer link. All public methods are safe to call from
    the asyncio loop thread; use ``loop.call_soon_threadsafe(...)`` or
    ``asyncio.run_coroutine_threadsafe(...)`` to reach them from Tk.
    """

    def __init__(self, device_name, token, port=DEFAULT_PORT,
                 on_role_change=None, on_remote_bpm=None, on_status=None,
                 on_discord_change=None, on_discord_guilds_change=None,
                 peers_file=PEERS_FILE):
        self.device_name = device_name
        self.token = token
        self.port = port
        self.node_id = f"{device_name}-{secrets.token_hex(4)}"
        self._peers_file = peers_file
        # on_role_change(role, peer_name)  -- role is ROLE_UNLINKED/HOST/MIRROR
        self.on_role_change = on_role_change or (lambda role, peer: None)
        # on_remote_bpm(bpm, phase) -- called with relayed readings while MIRROR
        self.on_remote_bpm = on_remote_bpm or (lambda bpm, phase: None)
        # on_status(text) -- human-readable status for the UI ("Linking...", "No device found", ...)
        self.on_status = on_status or (lambda text: None)

        self.on_discord_change = on_discord_change or (lambda enabled: None)
        self.discord_enabled = False
        self.discord_revision = (0, "")

        # on_discord_guilds_change(configured, enabled_ids, revision, source)
        self.on_discord_guilds_change = on_discord_guilds_change or (
            lambda configured, enabled_ids, revision, source: None
        )
        self.discord_guilds_configured = False
        self.discord_guilds_enabled_ids = []
        self.discord_guilds_revision = (0, "")

        self.role = ROLE_UNLINKED
        self.peer_name = None

        self._fitbit_connected = False
        self._connected_since = None
        self._peer_fitbit_connected = False
        self._peer_connected_since = None
        self._last_local_bpm = 0
        self._last_local_phase = None
        self._last_local_bpm_at = 0.0
        self.last_bpm_received_at = 0
        # When we last entered ROLE_MIRROR. Anchors the relay-staleness window
        # until the first relayed reading arrives; see mirror_is_stale().
        self.mirror_since = 0
        self.last_peer_activity_at = 0

        self._aiozc = None
        self._service_info = None
        self._mdns_interfaces = None
        self._advertised_ips = None
        self._cached_self_tailscale_endpoints = []
        self._server = None
        self._ws = None  # the single active authenticated peer connection
        self._active_is_outbound = False
        self._peer_node_id = None
        self._link_lock = asyncio.Lock()
        self._link_task = None
        self._refresh_task = None
        self._reconnect_enabled = False
        self._reconnect_handle = None
        self._linked_event = None
        self._stopped = False

    @property
    def is_linked(self):
        return self._ws is not None and self.peer_name is not None

    @property
    def reconnect_enabled(self):
        return self._reconnect_enabled

    def discord_setting(self):
        return {"enabled": self.discord_enabled, "revision": self.discord_revision[0],
                "source": self.discord_revision[1]}

    def set_discord_enabled(self, enabled):
        self.discord_enabled = bool(enabled)
        self.discord_revision = (max(int(time.time() * 1000), self.discord_revision[0] + 1), self.device_name)
        if self._ws is not None:
            asyncio.ensure_future(self._send(self._ws, {"type": "discord_setting", **self.discord_setting()}))

    def receive_discord_setting(self, setting):
        if not isinstance(setting, dict) or not isinstance(setting.get("enabled"), bool):
            return
        revision, source = setting.get("revision"), setting.get("source")
        if type(revision) is not int or revision < 0 or not isinstance(source, str):
            return
        if (revision, source) > self.discord_revision:
            self.discord_revision = (revision, source)
            self.discord_enabled = setting["enabled"]
            self.on_discord_change(self.discord_enabled)

    @staticmethod
    def _normalize_guild_ids(enabled_ids):
        if not isinstance(enabled_ids, (list, tuple, set, frozenset)):
            return None
        cleaned = set()
        for item in enabled_ids:
            if not isinstance(item, str):
                return None
            stripped = item.strip()
            if stripped:
                cleaned.add(stripped)
        return sorted(cleaned)

    def discord_guilds_setting(self):
        return {
            "configured": self.discord_guilds_configured,
            "enabled_ids": list(self.discord_guilds_enabled_ids),
            "revision": self.discord_guilds_revision[0],
            "source": self.discord_guilds_revision[1],
        }

    def seed_discord_guilds(self, configured, enabled_ids, revision=0, source=""):
        """Load persisted guild state before connecting without emitting a wire update."""
        normalized = self._normalize_guild_ids(enabled_ids)
        if normalized is None or not isinstance(configured, bool):
            return
        if type(revision) is not int or revision < 0 or not isinstance(source, str):
            return
        self.discord_guilds_configured = configured
        self.discord_guilds_enabled_ids = normalized if configured else []
        self.discord_guilds_revision = (revision, source)

    def set_discord_guilds(self, configured, enabled_ids, revision=None, source=None):
        normalized = self._normalize_guild_ids(enabled_ids)
        if normalized is None:
            return
        self.discord_guilds_configured = bool(configured)
        self.discord_guilds_enabled_ids = normalized if self.discord_guilds_configured else []
        if type(revision) is int and revision >= 0 and isinstance(source, str) and (revision, source) > self.discord_guilds_revision:
            self.discord_guilds_revision = (revision, source)
        else:
            self.discord_guilds_revision = (
                max(int(time.time() * 1000), self.discord_guilds_revision[0] + 1),
                self.device_name,
            )
        if self._ws is not None:
            asyncio.ensure_future(
                self._send(self._ws, {"type": "discord_guilds_setting", **self.discord_guilds_setting()})
            )

    def receive_discord_guilds_setting(self, setting):
        if not isinstance(setting, dict) or not isinstance(setting.get("configured"), bool):
            return
        normalized = self._normalize_guild_ids(setting.get("enabled_ids"))
        if normalized is None:
            return
        revision, source = setting.get("revision"), setting.get("source")
        if type(revision) is not int or revision < 0 or not isinstance(source, str):
            return
        if (revision, source) > self.discord_guilds_revision:
            self.discord_guilds_revision = (revision, source)
            self.discord_guilds_configured = setting["configured"]
            self.discord_guilds_enabled_ids = normalized if self.discord_guilds_configured else []
            self.on_discord_guilds_change(
                self.discord_guilds_configured,
                list(self.discord_guilds_enabled_ids),
                revision,
                source,
            )

    # --- lifecycle -----------------------------------------------------

    async def start(self):
        self._stopped = False
        _dbg(f"start() device_name={self.device_name!r} port={self.port}")
        try:
            self._server = await websockets.serve(
                self._handle_incoming,
                "0.0.0.0",
                self.port,
                reuse_address=(os.name != "nt"),
            )
        except OSError as e:
            _dbg(f"Failed to bind port {self.port}: {e}. "
                 f"Is another copy of the widget already running?")
            raise
        _dbg(f"WebSocket server listening on 0.0.0.0:{self.port}")
        try:
            self_ts, _ = await discover_tailscale_info(timeout=1.0)
            if self_ts:
                self._cached_self_tailscale_endpoints = self_ts
        except Exception:
            pass
        await self._ensure_mdns_current(force=True)
        self._refresh_task = asyncio.ensure_future(self._interface_watch_loop())

    async def stop(self):
        _dbg("stop() called")
        self._stopped = True
        self._reconnect_enabled = False
        self._cancel_reconnect()
        if self._refresh_task is not None and not self._refresh_task.done():
            self._refresh_task.cancel()
            try:
                await self._refresh_task
            except asyncio.CancelledError:
                pass
        self._refresh_task = None
        if self._link_task is not None and not self._link_task.done():
            self._link_task.cancel()
            try:
                await self._link_task
            except asyncio.CancelledError:
                pass
        self._link_task = None
        if self._ws is not None:
            await self._close_peer("shutting down")
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:
                pass
            self._server = None
        await self._shutdown_mdns()
        _dbg("stop() complete")

    async def _shutdown_mdns(self):
        aiozc, self._aiozc = self._aiozc, None
        info, self._service_info = self._service_info, None
        self._mdns_interfaces = None
        self._advertised_ips = None
        if aiozc is not None:
            try:
                if info is not None:
                    await aiozc.async_unregister_service(info)
            except Exception:
                pass
            try:
                await aiozc.async_close()
            except Exception:
                pass

    async def _ensure_mdns_current(self, force=False):
        """Ensure AsyncZeroconf is bound to every active LAN interface and
        advertises all current LAN + Tailscale IPv4 addresses."""
        if self._stopped:
            return
        interfaces = get_mdns_interfaces()
        advertised_ips = tuple(get_advertised_ipv4s())
        if (
            not force
            and self._aiozc is not None
            and self._service_info is not None
            and interfaces == self._mdns_interfaces
            and advertised_ips == self._advertised_ips
        ):
            return

        need_new_zc = force or self._aiozc is None or interfaces != self._mdns_interfaces
        if need_new_zc:
            await self._shutdown_mdns()
            try:
                zc_interfaces = list(interfaces) if isinstance(interfaces, tuple) else interfaces
                self._aiozc = AsyncZeroconf(interfaces=zc_interfaces)
                self._mdns_interfaces = interfaces
                _dbg(f"Started AsyncZeroconf on interfaces={zc_interfaces}")
            except Exception as e:
                _dbg(f"Failed to start AsyncZeroconf on {interfaces}: {e}; falling back to InterfaceChoice.All")
                try:
                    self._aiozc = AsyncZeroconf(interfaces=InterfaceChoice.All)
                    self._mdns_interfaces = InterfaceChoice.All
                except Exception as e2:
                    _dbg(f"AsyncZeroconf unavailable: {e2}")
                    self._aiozc = None
                    return

        if self._aiozc is None:
            return

        if self._service_info is not None:
            try:
                await self._aiozc.async_unregister_service(self._service_info)
            except Exception:
                pass
            self._service_info = None

        await self._register_mdns(advertised_ips)

    async def _register_mdns(self, advertised_ips=None):
        if self._aiozc is None:
            return
        ips = tuple(advertised_ips) if advertised_ips is not None else tuple(get_advertised_ipv4s())
        packed = []
        for ip in ips:
            try:
                packed.append(socket.inet_aton(ip))
            except OSError:
                pass
        if not packed:
            packed = [socket.inet_aton(_local_ip())]

        safe_name = "".join(c for c in self.device_name if c.isalnum() or c in "-_") or "hr-widget"
        instance = f"{safe_name}-{secrets.token_hex(2)}"
        self._service_info = ServiceInfo(
            SERVICE_TYPE,
            f"{instance}.{SERVICE_TYPE}",
            addresses=packed,
            port=self.port,
            properties={},
            server=f"{instance}.local.",
        )
        try:
            await self._aiozc.async_register_service(self._service_info)
            self._advertised_ips = ips
            _dbg(f"Registered mDNS service {self._service_info.name!r} at {list(ips)}:{self.port}")
        except Exception as e:
            _dbg(f"mDNS registration failed: {e}")
            self._service_info = None

    async def _interface_watch_loop(self):
        """Refresh Tailscale self info once at startup and keep mDNS updated if
        Wi-Fi/Ethernet/Tailscale interfaces change after launch."""
        try:
            self_ts, _ = await discover_tailscale_info(timeout=2.0)
            if self_ts:
                self._cached_self_tailscale_endpoints = self_ts
        except Exception:
            pass
        while not self._stopped:
            try:
                await asyncio.sleep(INTERFACE_REFRESH_INTERVAL)
                if self._stopped:
                    break
                await self._ensure_mdns_current(force=False)
                self_ts, _ = await discover_tailscale_info(timeout=2.0)
                if self_ts:
                    self._cached_self_tailscale_endpoints = self_ts
            except asyncio.CancelledError:
                break
            except Exception as e:
                _dbg(f"Interface watch error: {e}")

    def _local_endpoints_for_hello(self):
        endpoints = []
        for ep in get_advertised_ipv4s() + list(self._cached_self_tailscale_endpoints):
            if isinstance(ep, str) and is_usable_endpoint_host(ep) and ep not in endpoints:
                endpoints.append(ep)
        return endpoints

    def _remember_peer_endpoints(self, remote_host, remote_endpoints, remote_port):
        if not self._peers_file:
            return
        new_entries = []
        if remote_host:
            ep = normalize_endpoint((remote_host, remote_port), default_port=self.port)
            if ep:
                new_entries.append(ep)
        if isinstance(remote_endpoints, (list, tuple)):
            for item in remote_endpoints:
                ep = normalize_endpoint(item, default_port=remote_port)
                if ep and ep not in new_entries:
                    new_entries.append(ep)
        if not new_entries:
            return
        existing = load_known_peers(self._peers_file, default_port=self.port)
        merged = list(new_entries)
        for ep in existing:
            if ep not in merged:
                merged.append(ep)
        save_known_peers(merged, path=self._peers_file)

    # --- BLE-side hooks (called by hr_widget.py) ------------------------

    def notify_fitbit_state(self, connected):
        """Call whenever the local BLE connection to the Fitbit changes."""
        _dbg(f"notify_fitbit_state(connected={connected}) role={self.role}")
        self._fitbit_connected = connected
        self._connected_since = (self._connected_since or time.time()) if connected else None
        if not connected:
            self._last_local_bpm = 0
            self._last_local_phase = None
            self._last_local_bpm_at = 0.0
        if self._ws is not None:
            asyncio.ensure_future(self._send_status())
            # Our own state changed; the peer only learns of it once its
            # status message arrives, but we know enough right now to
            # re-negotiate our own role immediately.
            self._renegotiate()
        if not connected and self.role == ROLE_HOST:
            # Our own source dropped; let the mirror show staleness too.
            self.on_remote_bpm(0, None)

    def notify_bpm(self, bpm, phase=None):
        """Call with every BPM reading from the local BLE connection."""
        self._last_local_bpm = bpm
        self._last_local_phase = phase
        self._last_local_bpm_at = time.time() if bpm > 0 else 0.0
        if self.role == ROLE_HOST and self._ws is not None:
            _dbg(f"relaying bpm={bpm} phase={phase} to {self.peer_name}")
            payload = {"type": "hr", "bpm": bpm, "ts": time.time()}
            if phase is not None:
                payload["phase"] = phase
            asyncio.ensure_future(self._send(self._ws, payload))

    def mirror_is_stale(self, timeout=30.0, now=None):
        """True when we are MIRRORing but the peer's relay has gone quiet.

        Before the first relayed reading arrives the window runs from the
        moment we became MIRROR, not from the epoch. Measuring against a bare
        ``last_bpm_received_at == 0`` makes a freshly-linked mirror look
        decades stale, which sends the widget straight back to scanning and
        racing the peer for the Fitbit's single BLE slot.
        """
        if self.role != ROLE_MIRROR:
            return False
        now = time.time() if now is None else now
        anchor = self.last_bpm_received_at or self.mirror_since or now
        return (now - anchor) > timeout

    # --- linking ---------------------------------------------------------

    def _cancel_reconnect(self):
        if self._reconnect_handle is not None:
            try:
                self._reconnect_handle.cancel()
            except Exception:
                pass
            self._reconnect_handle = None

    def _schedule_reconnect(self):
        self._cancel_reconnect()
        if not self._reconnect_enabled or self._stopped or self._ws is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._reconnect_handle = loop.call_later(RECONNECT_DELAY, self.request_link)

    def request_link(self, force=False):
        """Kick off a (re)link attempt. Safe to call repeatedly from the event
        loop thread; a search already in progress is not duplicated unless
        ``force=True``."""
        if self._stopped:
            return None
        self._reconnect_enabled = True
        self._cancel_reconnect()
        if self._ws is not None:
            self.on_status(f"Already linked to {self.peer_name}")
            return None
        if force and self._link_task is not None and not self._link_task.done():
            self._link_task.cancel()
        if self._link_task is None or self._link_task.done():
            self._link_task = asyncio.ensure_future(self._do_request_link())
        return self._link_task

    def connect_manual(self, host, port=None):
        """Directly dial a user-supplied IP or hostname (LAN or Tailscale)."""
        ep = normalize_endpoint(host, default_port=port or self.port)
        if not ep:
            self.on_status("Invalid host or IP address")
            return None
        target_host, target_port = ep
        if self._stopped:
            return None
        self._reconnect_enabled = True
        self._cancel_reconnect()
        self._remember_peer_endpoints(target_host, [], target_port)
        if self._ws is not None:
            self.on_status(f"Already linked to {self.peer_name}")
            return None
        if self._link_task is not None and not self._link_task.done():
            self._link_task.cancel()
        self._link_task = asyncio.ensure_future(
            self._do_request_link(manual_endpoints=[(target_host, target_port)])
        )
        return self._link_task

    async def disconnect(self):
        self._reconnect_enabled = False
        self._cancel_reconnect()
        if self._link_task is not None and not self._link_task.done():
            self._link_task.cancel()
            try:
                await self._link_task
            except asyncio.CancelledError:
                pass
        self._link_task = None
        await self._close_peer("user disconnected")

    async def _do_request_link(self, manual_endpoints=None):
        async with self._link_lock:
            if self._stopped or self._ws is not None:
                return

            loop = asyncio.get_running_loop()
            linked_event = asyncio.Event()
            self._linked_event = linked_event
            saw_token_mismatch = False
            tried = set()
            probe_tasks = set()
            resolve_tasks = set()
            browser = None

            _, _, local_ips = get_local_network_info()
            self_ips_and_hosts = set(local_ips)
            for ep in self._cached_self_tailscale_endpoints:
                self_ips_and_hosts.add(ep.lower())

            if manual_endpoints:
                first_host, first_port = manual_endpoints[0]
                self.on_status(f"Connecting to {first_host}:{first_port}...")
            else:
                _dbg("request_link: searching LAN (mDNS), Tailscale, and known peers...")
                self.on_status("Searching for device (LAN & Tailscale)...")

            def schedule_probe(host, port, source):
                nonlocal saw_token_mismatch
                if self._stopped or self._ws is not None or linked_event.is_set():
                    return
                ep = normalize_endpoint((host, port), default_port=self.port)
                if not ep:
                    return
                norm_host, norm_port = ep
                if norm_host.lower() in self_ips_and_hosts and norm_port == self.port:
                    return
                if ep in tried:
                    return
                tried.add(ep)
                _dbg(f"request_link: probing {norm_host}:{norm_port} ({source})")
                task = asyncio.ensure_future(probe_endpoint(norm_host, norm_port, source))
                probe_tasks.add(task)
                task.add_done_callback(probe_tasks.discard)

            async def probe_endpoint(host, port, source):
                nonlocal saw_token_mismatch
                uri = format_ws_uri(host, port)
                ws = None
                try:
                    ws = await asyncio.wait_for(
                        websockets.connect(uri, open_timeout=PROBE_CONNECT_TIMEOUT, close_timeout=1.0),
                        timeout=PROBE_CONNECT_TIMEOUT + 0.5,
                    )
                    remote = await self._exchange_hello(ws, timeout=3.0)
                except asyncio.CancelledError:
                    if ws is not None:
                        try:
                            await ws.close()
                        except Exception:
                            pass
                    raise
                except Exception as e:
                    _dbg(f"request_link: probe {uri} ({source}) failed: {type(e).__name__}: {e}")
                    if ws is not None:
                        try:
                            await ws.close()
                        except Exception:
                            pass
                    return

                if remote is None:
                    try:
                        await ws.close()
                    except Exception:
                        pass
                    return

                if remote.get("type") != "hello" or remote.get("token") != self.token:
                    _dbg(f"request_link: token mismatch from {uri}")
                    saw_token_mismatch = True
                    try:
                        await ws.close(code=1008, reason="token mismatch")
                    except Exception:
                        pass
                    return

                adopted = await self._adopt_authenticated_peer(
                    ws,
                    remote,
                    initiator=True,
                    remote_host=host,
                    remote_port=port,
                )
                if adopted:
                    linked_event.set()

            async def resolve_mdns_service(name):
                if self._aiozc is None or self._stopped or linked_event.is_set():
                    return
                _dbg(f"request_link: resolving mDNS service {name!r}")
                info = AsyncServiceInfo(SERVICE_TYPE, name)
                try:
                    ok = await info.async_request(self._aiozc.zeroconf, 2500)
                except Exception as e:
                    _dbg(f"request_link: mDNS resolve error for {name!r}: {e}")
                    return
                if not ok:
                    return
                addresses = _prioritize_addresses(info.parsed_addresses())
                _dbg(f"request_link: resolved {name!r} -> {addresses}:{info.port}")
                for addr in addresses:
                    schedule_probe(addr, info.port or self.port, f"mdns:{name}")

            async def discover_tailscale_candidates():
                self_ts, peer_ips = await discover_tailscale_info(timeout=2.0)
                if self_ts:
                    self._cached_self_tailscale_endpoints = self_ts
                    for ep in self_ts:
                        self_ips_and_hosts.add(ep.lower())
                for ip in peer_ips:
                    schedule_probe(ip, self.port, "tailscale")

            try:
                if manual_endpoints:
                    for host, port in manual_endpoints:
                        schedule_probe(host, port, "manual")
                else:
                    # 1. Refresh mDNS interfaces if Wi-Fi/Ethernet changed since launch.
                    await self._ensure_mdns_current(force=False)

                    # 2. Immediately probe remembered peer endpoints (LAN + Tailscale + MagicDNS).
                    for host, port in load_known_peers(self._peers_file, default_port=self.port):
                        schedule_probe(host, port, "remembered")

                    # 3. Discover online Tailscale peers in parallel.
                    ts_task = asyncio.ensure_future(discover_tailscale_candidates())
                    resolve_tasks.add(ts_task)
                    ts_task.add_done_callback(resolve_tasks.discard)

                    # 4. Browse mDNS across all active LAN interfaces.
                    if self._aiozc is not None:
                        seen_services = set()

                        def handler(zeroconf, service_type, name, state_change):
                            if self._stopped or linked_event.is_set():
                                return
                            own_name = self._service_info.name if self._service_info else None
                            if name == own_name:
                                return
                            if state_change in (ServiceStateChange.Added, ServiceStateChange.Updated):
                                if name in seen_services and state_change is ServiceStateChange.Added:
                                    return
                                seen_services.add(name)

                                def _kick():
                                    if self._stopped or linked_event.is_set():
                                        return
                                    t = asyncio.ensure_future(resolve_mdns_service(name))
                                    resolve_tasks.add(t)
                                    t.add_done_callback(resolve_tasks.discard)

                                loop.call_soon_threadsafe(_kick)

                        browser = AsyncServiceBrowser(
                            self._aiozc.zeroconf,
                            SERVICE_TYPE,
                            handlers=[handler],
                        )

                search_timeout = 5.0 if manual_endpoints else LINK_SEARCH_TIMEOUT
                deadline = loop.time() + search_timeout
                while not linked_event.is_set() and not self._stopped and self._ws is None:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        break
                    if manual_endpoints and not probe_tasks:
                        break
                    try:
                        await asyncio.wait_for(linked_event.wait(), timeout=min(0.25, remaining))
                    except asyncio.TimeoutError:
                        continue
            finally:
                if self._linked_event is linked_event:
                    self._linked_event = None
                if browser is not None:
                    try:
                        await browser.async_cancel()
                    except Exception:
                        pass
                pending = list(probe_tasks) + list(resolve_tasks)
                for task in pending:
                    if not task.done():
                        task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

            if self._ws is not None or self._stopped:
                return

            if saw_token_mismatch:
                self._reconnect_enabled = False
                self.on_status("Link rejected: pairing token mismatch")
                self.on_role_change(ROLE_UNLINKED, None)
            else:
                if manual_endpoints:
                    host, port = manual_endpoints[0]
                    self.on_status(f"Couldn't connect to {host}:{port}")
                else:
                    self.on_status("No device found (checked LAN & Tailscale)")
                self._schedule_reconnect()

    # --- WebSocket peer handling ------------------------------------------

    def _hello_payload(self):
        return {
            "type": "hello",
            "discord_setting": self.discord_setting(),
            "discord_guilds_setting": self.discord_guilds_setting(),
            "device": self.device_name,
            "node_id": self.node_id,
            "port": self.port,
            "endpoints": self._local_endpoints_for_hello(),
            "fitbit_connected": self._fitbit_connected,
            "connected_since": self._connected_since,
            "token": self.token,
        }

    async def _exchange_hello(self, ws, timeout=5.0):
        await self._send(ws, self._hello_payload())
        raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
        remote = json.loads(raw)
        if not isinstance(remote, dict):
            return None
        return remote

    async def _handle_incoming(self, ws):
        remote_addr = getattr(ws, "remote_address", None)
        remote_host = remote_addr[0] if isinstance(remote_addr, (tuple, list)) and remote_addr else None
        _dbg(f"incoming connection from {remote_addr}")
        if self._stopped:
            await ws.close(code=1001, reason="shutting down")
            return

        try:
            remote = await self._exchange_hello(ws, timeout=5.0)
        except Exception as e:
            _dbg(f"incoming handshake failed from {remote_addr}: {e!r}")
            try:
                await ws.close(code=1002, reason="handshake failed")
            except Exception:
                pass
            return

        if remote is None or remote.get("type") != "hello" or remote.get("token") != self.token:
            _dbg(f"incoming token mismatch from {remote_addr}")
            self.on_status("Link rejected: pairing token mismatch")
            try:
                await ws.close(code=1008, reason="token mismatch")
            except Exception:
                pass
            return

        remote_port = remote.get("port")
        if type(remote_port) is not int or not (1 <= remote_port <= 65535):
            remote_port = self.port

        adopted = await self._adopt_authenticated_peer(
            ws,
            remote,
            initiator=False,
            remote_host=remote_host,
            remote_port=remote_port,
        )
        if not adopted:
            return

        # Keep the handler alive for the lifetime of the connection; the
        # server closes it automatically once this coroutine returns.
        try:
            while self._ws is ws:
                await asyncio.sleep(0.5)
        except ConnectionClosed:
            pass

    async def _adopt_authenticated_peer(self, ws, remote, initiator, remote_host=None, remote_port=None):
        remote_device = remote.get("device", "peer")
        remote_node_id = remote.get("node_id")
        effective_port = remote_port if isinstance(remote_port, int) and 1 <= remote_port <= 65535 else self.port

        if self._ws is not None:
            same_peer = (
                (remote_node_id and self._peer_node_id and remote_node_id == self._peer_node_id)
                or (remote_device and self.peer_name and remote_device == self.peer_name)
            )
            if same_peer and should_keep_new_connection(
                self.node_id,
                remote_node_id or remote_device,
                new_is_outbound=initiator,
                existing_is_outbound=self._active_is_outbound,
            ):
                _dbg(f"simultaneous link tie-break: replacing old link with initiator={initiator}")
                old_ws = self._ws
                self._ws = ws
                self._active_is_outbound = initiator
                self._peer_node_id = remote_node_id
                try:
                    await old_ws.close(code=1000, reason="duplicate")
                except Exception:
                    pass
            else:
                reason = "duplicate" if same_peer else "busy"
                code = 1000 if same_peer else 1013
                _dbg(f"rejecting extra connection ({reason}) from {remote_device}")
                try:
                    await ws.close(code=code, reason=reason)
                except Exception:
                    pass
                return False
        else:
            self._ws = ws
            self._active_is_outbound = initiator
            self._peer_node_id = remote_node_id

        _dbg(
            f"_adopt_authenticated_peer(initiator={initiator}) peer={remote_device!r} "
            f"fitbit_connected={self._fitbit_connected} remote_fitbit={remote.get('fitbit_connected')}"
        )
        self._cancel_reconnect()
        self._reconnect_enabled = True
        now = time.time()
        self.last_peer_activity_at = now
        self.last_bpm_received_at = 0
        self.peer_name = remote_device

        self._remember_peer_endpoints(remote_host, remote.get("endpoints"), effective_port)

        if self._linked_event is not None:
            self._linked_event.set()

        self._negotiate_role(remote)
        self.receive_discord_setting(remote.get("discord_setting"))
        self.receive_discord_guilds_setting(remote.get("discord_guilds_setting"))

        # If we are already streaming live Fitbit HR as HOST, push the latest
        # fresh reading immediately so the mirror updates without waiting.
        if (
            self.role == ROLE_HOST
            and self._last_local_bpm > 0
            and (now - self._last_local_bpm_at) < 10.0
        ):
            payload = {"type": "hr", "bpm": self._last_local_bpm, "ts": now}
            if self._last_local_phase is not None:
                payload["phase"] = self._last_local_phase
            asyncio.ensure_future(self._send(ws, payload))

        asyncio.ensure_future(self._recv_loop(ws))
        asyncio.ensure_future(self._heartbeat_loop(ws))
        return True

    async def _heartbeat_loop(self, ws):
        """Send a ping every 2s to keep the link alive and detect stale peers."""
        try:
            while self._ws is ws:
                await self._send(ws, {"type": "ping"})

                # Timeout check: 6 seconds of silence = peer lost
                if self.last_peer_activity_at > 0 and (time.time() - self.last_peer_activity_at > 6.0):
                    _dbg("Link timed out (6s silence); closing.")
                    await self._close_peer("timeout")
                    return

                await asyncio.sleep(2.0)
        except Exception:
            pass

    def _negotiate_role(self, remote):
        self._peer_fitbit_connected = bool(remote.get("fitbit_connected"))
        self._peer_connected_since = remote.get("connected_since")
        self._renegotiate()

    def _renegotiate(self):
        """Recompute our role from the last-known local + peer state. Safe to
        call whenever either side of that state changes, not just when a
        message arrives from the peer."""
        if self.peer_name is None:
            return

        mine_ts = self._connected_since or 0
        theirs_ts = self._peer_connected_since or 0
        remote_connected = self._peer_fitbit_connected

        if self._fitbit_connected and not remote_connected:
            new_role = ROLE_HOST
        elif remote_connected and not self._fitbit_connected:
            new_role = ROLE_MIRROR
        elif self._fitbit_connected and remote_connected:
            # Tie-break: earlier connection wins
            if mine_ts <= theirs_ts:
                new_role = ROLE_HOST
            else:
                new_role = ROLE_MIRROR
        else:
            new_role = ROLE_UNLINKED

        _dbg(f"_renegotiate: mine(conn={self._fitbit_connected}, ts={mine_ts}) "
             f"theirs(conn={remote_connected}, ts={theirs_ts}) -> {new_role}")
        if new_role == ROLE_MIRROR:
            if self.role != ROLE_MIRROR:
                self.mirror_since = time.time()
        else:
            self.mirror_since = 0
        self.role = new_role
        self.on_role_change(self.role, self.peer_name)
        if self.role == ROLE_MIRROR:
            self.on_status(f"Mirroring HR from {self.peer_name}")
        elif self.role == ROLE_HOST:
            self.on_status(f"Sharing HR with {self.peer_name}")
        else:
            self.on_status(f"Linked to {self.peer_name} (waiting for a Fitbit connection)")

    async def _recv_loop(self, ws):
        close_reason = "link lost"
        try:
            async for raw in ws:
                if self._ws is not ws:
                    return
                try:
                    msg = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    continue

                self.last_peer_activity_at = time.time()

                mtype = msg.get("type")
                if mtype == "discord_setting":
                    self.receive_discord_setting(msg)
                elif mtype == "discord_guilds_setting":
                    self.receive_discord_guilds_setting(msg)
                elif mtype == "hr" and self.role == ROLE_MIRROR:
                    _dbg(f"_recv_loop: got relayed bpm={msg.get('bpm', 0)} phase={msg.get('phase')}")
                    self.last_bpm_received_at = time.time()
                    self.on_remote_bpm(msg.get("bpm", 0), msg.get("phase"))
                elif mtype == "ping":
                    await self._send(ws, {"type": "pong"})
                elif mtype == "pong":
                    pass  # alive
                elif mtype == "status":
                    _dbg(f"_recv_loop: got status {msg}")
                    self._negotiate_role(msg)
                elif mtype == "bye":
                    _dbg(f"_recv_loop: got bye reason={msg.get('reason')!r}")
                    if msg.get("reason") == "user disconnected":
                        self._reconnect_enabled = False
                        close_reason = "peer disconnected"
                    break
        except ConnectionClosed as exc:
            _dbg(f"_recv_loop: connection closed ({exc.code} {exc.reason!r})")
            if getattr(exc, "reason", None) == "user disconnected":
                self._reconnect_enabled = False
                close_reason = "peer disconnected"
        finally:
            if self._ws is ws:
                await self._close_peer(close_reason)

    async def _send_status(self):
        if self._ws is not None:
            await self._send(self._ws, {
                "type": "status",
                "fitbit_connected": self._fitbit_connected,
                "connected_since": self._connected_since,
            })

    async def _send(self, ws, payload):
        try:
            await ws.send(json.dumps(payload))
        except Exception:
            pass

    async def _close_peer(self, reason):
        _dbg(f"_close_peer(reason={reason!r})")
        ws, self._ws = self._ws, None
        self._peer_node_id = None
        self._active_is_outbound = False
        if ws is not None:
            try:
                await self._send(ws, {"type": "bye", "reason": reason})
                await ws.close(code=1000, reason=reason or "")
            except Exception:
                pass
        self.role = ROLE_UNLINKED
        self.peer_name = None
        self._peer_fitbit_connected = False
        self._peer_connected_since = None
        self.mirror_since = 0
        self.on_role_change(self.role, None)
        self.on_status(f"Not linked ({reason})" if reason else "Not linked")
        if reason not in ("user disconnected", "peer disconnected", "shutting down", "token mismatch"):
            self._schedule_reconnect()
