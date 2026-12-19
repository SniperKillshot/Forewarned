# Changelog

## [1.0.68] - 2026-12-19
### Added
- TAK fire feed (`tak_fires_enabled`, off by default): NSW RFS incidents from
  the Fires Near Me feed on their own TAK channel, group `Fires-NSW`, with the
  certificate `fires-nsw.pem`. Each incident is a marker with an icon from the
  new Fires iconset (`tak/fires-iconset.zip`): flame, burn-off or non-fire
  shape, coloured by alert level. Fireground outlines become polygons in the
  same colour. GeoChat announces Watch and Act and Emergency Warning changes.
  Polled every `tak_fires_interval` seconds (default 300).
- Fire feeds for QLD, VIC, SA, WA, TAS and ACT as well (`tak_fires_states`),
  one channel each (`Fires-<STATE>`, certificate `fires-<state>.pem`).
  Incidents come from dispatch feeds where published (QFD ESCAD, CFS/MFS, DFES,
  TFS, ESA, VicEmergency), with each state's CAP-AU warnings joined on by id or
  location for warning levels, dashed warning areas and extra details. NSW is
  enriched from the RFS CAP feed. NT is left out at PFES's request.
- Cyclone forecast tracks on the TAK weather channels: BOM's Tropical Cyclone
  Forecast Track Map GIS products (only on the FTP while a system is tracked)
  drawn as the likely tracks cone, wind areas by strength (now filled, forecast
  dashed), observed and forecast tracks, and category-coloured cyclone icons
  at the current and forecast positions. GeoChat announces new systems,
  category changes and the end of tracking.
- The iconset is now named Forewarned (same UID), with Fires and Cyclones
  groups.

## [1.0.67] - 2026-12-14
### Added
- TAK Server feed (`tak_*` options, off by default). Every current BOM
  warning in Australia is sent to a TAK Server as filled polygons coloured by
  warning type (warning red, watch orange, advice yellow, cancelled dashed
  green), worked out per CAP info block from the headline because BOM's CAP
  has no explicit level. The warning text is in the shape's details, and a
  GeoChat message goes out when a warning is issued, changes, is cancelled or
  ends.
- One channel per state (TAK groups `Weather-QLD` ... `Weather-NT`, ACT in
  NSW), each sent with its own client certificate from `/ssl/forewarned/`
  (now mapped read-only), because the TAK Server delivers a client's traffic
  to all of its groups. ATAK users switch the state channels on and off.
  `tak_states` picks which states are sent; a state without a certificate is
  skipped.
- Polygons come from BOM's boundary files (public warning districts, marine
  zones, fire weather districts, flood catchments), downloaded monthly and
  cached simplified in `/data/tak_boundaries.json`, because BOM's CAP
  warnings only name area codes. National warnings are split by the state of
  each area.
- With the feed on, the other states' CAP files are downloaded too. A cycle
  in which any CAP file failed to download is skipped for TAK, so a dropout
  can't clear the map.

## [1.0.66] - 2026-08-26
### Fixed
- Manual override switches reverted to OFF within seconds of being turned on
  in Home Assistant, with no trace of it in the addon log. Command-topic
  subscriptions were only ever set up inside `on_connect`, but
  `self.switches` is still empty at that point - the switches are only
  registered afterward, when `initialize_manual_switches()` publishes their
  MQTT discovery configs. So the addon never subscribed to any
  `homeassistant/switch/forewarned/*/set` topic, never saw the toggle,
  never confirmed it, and Home Assistant reverted its optimistic UI state
  after getting no confirmation. `publish_discovery()` now subscribes to
  the switch's command topic itself instead of relying on a connect-time
  pass that always ran too early.
- The "re-evaluate immediately on manual toggle" path
  (`handle_manual_switch_change`) silently never ran: `on_message` fires on
  paho-mqtt's own network thread, which has no asyncio event loop, so
  `asyncio.create_task()` raised `RuntimeError: no running event loop` and
  was swallowed by the surrounding `except Exception`. Now scheduled via
  `asyncio.run_coroutine_threadsafe()` onto the addon's actual event loop
  (captured at `connect()` time).

