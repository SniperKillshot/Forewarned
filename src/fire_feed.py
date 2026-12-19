"""Push fire and emergency incidents for each state to a TAK Server.

Incidents come from each state's dispatch feed where it publishes one, with the
state's CAP-AU warnings merged in for alert levels, warning areas and anything
the dispatch feed lacks:

  NSW  RFS major incidents (GeoJSON), enriched from RFS CAP-AU (fuel, resources,
       fire danger, evacuation)
  QLD  QFD ESCAD dispatch (all jobs) + QFD CAP-AU alerts
  VIC  VicEmergency (incidents, warnings, recent burn areas in one feed)
  SA   CFS/MFS current incidents + SA CAP-AU
  WA   DFES incidents + DFES CAP-AU warnings
  TAS  TFS incidents (KML) + TasALERT CAP-AU
  ACT  ESA incidents (ambulance jobs left out)
NT is left out: PFES's incident file asks not to be used or republished.

A CAP alert is joined to its incident by a shared id where the state gives one
(NSW, SA, WA), otherwise when it lies inside the alert's polygon or within a few
kilometres of the alert's point. Its warning level raises the incident's level,
its polygons are drawn as dashed warning areas, and its headline goes into the
details. An alert that matches no incident (a smoke alert, a warning for an
incident the dispatch feed doesn't list) becomes a marker of its own.

Each incident is a marker with an icon from the Forewarned iconset
(tak/fires-iconset.zip): the shape says what it is (fire, hazard reduction or
burn-off, or a non-fire job) and the colour its alert level. A client without
the iconset sees a coloured spot instead. Fireground outlines are solid polygons,
warning areas dashed, in the same colour.

Each state is its own channel: TAK group Fires-<STATE>, certificate
fires-<state>.pem. A GeoChat message goes to All Chat Rooms when an incident
reaches Watch and Act or Emergency Warning, changes level from or to one of
those, or drops out of the feeds while at one.
"""
import asyncio
import json
import logging
import math
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from html import unescape
from xml.sax.saxutils import escape, quoteattr

import requests
from lxml import etree

from src.tak_feed import _cap_polygon, _signed, _ts, chat_cot, delete_cot, send_tls, simplify_ring

logger = logging.getLogger(__name__)

ICONSET_UID = '4f1e9c2a-7b3d-4e8f-9a61-2c5d0e7f3b18'
ICONSET_GROUP = 'Fires'

STATES = ['NSW', 'QLD', 'VIC', 'SA', 'WA', 'TAS', 'ACT']
SOURCES = {
    'NSW': {'geojson': 'https://www.rfs.nsw.gov.au/feeds/majorIncidents.json',
            'cap': 'https://www.rfs.nsw.gov.au/feeds/majorIncidentsCAP.xml'},
    'QLD': {'escad': 'https://services1.arcgis.com/vkTwD8kHw2woKBqV/arcgis/rest/services/'
                     'ESCAD_Current_Incidents_Public/FeatureServer/0/query?where=1%3D1&outFields=*&f=geojson',
            'cap': 'https://publiccontent-gis-psba-qld-gov-au.s3.amazonaws.com/content/Feeds/'
                   'BushfireCurrentIncidents/bushfireAlert_capau.xml'},
    'VIC': {'osom': 'https://emergency.vic.gov.au/public/osom-geojson.json'},
    'SA': {'incidents': 'https://data.eso.sa.gov.au/feeds/prod/cfs_current_incidents.json',
           'cap': 'https://data.eso.sa.gov.au/feeds/prod/cap-au.xml'},
    'WA': {'incidents': 'https://api.emergency.wa.gov.au/v1/incidents',
           'cap': 'https://api.emergency.wa.gov.au/v1/capau'},
    'TAS': {'kml': 'https://www.fire.tas.gov.au/Show?pageId=bfKml',
            'cap': 'https://alert.tas.gov.au/data/cap-au.xml'},
    'ACT': {'incidents': 'https://esa.act.gov.au/feeds/allincidents.json'},
}
USER_AGENT = 'Mozilla/5.0 (compatible; Forewarned/1.0; Home Assistant add-on)'

