"""BOM Tropical Cyclone Forecast Track Maps, as CoT for the TAK feed.

While a cyclone or tropical low is being tracked, BOM puts one zip per regional
product on its FTP (/anon/gen/fwo/IDQ65248.zip and so on). Each holds four
shapefiles, all tagged with the system's distId (AU201415_17U) and name:
  fix       observed, current and forecast positions, with category
  track     the observed track and the forecast track as lines
  windarea  gale, storm and hurricane force wind areas, now and forecast
  areas     the watch and warning zones and the likely tracks area (the cone)
The zips disappear when nothing is being tracked.

On the map: the cone in grey; wind areas orange (gale), red (storm) and purple
(hurricane), filled now and dashed for forecasts; the observed track solid and
the forecast dashed; a cyclone icon at the current position and at each forecast
position, coloured and labelled by category. Icons come from the Forewarned
iconset (tak/fires-iconset.zip, group Cyclones); without it a client shows a
coloured spot.
"""
import io
import logging
import zipfile
from xml.sax.saxutils import escape, quoteattr

from src.tak_feed import _signed, _ts, outer_rings, read_dbf, read_shp_points, read_shp_polygons

logger = logging.getLogger(__name__)

ICONSET_UID = '4f1e9c2a-7b3d-4e8f-9a61-2c5d0e7f3b18'  # same iconset as the fire feed
ICON_GROUP = 'Cyclones'

# Forecast track map product -> TAK state channel. Starred ones on BOM's list are issued
# by a neighbouring office for a system near the border; they still go to this state.
TRACK_PRODUCTS = {
    'IDQ65248': 'QLD', 'IDQ65249': 'QLD', 'IDQ65250': 'QLD', 'IDQ65251': 'QLD', 'IDQ65252': 'NSW',
    'IDD65401': 'NT', 'IDD65402': 'NT', 'IDD65408': 'NT', 'IDD65409': 'NT',
    'IDW60266': 'WA', 'IDW60267': 'WA', 'IDW60268': 'WA', 'IDW60283': 'WA',
}
# Which of BOM's local time strings to show, per channel
LOCAL_TIME_FIELD = {'WA': 'fixTimeWA', 'NT': 'fixTimeNT'}

CATEGORY_COLOURS = {0: 0xFF78909C, 1: 0xFFFDD835, 2: 0xFFFB8C00, 3: 0xFFE53935, 4: 0xFFD81B60, 5: 0xFF8E24AA}
WIND_STYLES = {  # windtype -> (colour, fill alpha now)
    'damaging': (0xFFFB8C00, 0x40),
    'destructive': (0xFFE53935, 0x50),
    'very destructive': (0xFF8E24AA, 0x60),
}
AREA_STYLES = {  # areaType -> (colour, fill alpha, stroke style)
    'likely tracks area': (0xFF9E9E9E, 0x40, 'solid'),
    'warning area': (0xFFE53935, 0x00, 'dashed'),
    'watch area': (0xFFFB8C00, 0x00, 'dashed'),
}
TRACK_COLOUR = 0xFF212121
SOURCE = 'Source: Bureau of Meteorology tropical cyclone forecast track map, via Forewarned'


def _member(z, suffix):
    for name in z.namelist():
        if name.lower().endswith(suffix):
            return z.read(name)
    return None


def _layer(z, pid, layer, geometry):
    """[(row, geometry)] for one layer of the zip; geometry 'point', 'line' or 'polygon'."""
    dbf = _member(z, '.%s.dbf' % layer)
    shp = _member(z, '.%s.shp' % layer)
    if dbf is None or shp is None:
        return []
    rows = read_dbf(dbf)
    if geometry == 'point':
        shapes = read_shp_points(shp)
    elif geometry == 'line':
        shapes = read_shp_polygons(shp, (3, 13, 23))
    else:
        shapes = read_shp_polygons(shp)
    return [(r, g) for r, g in zip(rows, shapes) if g]


def _num(text, default=0):
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return default


