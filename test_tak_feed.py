"""Tests for the TAK Server feed (src/tak_feed.py). Run: python -m pytest test_tak_feed.py"""
import struct
from datetime import datetime, timedelta, timezone

from lxml import etree

from src import tak_feed
from src.tak_feed import (BoundaryStore, warning_category, TakChannels, TakFeed, build_boundaries, code_state, parse_cap,
                          read_dbf, read_shp_polygons, ring_area, simplify_ring)

NOW = datetime(2026, 12, 14, 6, 0, tzinfo=timezone.utc)


def make_dbf(rows):
    fields = [('AAC', 12), ('DIST_NAME', 40)]
    hlen = 32 + 32 * len(fields) + 1
    rlen = 1 + sum(l for _, l in fields)
    out = bytearray(struct.pack('<BBBBIHH20x', 3, 126, 1, 1, len(rows), hlen, rlen))
    for name, length in fields:
        out += name.encode().ljust(11, b'\0') + b'C' + b'\0' * 4 + bytes([length]) + b'\0' * 15
    out += b'\x0d'
    for row in rows:
        out += b' ' + b''.join(row[n].encode().ljust(l) for n, l in fields)
    return bytes(out)


def make_shp(records):
    """records: list of lists of rings [(lon, lat), ...]"""
    body = bytearray()
    for n, rings in enumerate(records, 1):
        pts = [p for r in rings for p in r]
        parts, idx = [], 0
        for r in rings:
            parts.append(idx)
            idx += len(r)
        content = struct.pack('<i4d', 5, 0, 0, 0, 0) + struct.pack('<ii', len(rings), len(pts))
        content += struct.pack('<%di' % len(parts), *parts)
        content += b''.join(struct.pack('<2d', *p) for p in pts)
        body += struct.pack('>ii', n, len(content) // 2) + content
    header = struct.pack('>i20xi', 9994, (100 + len(body)) // 2) + struct.pack('<ii4d4d', 1000, 5, 0, 0, 0, 0, 0, 0, 0, 0)
    return header + bytes(body)


def square(lon, lat, size, clockwise=True):
    ring = [(lon, lat), (lon, lat + size), (lon + size, lat + size), (lon + size, lat), (lon, lat)]
    return ring if clockwise else ring[::-1]


def fake_fetch(files):
    return lambda name: files[name]


def boundary_files():
    files = {}
    for layer in tak_feed.BOUNDARY_LAYERS.values():
        files[layer + '.dbf'] = make_dbf([])
        files[layer + '.shp'] = make_shp([])
    files['IDM00001.dbf'] = make_dbf([
        {'AAC': 'QLD_PW001', 'DIST_NAME': 'Peninsula'},
        {'AAC': 'NSW_PW001', 'DIST_NAME': 'Northern Rivers'},
        {'AAC': 'QLD_PW015', 'DIST_NAME': 'Herbert and Lower Burdekin'},
    ])
    files['IDM00001.shp'] = make_shp([
        [square(142, -14, 2), square(145, -14, 0.01)],             # mainland + a tiny island
        [square(153, -29, 1)],
        [square(146, -20, 1), square(146.2, -19.8, 0.2, False)],   # with a hole
    ])
    return files


def cap(msg_type='Alert', severity='Severe', headline='Severe heatwave warning for Queensland',
        expires='2026-12-15T09:50:49+00:00', codes=('QLD_PW001', 'QLD_PW015'), polygon=None):
    geo = ''.join('<geocode><valueName>AMOC-AreaCode</valueName><value>%s</value></geocode>' % c for c in codes)
    poly = '<polygon>%s</polygon>' % polygon if polygon else ''
    return ('<alert xmlns="urn:oasis:names:tc:emergency:cap:1.2"><msgType>%s</msgType><info>'
            '<event>Extreme Heat</event><urgency>Immediate</urgency><severity>%s</severity>'
            '<expires>%s</expires><headline>%s</headline><description>Hot.</description>'
            '<web>http://www.bom.gov.au/australia/warnings</web>'
            '<area><areaDesc>Queensland: Peninsula and Herbert</areaDesc>%s%s</area></info></alert>'
            % (msg_type, severity, expires, headline, geo, poly)).encode()


def test_dbf_and_shp_round_trip():
    files = boundary_files()
    rows = read_dbf(files['IDM00001.dbf'])
    assert [r['AAC'] for r in rows] == ['QLD_PW001', 'NSW_PW001', 'QLD_PW015']
    shapes = read_shp_polygons(files['IDM00001.shp'])
    assert len(shapes) == 3 and len(shapes[0]) == 2
    assert shapes[0][0][0] == (142, -14)


def test_boundaries_keep_state_outer_rings_only():
    areas = build_boundaries(fake_fetch(boundary_files()), 'QLD_')
    assert set(areas) == {'QLD_PW001', 'QLD_PW015'}
    assert areas['QLD_PW001']['name'] == 'Peninsula'
    assert len(areas['QLD_PW001']['rings']) == 1       # tiny island dropped
    assert len(areas['QLD_PW015']['rings']) == 1       # hole dropped
    lat, lon = areas['QLD_PW001']['rings'][0][0]
    assert (lat, lon) == (-14, 142)                    # stored as [lat, lon]


def test_simplify_caps_points_and_stays_closed():
    import math
    ring = [(math.cos(t / 1000 * 2 * math.pi), math.sin(t / 1000 * 2 * math.pi)) for t in range(1000)]
    out = simplify_ring(ring, tol=0.0001, max_points=50)
    assert len(out) <= 50 and out[0] == out[-1]
    assert ring_area(square(0, 0, 1)) < 0               # clockwise outer ring is negative


def test_parse_cap():
    w = parse_cap(cap(polygon='-19,146 -19,147 -20,147 -19,146'), 'IDQ21013')
    assert w['msg_type'] == 'Alert'
    info = w['infos'][0]
    assert info['severity'] == 'Severe' and info['expires'].year == 2026
    assert info['areas'][0]['codes'] == ['QLD_PW001', 'QLD_PW015']
    assert info['areas'][0]['polygons'] == [[[-19, 146], [-19, 147], [-20, 147], [-19, 146]]]


class Recorder:
    def __init__(self):
        self.batches = []

    def __call__(self, events):
        self.batches.append([etree.fromstring(e.encode()) for e in events])

    def last(self, cot_type):
        return [e for e in self.batches[-1] if e.get('type') == cot_type]


def make_feed(tmp_path, channel='QLD', **cfg):
    rec = Recorder()
    store = BoundaryStore(str(tmp_path), fetch=fake_fetch(boundary_files()))
    feed = TakFeed({'host': 'tak', **cfg}, str(tmp_path), channel, store, sender=rec)
    return feed, rec


def test_full_cycle(tmp_path):
    feed, rec = make_feed(tmp_path)

    # Issued: two districts drawn, one chat message
    feed.update({'IDQ21013': cap()}, now=NOW)
    shapes = rec.last('u-d-f')
    assert sorted(s.get('uid') for s in shapes) == ['forewarned.QLD.IDQ21013.0.QLD_PW001.0', 'forewarned.QLD.IDQ21013.0.QLD_PW015.0']
    s = shapes[0]
    assert s.find('detail/strokeColor').get('value') == str(0xFFE53935 - (1 << 32))
    assert len(s.findall('detail/link')) == 5
    assert 'Severe heatwave' in s.find('detail/remarks').text
    chats = rec.last('b-t-f')
    assert len(chats) == 1 and chats[0].find('detail/remarks').text.startswith('[BOM WARNING]')
    assert chats[0].find('detail/__chat').get('senderCallsign') == 'Forewarned QLD'

    # Same warning again: shapes re-sent, no chat
    feed.update({'IDQ21013': cap()}, now=NOW + timedelta(minutes=5))
    assert len(rec.last('u-d-f')) == 2 and not rec.last('b-t-f')

    # Area shrinks and severity rises: one area deleted, one UPDATE chat
    feed.update({'IDQ21013': cap(severity='Extreme', codes=('QLD_PW015',))}, now=NOW + timedelta(minutes=10))
    assert [d.find('detail/link').get('uid') for d in rec.last('t-x-d-d')] == ['forewarned.QLD.IDQ21013.0.QLD_PW001.0']
    assert rec.last('b-t-f')[0].find('detail/remarks').text.startswith('[BOM UPDATE]')

    # Cancelled: areas stay on the map in dashed green, CANCELLED chat
    feed.update({'IDQ21013': cap(msg_type='Cancel', codes=('QLD_PW015',))}, now=NOW + timedelta(minutes=15))
    shapes = rec.last('u-d-f')
    assert [x.get('uid') for x in shapes] == ['forewarned.QLD.IDQ21013.0.QLD_PW015.0']
    assert shapes[0].find('detail/strokeColor').get('value') == str(0xFF43A047 - (1 << 32))
    assert shapes[0].find('detail/strokeStyle').get('value') == 'dashed'
    assert not rec.last('t-x-d-d')
    assert rec.last('b-t-f')[0].find('detail/remarks').text.startswith('[BOM CANCELLED]')

    # BOM drops the file: shapes deleted, no second message
    feed.update({}, now=NOW + timedelta(minutes=20))
    assert [d.find('detail/link').get('uid') for d in rec.last('t-x-d-d')] == ['forewarned.QLD.IDQ21013.0.QLD_PW015.0']
    assert not rec.last('b-t-f')

    # Nothing left: nothing to send
    n = len(rec.batches)
    feed.update({}, now=NOW + timedelta(minutes=25))
    assert len(rec.batches) == n


def test_expired_info_is_dropped(tmp_path):
    feed, rec = make_feed(tmp_path)
    feed.update({'IDQ21013': cap(expires='2026-12-14T05:00:00+00:00')}, now=NOW)
    assert not rec.batches


def test_state_survives_restart(tmp_path):
    feed, rec = make_feed(tmp_path)
    feed.update({'IDQ21013': cap()}, now=NOW)
    sender = feed.state['sender_uid']
    feed2, rec2 = make_feed(tmp_path)
    assert feed2.state['sender_uid'] == sender
    feed2.update({}, now=NOW + timedelta(minutes=5))   # warning gone while we were down
    assert len(rec2.last('t-x-d-d')) == 2
    assert rec2.last('b-t-f')[0].find('detail/remarks').text.startswith('[BOM ENDED]')


def test_failed_send_is_retried(tmp_path):
    feed, rec = make_feed(tmp_path)

    def broken(events):
        raise OSError('connection refused')
    feed.send = broken
    feed.update({'IDQ21013': cap()}, now=NOW)
    feed.send = rec
    feed.update({'IDQ21013': cap()}, now=NOW + timedelta(minutes=5))
    assert len(rec.last('b-t-f')) == 1                  # the NEW chat wasn't lost


def test_no_boundaries_keeps_existing_shapes(tmp_path):
    feed, rec = make_feed(tmp_path)
    feed.update({'IDQ21013': cap()}, now=NOW)
    store = feed.boundaries
    store.areas = None
    store.fetch = lambda name: (_ for _ in ()).throw(OSError('ftp down'))
    import os
    os.remove(store.path)
    feed.update({'IDQ21013': cap()}, now=NOW + timedelta(minutes=5))
    assert not rec.last('t-x-d-d')


def test_cap_polygon_drawn_and_chat_off(tmp_path):
    feed, rec = make_feed(tmp_path, chat_enabled=False)
    feed.update({'IDQ99999': cap(codes=(), polygon='-19,146 -19,147 -20,147 -19,146')}, now=NOW)
    assert [s.get('uid') for s in rec.last('u-d-f')] == ['forewarned.QLD.IDQ99999.0.poly0.0']
    assert not rec.last('b-t-f')


def test_other_states_warnings_stay_out_of_this_channel(tmp_path):
    feed, rec = make_feed(tmp_path, channel='QLD')
    feed.update({'IDN21013': cap(codes=('NSW_PW001',))}, now=NOW)
    assert not rec.batches
    nsw, rec2 = make_feed(tmp_path, channel='NSW')
    nsw.update({'IDN21013': cap(codes=('NSW_PW001',))}, now=NOW)
    assert [s.get('uid') for s in rec2.last('u-d-f')] == ['forewarned.NSW.IDN21013.0.NSW_PW001.0']
    assert rec2.last('b-t-f')[0].find('detail/__chat').get('senderCallsign') == 'Forewarned NSW'


def test_national_warning_split_by_area_state(tmp_path):
    qld, rq = make_feed(tmp_path, channel='QLD')
    nsw, rn = make_feed(tmp_path, channel='NSW')
    doc = {'IDZ00001': cap(codes=('QLD_PW001', 'NSW_PW001'))}
    qld.update(doc, now=NOW)
    nsw.update(doc, now=NOW)
    assert [s.get('uid') for s in rq.last('u-d-f')] == ['forewarned.QLD.IDZ00001.0.QLD_PW001.0']
    assert [s.get('uid') for s in rn.last('u-d-f')] == ['forewarned.NSW.IDZ00001.0.NSW_PW001.0']
    vic, rv = make_feed(tmp_path, channel='VIC')
    vic.update(doc, now=NOW)
    assert not rv.batches


def test_act_codes_belong_to_nsw():
    assert code_state('ACT_PW001') == 'NSW' and code_state('QLD_MW005') == 'QLD'


def test_channels_skip_states_without_certificates(tmp_path):
    certs = tmp_path / 'certs'
    certs.mkdir()
    for name in ('qld.pem', 'qld.key', 'ca.pem', 'nsw.pem'):
        (certs / name).write_text('x')
    channels = TakChannels({'host': 'tak', 'cert_dir': str(certs)}, str(tmp_path), fetch=fake_fetch(boundary_files()))
    assert [f.channel for f in channels.feeds] == ['QLD']   # NSW has no key, the rest nothing
    assert channels.feeds[0].cert.endswith('qld.pem')


def test_channels_update_each_state(tmp_path):
    recs = {}

    def factory(channel):
        recs[channel] = Recorder()
        return recs[channel]
    channels = TakChannels({'host': 'tak', 'states': ['qld', 'nsw']}, str(tmp_path),
                           fetch=fake_fetch(boundary_files()), sender_factory=factory)
    channels.update({'IDQ21013': cap(), 'IDN21013': cap(codes=('NSW_PW001',))}, now=NOW)
    assert len(recs['QLD'].last('u-d-f')) == 2 and len(recs['NSW'].last('u-d-f')) == 1


def test_warning_category_from_headline():
    def cat(headline, msg_type='Alert', event=''):
        return warning_category({'headline': headline, 'event': event}, msg_type)
    assert cat('Severe Thunderstorm Warning for Sydney') == 'warning'
    assert cat('Flood Watch for the Burdekin') == 'watch'
    assert cat('Watch and Act: bushfire near Paluma') == 'watch'
    assert cat('Bushwalkers Advice for the Alpine area') == 'advisory'
    assert cat('Cancellation of heatwave warning for Victoria') == 'cancelled'
    assert cat('Severe Thunderstorm Warning', msg_type='Cancel') == 'cancelled'


def two_info_cap():
    """Severe heatwave for one district, cancellation for another, as BOM sends them."""
    info = ('<info><event>Extreme Heat</event><severity>%s</severity><expires>2026-12-15T09:50:49+00:00</expires>'
            '<headline>%s</headline><area><areaDesc>%s</areaDesc><geocode><valueName>AMOC-AreaCode</valueName>'
            '<value>%s</value></geocode></area></info>')
    return ('<alert xmlns="urn:oasis:names:tc:emergency:cap:1.2"><msgType>Update</msgType>%s%s</alert>' % (
        info % ('Severe', 'Severe heatwave warning for Queensland', 'Peninsula', 'QLD_PW001'),
        info % ('Moderate', 'Cancellation of heatwave warning for Queensland', 'Herbert', 'QLD_PW015'))).encode()


def test_mixed_warning_colours_each_part_and_announces_the_active_one(tmp_path):
    feed, rec = make_feed(tmp_path)
    feed.update({'IDQ21013': two_info_cap()}, now=NOW)
    colours = {x.get('uid'): x.find('detail/strokeColor').get('value') for x in rec.last('u-d-f')}
    assert colours == {'forewarned.QLD.IDQ21013.0.QLD_PW001.0': str(0xFFE53935 - (1 << 32)),
                       'forewarned.QLD.IDQ21013.1.QLD_PW015.0': str(0xFF43A047 - (1 << 32))}
    text = rec.last('b-t-f')[0].find('detail/remarks').text
    assert text.startswith('[BOM WARNING] Severe heatwave') and 'Herbert' not in text


def test_watch_is_orange_and_announced_as_watch(tmp_path):
    feed, rec = make_feed(tmp_path)
    feed.update({'IDQ20885': cap(headline='Flood Watch for the Burdekin', codes=('QLD_PW015',))}, now=NOW)
    assert rec.last('u-d-f')[0].find('detail/strokeColor').get('value') == str(0xFFFB8C00 - (1 << 32))
    assert rec.last('b-t-f')[0].find('detail/remarks').text.startswith('[BOM WATCH]')


def test_cancellation_never_announced_is_drawn_but_not_chatted(tmp_path):
    feed, rec = make_feed(tmp_path)
    feed.update({'IDN21033': cap(msg_type='Cancel', codes=('NSW_PW001',))}, now=NOW)
    nsw, rec2 = make_feed(tmp_path, channel='NSW')
    nsw.update({'IDN21033': cap(msg_type='Cancel', codes=('NSW_PW001',))}, now=NOW)
    assert len(rec2.last('u-d-f')) == 1 and not rec2.last('b-t-f')