# Alert level -> (key, colour). Incidents without a warning are split by status:
# still going (blue) or under control (grey).
LEVELS = {
    'emergency warning': ('emergency', 0xFFD32F2F),
    'watch and act': ('watchact', 0xFFF57C00),
    'advice': ('advice', 0xFFFBC02D),
}
ACTIVE = ('active', 0xFF1E88E5)
CONTROLLED = ('controlled', 0xFF78909C)
LEVEL_COLOURS = dict([v for v in LEVELS.values()] + [ACTIVE, CONTROLLED])
LEVEL_RANK = {'controlled': 0, 'active': 0, 'advice': 1, 'watchact': 2, 'emergency': 3}
LEVEL_NAMES = {'emergency': 'EMERGENCY WARNING', 'watchact': 'WATCH AND ACT', 'advice': 'ADVICE',
               'active': 'NOT APPLICABLE', 'controlled': 'NOT APPLICABLE'}
LEVEL_LABELS = {'emergency': 'Emergency Warning', 'watchact': 'Watch and Act', 'advice': 'Advice'}
ANNOUNCE_RANK = LEVEL_RANK['watchact']

CONTROLLED_STATUSES = ('under control', 'controlled', 'contained', 'patrolled', 'patrol', 'safe', 'out',
                       'monitoring', 'finished', 'closed')

POLY_TOLERANCE = 0.0002  # degrees, about 20 m
POLY_MAX_POINTS = 200
POLY_MAX_PER_INCIDENT = 10
MATCH_RADIUS_KM = 5.0
BURN_AREA_MAX_AGE = timedelta(days=3)
AEST = timezone(timedelta(hours=10), 'AEST')


# --- Classification -----------------------------------------------------------

def level_from_text(text):
    """emergency, watchact or advice if the text names an Australian Warning System level."""
    t = (text or '').lower()
    if 'emergency warning' in t:
        return 'emergency'
    if 'watch and act' in t or 'watch & act' in t:
        return 'watchact'
    if re.search(r'\badvice\b', t):
        return 'advice'
    return None


def status_level(status):
    s = (status or '').strip().lower()
    return 'controlled' if any(s == c or s.startswith(c + ' ') for c in CONTROLLED_STATUSES) else 'active'


def incident_kind(type_text, fire=None):
    t = (type_text or '').lower()
    if any(k in t for k in ('hazard reduction', 'burn off', 'burn-off', 'pile burn', 'permitted burn',
                            'planned burn', 'burn area')):
        return 'hr'
    if fire is not None:
        return 'fire' if fire else 'other'
    return 'fire' if re.search(r'fire|smoke|burn', t) else 'other'


def make_incident(ident, title, point, kind, level, fields, rings=(), areas=(), link='', key=None):
    return {'id': re.sub(r'[^A-Za-z0-9_-]', '_', str(ident)), 'key': str(key if key is not None else ident),
            'title': (title or 'Incident').strip(), 'point': point, 'kind': kind, 'level': level,
            'category': LEVEL_LABELS.get(level, 'Not Applicable'), 'colour': LEVEL_COLOURS[level],
            'fields': [(k, str(v).strip()) for k, v in fields if v not in (None, '')],
            'rings': list(rings)[:POLY_MAX_PER_INCIDENT], 'areas': list(areas), 'link': link or ''}


def _title_case(text):
    return ' '.join(w.capitalize() for w in (text or '').split())


def _epoch_local(ms):
    try:
        return datetime.fromtimestamp(int(ms) / 1000, timezone.utc).astimezone(AEST).strftime('%d %b %Y %H:%M AEST')
    except (TypeError, ValueError, OverflowError, OSError):
        return ''


# --- Geometry -----------------------------------------------------------------

def _geometries(geom):
    if not geom:
        return
    if geom.get('type') == 'GeometryCollection':
        for g in geom.get('geometries') or []:
            yield from _geometries(g)
    else:
        yield geom


def _simplify(ring_lonlat):
    if len(ring_lonlat) < 4:
        return None
    simple = simplify_ring([tuple(p[:2]) for p in ring_lonlat], POLY_TOLERANCE, POLY_MAX_POINTS)
    return [[round(lat, 6), round(lon, 6)] for lon, lat in simple] if len(simple) >= 4 else None


def geojson_shapes(geom):
    """(first point as (lat, lon) or None, [rings as [[lat, lon], ...]]) of a GeoJSON geometry."""
    point, rings = None, []
    for g in _geometries(geom):
        coords = g.get('coordinates')
        if not coords:
            continue
        if g['type'] == 'Point' and point is None:
            point = (float(coords[1]), float(coords[0]))
        elif g['type'] == 'Polygon':
            rings.append(coords[0])
        elif g['type'] == 'MultiPolygon':
            rings.extend(p[0] for p in coords if p)
    out = [r for r in (_simplify(r) for r in rings) if r]
    out.sort(key=len, reverse=True)
    return point, out