def parse_track_zip(data, pid=''):
    """{distId: system} from one forecast track map zip."""
    z = zipfile.ZipFile(io.BytesIO(data))
    systems = {}

    def system(row):
        ident = row.get('distId') or 'unknown'
        return systems.setdefault(ident, {
            'id': ident, 'name': row.get('distName', ''), 'issued': row.get('issueTime', ''),
            'product': pid, 'fixes': [], 'tracks': [], 'winds': [], 'areas': []})

    for row, (lon, lat) in _layer(z, pid, 'fix', 'point'):
        system(row)['fixes'].append({
            'time': row.get('fixTimeUTC', ''), 'offset': _num(row.get('timeOffset')),
            'type': row.get('fixType', ''), 'category': _num(row.get('category')),
            'symbol': row.get('symbol', ''), 'point': [round(lat, 4), round(lon, 4)],
            'local': {k: row.get(k, '').replace('X', ' ') for k in ('fixTimeWA', 'fixTimeNT', 'fixTimeQLD')},
        })
    for row, parts in _layer(z, pid, 'track', 'line'):
        system(row)['tracks'].append({
            'type': row.get('tracktype', ''), 'start': row.get('starttime', ''), 'end': row.get('endtime', ''),
            'parts': [[[round(lat, 4), round(lon, 4)] for lon, lat in part] for part in parts if len(part) >= 2],
        })
    for row, rings in _layer(z, pid, 'windarea', 'polygon'):
        system(row)['winds'].append({
            'type': row.get('windtype', ''), 'marine': row.get('marineType', ''),
            'fixtime': row.get('fixtime', ''), 'fixtype': row.get('fixtype', ''), 'rings': outer_rings(rings),
        })
    for row, rings in _layer(z, pid, 'areas', 'polygon'):
        system(row)['areas'].append({
            'type': row.get('areaType', ''), 'extent': row.get('extent', ''), 'rings': outer_rings(rings)})
    for s in systems.values():
        s['fixes'].sort(key=lambda f: f['offset'])
    return systems


def systems_for_channel(track_zips, channel):
    """The systems tracked by this channel's products, newest issue per system.
    Raises nothing: a zip that won't parse is logged and reported in the second value."""
    systems, failed = {}, False
    for pid, data in sorted((track_zips or {}).items()):
        if TRACK_PRODUCTS.get(pid) != channel:
            continue
        try:
            found = parse_track_zip(data, pid)
        except Exception as e:
            logger.warning("TAK feed: could not read cyclone track %s: %s", pid, e)
            failed = True
            continue
        for ident, s in found.items():
            if ident not in systems or s['issued'] > systems[ident]['issued']:
                systems[ident] = s
    return systems, failed


def current_fix(system):
    current = [f for f in system['fixes'] if f['type'].lower() == 'current']
    if current:
        return current[0]
    past = [f for f in system['fixes'] if f['offset'] <= 0]
    return past[-1] if past else (system['fixes'][0] if system['fixes'] else None)


def system_title(system, category=None):
    name = system['name'] or system['id']
    if category is None:
        fix = current_fix(system)
        category = fix['category'] if fix else 0
    return ('Tropical Low %s' % name) if category <= 0 else ('TC %s' % name)


def _poly(uid, points, title, colour, alpha, style, weight, remarks, now, stale, closed=True):
    if closed and points[0] != points[-1]:
        points = points + [points[0]]
    body = points[:-1] if closed else points
    lat = sum(p[0] for p in body) / len(body)
    lon = sum(p[1] for p in body) / len(body)
    links = ''.join('<link point="%.4f,%.4f"/>' % (p[0], p[1]) for p in points)
    fill = '<fillColor value="%d"/>' % _signed((alpha << 24) | (colour & 0xFFFFFF)) if closed else ''
    return (
        '<event version="2.0" uid=%s type="u-d-f" how="m-g" time="%s" start="%s" stale="%s">'
        '<point lat="%.4f" lon="%.4f" hae="9999999.0" ce="9999999.0" le="9999999.0"/>'
        '<detail>%s<contact callsign=%s/>'
        '<strokeColor value="%d"/><strokeWeight value="%.1f"/><strokeStyle value="%s"/>%s'
        '<labels_on value="false"/><remarks>%s</remarks></detail></event>'
    ) % (quoteattr(uid), _ts(now), _ts(now), _ts(stale), lat, lon, links, quoteattr(title),
         _signed(colour), weight, style, fill, escape(remarks))


def _marker(uid, point, title, icon, colour, remarks, now, stale):
    return (
        '<event version="2.0" uid=%s type="b-m-p-s-m" how="m-g" time="%s" start="%s" stale="%s">'
        '<point lat="%.4f" lon="%.4f" hae="9999999.0" ce="9999999.0" le="9999999.0"/>'
        '<detail><contact callsign=%s/><usericon iconsetpath=%s/><color argb="%d"/>'
        '<remarks>%s</remarks></detail></event>'
    ) % (quoteattr(uid), _ts(now), _ts(now), _ts(stale), point[0], point[1], quoteattr(title),
         quoteattr(icon), _signed(colour), escape(remarks))


