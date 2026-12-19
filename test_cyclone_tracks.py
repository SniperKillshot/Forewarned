"""Tests for cyclone forecast track maps on the TAK feed. Run: python -m pytest test_cyclone_tracks.py"""
import io
import os
import struct
import zipfile
from datetime import datetime, timedelta, timezone

from lxml import etree

from src import cyclone_tracks as tc
from src.tak_feed import TakFeed

NOW = datetime(2026, 12, 19, 6, 0, tzinfo=timezone.utc)
SYSTEM = {'fcastTime': '2026-12-19T00:00:00Z', 'issueTime': '2026-12-19T00:40:00Z', 'expiryHrs': '4',
          'distId': 'AU202627_05U', 'distName': 'Zelda'}


def make_dbf(rows):
    fields = list(rows[0].keys()) if rows else ['x']
    widths = {f: max([len(f)] + [len(str(r.get(f, ''))) for r in rows]) for f in fields}
    hlen = 32 + 32 * len(fields) + 1
    rlen = 1 + sum(widths.values())
    out = bytearray(struct.pack('<BBBBIHH20x', 3, 126, 1, 1, len(rows), hlen, rlen))
    for f in fields:
        out += f.encode()[:11].ljust(11, b'\0') + b'C' + b'\0' * 4 + bytes([widths[f]]) + b'\0' * 15
    out += b'\x0d'
    for r in rows:
        out += b' ' + b''.join(str(r.get(f, '')).encode().ljust(widths[f]) for f in fields)
    return bytes(out)