def centroid(ring):
    body = ring[:-1] if len(ring) > 1 and ring[0] == ring[-1] else ring
    return (sum(p[0] for p in body) / len(body), sum(p[1] for p in body) / len(body))


def distance_km(a, b):
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(min(1, math.sqrt(h)))


def inside(point, ring):
    lat, lon = point
    hit = False
    for (y1, x1), (y2, x2) in zip(ring, ring[1:] + ring[:1]):
        if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / ((y2 - y1) or 1e-12) + x1:
            hit = not hit
    return hit


# --- CAP-AU ---------------------------------------------------------------------

def _child_text(el, name):
    found = el.xpath('./*[local-name()=$n]', n=name)
    return (found[0].text or '').strip() if found and found[0].text else ''


def parse_cap_feed(data):
    """Every CAP alert in a feed, whatever wraps it (EDXL, Atom, RSS or a bare alert)."""
    root = etree.fromstring(data, parser=etree.XMLParser(recover=True, huge_tree=True, resolve_entities=False))
    if root is None:
        return []
    alerts = []
    for alert in root.xpath('//*[local-name()="alert"]'):
        info = alert.xpath('./*[local-name()="info"]')
        if not info:
            continue
        info = info[0]
        params = {}
        for p in info.xpath('./*[local-name()="parameter"]'):
            params[_child_text(p, 'valueName')] = _child_text(p, 'value')
        polygons, circles = [], []
        for area in info.xpath('./*[local-name()="area"]'):
            for el in area.xpath('./*[local-name()="polygon"]'):
                ring = _cap_polygon(el.text)
                if ring:
                    polygons.append(ring)
            for el in area.xpath('./*[local-name()="circle"]'):
                try:
                    centre, radius = (el.text or '').split()
                    lat, lon = (float(v) for v in centre.split(','))
                    circles.append((lat, lon, float(radius)))
                except ValueError:
                    pass
        headline = _child_text(info, 'headline')
        level_text = params.get('AlertLevel') or params.get('WarningLevel') or ''
        point = (circles[0][0], circles[0][1]) if circles else (centroid(polygons[0]) if polygons else None)
        alerts.append({
            'identifier': _child_text(alert, 'identifier'), 'incidents': _child_text(alert, 'incidents'),
            'msg_type': _child_text(alert, 'msgType'), 'event': _child_text(info, 'event'),
            'headline': headline, 'description': _child_text(info, 'description'),
            'web': _child_text(info, 'web'), 'params': params, 'polygons': polygons, 'point': point,
            'level': level_from_text(level_text) or level_from_text(headline),
        })
    return [a for a in alerts if a['msg_type'].lower() != 'cancel']


def merge_alerts(incidents, alerts, link=None, extra_params=(), prefix='cap'):
    """Join CAP alerts to incidents (see module doc); unmatched alerts become incidents."""
    by_key = {i['key']: i for i in incidents}
    standalone = []
    for a in alerts:
        target = None
        key = link(a) if link else None
        if key:
            target = by_key.get(key)
        if target is None and a['polygons']:
            target = next((i for i in incidents if any(inside(i['point'], r) for r in a['polygons'])), None)
        if target is None and a['point'] and incidents:
            dist, nearest = min(((distance_km(a['point'], i['point']), i) for i in incidents), key=lambda x: x[0])
            if dist <= MATCH_RADIUS_KM:
                target = nearest
        areas = [r for r in a['polygons'] if len(r) >= 4]
        extras = [(label, a['params'].get(name)) for name, label in extra_params]
        if target is not None:
            if a['level'] and LEVEL_RANK[a['level']] > LEVEL_RANK[target['level']]:
                target['level'] = a['level']
                target['category'] = LEVEL_LABELS[a['level']]
                target['colour'] = LEVEL_COLOURS[a['level']]
            target['areas'].extend(areas)
            if a['headline'] and a['headline'] != target['title']:
                target['fields'].append(('Alert', a['headline']))
            target['fields'].extend((k, v) for k, v in extras if v)
            target['link'] = target['link'] or a['web']
        elif a['point']:
            ident = '%s-%s' % (prefix, a['identifier'] or len(standalone))
            standalone.append(make_incident(
                ident, a['headline'] or a['event'], a['point'], incident_kind(a['event'] + ' ' + a['headline']),
                a['level'] or 'active',
                [('Event', a['event']), ('Location', a['params'].get('Location'))] + extras +
                [('Details', a['description'][:600])],
                areas=areas, link=a['web']))
    return incidents + standalone


