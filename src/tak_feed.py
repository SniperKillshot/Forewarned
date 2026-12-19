"""Push BOM warnings to a TAK Server as filled polygons and GeoChat messages.

The weather monitor hands over the CAP (.cap.xml) version of every warning BOM
lists, nationally. BOM's CAP warnings name their areas by AMOC area code
(QLD_PW015 and so on) instead of carrying polygons, so the shapes come from
BOM's own boundary files (ftp.bom.gov.au/anon/home/adfd/spatial), downloaded
once a month, simplified and cached.

There is one channel per state: a TAK group (Weather-QLD, Weather-NSW, ...)
with its own client certificate, because the TAK Server delivers a client's
traffic to every group that client is in. ATAK users switch channels on and
off themselves. Each cycle, each channel sends its state's warning areas as CoT
shapes, deletes shapes for areas no longer warned, and posts a GeoChat message
to All Chat Rooms when a warning is issued, changes, is cancelled or ends.
Polygons are coloured by warning type: warning red, watch orange, advice
yellow, cancelled green.
"""
import io
import json
import logging
import os
import socket
import ssl
import struct
import time
import uuid
from datetime import datetime, timedelta, timezone
from ftplib import FTP
from xml.sax.saxutils import escape, quoteattr

from lxml import etree

logger = logging.getLogger(__name__)

CAP_NS = {'cap': 'urn:oasis:names:tc:emergency:cap:1.2'}
AEST = timezone(timedelta(hours=10), 'AEST')  # Queensland has no daylight saving

BOM_FTP_HOST = 'ftp.bom.gov.au'
SPATIAL_PATH = '/anon/home/adfd/spatial'
# Area code type (the two letters after the state) -> BOM boundary file
BOUNDARY_LAYERS = {
    'PW': 'IDM00001',  # public warning districts
    'MW': 'IDM00003',  # marine zones
    'FW': 'IDM00007',  # fire weather districts
    'RC': 'IDM00017',  # flood warning river catchments
}
BOUNDARY_MAX_AGE = 30 * 86400
BOUNDARY_RETRY = 3600
SIMPLIFY_TOLERANCE = 0.005  # degrees, about 500 m
MAX_POINTS = 300            # per ring, after simplification
MIN_PART_FRACTION = 0.05    # drop islands smaller than this share of the largest part

# Warning type -> (colour, fill alpha, stroke style). BOM's CAP has no explicit
# warning level, so the type comes from the headline: see warning_category().
CATEGORY_STYLES = {
    'warning': (0xFFE53935, 0x50, 'solid'),     # red
    'watch': (0xFFFB8C00, 0x50, 'solid'),       # orange
    'advisory': (0xFFFDD835, 0x50, 'solid'),    # yellow
    'cancelled': (0xFF43A047, 0x30, 'dashed'),  # green, fainter, dashed
}
CATEGORY_LABELS = {'warning': 'WARNING', 'watch': 'WATCH', 'advisory': 'ADVICE', 'cancelled': 'CANCELLED'}
CATEGORY_ORDER = ['cancelled', 'advisory', 'watch', 'warning']
SEVERITY_ORDER = ['unknown', 'minor', 'moderate', 'severe', 'extreme']


# --- BOM boundary files -----------------------------------------------------

def read_dbf(data):
    """Rows of a dBase file as dicts, in file order (deleted rows included, to stay aligned with the .shp)."""
    nrec, hlen, rlen = struct.unpack('<IHH', data[4:12])
    fields = []
    for off in range(32, hlen - 1, 32):
        desc = data[off:off + 32]
        if desc[0] == 0x0D:
            break
        fields.append((desc[:11].split(b'\0')[0].decode('ascii'), desc[16]))
    rows = []
    for i in range(nrec):
        rec = data[hlen + i * rlen:hlen + (i + 1) * rlen]
        pos, row = 1, {}
        for name, length in fields:
            row[name] = rec[pos:pos + length].decode('latin-1').strip()
            pos += length
        rows.append(row)
    return rows