def make_shp(shape_type, records):
    """records: for points (lon, lat); otherwise lists of parts of (lon, lat)."""
    body = bytearray()
    for n, rec in enumerate(records, 1):
        if shape_type == 1:
            content = struct.pack('<i2d', 1, *rec)
        else:
            pts = [p for part in rec for p in part]
            starts, idx = [], 0
            for part in rec:
                starts.append(idx)
                idx += len(part)
            content = struct.pack('<i4d', shape_type, 0, 0, 0, 0) + struct.pack('<ii', len(rec), len(pts))
            content += struct.pack('<%di' % len(starts), *starts) + b''.join(struct.pack('<2d', *p) for p in pts)
        body += struct.pack('>ii', n, len(content) // 2) + content
    header = struct.pack('>i20xi', 9994, (100 + len(body)) // 2) + struct.pack('<ii4d4d', 1000, shape_type, *[0] * 8)
    return header + bytes(body)


def box(lon, lat, size):  # clockwise, as shapefile outer rings are
    return [(lon, lat), (lon, lat + size), (lon + size, lat + size), (lon + size, lat), (lon, lat)]


def fix(offset, kind, cat, lon, lat):
    return dict(SYSTEM, fixTimeUTC='t%+d' % offset, fixTimeWA='w', fixTimeNT='n',
                fixTimeQLD='04:00pm ESTX19 Mar 2026', timeOffset=str(offset), fixType=kind,
                category=str(cat), symbol='Cyclone' if cat else 'Low'), (lon, lat)


def track_zip(pid='IDQ65248', category=2, name='Zelda', issue='2026-12-19T00:40:00Z'):
    system = dict(SYSTEM, distName=name, issueTime=issue)
    fixes = [fix(-12, 'Observed', 1, 152.0, -15.0), fix(0, 'Current', category, 151.0, -15.5),
             fix(12, 'Forecast', category + 1, 150.0, -16.0), fix(24, 'Forecast', category + 1, 149.0, -16.5)]
    fixes = [(dict(r, **{k: system[k] for k in ('distName', 'issueTime')}), p) for r, p in fixes]
    layers = {
        'fix': (1, fixes),
        'track': (3, [(dict(system, tracktype='Observed', starttime='a', endtime='b'), [[(152.0, -15.0), (151.0, -15.5)]]),
                      (dict(system, tracktype='Forecast', starttime='b', endtime='c'),
                       [[(151.0, -15.5), (150.0, -16.0), (149.0, -16.5)]])]),
        'windarea': (5, [(dict(system, windtype='Damaging', marineType='Gale', fixtime='t', fixtype='Current'),
                          [box(150.5, -16.0, 1.0)]),
                         (dict(system, windtype='Destructive', marineType='Storm', fixtime='t12', fixtype='Forecast'),
                          [box(149.8, -16.3, 0.4)])]),
        'areas': (5, [(dict(system, areaType='Likely Tracks Area', extent='Up to 72 hours'), [box(148.0, -18.0, 4.0)]),
                      (dict(system, areaType='Warning Area', extent='Cooktown to Cardwell'), [box(145.0, -16.0, 1.0)])]),
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        for layer, (stype, recs) in layers.items():
            z.writestr('%s.%s.dbf' % (pid, layer), make_dbf([r for r, _ in recs]))
            z.writestr('%s.%s.shp' % (pid, layer), make_shp(stype, [g for _, g in recs]))
    return buf.getvalue()


def test_parse_track_zip():
    systems = tc.parse_track_zip(track_zip(), 'IDQ65248')
    s = systems['AU202627_05U']
    assert s['name'] == 'Zelda'
    assert [f['offset'] for f in s['fixes']] == [-12, 0, 12, 24]
    assert tc.current_fix(s)['point'] == [-15.5, 151.0]
    assert s['tracks'][1]['parts'][0][0] == [-15.5, 151.0]
    assert [w['type'] for w in s['winds']] == ['Damaging', 'Destructive']
    assert s['areas'][0]['rings'][0][0] == s['areas'][0]['rings'][0][-1]


def test_events_for_channel():
    systems, failed = tc.systems_for_channel({'IDQ65248': track_zip(), 'IDW60266': track_zip('IDW60266')}, 'QLD')
    assert not failed and list(systems) == ['AU202627_05U']
    evs = dict(tc.system_events(systems['AU202627_05U'], 'QLD', 'forewarned.QLD', NOW, NOW + timedelta(minutes=30)))
    markers = {u: etree.fromstring(e.encode()) for u, e in evs.items() if '.fix' in u}
    assert sorted(markers) == ['forewarned.QLD.tc.AU202627_05U.fix+0', 'forewarned.QLD.tc.AU202627_05U.fix+12',
                               'forewarned.QLD.tc.AU202627_05U.fix+24']  # past positions are left to the track
    now_marker = markers['forewarned.QLD.tc.AU202627_05U.fix+0']
    assert now_marker.find('detail/contact').get('callsign') == 'TC Zelda Cat 2'
    assert now_marker.find('detail/usericon').get('iconsetpath').endswith('/Cyclones/cyclone_2_current.png')
    assert '04:00pm EST 19 Mar 2026' in now_marker.findtext('detail/remarks')
    fc = markers['forewarned.QLD.tc.AU202627_05U.fix+12']
    assert fc.find('detail/contact').get('callsign') == 'TC Zelda +12h Cat 3'
    track = etree.fromstring(evs['forewarned.QLD.tc.AU202627_05U.track1.0'].encode())
    assert track.find('detail/strokeStyle').get('value') == 'dashed'
    assert track.find('detail/fillColor') is None and len(track.findall('detail/link')) == 3  # open line
    cone = etree.fromstring(evs['forewarned.QLD.tc.AU202627_05U.area0.0'].encode())
    assert cone.find('detail/contact').get('callsign') == 'TC Zelda likely tracks area'
    fwind = etree.fromstring(evs['forewarned.QLD.tc.AU202627_05U.wind1.0'].encode())
    assert fwind.find('detail/strokeStyle').get('value') == 'dashed'
    assert int(fwind.find('detail/fillColor').get('value')) & 0xFF000000 == 0  # forecast: outline only


def test_newest_issue_wins_and_bad_zip_flagged():
    old = track_zip('IDQ65248', category=1, issue='2026-12-18T00:00:00Z')
    new = track_zip('IDQ65249', category=3)
    systems, failed = tc.systems_for_channel({'IDQ65248': old, 'IDQ65249': new}, 'QLD')
    assert tc.cyclone_summary(systems['AU202627_05U'])['category'] == 3
    systems, failed = tc.systems_for_channel({'IDQ65248': b'not a zip'}, 'QLD')
    assert failed and systems == {}


def make_feed(tmp_path, channel='QLD'):
    sent = []
    feed = TakFeed({'host': 'tak'}, str(tmp_path), channel, boundaries=type('B', (), {'get': lambda self, ts: {}})(),
                   sender=sent.append)
    return feed, sent


def chats(batch):
    return [e.find('detail/remarks').text for e in (etree.fromstring(x.encode()) for x in batch)
            if e.get('type') == 'b-t-f']


def deleted(batch):
    return sorted(e.find('detail/link').get('uid') for e in (etree.fromstring(x.encode()) for x in batch)
                  if e.get('type') == 't-x-d-d')


def test_feed_draws_announces_and_removes(tmp_path):
    feed, sent = make_feed(tmp_path)
    feed.update({}, now=NOW, tracks={'IDQ65248': track_zip()})
    assert chats(sent[-1]) == ['[BOM CYCLONE] TC Zelda tracked\nCategory 2\nPosition -15.5, 151.0']
    drawn = set(feed.state['sent_uids'])
    assert len(drawn) == 9

    feed.update({}, now=NOW, tracks={'IDQ65248': track_zip()})
    assert chats(sent[-1]) == []
    feed.update({}, now=NOW, tracks={'IDQ65248': track_zip(category=3)})
    assert chats(sent[-1])[0].startswith('[BOM CYCLONE] TC Zelda upgraded\nCategory 3')

    # Not fetched this cycle, or unreadable: leave everything as it is (nothing to send)
    batches = len(sent)
    feed.update({}, now=NOW, tracks=None)
    feed.update({}, now=NOW, tracks={'IDQ65248': b'junk'})
    assert len(sent) == batches and set(feed.state['sent_uids']) == drawn

    feed.update({}, now=NOW, tracks={})
    assert deleted(sent[-1]) == sorted(drawn)
    assert chats(sent[-1]) == ['[BOM CYCLONE] TC Zelda no longer tracked']
    assert feed.state['cyclones'] == {}


def test_other_states_products_ignored(tmp_path):
    feed, sent = make_feed(tmp_path, 'NT')
    feed.update({}, now=NOW, tracks={'IDQ65248': track_zip()})
    assert sent == []


def test_real_bom_samples():
    """Set CYCLONE_SAMPLES to a folder of real BOM track zips (named <product>*.zip) to run."""
    folder = os.environ.get('CYCLONE_SAMPLES')
    if not folder:
        return
    for name in os.listdir(folder):
        pid = name[:8].upper()
        if pid in tc.TRACK_PRODUCTS:
            systems = tc.parse_track_zip(open(os.path.join(folder, name), 'rb').read(), pid)
            for s in systems.values():
                assert tc.current_fix(s) and s['tracks']
                assert tc.system_events(s, tc.TRACK_PRODUCTS[pid], 'x', NOW, NOW)