# --- State adapters -------------------------------------------------------------
# Each takes {source name: bytes} (see SOURCES) and returns a list of incidents.

def parse_description(text):
    """RFS description ("KEY: value <br />KEY: value ...") as a dict."""
    out = {}
    for part in re.split(r'<br\s*/?>', text or '', flags=re.I):
        key, sep, value = part.partition(':')
        if sep:
            out[key.strip().upper()] = unescape(value).strip()
    return out


def parse_incidents(feed):
    """NSW RFS major incidents GeoJSON as incidents."""
    incidents = []
    for feature in feed.get('features') or []:
        props = feature.get('properties') or {}
        ident = (props.get('guid') or '').rstrip('/').rsplit('/', 1)[-1] or props.get('title', '')
        if not ident:
            continue
        point, rings = geojson_shapes(feature.get('geometry'))
        if point is None and rings:
            point = centroid(rings[0])
        if point is None:
            continue
        d = parse_description(props.get('description'))
        level = level_from_text(props.get('category')) or status_level(d.get('STATUS'))
        kind = incident_kind(d.get('TYPE'), d.get('FIRE', '').lower() == 'yes')
        incidents.append(make_incident(
            ident, props.get('title'), point, kind, level,
            [('Alert level', (props.get('category') or '').strip() or 'Not stated'), ('Type', d.get('TYPE')),
             ('Status', d.get('STATUS')), ('Location', d.get('LOCATION')), ('Council', d.get('COUNCIL AREA')),
             ('Size', d.get('SIZE')), ('Agency', d.get('RESPONSIBLE AGENCY')), ('Updated', d.get('UPDATED'))],
            rings=rings, link=props.get('link') or ''))
    return incidents


def build_nsw(data):
    incidents = parse_incidents(json.loads(data['geojson']))
    if data.get('cap'):
        alerts = parse_cap_feed(data['cap'])
        for a in alerts:
            # Same incidents and firegrounds as the GeoJSON: only the extra details are wanted
            a['headline'] = ''
            a['polygons'] = []
        incidents = merge_alerts(incidents, [a for a in alerts if a['incidents']], link=lambda a: a['incidents'],
                                 extra_params=[('AllocatedResources', 'Resources'), ('FuelType', 'Fuel'),
                                               ('FireDangerClass', 'Fire danger'), ('Evacuation', 'Evacuation')])
        incidents = [i for i in incidents if not i['id'].startswith('cap-')]
    return incidents


def build_qld(data):
    incidents = []
    for f in json.loads(data['escad']).get('features') or []:
        p = f.get('properties') or {}
        point, _ = geojson_shapes(f.get('geometry'))
        if point is None and p.get('Latitude') is not None:
            point = (float(p['Latitude']), float(p['Longitude']))
        ident = p.get('Master_Incident_Number') or p.get('OBJECTID')
        if point is None or not ident:
            continue
        kind_text = p.get('GroupedType') or ''
        vehicles = '%s assigned, %s on route, %s on scene' % (
            p.get('VehiclesAssigned', 0), p.get('VehiclesOnRoute', 0), p.get('VehiclesOnScene', 0))
        incidents.append(make_incident(
            ident, '%s - %s' % (_title_case(kind_text), _title_case(p.get('Locality'))), point,
            incident_kind(kind_text), status_level(p.get('CurrentStatus')),
            [('Type', _title_case(kind_text)), ('Status', p.get('CurrentStatus')),
             ('Location', ', '.join(x for x in (p.get('Location'), _title_case(p.get('Locality'))) if x)),
             ('Region', p.get('Jurisdiction')), ('Vehicles', vehicles), ('Incident', ident),
             ('Responded', _epoch_local(p.get('Response_Date'))), ('Updated', _epoch_local(p.get('LastUpdate')))],
            link='https://www.fire.qld.gov.au/Current-Incidents'))
    if data.get('cap'):
        incidents = merge_alerts(incidents, parse_cap_feed(data['cap']), prefix='qld-cap')
    return incidents