def read_shp_polygons(data, shape_types=(5, 15, 25)):
    """One entry per shapefile record: a list of rings (or line parts) of (lon, lat), or None if
    not one of shape_types. Polygons by default; pass (3, 13, 23) for polylines."""
    out, pos = [], 100
    while pos + 8 <= len(data):
        words = struct.unpack('>i', data[pos + 4:pos + 8])[0]
        content = data[pos + 8:pos + 8 + words * 2]
        pos += 8 + words * 2
        if len(content) < 44 or struct.unpack('<i', content[:4])[0] not in shape_types:
            out.append(None)
            continue
        nparts, npoints = struct.unpack('<ii', content[36:44])
        parts = list(struct.unpack('<%di' % nparts, content[44:44 + 4 * nparts])) + [npoints]
        base = 44 + 4 * nparts
        coords = struct.unpack('<%dd' % (2 * npoints), content[base:base + 16 * npoints])
        points = list(zip(coords[0::2], coords[1::2]))
        out.append([points[parts[k]:parts[k + 1]] for k in range(nparts)])
    return out


def read_shp_points(data):
    """One (lon, lat) per shapefile record, or None if the record isn't a point."""
    out, pos = [], 100
    while pos + 8 <= len(data):
        words = struct.unpack('>i', data[pos + 4:pos + 8])[0]
        content = data[pos + 8:pos + 8 + words * 2]
        pos += 8 + words * 2
        if len(content) >= 20 and struct.unpack('<i', content[:4])[0] in (1, 11, 21):
            out.append(struct.unpack('<2d', content[4:20]))
        else:
            out.append(None)
    return out


def ring_area(ring):
    """Signed area (shoelace). Shapefile outer rings run clockwise, so they come out negative."""
    total = 0.0
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
        total += x1 * y2 - x2 * y1
    return total / 2


def _thin(ring, tol):
    """Drop points within tol of the last kept point: cheap, and shrinks dense coastlines a lot."""
    out = [ring[0]]
    for p in ring[1:-1]:
        if abs(p[0] - out[-1][0]) > tol or abs(p[1] - out[-1][1]) > tol:
            out.append(p)
    out.append(ring[-1])
    return out


def douglas_peucker(points, tol):
    if len(points) < 3:
        return list(points)
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        s, e = stack.pop()
        (x1, y1), (x2, y2) = points[s], points[e]
        dx, dy = x2 - x1, y2 - y1
        norm = (dx * dx + dy * dy) ** 0.5
        dmax, idx = 0.0, None
        for i in range(s + 1, e):
            x, y = points[i]
            if norm == 0:
                d = ((x - x1) ** 2 + (y - y1) ** 2) ** 0.5
            else:
                d = abs(dy * x - dx * y + x2 * y1 - y2 * x1) / norm
            if d > dmax:
                dmax, idx = d, i
        if idx is not None and dmax > tol:
            keep[idx] = True
            stack.append((s, idx))
            stack.append((idx, e))
    return [p for p, k in zip(points, keep) if k]


def simplify_ring(ring, tol=SIMPLIFY_TOLERANCE, max_points=MAX_POINTS):
    """Closed, simplified copy of ring with at most max_points points."""
    if ring[0] != ring[-1]:
        ring = list(ring) + [ring[0]]
    while True:
        out = douglas_peucker(_thin(ring, tol / 2), tol)
        if len(out) <= max_points or tol > 1:
            return out
        tol *= 1.5


def outer_rings(rings):
    """Simplified outer rings of one district as [[lat, lon], ...], small islands and holes dropped."""
    measured = [(r, ring_area(r)) for r in rings if len(r) >= 4]
    outer = [(r, -a) for r, a in measured if a < 0] or [(r, abs(a)) for r, a in measured]
    if not outer:
        return []
    biggest = max(a for _, a in outer)
    kept = sorted((x for x in outer if x[1] >= biggest * MIN_PART_FRACTION), key=lambda x: -x[1])
    result = []
    for ring, _ in kept:
        simple = simplify_ring(ring)
        if len(simple) >= 4:
            result.append([[round(lat, 5), round(lon, 5)] for lon, lat in simple])
    return result


