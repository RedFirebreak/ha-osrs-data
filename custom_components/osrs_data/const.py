DOMAIN = "osrs_data"

EVENT_TYPE = "osrs_data_event"

CONF_TITLE = "title"

# Storage
STORAGE_VERSION = 2
# 2.2: history keyed by account key instead of display name
STORAGE_MINOR_VERSION = 2
STORAGE_KEY = f"{DOMAIN}_store"

# Data key for the per-entry AccountStore kept in hass.data
DATA_ACCOUNT_STORE = "account_store"
DATA_HISTORY_STORE = "history_store"
DATA_STORE = "store"
DATA_PAIRING_STORE = "pairing_store"
DATA_EVENT_DEDUPE_CACHE = "event_dedupe_cache"
DATA_ICON_RESOLVER = "icon_resolver"
# Device registry id of the entry's "OSRS Data" receiver device (see device.py)
DATA_RECEIVER_DEVICE_ID = "receiver_device_id"

# Dispatcher signal for account updates
SIGNAL_ACCOUNT_UPDATED = f"{DOMAIN}_account_updated"

# Pairing
PAIRING_CODE_LENGTH = 5
PAIRING_CODE_TTL = 300  # seconds (5 minutes)
DEVICE_TOKEN_LENGTH = 64  # hex characters
# The pair endpoint needs no auth: limit failed attempts per client IP.
PAIR_MAX_FAILED_ATTEMPTS = 10
PAIR_ATTEMPT_WINDOW = 600  # seconds (10 minutes)
DATA_PAIR_LIMITER = "_pair_limiter"  # hass.data[DOMAIN] key

# Presence / online detection
PRESENCE_TIMEOUT = 1500  # seconds (25 minutes) — fallback when no tickDelay known
PRESENCE_CHECK_INTERVAL = 5  # seconds between periodic checks

# OSRS game tick duration in seconds
TICK_DURATION = 0.6
# Multiplier applied to tickDelay to compute the per-account timeout
# timeout = floor(tickDelay * TICK_TIMEOUT_MULTIPLIER * TICK_DURATION)
# 3.1x allows ~2 missed messages of grace before marking offline.
TICK_TIMEOUT_MULTIPLIER = 3.1

# World types whose stats are separate from the main game (Leagues, DMM,
# beta, tournament, …).  Skill/XP sensors are not updated on these worlds
# so they don't overwrite main-game values; live sensors still update.
NON_MAIN_WORLD_TYPES = frozenset({
    "SEASONAL",
    "DEADMAN",
    "BETA_WORLD",
    "TOURNAMENT_WORLD",
    "QUEST_SPEEDRUNNING",
    "NOSAVE_MODE",
    "PVP_ARENA",
})

# ── Configurable options (stored in ConfigEntry.options) ────────────
# Keys and their defaults.  Defaults preserve prior hardcoded behavior,
# so an entry with no options behaves exactly as before.
CONF_DEATH_LIMIT = "death_limit"
CONF_LOOT_LIMIT = "loot_limit"
CONF_DEFAULT_LIMIT = "default_limit"
CONF_DEDUPE_TTL = "dedupe_ttl"
CONF_PRESENCE_TIMEOUT = "presence_timeout"
# Base URL of the OSRS icon CDN (see icons.py); "" turns icons off.
CONF_ICONS_BASE_URL = "icons_base_url"

DEFAULT_DEATH_LIMIT = 50
DEFAULT_LOOT_LIMIT = 100
DEFAULT_HISTORY_LIMIT = 50
DEFAULT_DEDUPE_TTL = 30
DEFAULT_ICONS_BASE_URL = "https://icons.scapekeeper.com"

# ── Hub mode (see hub.py) ───────────────────────────────────────────
# A Scapekeeper hub (osrs-data-hub) that this entry reads accounts from,
# with an API key, besides (or instead of) paired RuneLite clients.
# Stored in ConfigEntry.data; an empty URL means no hub.
CONF_HUB_URL = "hub_url"
CONF_HUB_API_KEY = "hub_api_key"
# Seconds between two reads of the hub (snapshot and events)
CONF_HUB_POLL_INTERVAL = "hub_poll_interval"
DEFAULT_HUB_POLL_INTERVAL = 10
MIN_HUB_POLL_INTERVAL = 5
MAX_HUB_POLL_INTERVAL = 300

DATA_HUB = "hub"
# Dispatcher signal: the hub connection's state changed (Status sensor)
SIGNAL_HUB_UPDATED = f"{DOMAIN}_hub_updated"