def build_vic(data, now=None):
    now = now or datetime.now(timezone.utc)
    features = json.loads(data['osom']).get('features') or []
    incidents, alerts, burns = [], [], []
    for f in features:
        p = f.get('properties') or {}
        point, rings = geojson_shapes(f.get('geometry'))
        kind_type = p.get('feedType')
        if kind_type == 'incident':
            if point is None and rings:
                point = centroid(rings[0])
            if point is None:
                continue
            type_text = ' '.join(x for x in (p.get('category1'), p.get('category2')) if x)
            incidents.append(make_incident(
                'vic-%s' % p.get('id'), p.get('sourceTitle') or p.get('name') or p.get('location'), point,
                incident_kind(type_text), status_level(p.get('status')),
                [('Type', p.get('category2') or p.get('category1')), ('Status', p.get('status')),
                 ('Location', p.get('location')), ('Size', p.get('sizeFmt')), ('Resources', p.get('resources')),
                 ('Agency', p.get('sourceOrg')), ('Updated', p.get('updated'))],
                rings=rings, link=p.get('url') or 'https://emergency.vic.gov.au'))
        elif kind_type == 'warning':
            headline = (p.get('text') or p.get('name') or '').split('\n')[0]
            level = level_from_text(p.get('category1')) or level_from_text(p.get('name')) or level_from_text(headline)
            if point is None and rings:
                point = centroid(rings[0])
            alerts.append({'identifier': 'vic-w-%s' % p.get('id'), 'incidents': '', 'event': p.get('category2') or '',
                           'headline': headline, 'description': p.get('location') or '', 'web': p.get('url') or '',
                           'params': {'Location': p.get('location')}, 'polygons': rings, 'point': point,
                           'level': level})
        elif kind_type == 'burn-area' and rings:
            try:
                updated = datetime.fromisoformat((p.get('updated') or '').replace('Z', '+00:00'))
            except ValueError:
                continue
            if updated.tzinfo and now - updated <= BURN_AREA_MAX_AGE:
                burns.append(rings)
    for rings in burns:  # recent burn areas outline the nearest incident's fireground
        if not incidents:
            break
        c = centroid(rings[0])
        dist, nearest = min(((distance_km(c, i['point']), i) for i in incidents), key=lambda x: x[0])
        if dist <= MATCH_RADIUS_KM:
            nearest['rings'] = (nearest['rings'] + rings)[:POLY_MAX_PER_INCIDENT]
    return merge_alerts(incidents, alerts, prefix='vic-w')


def build_sa(data):
    incidents = []
    for x in json.loads(data['incidents']):
        loc = x.get('location') or {}
        inc = x.get('incident') or {}
        try:
            point = (float(loc['coordinates']['lat']), float(loc['coordinates']['lon']))
        except (KeyError, TypeError, ValueError):
            continue
        res = x.get('resources') or {}
        reported = x.get('reported') or {}
        incidents.append(make_incident(
            x.get('id'), '%s - %s' % (_title_case(inc.get('type')), _title_case(loc.get('name'))), point,
            incident_kind(inc.get('type')), status_level(inc.get('status')),
            [('Type', _title_case(inc.get('type'))), ('Status', inc.get('status')), ('Agency', x.get('agency')),
             ('Location', _title_case(loc.get('name'))), ('Fire ban district', _title_case(loc.get('fbd'))),
             ('Resources', '%s ground, %s aircraft' % (res.get('ground', 0), res.get('aircraft', 0))),
             ('Incident level', inc.get('level')), ('Reported', ' '.join(x for x in (reported.get('date'),
                                                                                   reported.get('time')) if x))],
            link='https://www.cfs.sa.gov.au/warnings-restrictions/warnings/incidents-warnings/'))
    if data.get('cap'):
        incidents = merge_alerts(incidents, parse_cap_feed(data['cap']),
                                 link=lambda a: a['identifier'].split('-')[0],
                                 extra_params=[('CallToAction', 'Action')], prefix='sa-cap')
    return incidents