def build_boundaries(fetch, state_prefix):
    """{area code: {'name', 'rings'}} for one state, from BOM's boundary files. fetch(filename) -> bytes."""
    areas = {}
    for layer in BOUNDARY_LAYERS.values():
        rows = read_dbf(fetch(layer + '.dbf'))
        shapes = read_shp_polygons(fetch(layer + '.shp'))
        for row, rings in zip(rows, shapes):
            code = row.get('AAC', '')
            if rings and code.startswith(state_prefix):
                simple = outer_rings(rings)
                if simple:
                    areas[code] = {'name': row.get('DIST_NAME') or code, 'rings': simple}
    return areas


def fetch_bom_spatial(filename):
    with FTP(BOM_FTP_HOST, timeout=120) as ftp:
        ftp.login()
        ftp.cwd(SPATIAL_PATH)
        buf = io.BytesIO()
        ftp.retrbinary('RETR ' + filename, buf.write)
        return buf.getvalue()


# --- CAP --------------------------------------------------------------------

def _parse_time(text):
    if not text:
        return None
    try:
        value = datetime.fromisoformat(text.strip().replace('Z', '+00:00'))
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _cap_polygon(text):
    """CAP polygon text ("lat,lon lat,lon ...") as [[lat, lon], ...]."""
    ring = []
    for pair in (text or '').split():
        try:
            lat, lon = (float(v) for v in pair.split(','))
        except ValueError:
            return []
        ring.append([lat, lon])
    return ring if len(ring) >= 4 else []


def parse_cap(xml_bytes, product_id):
    root = etree.fromstring(xml_bytes)

    def text(el, tag):
        return (el.findtext('cap:' + tag, default='', namespaces=CAP_NS) or '').strip()

    infos = []
    for info in root.findall('cap:info', CAP_NS):
        areas = []
        for area in info.findall('cap:area', CAP_NS):
            codes = [
                (g.findtext('cap:value', default='', namespaces=CAP_NS) or '').strip()
                for g in area.findall('cap:geocode', CAP_NS)
                if (g.findtext('cap:valueName', default='', namespaces=CAP_NS) or '').strip() == 'AMOC-AreaCode'
            ]
            polygons = [p for p in (_cap_polygon(el.text) for el in area.findall('cap:polygon', CAP_NS)) if p]
            areas.append({'desc': text(area, 'areaDesc'), 'codes': [c for c in codes if c], 'polygons': polygons})
        infos.append({
            'event': text(info, 'event'),
            'headline': text(info, 'headline'),
            'description': text(info, 'description'),
            'instruction': text(info, 'instruction'),
            'severity': text(info, 'severity') or 'Unknown',
            'urgency': text(info, 'urgency'),
            'expires': _parse_time(text(info, 'expires')),
            'web': text(info, 'web'),
            'areas': areas,
        })
    msg_type = text(root, 'msgType')
    for info in infos:
        info['category'] = warning_category(info, msg_type)
    return {'id': product_id, 'msg_type': msg_type, 'infos': infos}


def warning_category(info, msg_type=''):
    """warning, watch, advisory or cancelled, from the message type and headline wording."""
    text = ('%s %s' % (info.get('headline', ''), info.get('event', ''))).lower()
    if msg_type.lower() == 'cancel' or 'cancellation' in text or 'cancelled' in text:
        return 'cancelled'
    if 'watch' in text:  # Flood Watch, Cyclone Watch, Watch and Act
        return 'watch'
    if 'advice' in text or 'advisory' in text:
        return 'advisory'
    return 'warning'


def current_infos(warning, now):
    """The warning's infos that haven't expired, cancellations included."""
    return [i for i in warning['infos'] if not i['expires'] or i['expires'] > now]


def top_category(infos):
    return max((i['category'] for i in infos), key=CATEGORY_ORDER.index, default='warning')


def top_severity(infos):
    def rank(s):
        s = s.lower()
        return SEVERITY_ORDER.index(s) if s in SEVERITY_ORDER else 0
    return max((i['severity'] for i in infos), key=rank, default='Unknown')


