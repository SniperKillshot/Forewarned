# Forewarned ⚠️

A Home Assistant addon for monitoring weather alerts and Emergency Operations Center (EOC) status, with automated routine activation based on conditions.

## Features

- **Weather Alert Monitoring**
  - Australian Bureau of Meteorology (BOM) integration via FTP
  - Real-time severe weather warnings (XML and CAP formats)
  - Customizable alert types (Severe Thunderstorm, Flood, Fire Weather, Cyclone, etc.)
  - Automatic Home Assistant notifications
  - Location-based filtering (default: Townsville and surrounds)
  - Only processes Queensland warnings (IDQ prefix)

- **EOC Status Monitoring**
  - Polls the Townsville LDMG Guardian IMS API for operation status
  - Maps status to stand up / lean forward / alert / stand down / inactive
  - Sends a Home Assistant notification and triggers routines on state change
  - Currently supports the Townsville (`disaster.townsville.qld.gov.au`) Guardian
    IMS endpoint only — other configured `eoc_urls` are logged and ignored

- **Automated Routine Activation**
  - Trigger Home Assistant scenes and scripts based on alerts
  - Separate routines for different alert types:
    - Tornado warnings
    - Severe weather
    - EOC activation
  - Customizable automation workflows

- **Web Dashboard**
  - Real-time alert status display
  - Visual indicators for active alerts
  - EOC activation status tracking
  - Auto-refresh every 30 seconds

- **TAK Server Feed (optional)**
  - Every current BOM warning in Australia drawn on ATAK/WinTAK/iTAK maps as
    filled polygons, coloured by type (warning, watch, advice, cancelled),
    with the warning text attached
  - GeoChat message when a warning is issued, changes headline or severity,
    or ends
  - One TAK channel per state, which users switch on and off in ATAK
  - Fire and emergency incidents for every state but NT (dispatch feeds plus
    CAP-AU warnings) as icons, firegrounds and warning areas, one channel per
    state (`Fires-NSW`, `Fires-QLD`, ...)

## Installation

### Home Assistant Add-on Store

1. Navigate to **Supervisor** → **Add-on Store**
2. Click the **⋮** menu → **Repositories**
3. Add this repository URL: `https://github.com/SniperKillshot/Forewarned`
4. Find "Forewarned" in the add-on list
5. Click **Install**

### Manual Installation

1. Copy the `forewarned` folder to `/addons/` on your Home Assistant instance
2. Restart Home Assistant
3. Navigate to **Supervisor** → **Add-on Store**
4. Refresh the page
5. Install "Forewarned"

## Configuration

### Basic Setup

```yaml
check_interval: 300  # Check interval in seconds (default: 5 minutes)
location: "Townsville"  # Location to filter warnings for
alert_entities: []   # Home Assistant entities to monitor
eoc_urls: []         # EOC websites to monitor
```

### Advanced Configuration

```yaml
check_interval: 180

# Location to monitor (filters warnings for this area)
location: "Townsville"

# EOC URLs to monitor — currently only the Townsville LDMG Guardian IMS
# endpoint is actually supported; other URLs are logged as unsupported and
# skipped.
eoc_urls:
  - "https://disaster.townsville.qld.gov.au/"

# Home Assistant routines (scenes/scripts to activate)
routines:
  tornado_warning:
    - script.close_all_blinds
    - scene.basement_lights
  severe_weather:
    - script.secure_outdoor_items
    - scene.all_lights_on
  eoc_activated:
    - script.emergency_prep
    - scene.communication_mode
```

### TAK Server Feed

Sends every current BOM warning in Australia to a TAK Server over its TLS
streaming port, as one **channel per state**: TAK groups `Weather-QLD`,
`Weather-NSW`, `Weather-VIC`, `Weather-SA`, `Weather-WA`, `Weather-TAS` and
`Weather-NT` (ACT warnings are in NSW). ATAK shows each group a user belongs
to as a channel they can switch on and off themselves.

The TAK Server delivers a client's traffic to every group that client is in,
so each state needs its own client certificate, in its own group.