def build_wa(data):
    incidents = []
    for x in json.loads(data['incidents']).get('incidents') or []:
        loc = x.get('location') or {}
        try:
            point = (float(loc['latitude']), float(loc['longitude']))
        except (KeyError, TypeError, ValueError):
            continue
        rings = []
        for g in (x.get('geo-source') or {}).get('features') or []:
            rings += geojson_shapes(g.get('geometry'))[1]
        type_text = x.get('incident-type') or x.get('name') or ''
        incidents.append(make_incident(
            'wa-%s' % (x.get('cad-id') or x.get('id')), '%s - %s' % (type_text, _title_case(loc.get('value'))),
            point, incident_kind(type_text), status_level(x.get('incident-status')),
            [('Type', type_text), ('Status', x.get('incident-status')), ('Location', _title_case(loc.get('value'))),
             ('Council', ', '.join(_title_case(v) for v in x.get('lga') or [])),
             ('Region', ', '.join(_title_case(v) for v in x.get('dfes-regions') or [])),
             ('Started', x.get('start-date-time')), ('Updated', x.get('updated-date-time'))],
            rings=rings, link='https://www.emergency.wa.gov.au/', key=x.get('cad-id') or x.get('id')))
    if data.get('cap'):
        incidents = merge_alerts(incidents, parse_cap_feed(data['cap']),
                                 link=lambda a: (a['params'].get('CAD_ID') or '').strip(), prefix='wa-cap')
    return incidents


def build_tas(data):
    incidents = []
    text = data['kml'].decode('utf-8', 'replace') if isinstance(data['kml'], bytes) else data['kml']
    for ident, name, desc, rest in re.findall(
            r'(?s)<Placemark id="([^"]*)">.*?<name>(.*?)</name>.*?<description>(.*?)</description>(.*?)</Placemark>',
            text):
        desc = unescape(unescape(desc))
        fields = {}
        for label, value in re.findall(r'(?s)<th[^>]*>(.*?)</th>\s*<td[^>]*>(.*?)</td>', desc):
            fields[re.sub(r'<[^>]+>', '', label).strip()] = re.sub(r'<[^>]+>', '', value).strip()
        coords = re.search(r'<coordinates>\s*([-\d.]+)\s*,\s*([-\d.]+)', rest)
        if not coords:
            continue
        a, b = float(coords.group(1)), float(coords.group(2))
        point = (a, b) if a < 0 else (b, a)  # TFS writes lat,lon, against the KML standard; accept either
        level = level_from_text(fields.get('Alert Level')) or status_level(fields.get('Status'))
        incidents.append(make_incident(
            ident, unescape(name), point, incident_kind(fields.get('Type')), level,
            [('Alert level', fields.get('Alert Level')), ('Type', _title_case(fields.get('Type'))),
             ('Status', fields.get('Status')), ('Agency', fields.get('Agency')),
             ('First report', fields.get('First Report')), ('Updated', fields.get('Last Update')),
             ('Incident', fields.get('Incident No'))],
            link='https://www.fire.tas.gov.au/'))
    if data.get('cap'):
        incidents = merge_alerts(incidents, parse_cap_feed(data['cap']), prefix='tas-cap')
    return incidents


def build_act(data):
    incidents = []
    for x in json.loads(data['incidents']):
        if x.get('state') != 'ACT':
            continue  # the feed mirrors NSW RFS incidents too
        d = {}
        for line in re.split(r'<br\s*/?>', x.get('description') or '', flags=re.I):
            k, sep, v = line.partition(':')
            if sep:
                d[k.strip()] = unescape(v).strip()
        if (d.get('Agency') or '').lower() == 'ambulance' or 'AMBULANCE' in (x.get('title') or ''):
            continue
        try:
            coords = (x.get('point') or {}).get('coordinates') or []
            point = (float(coords[0]), float(coords[1]))  # [lat, lon], as strings
        except (IndexError, TypeError, ValueError):
            continue
        incidents.append(make_incident(
            'act-%s' % (x.get('guid') or d.get('Incident Number')), _title_case(x.get('title')), point,
            incident_kind(d.get('Type')), status_level(d.get('Status')),
            [('Type', _title_case(d.get('Type'))), ('Status', d.get('Status')), ('Agency', d.get('Agency')),
             ('Location', _title_case(d.get('Location'))), ('Time of call', d.get('Time of Call')),
             ('Updated', d.get('Updated')), ('Incident', d.get('Incident Number'))],
            link='https://esa.act.gov.au/'))
    return incidents


BUILDERS = {'NSW': build_nsw, 'QLD': build_qld, 'VIC': build_vic, 'SA': build_sa, 'WA': build_wa,
            'TAS': build_tas, 'ACT': build_act}


# --- CoT ------------------------------------------------------------------------

def icon_path(incident):
    return '%s/%s/%s_%s.png' % (ICONSET_UID, ICONSET_GROUP, incident['kind'], incident['level'])


def _remarks(incident):
    lines = [incident['title']] + ['%s: %s' % (k, v) for k, v in incident['fields']]
    lines += ['', incident['link'], 'Source: %s, via Forewarned' % incident.get('source', 'state emergency services')]
    return '\n'.join(lines)