# --- CoT --------------------------------------------------------------------

def _ts(when):
    return when.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'


def _signed(argb):
    return argb - (1 << 32) if argb >= (1 << 31) else argb


def _local(when):
    return when.astimezone(AEST).strftime('%a %d %b %H:%M AEST') if when else 'not stated'


def shape_cot(uid, ring, title, info, now, stale):
    colour, alpha, stroke = CATEGORY_STYLES[info['category']]
    fill = (alpha << 24) | (colour & 0xFFFFFF)
    body = ring[:-1] if ring[0] == ring[-1] else ring
    lat = sum(p[0] for p in body) / len(body)
    lon = sum(p[1] for p in body) / len(body)
    remarks = '\n'.join(x for x in [
        info['headline'],
        'Type: ' + CATEGORY_LABELS[info['category']].capitalize(),
        '%s, severity %s%s' % (info['event'], info['severity'], ', urgency ' + info['urgency'] if info['urgency'] else ''),
        'Expires: ' + _local(info['expires']),
        '',
        info['description'],
        info['instruction'],
        info['web'],
        'Source: Bureau of Meteorology, via Forewarned',
    ] if x is not None)
    links = ''.join('<link point="%.5f,%.5f"/>' % (p[0], p[1]) for p in ring)
    return (
        '<event version="2.0" uid=%s type="u-d-f" how="m-g" time="%s" start="%s" stale="%s">'
        '<point lat="%.5f" lon="%.5f" hae="9999999.0" ce="9999999.0" le="9999999.0"/>'
        '<detail>%s<contact callsign=%s/>'
        '<strokeColor value="%d"/><strokeWeight value="3.0"/><strokeStyle value="%s"/>'
        '<fillColor value="%d"/><labels_on value="true"/>'
        '<remarks>%s</remarks></detail></event>'
    ) % (quoteattr(uid), _ts(now), _ts(now), _ts(stale), lat, lon, links,
         quoteattr(title), _signed(colour), stroke, _signed(fill), escape(remarks))


def delete_cot(uid, now):
    return (
        '<event version="2.0" uid="%s" type="t-x-d-d" how="m-g" time="%s" start="%s" stale="%s">'
        '<point lat="0.0" lon="0.0" hae="9999999.0" ce="9999999.0" le="9999999.0"/>'
        '<detail><link uid=%s relation="none" type="none"/><__forcedelete/></detail></event>'
    ) % (uuid.uuid4(), _ts(now), _ts(now), _ts(now + timedelta(minutes=5)), quoteattr(uid))


def chat_cot(sender_uid, callsign, message, now):
    msg_id = str(uuid.uuid4())
    room = 'All Chat Rooms'
    return (
        '<event version="2.0" uid=%s type="b-t-f" how="h-g-i-g-o" time="%s" start="%s" stale="%s">'
        '<point lat="0.0" lon="0.0" hae="9999999.0" ce="9999999.0" le="9999999.0"/>'
        '<detail><__chat parent="RootContactGroup" groupOwner="false" messageId="%s" chatroom="%s" id="%s" senderCallsign=%s>'
        '<chatgrp uid0=%s uid1="%s" id="%s"/></__chat>'
        '<link uid=%s type="a-f-G-U-C" relation="p-p"/>'
        '<remarks source=%s to="%s" time="%s">%s</remarks></detail></event>'
    ) % (quoteattr('GeoChat.%s.%s.%s' % (sender_uid, room, msg_id)), _ts(now), _ts(now),
         _ts(now + timedelta(days=1)), msg_id, room, room, quoteattr(callsign),
         quoteattr(sender_uid), room, room, quoteattr(sender_uid),
         quoteattr('BAO.F.ATAK.' + sender_uid), room, _ts(now), escape(message))