## [1.0.65] - 2026-08-24
### Fixed
- Manual override switches were still resetting to OFF on every addon
  restart when MQTT was enabled. The v1.0.64 fix repointed
  `self.manual_switches` to the `input_boolean.forewarned_manual_*` entities
  for the non-MQTT fallback, but `initialize_manual_switches()` also reused
  that same mapping to check whether a switch was currently ON before
  restoring it - so with MQTT enabled it was checking an `input_boolean`
  helper that doesn't exist instead of the real
  `switch.forewarned_manual_*` entity, always found nothing, and never
  restored the ON state. Now the MQTT restore check uses the correct
  `switch.forewarned_manual_*` entity ID.

## [1.0.64] - 2026-07-19
### Fixed
- Manual override switches were completely non-functional without MQTT: the
  code checked `switch.forewarned_manual_*`, but MANUAL_SWITCHES.md instructed
  users to create `input_boolean.forewarned_manual_*` helpers instead, so the
  real switch was never seen. The REST-fallback path also used to create its
  own placeholder `switch.*` state via the raw states API, which isn't backed
  by any platform and can't be toggled from the HA UI anyway. Now the
  non-MQTT fallback correctly checks the documented `input_boolean.*` helpers,
  with no pointless placeholder creation.
- Manual switch toggles over MQTT now take effect immediately instead of
  waiting for the next periodic weather/EOC check (up to `check_interval`,
  5 minutes by default)
### Changed
- `_check_manual_overrides()` no longer makes a redundant REST API call to
  Home Assistant for every alert level when MQTT is already connected
- Corrected MANUAL_SWITCHES.md: clarified MQTT (`switch.*`, automatic) vs.
  no-MQTT (`input_boolean.*`, manual setup) entity domains, and fixed an
  incorrect note claiming clear routines never fire when turning off a
  manual switch (they do, if that leaves the alert state inactive)
- Updated hardcoded MQTT discovery `sw_version` (was stale at 1.0.50)

## [1.0.63] - 2026-07-19
### Fixed
- Config saved via the `/config` web page (routines, alert_rules, etc.) no
  longer vanishes on restart — `load_config()` now reads back `/data/config.json`
  before applying HA-managed addon options
- Disabled Flask debug mode in production
- Removed dead `app.voip_integration` reference in favor of the working
  `app_state['voip_integration']`, which also revives the `/api/voip/test-call`
  endpoint (previously always returned "not configured")
- Removed unreachable duplicate `except`/logging code in
  `src/voip_integration.py`'s `_make_sip_call`
- Removed unused `weather_api_key` plumbing (BOM FTP requires no API key)
### Changed
- Downgraded leftover "DEBUG"/"HEATWAVE DEBUG" troubleshooting log lines in
  `weather_monitor.py` from `info` to `debug` level
- `requirements.txt` now reflects the actual local-dev dependency set (removed
  unused `aioftp`; addon container deps still come from the Dockerfile's apk
  packages)
### Docs
- Removed FREEPBX_NOTE.md and VOIP_SUMMARY.md (superseded by
  VOIP_INTEGRATION.md/VOIP_QUICKSTART.md and this changelog)