def marker_cot(uid, incident, now, stale):
    lat, lon = incident['point']
    title = incident['title']
    if incident['level'] in LEVEL_LABELS:
        title += ' (%s)' % incident['category']
    return (
        '<event version="2.0" uid=%s type="b-m-p-s-m" how="h-e" time="%s" start="%s" stale="%s">'
        '<point lat="%.6f" lon="%.6f" hae="9999999.0" ce="9999999.0" le="9999999.0"/>'
        '<detail><contact callsign=%s/><usericon iconsetpath=%s/><color argb="%d"/>'
        '<remarks>%s</remarks></detail></event>'
    ) % (quoteattr(uid), _ts(now), _ts(now), _ts(stale), lat, lon, quoteattr(title),
         quoteattr(icon_path(incident)), _signed(incident['colour']), escape(_remarks(incident)))


def area_cot(uid, ring, incident, now, stale, warning=False):
    colour = incident['colour']
    fill = ((0x20 if warning else 0x40) << 24) | (colour & 0xFFFFFF)
    if ring[0] != ring[-1]:
        ring = ring + [ring[0]]
    lat, lon = centroid(ring)
    links = ''.join('<link point="%.6f,%.6f"/>' % (p[0], p[1]) for p in ring)
    return (
        '<event version="2.0" uid=%s type="u-d-f" how="h-e" time="%s" start="%s" stale="%s">'
        '<point lat="%.6f" lon="%.6f" hae="9999999.0" ce="9999999.0" le="9999999.0"/>'
        '<detail>%s<contact callsign=%s/>'
        '<strokeColor value="%d"/><strokeWeight value="2.0"/><strokeStyle value="%s"/>'
        '<fillColor value="%d"/><labels_on value="false"/>'
        '<remarks>%s</remarks></detail></event>'
    ) % (quoteattr(uid), _ts(now), _ts(now), _ts(stale), lat, lon, links,
         quoteattr(incident['title'] + (' warning area' if warning else ' fireground')), _signed(colour),
         'dashed' if warning else 'solid', _signed(fill), escape(_remarks(incident)))


def fireground_cot(uid, ring, incident, now, stale):
    return area_cot(uid, ring, incident, now, stale)


def incident_message(kind, summary):
    lines = ['[%s %s] %s' % (summary.get('agency', 'FIRE'), kind, summary['title'])]
    for key in ('location', 'status', 'size'):
        if summary.get(key):
            lines.append('%s: %s' % (key.capitalize(), summary[key]))
    return '\n'.join(lines)


AGENCY_TAGS = {'NSW': 'RFS', 'QLD': 'QFD', 'VIC': 'VIC', 'SA': 'SA', 'WA': 'DFES', 'TAS': 'TFS', 'ACT': 'ESA'}
SOURCE_NAMES = {'NSW': 'NSW Rural Fire Service', 'QLD': 'Queensland Fire Department',
                'VIC': 'Emergency Management Victoria (VicEmergency)', 'SA': 'SA CFS and MFS',
                'WA': 'DFES Western Australia', 'TAS': 'Tasmania Fire Service and TasALERT',
                'ACT': 'ACT Emergency Services Agency'}


# --- Feed -----------------------------------------------------------------------