BOM's CAP warnings name their areas by code (`QLD_PW015` and so on), not by
polygon. The addon draws them from BOM's own boundary files: public warning
districts, marine zones, fire weather districts and flood catchments. It
downloads them once a month (about 60 MB, a minute or two) and caches the
simplified shapes in `/data/tak_boundaries.json`.

1. On the TAK Server, make a certificate per state, each in its state's group:
   ```bash
   cd /opt/tak/certs
   for S in QLD NSW VIC SA WA TAS NT; do
     s=$(echo $S | tr A-Z a-z)
     ./makeCert.sh client forewarned-$s
     (cd /opt/tak && java -jar utils/UserManager.jar certmod -g Weather-$S certs/files/forewarned-$s.pem)
   done
   ```
2. Copy each certificate and its private key, decrypted (`openssl pkey -in
   files/forewarned-qld.key` with the certificate password from
   `cert-metadata.sh`), plus `ca.pem`, to Home Assistant's
   `/ssl/forewarned/` as `qld.pem`, `qld.key`, `nsw.pem`, `nsw.key`, ...
   and `ca.pem`. A state without both files is left out.
3. Set the addon options and restart:
   ```yaml
   tak_enabled: true
   tak_host: "192.0.2.10"     # TAK Server address
   tak_port: 8089
   tak_states: [QLD, NSW, VIC, SA, WA, TAS, NT]
   tak_callsign: "Forewarned" # GeoChat sender is "Forewarned QLD" etc.
   tak_chat_enabled: true
   ```
4. Add TAK users to the `Weather-*` groups they may follow. In ATAK they
   then turn each state's channel on or off.

Each state's warning areas are drawn as filled polygons coloured by warning
type, with the warning text in the shape's details:

| Type | Colour | Taken from the headline |
|---|---|---|
| Warning | Red | anything not below |
| Watch | Orange | "Watch" (Flood Watch, Watch and Act) |
| Advice | Yellow | "Advice" or "Advisory" |
| Cancelled | Green, dashed, fainter | "Cancellation", or a CAP Cancel message |

BOM's CAP has no explicit warning level, so the type comes from the wording.
One BOM product can mix types: a heatwave warning often carries a
cancellation for some districts, and each part gets its own colour.
Cancelled areas stay on the map until BOM stops listing the cancellation.

GeoChat messages go to All Chat Rooms in that channel when a warning is
issued (`[BOM WARNING]`, `[BOM WATCH]`, `[BOM ADVICE]`), changes
(`[BOM UPDATE]`), is cancelled (`[BOM CANCELLED]`) or ends (`[BOM ENDED]`).
Shapes are re-sent every check and go stale 30 minutes after the last one, so
devices that connect later catch up, and a stopped addon doesn't leave old
warnings on the map. Ended warnings are deleted from the map straight away.

#### Cyclone tracks

While BOM is tracking a tropical cyclone or low, its Tropical Cyclone Forecast
Track Map is also published as GIS data (`IDQ65248`-`IDQ65252`, `IDD65401`,
`IDD65402`, `IDD65408`, `IDD65409`, `IDW60266`-`IDW60268`, `IDW60283` as zips
on the FTP; they only exist while a system is active). Each is drawn on its
state's channel (QLD, NSW for `IDQ65252`, NT, WA):

- The likely tracks area (the cone) in grey, and the watch and warning zones as
  dashed orange and red outlines.
- Wind areas: gale orange, storm red, hurricane purple; filled for now,
  dashed outlines for forecast times.
- The observed track as a solid line, the forecast track dashed.
- A cyclone icon at the current position and at each forecast position,
  coloured by category with the number on it (L for a tropical low): solid
  for now, hollow for forecasts. Icons are in the Cyclones group of the
  Forewarned iconset (`tak/fires-iconset.zip`).

GeoChat posts `[BOM CYCLONE] TC <name> tracked`, `upgraded`, `downgraded` and
`no longer tracked`. If a track map fails to download or parse, the cyclone
shapes already on the map are left as they are for that cycle.