- Merged GIT_QUICKSTART.md into GITHUB_SETUP.md as a Quick Reference section
- Corrected README/copilot-instructions EOC monitoring description to match
  the actual Guardian IMS API implementation (was describing a generic
  CSS-selector/content-hash scraper that doesn't exist)
- Fixed stale NWS/api.weather.gov troubleshooting reference (project only
  monitors Australian BOM)
- Filled in real repository URL in build.json/repository.json/README (was
  `yourusername`/`YOUR-USERNAME` placeholders)

## [1.0.62] - 2026-04-14
### Fixed
- MQTT discovery no longer publishes an initial retained OFF state that overwrote user/manual switch values

## [1.0.61] - 2026-01-03
### Fixed
- Manual override switches now preserve their state across addon restarts
- MQTT discovery reads existing HA state and restores it instead of resetting to OFF
- Added MQTT state change callback to alert manager for proper switch integration

## [1.0.60] - 2026-01-03
### Fixed
- Fixed MQTT reconnect loop caused by client ID conflicts on addon restart
- MQTT client now uses unique timestamp-based ID to prevent broker session conflicts
- Removed verbose stack trace logging

## [1.0.59] - 2026-01-03
### Changed
- Added stack trace logging for MQTT disconnect events to diagnose reconnect loop

## [1.0.58] - 2026-01-03
### Fixed
- Added check for empty switches dict before subscribing to prevent errors
- Configured MQTT reconnect delays to reduce reconnection loop frequency

## [1.0.57] - 2026-01-03
### Fixed
- Prevented duplicate MQTT client connections that caused rapid connect/disconnect loops
- Reduced MQTT subscription logging verbosity (moved to debug level)

## [1.0.56] - 2026-01-03
### Fixed
- Added detailed logging to PJSUA2 initialization to diagnose segmentation faults
- Reduced PJSIP logging verbosity (level 3) and disabled SIP message logging to prevent crashes

## [1.0.55] - 2026-01-03
### Fixed
- Changed voip_sip_port schema from port? to int(0,65535)? to allow 0 for random port

## [1.0.54] - 2026-01-03
### Added
- Added voip_sip_port configuration option (default: 5060, use 0 for random port)

## [1.0.53] - 2026-01-03
### Fixed
- MQTT integration now correctly reads username/password from nested config structure
- Fixed MQTT authentication "not authorized" errors

## [1.0.52] - 2026-01-03
### Changed
- SIP transport now uses standard port 5060 instead of random port

## [1.0.51] - 2026-01-03
### Fixed
- Added JACK_NO_START_SERVER environment variable to suppress JACK audio server errors
- Fixed SIP transport initialization error: 'str' object has no attribute 'port'
- Improved handling of localAddress string parsing in PJSUA2

## [1.0.50] - 2025-12-31
### Fixed
- Enhanced ALSA error suppression with environment variables and improved asound.conf

## [1.0.49] - 2025-12-31
### Changed
- MQTT integration now disabled by default (prevents connection timeout on startup)
- Improved MQTT connection logging with clear status messages
- Added guidance to enable MQTT when Mosquitto addon is available

## [1.0.48] - 2025-12-31
### Fixed
- SIP transport now uses random available port (port 0) to avoid "Address in use" errors on restart
- Added better error logging for transport creation failures

## [1.0.47] - 2025-12-31
### Fixed
- Suppressed ALSA audio errors in Docker by configuring null audio device in /etc/asound.conf

## [1.0.46] - 2025-12-31
### Changed
- Added debug logging to show raw MQTT settings from options.json for troubleshooting

## [1.0.45] - 2025-12-29
### Changed
- Added username/password status logging to MQTT config loading for diagnostics

## [1.0.44] - 2025-12-28
### Changed
- Improved MQTT connection logging with detailed error messages
- Added connection status feedback and troubleshooting hints
- Enhanced error handling for broker connection failures
- Added MQTT protocol version specification (MQTTv3.1.1)

### Fixed
- Better diagnostic messages for MQTT connection issues

## [1.0.43] - 2025-12-28
### Fixed
- Removed additional duplicate code at end of _check_manual_overrides method

## [1.0.42] - 2025-12-28
### Fixed
- Duplicate code in _check_manual_overrides causing unterminated string literal

## [1.0.41] - 2025-12-28
### Fixed
- Syntax error in local_alert_manager.py from corrupted code merge

## [1.0.40] - 2025-12-28
### Added
- MQTT discovery integration for automatic switch creation with unique IDs
- Manual override switches now created via MQTT with proper entity registry entries
- MQTT configuration options (broker, port, username, password)
- Automatic fallback to REST API if MQTT unavailable
- Device info for all MQTT entities (appears as single Forewarned device in HA)

### Changed
- Manual switches now use MQTT discovery by default (core-mosquitto broker)
- Switch state checking now tries MQTT first, falls back to REST API
- Added py3-paho-mqtt to Dockerfile dependencies

## [1.0.39] - 2025-12-28
### Changed
- Manual switches now check for existing entities before creating temporary states
- Added detailed logging with instructions to create switches via HA UI Helpers
- Updated MANUAL_SWITCHES.md with clear instructions for creating switches with unique IDs
- Temporary switches created as fallback, but users should create proper Helper entities

## [1.0.38] - 2025-12-28
### Changed
- Changed manual override entities from input_boolean to switch domain
- Now uses switch.forewarned_manual_* instead of input_boolean.forewarned_manual_*
- Switches can be managed through HA UI with unique IDs

## [1.0.37] - 2025-12-28
### Added
- Manual override switches for all alert levels
- New entities: input_boolean.forewarned_manual_advisory/watch/warning/emergency
- Manual overrides take highest priority over automated triggers
- Switches automatically initialized on addon startup

## [1.0.36] - 2025-12-28
### Fixed
- Added unique IDs to all Home Assistant entities for UI management
- Entities can now be customized through Home Assistant UI
- Affects: binary_sensor.forewarned_local_alert, all alert level sensors, weather sensor, EOC sensor

## [1.0.35] - 2025-12-27
### Fixed
- TTS voice and speed settings now properly loaded from addon options
- Added tts_voice and tts_speed to VoIP config dictionary mapping
- Log TTS settings on startup for verification

## [1.0.34] - 2025-12-27
### Added
- Configurable TTS voice (en-us, en-gb, en-au, en-sc)
- Configurable TTS speech speed (80-450, default 160)
- New addon options: voip_tts_voice and voip_tts_speed

## [1.0.33] - 2025-12-27
### Added
- Automatic call hangup after TTS playback completes
- WAV file duration detection for precise hangup timing
- 2-second buffer after playback before hangup
- Threading-based timer for scheduled hangup

## [1.0.32] - 2025-12-27
### Fixed
- Increased SIP registration wait timeout from 10 to 30 seconds to prevent 401 errors
- Added periodic status logging during registration wait (every 5 seconds)
- Added double-check of account registration status before making calls
- Verify regIsActive flag to prevent calls with stale registration

## [1.0.31] - 2025-12-27
### Fixed
- Store references to active Call objects to prevent garbage collection
- Fixed 603 Decline issue - calls were being immediately destroyed after answer
- Added active_calls dictionary to maintain call object lifecycle
- Clean up call references when calls disconnect

## [1.0.30] - 2025-12-27
### Fixed
- Added async wait (up to 10 seconds) for SIP registration before making outbound calls
- Prevents call attempts before registration completes
- Logs registration wait status and timeout if registration fails

## [1.0.29] - 2025-12-27
### Fixed
- Added registration state tracking to prevent outbound calls before SIP registration completes
- Outbound calls now wait for confirmed SIP registration
- Added registration_active flag updated by onRegState callback

## [1.0.28] - 2025-12-27
### Fixed
- Added SIP registration state monitoring (onRegState callback)
- Fixed SIP transport to use configurable port (default 5060) instead of random port
- Improved incoming call handling with better error logging
- Added sip_port configuration option

## [1.0.27] - 2025-12-27

### Fixed
- PJSUA audio device error in Docker container (PJMEDIA_EAUD_NODEFDEV)
- Configured PJSUA to use null audio devices for headless operation
- Disabled VAD and echo cancellation for containerized environment

### Changed
- VoIP integration now works in headless Docker environment
- No audio hardware required for SIP calls

## [1.0.26] - 2025-12-27

### Changed
- LDMG status banner now displays operation description from Guardian IMS API
- HTML tags are stripped from description for clean display
- Replaces URL display with actual status message from TLDMG

## [1.0.25] - 2025-12-27

### Fixed
- Removed leftover HTML scraping code causing NameError in process_guardian_response
- Fixed 'selectors' is not defined error

## [1.0.24] - 2025-12-27

### Changed
- Replaced HTML scraping with Guardian IMS API for LDMG monitoring
- Now fetches JSON from `/dashboard/imsOperation` endpoint
- Parses `operationstatus` field for accurate state detection
- No longer dependent on JavaScript rendering or CSS selectors

### Added
- Guardian IMS API integration (disaster.townsville.qld.gov.au)
- Automatic timestamp parameter to prevent caching
- Operation name and description in state attributes

### Removed
- BeautifulSoup HTML scraping
- CSS selector support
- Content hashing for change detection

### Technical
- Lightweight API-based monitoring (no Selenium/Playwright needed)
- Directly reads `operationstatus` from JSON response
- Maps Guardian IMS states to EOC states (Alert, Lean Forward, Stand Up, Stand Down, Inactive)

## [1.0.23] - 2025-12-27

### Removed
- LDMG iframe embed (blocked by Content-Security-Policy frame-ancestors)
- Site cannot be embedded from different origins

### Note
- LDMG monitoring requires manual intervention or alternative approach
- JavaScript-rendered dashboard cannot be scraped with current implementation
- Consider using manual switches for EOC state management

## [1.0.22] - 2025-12-27

### Added
- LDMG dashboard iframe embed in web UI
- Live view of disaster.townsville.qld.gov.au dashboard
- Responsive iframe sizing (800px desktop, 600px mobile)

### Note
- LDMG automation still requires manual switches due to JavaScript-rendered dashboard
- Iframe provides visual monitoring but cannot trigger automations

## [1.0.21] - 2025-12-27

### Changed
- Alert state detection now looks for "Status:Alert" or "Status: Alert"
- Removed requirement for "eoc" + "alert" keywords
- Matches LDMG website format

## [1.0.20] - 2025-12-27

### Added
- Debug logging shows first 500 chars of page content
- Log which keywords are found during state detection
- Log when no EOC keywords found (inactive state)

### Fixed
- Better visibility into why EOC state detection returns inactive
- Helps diagnose keyword matching issues with LDMG website

## [1.0.19] - 2025-12-27

### Fixed
- EOC states now stored on first check, not only on changes
- LDMG status now appears immediately instead of waiting for site change
- Added detailed logging for EOC site checks and state detection
- Log shows detected state, page size, and state changes

### Changed
- EOC state detection happens on every check, not just changes
- eoc_states dictionary populated immediately on first check

## [1.0.18] - 2025-12-27

### Fixed
- Changed from espeak-ng to espeak (available in Alpine stable)
- Removed espeak-ng fallback logic
- TTS now uses standard espeak package

## [1.0.17] - 2025-12-27

### Fixed
- Added debug logging for EOC state updates to shared_state
- Log number of EOC sites and current state when updating
- Added debug log to /api/status endpoint
- Helps diagnose LDMG status not updating issues

## [1.0.16] - 2025-12-27

### Fixed
- Added debug logging for VoIP configuration loading
- Log voip_enabled and voip_alert_numbers from options.json
- Helps diagnose configuration persistence issues

## [1.0.15] - 2025-12-27

### Added
- Custom AlertCall class with TTS playback support
- Custom AlertAccount class to auto-answer incoming calls
- TTS message generation using espeak-ng
- WAV file playback to SIP calls via AudioMediaPlayer
- Automatic incoming call handling with alert status announcement
- Call state and media state callbacks
- espeak-ng TTS engine in Docker image

### Changed
- Outbound calls now play TTS message when answered
- Inbound calls automatically answered and play current alert status
- Full duplex audio support for calls

## [1.0.14] - 2025-12-27

### Fixed
- VoIP calls now use voip_alert_numbers from config
- All configured numbers called for any alert level
- Simplified alert calling logic to match config structure

## [1.0.13] - 2025-12-27

### Added
- Full PJSUA2 SIP registration implementation
- SIP endpoint initialization with UDP transport
- Account registration with digest authentication
- Outbound SIP call capability
- Proper SIP cleanup/shutdown on addon stop
- SIP message trace logging (level 5 verbosity)
- Console logging of all SIP packets for debugging

### Fixed
- VoIP configuration now properly loaded from addon options
- Flat voip_* fields transformed into nested config structure
- SIP backend now actually registers with PBX

## [1.0.12] - 2025-12-27

### Added
- VoIP configuration options in addon config page
- Support for webhook backend (Asterisk/FreePBX)
- Support for SIP backend (direct calling)
- Support for Home Assistant notify service backend
- Authentication options (none, basic, bearer token)
- Configurable alert phone numbers

## [1.0.11] - 2025-12-27

### Fixed
- Package version conflicts by installing only py3-pjsua from edge repository
- lxml symbol errors caused by mixed stable/edge package versions
- Dockerfile now uses --repository flag for targeted edge package installation

## [1.0.10] - 2025-12-27

### Fixed
- API calls in JavaScript now use relative paths for ingress compatibility
- Dashboard and config page now load data correctly through Home Assistant ingress

## [1.0.9] - 2025-12-27

### Added
- Alpine edge repository for access to py3-pjsua package
- py3-pjsua package installed for VoIP integration support
- VoIP calling capabilities now available (requires configuration)

## [1.0.6] - 2025-12-27

### Added
- Individual alert level entities for Home Assistant
  - `binary_sensor.forewarned_alert_advisory`
  - `binary_sensor.forewarned_alert_watch`
  - `binary_sensor.forewarned_alert_warning`
  - `binary_sensor.forewarned_alert_emergency`
  - `sensor.forewarned_alert_level` (text sensor)
- All entities include reason, triggered_by, and timestamp attributes

## [1.0.5] - 2025-12-27

### Fixed
- Ingress path handling for static files (CSS/JS)
- Custom middleware to properly handle X-Ingress-Path header
- Static files now load correctly in Home Assistant ingress panel

## [1.0.4] - 2025-12-27

### Fixed
- Async event loop error when running FTP in thread pool
- FTP thread now returns data to async context properly
- Added favicon handler to prevent 404 errors

## [1.0.3] - 2025-12-27

### Added
- ProxyFix middleware for Home Assistant ingress compatibility

### Fixed
- Ingress CSS and static file loading issues

## [1.0.2] - 2025-12-26

### Changed
- Replaced aioftp with Python stdlib ftplib for BOM FTP access
- FTP operations run in thread pool via asyncio.to_thread()
- No external pip packages needed for FTP functionality

### Fixed
- Multiple syntax errors and duplicate function definitions
- Docker build issues with PEP 668 restrictions

## [1.0.1] - 2025-12-26

### Changed
- Replaced FTP with HTTP for BOM warnings (switched to aiohttp)
- Changed from aioftp to aiohttp for weather data fetching
- Using only Alpine apk packages (no pip dependencies)

### Fixed
- Docker build failures on Alpine Linux
- PEP 668 externally-managed environment issues
- Ingress compatibility for web UI
- Used Flask url_for() for all paths

### Removed
- pjsua2 dependency (optional VoIP, not available in Alpine)
- All pip-only packages replaced with apk equivalents

## [1.0.0] - 2025-11-26

### Added
- Initial release
- Bureau of Meteorology (BOM) alert monitoring for Queensland
- EOC website monitoring with change detection
- Home Assistant integration with binary sensors
- Web dashboard for real-time status
- Automated routine activation (scenes/scripts)
- Configurable alert types and check intervals
- CSS selector support for targeted EOC monitoring
- REST API endpoints for external integration
- Docker container support
- Home Assistant addon configuration

### Features
- Real-time weather alert notifications
- EOC activation detection
- Customizable automation workflows
- Auto-refresh dashboard (30s interval)
- Mobile-responsive web interface
- Severity-based alert styling
- Content hash-based change detection