def icon_path(category, forecast):
    return '%s/%s/cyclone_%d_%s.png' % (ICONSET_UID, ICON_GROUP, max(0, min(5, category)),
                                        'forecast' if forecast else 'current')


def system_events(system, channel, prefix, now, stale):
    """[(uid, CoT)] for one system: areas first, then wind areas, tracks and positions."""
    out = []
    name = system_title(system)
    time_field = LOCAL_TIME_FIELD.get(channel, 'fixTimeQLD')
    base = '%s.tc.%s' % (prefix, system['id'])
    issued = 'Issued: %s' % system['issued'] if system['issued'] else ''

    for k, area in enumerate(system['areas']):
        colour, alpha, style = AREA_STYLES.get(area['type'].lower(), (0xFF9E9E9E, 0x20, 'dashed'))
        title = '%s %s' % (name, area['type'].lower())
        remarks = '\n'.join(x for x in [title, area['extent'], issued, SOURCE] if x)
        for r, ring in enumerate(area['rings']):
            uid = '%s.area%d.%d' % (base, k, r)
            out.append((uid, _poly(uid, ring, title, colour, alpha, style, 2.0, remarks, now, stale)))

    for k, wind in enumerate(system['winds']):
        colour, alpha = WIND_STYLES.get(wind['type'].lower(), (0xFFFB8C00, 0x30))
        forecast = wind['fixtype'].lower() == 'forecast'
        title = '%s %s winds%s' % (name, wind['type'].lower(), ' (forecast %s)' % wind['fixtime'] if forecast else '')
        remarks = '\n'.join(x for x in [
            title, '%s winds (marine: %s)' % (wind['type'], wind['marine']) if wind['marine'] else '',
            'Valid: ' + wind['fixtime'] if wind['fixtime'] else '', issued, SOURCE] if x)
        for r, ring in enumerate(wind['rings']):
            uid = '%s.wind%d.%d' % (base, k, r)
            out.append((uid, _poly(uid, ring, title, colour, 0 if forecast else alpha,
                                   'dashed' if forecast else 'solid', 2.0, remarks, now, stale)))

    for k, track in enumerate(system['tracks']):
        forecast = track['type'].lower() == 'forecast'
        title = '%s %s track' % (name, track['type'].lower() or 'observed')
        remarks = '\n'.join(x for x in [title, '%s to %s' % (track['start'], track['end']), issued, SOURCE] if x)
        for p, part in enumerate(track['parts']):
            uid = '%s.track%d.%d' % (base, k, p)
            out.append((uid, _poly(uid, part, title, TRACK_COLOUR, 0, 'dashed' if forecast else 'solid',
                                   3.0, remarks, now, stale, closed=False)))

    current = current_fix(system)
    for fix in system['fixes']:
        if fix is not current and fix['type'].lower() != 'forecast':
            continue  # past positions: the observed track shows them
        forecast = fix is not current
        cat = fix['category']
        label = 'Category %d' % cat if cat > 0 else 'Tropical low'
        title = '%s %s' % (name, ('+%dh ' % fix['offset']) if forecast else '') + ('Cat %d' % cat if cat > 0 else 'Low')
        when = fix['local'].get(time_field) or fix['time']
        remarks = '\n'.join(x for x in [
            '%s, %s' % (name, label), ('Forecast position for ' if forecast else 'Position at ') + when,
            issued, SOURCE] if x)
        uid = '%s.fix%+d' % (base, fix['offset'])
        out.append((uid, _marker(uid, fix['point'], title, icon_path(cat, forecast),
                                 CATEGORY_COLOURS.get(max(0, min(5, cat))), remarks, now, stale)))
    return out


def cyclone_summary(system):
    fix = current_fix(system)
    return {'title': system_title(system), 'category': fix['category'] if fix else 0,
            'point': fix['point'] if fix else None}


def cyclone_message(kind, summary):
    lines = ['[BOM CYCLONE] %s %s' % (summary['title'], kind)]
    if kind != 'no longer tracked':
        cat = summary['category']
        lines.append('Category %d' % cat if cat > 0 else 'Tropical low, below cyclone strength')
        if summary.get('point'):
            lines.append('Position %.1f, %.1f' % tuple(summary['point']))
    return '\n'.join(lines)