def warning_message(kind, warning_summary):
    lines = ['[BOM %s] %s' % (kind, warning_summary['headline'])]
    if kind == 'CANCELLED':
        if warning_summary.get('areas'):
            lines.append('Areas: ' + warning_summary['areas'])
    elif kind != 'ENDED':
        lines.append('Severity: ' + warning_summary['severity'])
        if warning_summary.get('areas'):
            lines.append('Areas: ' + warning_summary['areas'])
        lines.append('Expires: ' + warning_summary.get('expires_text', 'not stated'))
    return '\n'.join(lines)


def send_tls(host, port, cert, key, ca, events):
    """Send CoT events to a TAK Server's client-certificate TLS port (8089)."""
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=ca)
    ctx.check_hostname = False  # TAK's certificate is pinned to its own CA instead
    ctx.load_cert_chain(cert, key)
    with socket.create_connection((host, port), timeout=20) as raw:
        with ctx.wrap_socket(raw) as conn:
            for event in events:
                conn.sendall(event.encode('utf-8'))
            # Read what the server sends back (other clients' traffic) for a moment before
            # closing: closing with unread data resets the connection, which can lose the tail
            # of what we sent.
            conn.settimeout(1.0)
            deadline = time.monotonic() + 2
            try:
                while time.monotonic() < deadline and conn.recv(65536):
                    pass
            except (socket.timeout, ssl.SSLError, OSError):
                pass


# --- Channels ---------------------------------------------------------------

STATES = ['QLD', 'NSW', 'VIC', 'SA', 'WA', 'TAS', 'NT']
# BOM product id prefix -> state channel. ACT warnings come from the NSW office.
PRODUCT_STATES = {'IDQ': 'QLD', 'IDN': 'NSW', 'IDV': 'VIC', 'IDS': 'SA', 'IDW': 'WA', 'IDT': 'TAS', 'IDD': 'NT'}


def code_state(code):
    state = code.split('_')[0].upper()
    return 'NSW' if state == 'ACT' else state


def product_state(product_id):
    return PRODUCT_STATES.get(product_id[:3].upper())


class BoundaryStore:
    """BOM warning area outlines for all of Australia, cached on disk and rebuilt monthly."""

    def __init__(self, data_dir, fetch=fetch_bom_spatial):
        self.path = os.path.join(data_dir, 'tak_boundaries.json')
        self.fetch = fetch
        self.areas = None
        self._attempt = 0

    def get(self, now_ts):
        if self.areas is None:
            try:
                with open(self.path) as f:
                    cached = json.load(f)
                if cached.get('scope') == 'AU' and now_ts - cached.get('built', 0) < BOUNDARY_MAX_AGE:
                    self.areas = cached['areas']
                    logger.info("TAK feed: loaded %d warning area boundaries from cache", len(self.areas))
            except (OSError, ValueError, KeyError):
                pass
        stale = self.areas is None
        if not stale:
            try:
                stale = now_ts - os.path.getmtime(self.path) >= BOUNDARY_MAX_AGE
            except OSError:
                stale = True
        if stale and now_ts - self._attempt >= BOUNDARY_RETRY:
            self._attempt = now_ts
            try:
                logger.info("TAK feed: downloading BOM warning area boundaries (once a month, takes a minute or two)")
                areas = build_boundaries(self.fetch, '')
                tmp = self.path + '.tmp'
                with open(tmp, 'w') as f:
                    json.dump({'scope': 'AU', 'built': now_ts, 'areas': areas}, f)
                os.replace(tmp, self.path)
                self.areas = areas
                logger.info("TAK feed: built %d warning area boundaries", len(areas))
            except Exception as e:
                logger.error("TAK feed: could not build warning area boundaries: %s", e)
        return self.areas