### TAK Fire Feeds (all states but NT)

With `tak_fires_enabled: true` (and the TAK feed configured above), each state
in `tak_fires_states` gets its own channel, TAK group `Fires-<STATE>`, sent
with the certificate `fires-<state>.pem` / `fires-<state>.key` in
`tak_cert_dir`, every `tak_fires_interval` seconds (default 300). Incidents come
from the state's dispatch feed where it has one, with its CAP-AU warnings merged
in for warning levels, warning areas and extra details:

| State | Incidents from | CAP-AU merged | Joined by |
|---|---|---|---|
| NSW | RFS major incidents (GeoJSON) | RFS CAP (fuel, resources, fire danger, evacuation) | incident id |
| QLD | QFD ESCAD dispatch (all jobs, with vehicles) | QFD bushfire alerts | location |
| VIC | VicEmergency (incidents, warnings, burn areas from the last 3 days) | warnings in the same feed | location |
| SA | CFS/MFS current incidents | SA CAP-AU | incident id |
| WA | DFES incidents | DFES CAP-AU | CAD id |
| TAS | TFS incidents (KML) | TasALERT CAP-AU | location |
| ACT | ESA incidents (ambulance jobs left out) | none published | |

"Location" means the incident lies inside the alert's polygon or within 5 km of
its point. A warning raises an incident's level but never lowers it; an alert
that matches no incident becomes a marker of its own. NT is left out because
PFES's incident file asks not to be used or republished. If any of a state's
feeds can't be fetched, that state skips the cycle rather than clearing the map.

```sh
cd /opt/tak/certs
for s in nsw qld vic sa wa tas act; do
  ./makeCert.sh client forewarned-fires-$s
  (cd /opt/tak && java -jar utils/UserManager.jar certmod -g Fires-${s^^} certs/files/forewarned-fires-$s.pem)
done
# copy each pem and decrypted key to /ssl/forewarned/fires-<state>.pem / .key
```

Each incident is a marker whose icon comes from the **Fires iconset**
(`tak/fires-iconset.zip`, built by `tools/make_fire_iconset.py`). The shape
gives the kind and the colour the alert level:

| Shape | Kind | | Colour | Alert level |
|---|---|---|---|---|
| Flame | Fire | | Red | Emergency Warning |
| Flame on a square | Hazard reduction, burn-off | | Orange | Watch and Act |
| Triangle with ! | Non-fire job (MVA, storm, alarm) | | Yellow | Advice |
| | | | Blue | Not Applicable, still active |
| | | | Grey | Not Applicable, under control |

Fireground outlines are solid polygons and CAP warning areas dashed, in the incident's colour.
Clients need the iconset imported once: hand it out with the TAK Server's
connection profile or Data Sync, or import the zip in ATAK. Without it a
marker shows as a spot in the same colour. Fireground outlines in the feed are
drawn as polygons in the incident's colour, and the marker's details carry the
location, status, size, agency and update time.

A GeoChat message (`[RFS WATCH AND ACT]`, `[RFS EMERGENCY WARNING]`,
`[RFS DOWNGRADED TO ...]`, `[RFS NO LONGER LISTED]`) goes to All Chat Rooms
when an incident reaches, changes from or leaves Watch and Act or Emergency
Warning; `tak_fires_chat_enabled: false` turns that off. Incidents that drop
out of the feed are deleted from the map.

## Home Assistant Integration

Forewarned creates the following entities in Home Assistant:

### Binary Sensors

- `binary_sensor.forewarned_weather_alert` - Weather alert status
  - Attributes: `alert_count`, `alerts`, `last_check`
  
- `binary_sensor.forewarned_eoc_active` - EOC activation status
  - Attributes: `monitored_sites`, `activated_sites`, `sites`, `last_check`

- `binary_sensor.forewarned_local_alert` - Combined alert state (see [LOCAL_ALERT_STATE.md](LOCAL_ALERT_STATE.md))
  - Attributes: `alert_level`, `reason`, `triggered_by`, `timestamp`

### Manual Override Switches (Optional)