class FireFeed:
    """Keeps one state's Fires-<STATE> channel on a TAK Server in step with its feeds."""

    def __init__(self, config, data_dir, state='NSW', sender=None, fetch=None):
        self.state_code = state.upper()
        self.channel = 'Fires-' + self.state_code
        self.host = config['host']
        self.port = int(config.get('port', 8089))
        cert_dir = config.get('cert_dir') or '/ssl/forewarned'
        name = 'fires-' + self.state_code.lower()
        self.cert = os.path.join(cert_dir, name + '.pem')
        self.key = os.path.join(cert_dir, name + '.key')
        self.ca = os.path.join(cert_dir, 'ca.pem')
        self.callsign = '%s Fires %s' % (config.get('callsign') or 'Forewarned', self.state_code)
        self.chat = config.get('fires_chat_enabled', True)
        self.interval = max(60, int(config.get('fires_interval', 300)))
        self.stale_after = max(int(config.get('stale_after', 1800)), 3 * self.interval)
        self.send = sender or (lambda events: send_tls(self.host, self.port, self.cert, self.key, self.ca, events))
        self.fetch = fetch or self._fetch
        self.uid_prefix = 'forewarned.fires.%s.' % self.state_code.lower()
        self.state_path = os.path.join(data_dir, 'tak_state_fires_%s.json' % self.state_code.lower())
        self.state = self._load_state()

    def certificates_present(self):
        return [p for p in (self.cert, self.key, self.ca) if not os.path.isfile(p)]

    def _load_state(self):
        try:
            with open(self.state_path) as f:
                state = json.load(f)
        except (OSError, ValueError):
            state = {}
        state.setdefault('sender_uid', 'Forewarned-%s-%s' % (self.channel, uuid.uuid4().hex[:12]))
        state.setdefault('sent_uids', [])
        state.setdefault('incidents', {})
        return state

    def _save_state(self):
        tmp = self.state_path + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(self.state, f)
        os.replace(tmp, self.state_path)

    @staticmethod
    def _fetch(url):
        resp = requests.get(url, timeout=30, headers={'User-Agent': USER_AGENT})
        resp.raise_for_status()
        return resp.content

    def collect(self):
        """{source name: bytes} for this state. Any failure raises, so a dropout can't clear the map."""
        return {name: self.fetch(url) for name, url in SOURCES[self.state_code].items()}

    def update(self, data=None, now=None):
        now = now or datetime.now(timezone.utc)
        if data is None:
            data = self.collect()
        elif self.state_code == 'NSW' and isinstance(data, dict) and 'features' in data:
            data = {'geojson': json.dumps(data)}  # a bare RFS GeoJSON document
        builder = BUILDERS[self.state_code]
        incidents = builder(data, now) if self.state_code == 'VIC' else builder(data)
        stale = now + timedelta(seconds=self.stale_after)

        events, uids, summaries = [], set(), {}
        for inc in incidents:
            inc['source'] = SOURCE_NAMES[self.state_code]
            base = self.uid_prefix + inc['id']
            if base in uids:
                continue
            uids.add(base)
            events.append(marker_cot(base, inc, now, stale))
            for k, ring in enumerate(inc['rings']):
                uid = '%s.poly%d' % (base, k)
                uids.add(uid)
                events.append(area_cot(uid, ring, inc, now, stale))
            for k, ring in enumerate(inc['areas'][:POLY_MAX_PER_INCIDENT]):
                uid = '%s.warn%d' % (base, k)
                uids.add(uid)
                events.append(area_cot(uid, ring, inc, now, stale, warning=True))
            f = dict(inc['fields'])
            summaries[inc['id']] = {'title': inc['title'], 'level': inc['level'], 'location': f.get('Location', ''),
                                    'status': f.get('Status', ''), 'size': f.get('Size', ''),
                                    'agency': AGENCY_TAGS[self.state_code]}

        for uid in sorted(set(self.state['sent_uids']) - uids):
            events.append(delete_cot(uid, now))

        if self.chat:
            known = self.state['incidents']
            sender = self.state['sender_uid']
            for ident, summary in summaries.items():
                new_rank = LEVEL_RANK[summary['level']]
                previous = known.get(ident)
                old_rank = LEVEL_RANK[previous['level']] if previous else -1
                if previous and previous['level'] == summary['level']:
                    continue
                if new_rank >= ANNOUNCE_RANK:
                    kind = LEVEL_NAMES[summary['level']]
                    if previous and old_rank > new_rank:
                        kind = 'DOWNGRADED TO ' + kind
                    events.append(chat_cot(sender, self.callsign, incident_message(kind, summary), now))
                elif old_rank >= ANNOUNCE_RANK:
                    kind = 'DOWNGRADED TO ' + LEVEL_NAMES[summary['level']]
                    events.append(chat_cot(sender, self.callsign, incident_message(kind, summary), now))
            for ident in sorted(set(known) - set(summaries)):
                if LEVEL_RANK[known[ident]['level']] >= ANNOUNCE_RANK:
                    events.append(chat_cot(sender, self.callsign,
                                           incident_message('NO LONGER LISTED', known[ident]), now))

        if not events:
            return
        self.send(events)
        self.state['sent_uids'] = sorted(uids)
        self.state['incidents'] = summaries
        self._save_state()
        logger.info("TAK feed %s: %d incidents, %d CoT events sent", self.channel, len(incidents), len(events))

    async def start(self):
        while True:
            try:
                await asyncio.to_thread(self.update)
            except Exception as e:
                logger.error("TAK feed %s: %s", self.channel, e)
            await asyncio.sleep(self.interval)