class TakFeed:
    """Keeps one state's channel on a TAK Server in step with BOM.

    The channel is a TAK group: the state's client certificate is in it, and the
    server delivers what this feed sends to that group's members only.
    """

    def __init__(self, config, data_dir, channel, boundaries, sender=None):
        self.channel = channel
        self.host = config['host']
        self.port = int(config.get('port', 8089))
        cert_dir = config.get('cert_dir') or '/ssl/forewarned'
        self.cert = os.path.join(cert_dir, channel.lower() + '.pem')
        self.key = os.path.join(cert_dir, channel.lower() + '.key')
        self.ca = os.path.join(cert_dir, 'ca.pem')
        self.callsign = '%s %s' % (config.get('callsign') or 'Forewarned', channel)
        self.chat = config.get('chat_enabled', True)
        self.stale_after = int(config.get('stale_after', 1800))
        self.boundaries = boundaries
        self.send = sender or self._send_tls
        self.state_path = os.path.join(data_dir, 'tak_state_%s.json' % channel.lower())
        self.state = self._load_state()

    def _load_state(self):
        try:
            with open(self.state_path) as f:
                state = json.load(f)
        except (OSError, ValueError):
            state = {}
        state.setdefault('sender_uid', 'Forewarned-%s-%s' % (self.channel, uuid.uuid4().hex[:12]))
        state.setdefault('sent_uids', [])
        state.setdefault('warnings', {})
        state.setdefault('cyclones', {})
        return state

    def _save_state(self):
        tmp = self.state_path + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(self.state, f)
        os.replace(tmp, self.state_path)

    def update(self, cap_docs, now=None, tracks=None):
        """cap_docs: {product id: CAP XML bytes} for every warning BOM currently lists, any state.
        tracks: {product id: zip bytes} for every cyclone forecast track map BOM currently lists,
        or None if they weren't fetched (cyclones on the map are then left as they are)."""
        from src import cyclone_tracks
        now = now or datetime.now(timezone.utc)
        boundaries = self.boundaries.get(now.timestamp())
        stale = now + timedelta(seconds=self.stale_after)

        events, uids, summaries = [], set(), {}
        for pid, xml in sorted(cap_docs.items()):
            home = product_state(pid)
            if home not in (None, self.channel):
                continue  # another state's warning (national ones are split by area below)
            try:
                warning = parse_cap(xml, pid)
            except Exception as e:
                logger.warning("TAK feed: could not parse %s: %s", pid, e)
                continue
            infos = current_infos(warning, now)
            if home is None:
                # National product: keep only the parts in this state
                infos = [i for i in infos if any(code_state(c) == self.channel for a in i['areas'] for c in a['codes'])]
            if not infos:
                continue
            # Describe the warning by its active parts; by its cancellations only if that's all there is
            lead = [i for i in infos if i['category'] != 'cancelled'] or infos
            expiries = [i['expires'] for i in lead if i['expires']]
            summaries[pid] = {
                'headline': lead[0]['headline'] or lead[0]['event'] or pid,
                'severity': top_severity(lead),
                'category': top_category(lead),
                'areas': '; '.join(a['desc'] for i in lead for a in i['areas'] if a['desc']),
                'expires_text': _local(max(expiries)) if expiries else 'not stated',
            }
            for n, info in enumerate(warning['infos']):
                if info not in infos:
                    continue
                for a, area in enumerate(info['areas']):
                    for code in area['codes']:
                        district = (boundaries or {}).get(code)
                        if not district or code_state(code) != self.channel:
                            continue
                        for k, ring in enumerate(district['rings']):
                            uid = 'forewarned.%s.%s.%d.%s.%d' % (self.channel, pid, n, code, k)
                            uids.add(uid)
                            title = '%s%s: %s' % ('Cancelled ' if info['category'] == 'cancelled' else '',
                                                  info['event'] or pid, district['name'])
                            events.append(shape_cot(uid, ring, title, info, now, stale))
                    if home is not None:
                        for k, ring in enumerate(area['polygons']):
                            uid = 'forewarned.%s.%s.%d.poly%d.%d' % (self.channel, pid, n, a, k)
                            uids.add(uid)
                            events.append(shape_cot(uid, ring, info['event'] or pid, info, now, stale))

        # Cyclone forecast track maps
        systems, tracks_failed = cyclone_tracks.systems_for_channel(tracks, self.channel)
        for system in systems.values():
            for uid, event in cyclone_tracks.system_events(system, self.channel, 'forewarned.' + self.channel, now, stale):
                uids.add(uid)
                events.append(event)
        cyclones = {ident: cyclone_tracks.cyclone_summary(s) for ident, s in systems.items()}
        keep_cyclones = tracks is None or tracks_failed

        sent = set(self.state['sent_uids'])
        if keep_cyclones:
            uids |= {u for u in sent if '.tc.' in u}
            cyclones = self.state['cyclones']
        if boundaries is None:
            uids |= sent  # can't redraw without boundaries: don't delete what's on the map either
        for uid in sorted(sent - uids):
            events.append(delete_cot(uid, now))

        if self.chat:
            known = self.state['warnings']
            sender = self.state['sender_uid']
            for pid, summary in summaries.items():
                previous = known.get(pid)
                kind = None
                if previous is None:
                    # A cancellation of a warning never announced here isn't news
                    if summary['category'] != 'cancelled':
                        kind = CATEGORY_LABELS[summary['category']]
                elif summary['category'] == 'cancelled':
                    if previous.get('category') != 'cancelled':
                        kind = 'CANCELLED'
                elif (previous['headline'], previous['severity'], previous.get('category')) != \
                        (summary['headline'], summary['severity'], summary['category']):
                    kind = 'UPDATE'
                if kind:
                    events.append(chat_cot(sender, self.callsign, warning_message(kind, summary), now))
            for pid in sorted(set(known) - set(summaries)):
                if known[pid].get('category') != 'cancelled':  # a cancellation was already announced
                    events.append(chat_cot(sender, self.callsign, warning_message('ENDED', known[pid]), now))
            if not keep_cyclones:
                tracked = self.state['cyclones']
                for ident, summary in sorted(cyclones.items()):
                    before = tracked.get(ident)
                    kind = None
                    if before is None:
                        kind = 'tracked'
                    elif summary['category'] != before['category']:
                        kind = 'upgraded' if summary['category'] > before['category'] else 'downgraded'
                    if kind:
                        events.append(chat_cot(sender, self.callsign, cyclone_tracks.cyclone_message(kind, summary), now))
                for ident in sorted(set(tracked) - set(cyclones)):
                    events.append(chat_cot(sender, self.callsign,
                                           cyclone_tracks.cyclone_message('no longer tracked', tracked[ident]), now))

        if not events:
            return
        try:
            self.send(events)
        except Exception as e:
            logger.error("TAK feed %s: send to %s:%s failed: %s", self.channel, self.host, self.port, e)
            return
        self.state['sent_uids'] = sorted(uids)
        self.state['warnings'] = summaries
        self.state['cyclones'] = cyclones
        self._save_state()
        logger.info("TAK feed %s: %d warnings, %d cyclones, %d shapes, %d CoT events sent",
                    self.channel, len(summaries), len(cyclones), len(uids), len(events))

    def _send_tls(self, events):
        send_tls(self.host, self.port, self.cert, self.key, self.ca, events)


class TakChannels:
    """One TakFeed per configured state that has a certificate, sharing the boundaries."""

    def __init__(self, config, data_dir, fetch=fetch_bom_spatial, sender_factory=None):
        self.boundaries = BoundaryStore(data_dir, fetch)
        cert_dir = config.get('cert_dir') or '/ssl/forewarned'
        self.feeds = []
        for channel in [s.upper() for s in (config.get('states') or STATES)]:
            if channel not in STATES:
                logger.warning("TAK feed: unknown state %r ignored", channel)
                continue
            if sender_factory is None:
                missing = [p for p in (channel.lower() + '.pem', channel.lower() + '.key', 'ca.pem')
                           if not os.path.isfile(os.path.join(cert_dir, p))]
                if missing:
                    logger.warning("TAK feed: %s channel off, missing %s in %s", channel, ', '.join(missing), cert_dir)
                    continue
            sender = sender_factory(channel) if sender_factory else None
            self.feeds.append(TakFeed(config, data_dir, channel, self.boundaries, sender=sender))

    def update(self, cap_docs, now=None, tracks=None):
        for feed in self.feeds:
            try:
                feed.update(cap_docs, now, tracks)
            except Exception as e:
                logger.error("TAK feed %s: %s", feed.channel, e)