You can add input_boolean switches to manually activate alert levels for testing or manual activations. See [MANUAL_SWITCHES.md](MANUAL_SWITCHES.md) for setup instructions.

```yaml
input_boolean:
  forewarned_manual_advisory:
    name: "Forewarned Manual Advisory"
  forewarned_manual_watch:
    name: "Forewarned Manual Watch"
  forewarned_manual_warning:
    name: "Forewarned Manual Warning"
  forewarned_manual_emergency:
    name: "Forewarned Manual Emergency"
```

### Services

Use these entities in your automations:

```yaml
automation:
  - alias: "Notify on Weather Alert"
    trigger:
      platform: state
      entity_id: binary_sensor.forewarned_weather_alert
      to: "on"
    action:
      service: notify.mobile_app
      data:
        message: "Weather alert active!"
```

## API Endpoints

The web interface exposes REST API endpoints:

- `GET /api/status` - Overall status
- `GET /api/weather` - Weather alerts
- `GET /api/eoc` - EOC states
- `GET /health` - Health check

## Development

### Project Structure

```
forewarned/
├── src/
│   ├── __init__.py
│   ├── config.py           # Configuration management
│   ├── weather_monitor.py  # Weather alert monitoring
│   ├── eoc_monitor.py      # EOC website monitoring
│   ├── ha_integration.py   # Home Assistant API client
│   └── web_ui.py           # Flask web interface
├── templates/
│   └── index.html          # Dashboard HTML
├── static/
│   ├── style.css           # Dashboard styles
│   └── script.js           # Dashboard JavaScript
├── config.json             # Addon configuration
├── Dockerfile              # Container build
├── requirements.txt        # Python dependencies
├── run.sh                  # Startup script
└── main.py                 # Application entry point
```

### Local Development

In the addon container, dependencies are installed via Alpine `apk` packages in
the `Dockerfile`, not pip. For local development outside Docker:

```bash
# Install dependencies
pip install -r requirements.txt

# Set environment variables
export SUPERVISOR_TOKEN="your-token"

# Run the application
python main.py
```

The web interface will be available at `http://localhost:5000`

## Supported Alert Types

Default monitored weather warnings from BOM:
- Severe Thunderstorm Warning
- Severe Weather Warning
- Flood Warning
- Fire Weather Warning
- Tropical Cyclone Warning
- Tsunami Warning

Customize in configuration to add more types. The system monitors warnings in XML and CAP formats from `ftp://ftp.bom.gov.au/anon/gen/fwo/`.

## EOC Monitoring

The EOC monitor polls the Townsville LDMG Guardian IMS API (JSON) and maps its
`operationstatus` field to one of: `stand up`, `lean forward`, `alert`,
`stand down`, `inactive`. A Home Assistant notification is sent and the matching
`eoc_<state>` routine is triggered whenever the mapped state changes. Only the
Townsville `disaster.townsville.qld.gov.au` URL is currently wired up — this is
not a generic scraper.

## Troubleshooting

### No Weather Alerts Appearing

1. Check BOM FTP availability: `ftp://ftp.bom.gov.au/anon/gen/fwo/`
2. Verify internet connectivity
3. Check logs for FTP/parsing errors

### EOC Monitor Not Detecting Changes

1. Verify `eoc_urls` includes the Townsville LDMG URL — other URLs are not supported yet
2. Check that the Guardian IMS API (`https://disaster.townsville.qld.gov.au/dashboard/imsOperation`) is reachable
3. Check logs for the mapped status vs. the raw `operationstatus` value

### Home Assistant Integration Not Working

1. Verify `SUPERVISOR_TOKEN` is set
2. Check addon has `homeassistant_api: true` in config
3. Review logs for API call failures

## License

MIT License - See LICENSE file for details

## Support

For issues and feature requests, please use the GitHub issue tracker.

## Credits

Built with:
- Flask - Web framework
- BeautifulSoup4 - HTML parsing
- aiohttp - Async HTTP client
- Australian Bureau of Meteorology (BOM) FTP feed
- Townsville LDMG Guardian IMS API
