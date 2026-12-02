"""Runtime configuration for the Ember mobile API."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


class ConfigurationError(RuntimeError):
    """A configuration problem that should stop startup with a clear message."""


# The Discord client's own web origins. A browser on any other origin still
# needs the access key, and the key never travels to an origin it was not
# given to, so this list only decides who may read a response.
DEFAULT_CORS_ORIGINS = (
    "https://discord.com",
    "https://canary.discord.com",
    "https://ptb.discord.com",
)


def _positive_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigurationError(f"{name} must be a whole number.") from None
    if value < minimum:
        raise ConfigurationError(f"{name} must be at least {minimum}.")
    return value


@dataclass(frozen=True)
class Settings:
    token: str
    host: str = "127.0.0.1"
    port: int = 8080
    library_dir: Path = Path("/var/lib/ember/library")
    # The local music collection. Unset disables the /v1/local routes.
    music_root: Path | None = None
    lastfm_api_key: str = field(default="", repr=False)
    lastfm_api_secret: str = field(default="", repr=False)
    max_search_limit: int = 25
    max_concurrent_jobs: int = 3
    rate_limit_per_minute: int = 60
    # Peer addresses of reverse proxies whose X-Forwarded-For header is believed.
    trusted_proxies: frozenset = frozenset()
    # The address clients reach this server on, for minting artwork URLs.
    # Behind a reverse proxy the public address (including any path prefix)
    # cannot be recovered from the request itself, so it is configured.
    public_base: str = ""
    # The public address of the art alias, for minting cover URLs that
    # servers outside the tailnet must fetch: rich presence images are
    # downloaded by Discord's own servers, so they cannot be private. A
    # deployment puts a funnel in front of the art alias and names its
    # address here. Empty omits covers entirely.
    public_art_base: str = ""
    # Browser origins allowed to call this API with a bearer token. The
    # Discord client runs on a web origin and reads the playback roster to
    # show what is playing, so it needs one.
    cors_origins: frozenset = frozenset(DEFAULT_CORS_ORIGINS)
    # The Soulseek daemon that serves the recordings the music catalog
    # lacks. Without an address there is no second source and nothing
    # tries to reach one.
    soulseek_url: str = ""
    soulseek_api_key: str = field(default="", repr=False)
    # Where the daemon writes finished downloads, shared with this server.
    soulseek_downloads_dir: Path = Path("/slskd-downloads")
    # How long one fetch may wait for the network, in seconds.
    soulseek_timeout: int = 180

    @classmethod
    def from_env(cls) -> "Settings":
        token = os.environ.get("EMBER_API_TOKEN", "").strip()
        if len(token) < 24 or token.lower().startswith(("replace-", "changeme", "change-me")):
            raise ConfigurationError(
                "Set EMBER_API_TOKEN to a random value of at least 24 characters "
                "(for example: openssl rand -hex 32)."
            )
        return cls(
            token=token,
            host=os.environ.get("EMBER_BIND", "127.0.0.1").strip() or "127.0.0.1",
            port=_positive_int("EMBER_PORT", 8080),
            library_dir=Path(os.environ.get("EMBER_LIBRARY_DIR", "/var/lib/ember/library")),
            music_root=(
                Path(os.environ["EMBER_MUSIC_ROOT"])
                if os.environ.get("EMBER_MUSIC_ROOT", "").strip()
                else None
            ),
            lastfm_api_key=os.environ.get("LASTFM_API_KEY", "").strip(),
            lastfm_api_secret=os.environ.get("LASTFM_API_SECRET", "").strip(),
            max_concurrent_jobs=_positive_int("EMBER_MAX_JOBS", 3),
            rate_limit_per_minute=_positive_int("EMBER_RATE_LIMIT", 60),
            trusted_proxies=frozenset(
                item.strip() for item in os.environ.get("EMBER_TRUSTED_PROXIES", "").split(",") if item.strip()
            ),
            public_base=os.environ.get("EMBER_PUBLIC_BASE", "").strip().rstrip("/"),
            public_art_base=os.environ.get("EMBER_PUBLIC_ART_BASE", "").strip().rstrip("/"),
            cors_origins=frozenset(
                item.strip()
                for item in os.environ.get(
                    "EMBER_CORS_ORIGINS", ",".join(DEFAULT_CORS_ORIGINS)
                ).split(",")
                if item.strip()
            ),
            soulseek_url=os.environ.get("EMBER_SOULSEEK_URL", "").strip().rstrip("/"),
            soulseek_api_key=os.environ.get("EMBER_SOULSEEK_API_KEY", "").strip(),
            soulseek_downloads_dir=Path(
                os.environ.get("EMBER_SOULSEEK_DOWNLOADS_DIR", "/slskd-downloads")
            ),
            soulseek_timeout=_positive_int("EMBER_SOULSEEK_TIMEOUT", 180),
        )
