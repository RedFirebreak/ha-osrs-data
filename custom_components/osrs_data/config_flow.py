"""Config flow for the OSRS Data integration."""
from __future__ import annotations

import logging

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback

from .const import (
    DOMAIN,
    CONF_TITLE,
    PAIRING_CODE_TTL,
    DATA_PAIRING_STORE,
    CONF_DEATH_LIMIT,
    CONF_LOOT_LIMIT,
    CONF_DEFAULT_LIMIT,
    CONF_DEDUPE_TTL,
    CONF_PRESENCE_TIMEOUT,
    CONF_ICONS_BASE_URL,
    DEFAULT_DEATH_LIMIT,
    DEFAULT_LOOT_LIMIT,
    DEFAULT_HISTORY_LIMIT,
    DEFAULT_DEDUPE_TTL,
    DEFAULT_ICONS_BASE_URL,
    PRESENCE_TIMEOUT,
    CONF_HUB_API_KEY,
    CONF_HUB_POLL_INTERVAL,
    CONF_HUB_URL,
    DEFAULT_HUB_POLL_INTERVAL,
    MAX_HUB_POLL_INTERVAL,
    MIN_HUB_POLL_INTERVAL,
)
from .pairing import _generate_pairing_code


async def _validate_hub(hass, user_input: dict) -> tuple[dict | None, str | None]:
    """Check a hub address and API key with ``GET /api/v1/me``.

    Returns (the entry data for the hub, None) or (None, an error key).
    """
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    from .hub import STATUS_UNAUTHORIZED, HubClient, HubError, normalize_hub_url

    url = normalize_hub_url(user_input.get(CONF_HUB_URL, ""))
    key = user_input.get(CONF_HUB_API_KEY, "").strip()
    if not url.lower().startswith(("http://", "https://")):
        return None, "invalid_hub_url"
    if not key:
        return None, "invalid_hub_key"
    try:
        me = await HubClient(async_get_clientsession(hass), url, key).me()
    except HubError as err:
        _LOGGER.debug("Hub check failed: %s", err)
        return None, "invalid_hub_key" if err.status == STATUS_UNAUTHORIZED else "cannot_connect_hub"
    categories = (me.get("key") or {}).get("categories") or []
    if "activity" not in categories:
        # Without it the hub doesn't say who is online.
        return None, "hub_key_needs_activity"
    return {
        CONF_HUB_URL: url,
        CONF_HUB_API_KEY: key,
        CONF_HUB_POLL_INTERVAL: user_input.get(
            CONF_HUB_POLL_INTERVAL, DEFAULT_HUB_POLL_INTERVAL
        ),
    }, None


# hassfest refuses URLs in strings.json: they come in as placeholders.
HUB_PLACEHOLDERS = {"example_url": "https://yourclan.scapekeeper.com"}


def _hub_schema(defaults: dict) -> vol.Schema:
    return vol.Schema({
        vol.Optional(
            CONF_HUB_URL,
            description={"suggested_value": defaults.get(CONF_HUB_URL, "")},
        ): str,
        vol.Optional(
            CONF_HUB_API_KEY,
            description={"suggested_value": defaults.get(CONF_HUB_API_KEY, "")},
        ): str,
        vol.Optional(
            CONF_HUB_POLL_INTERVAL,
            default=defaults.get(CONF_HUB_POLL_INTERVAL, DEFAULT_HUB_POLL_INTERVAL),
        ): vol.All(int, vol.Range(min=MIN_HUB_POLL_INTERVAL, max=MAX_HUB_POLL_INTERVAL)),
    })

_LOGGER = logging.getLogger(__name__)


class OsrsDataConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for OSRS Data."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._device_name: str = "OSRS Data"
        self._pairing_code: str | None = None

    async def async_step_user(self, user_input=None):
        """Step 1: Ask for an integration / device name."""
        if user_input is None:
            schema = vol.Schema({
                vol.Optional(CONF_TITLE, default="OSRS Data"): str,
            })
            return self.async_show_form(step_id="user", data_schema=schema)

        self._device_name = user_input.get(CONF_TITLE, "OSRS Data")
        return await self.async_step_connect()

    async def async_step_connect(self, user_input=None):
        """Step 2: pair a RuneLite client, or read accounts from a hub."""
        return self.async_show_menu(step_id="connect", menu_options=["pair", "hub"])

    async def async_step_hub(self, user_input=None):
        """Step 2b: a Scapekeeper hub's address and an API key for it.

        RuneLite clients can still be paired later from the options.
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            hub_data, error = await _validate_hub(self.hass, user_input)
            if hub_data is not None:
                return self.async_create_entry(
                    title=self._device_name,
                    data={CONF_TITLE: self._device_name, **hub_data},
                )
            errors["base"] = error
        return self.async_show_form(
            step_id="hub",
            data_schema=_hub_schema(user_input or {}),
            errors=errors,
            description_placeholders=HUB_PLACEHOLDERS,
        )

    async def async_step_pair(self, user_input=None):
        """Step 2a: Show a pairing code for the RuneLite client.

        The pair API endpoint needs to be available for RuneLite to call
        while this step is displayed.  We register it here (guarded) and
        store a temporary PairingStore in hass.data so the endpoint can
        find the code.

        When the user clicks Submit we check whether pairing happened:
        - If yes  -> save paired-device data in the entry.
        - If no   -> save the pending code so async_setup_entry can
                     inject it with a fresh TTL (user can still pair).
        """
        if user_input is not None:
            # Check if RuneLite already consumed the code
            pending_pairings = (
                self.hass.data.get(DOMAIN, {}).get("_pending_pairings", {})
            )
            pending = pending_pairings.get(self.flow_id)

            data: dict = {CONF_TITLE: self._device_name}

            if pending and pending.get("result") is not None:
                # Pairing completed while the form was open
                data["initial_devices"] = pending["store"].to_dict()
            elif self._pairing_code:
                # Not yet paired — hand the code to async_setup_entry
                data["initial_pair"] = {
                    "code": self._pairing_code,
                    "device_name": self._device_name,
                }

            # Clean up temp state
            pending_pairings.pop(self.flow_id, None)

            return self.async_create_entry(title=self._device_name, data=data)

        # Generate code on first visit
        if self._pairing_code is None:
            self._pairing_code = _generate_pairing_code()

            # Store a temp PairingStore so the pair endpoint can validate
            from .pairing import PairingStore
            import time

            temp_store = PairingStore()
            temp_store.inject_pending_code(
                self._pairing_code,
                self._device_name,
                time.time() + PAIRING_CODE_TTL,
            )
            self.hass.data.setdefault(DOMAIN, {})
            self.hass.data[DOMAIN].setdefault("_pending_pairings", {})
            self.hass.data[DOMAIN]["_pending_pairings"][self.flow_id] = {
                "store": temp_store,
                "result": None,
            }

            # Ensure the pair endpoint is available during the first
            # config flow (before any entry exists).
            self._ensure_pair_view_registered()

        return self.async_show_form(
            step_id="pair",
            data_schema=vol.Schema({}),
            description_placeholders={
                "code": self._pairing_code,
                "ttl_minutes": str(PAIRING_CODE_TTL // 60),
            },
        )

    def _ensure_pair_view_registered(self) -> None:
        """Register the pair HTTP view once (idempotent)."""
        if self.hass.data.get(DOMAIN, {}).get("_pair_view_registered"):
            return
        try:
            from .api import OsrsPairView

            self.hass.http.register_view(OsrsPairView())
            self.hass.data[DOMAIN]["_pair_view_registered"] = True
            _LOGGER.debug("Registered OsrsPairView during config flow")
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Could not register pair view in config flow", exc_info=True)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Return the options flow handler."""
        return OsrsDataOptionsFlow()


class OsrsDataOptionsFlow(config_entries.OptionsFlow):
    """Options flow — pair additional clients or edit integration settings."""

    def __init__(self) -> None:
        """Initialize options flow."""
        self._device_name: str = "RuneLite Client"
        self._pairing_code: str | None = None

    async def async_step_init(self, user_input=None):
        """Present a menu: pair a new client, or edit settings."""
        return self.async_show_menu(
            step_id="init",
            menu_options=["pair_client", "hub", "settings"],
        )

    async def async_step_hub(self, user_input=None):
        """Connect to a hub, change the connection, or remove it.

        The hub settings live in the entry's data; saving them reloads the
        integration. An empty address removes the hub: its accounts stay,
        as devices that no longer update.
        """
        errors: dict[str, str] = {}
        entry = self.config_entry
        if user_input is not None:
            if not user_input.get(CONF_HUB_URL, "").strip():
                data = {
                    k: v
                    for k, v in entry.data.items()
                    if k not in (CONF_HUB_URL, CONF_HUB_API_KEY, CONF_HUB_POLL_INTERVAL)
                }
                self.hass.config_entries.async_update_entry(entry, data=data)
                return self.async_create_entry(title="", data=dict(entry.options))
            hub_data, error = await _validate_hub(self.hass, user_input)
            if hub_data is not None:
                self.hass.config_entries.async_update_entry(
                    entry, data={**entry.data, **hub_data}
                )
                return self.async_create_entry(title="", data=dict(entry.options))
            errors["base"] = error
        return self.async_show_form(
            step_id="hub",
            data_schema=_hub_schema(user_input or dict(entry.data)),
            errors=errors,
            description_placeholders=HUB_PLACEHOLDERS,
        )

    async def async_step_pair_client(self, user_input=None):
        """Ask for a device name for the new client."""
        if user_input is not None:
            self._device_name = user_input.get("device_name", "RuneLite Client")
            return await self.async_step_pair_code()

        schema = vol.Schema({
            vol.Optional("device_name", default="RuneLite Client"): str,
        })
        return self.async_show_form(step_id="pair_client", data_schema=schema)

    async def async_step_settings(self, user_input=None):
        """Edit configurable integration settings (stored in entry.options)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            # The frontend leaves a cleared text field out: that means
            # "no icon URL", which turns icons off.
            icons_url = user_input.get(CONF_ICONS_BASE_URL, "").strip()
            if icons_url and not icons_url.lower().startswith(("http://", "https://")):
                errors[CONF_ICONS_BASE_URL] = "invalid_icons_url"
            else:
                return self.async_create_entry(
                    title="", data={**user_input, CONF_ICONS_BASE_URL: icons_url}
                )

        opts = {**self.config_entry.options, **(user_input or {})}
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_DEATH_LIMIT,
                    default=opts.get(CONF_DEATH_LIMIT, DEFAULT_DEATH_LIMIT),
                ): vol.All(int, vol.Range(min=1, max=1000)),
                vol.Optional(
                    CONF_LOOT_LIMIT,
                    default=opts.get(CONF_LOOT_LIMIT, DEFAULT_LOOT_LIMIT),
                ): vol.All(int, vol.Range(min=1, max=1000)),
                vol.Optional(
                    CONF_DEFAULT_LIMIT,
                    default=opts.get(CONF_DEFAULT_LIMIT, DEFAULT_HISTORY_LIMIT),
                ): vol.All(int, vol.Range(min=1, max=1000)),
                vol.Optional(
                    CONF_DEDUPE_TTL,
                    default=opts.get(CONF_DEDUPE_TTL, DEFAULT_DEDUPE_TTL),
                ): vol.All(int, vol.Range(min=0, max=600)),
                vol.Optional(
                    CONF_PRESENCE_TIMEOUT,
                    default=opts.get(CONF_PRESENCE_TIMEOUT, PRESENCE_TIMEOUT),
                ): vol.All(int, vol.Range(min=30, max=86400)),
                # No default: a default would come back when the field is
                # cleared, so icons could never be turned off.
                vol.Optional(
                    CONF_ICONS_BASE_URL,
                    description={
                        "suggested_value": opts.get(
                            CONF_ICONS_BASE_URL, DEFAULT_ICONS_BASE_URL
                        )
                    },
                ): str,
            }
        )
        return self.async_show_form(
            step_id="settings", data_schema=schema, errors=errors
        )

    async def async_step_pair_code(self, user_input=None):
        """Show the pairing code."""
        if user_input is not None:
            # User clicked Submit — close the options flow.
            return self.async_create_entry(title="", data=self.config_entry.options)

        # Generate code via the live PairingStore (views already registered)
        entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
        if entry_data:
            pairing_store = entry_data.get(DATA_PAIRING_STORE)
            if pairing_store:
                self._pairing_code = pairing_store.create_pairing_code(
                    self._device_name
                )

        return self.async_show_form(
            step_id="pair_code",
            data_schema=vol.Schema({}),
            description_placeholders={
                "code": self._pairing_code or "Error — integration not ready",
                "ttl_minutes": str(PAIRING_CODE_TTL // 60),
            },
        )
