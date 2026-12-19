"""Tests for the NSW RFS fire feed (src/fire_feed.py). Run: python -m pytest test_fire_feed.py"""
from datetime import datetime, timezone

from lxml import etree

from src.fire_feed import FireFeed, icon_path, parse_description, parse_incidents

NOW = datetime(2026, 12, 19, 6, 0, tzinfo=timezone.utc)


def feature(ident, title, category, desc, geometry):
    return {'type': 'Feature', 'geometry': geometry, 'properties': {
        'title': title, 'category': category, 'link': 'https://www.rfs.nsw.gov.au/fire-information/fires-near-me',
        'guid': 'https://incidents.rfs.nsw.gov.au/api/v1/incidents/%s' % ident, 'description': desc}}


def desc(kind='Bush Fire', fire='Yes', status='Being controlled'):
    return ('ALERT LEVEL: x <br />LOCATION: COMMISSION RD, BULGA 2330 <br />COUNCIL AREA: Singleton <br />'
            'STATUS: %s <br />TYPE: %s <br />FIRE: %s <br />SIZE: 12 ha <br />'
            'RESPONSIBLE AGENCY: Rural Fire Service <br />UPDATED: 19 Dec 2026 16:00' % (status, kind, fire))


SQUARE = [[150.0, -32.0], [150.01, -32.0], [150.01, -32.01], [150.0, -32.01], [150.0, -32.0]]


def feed(category='Advice', status='Being controlled', with_poly=True):
    geoms = [{'type': 'Point', 'coordinates': [150.005, -32.005]}]
    if with_poly:
        geoms.append({'type': 'GeometryCollection', 'geometries': [{'type': 'Polygon', 'coordinates': [SQUARE]}]})
    return {'features': [
        feature(690724, 'Appletree', category, desc(status=status), {'type': 'GeometryCollection', 'geometries': geoms}),
        feature(690800, 'Main Rd', 'Not Applicable', desc('MVA/Transport', 'No', 'Under control'),
                {'type': 'Point', 'coordinates': [151.2, -33.8]}),
        feature(690801, 'Pile', 'Not Applicable', desc('Hazard Reduction', 'Yes', 'Responding'),
                {'type': 'Point', 'coordinates': [151.0, -33.0]}),
    ]}


def make(tmp_path, chat=True):
    sent = []
    f = FireFeed({'host': 'tak', 'fires_chat_enabled': chat}, str(tmp_path), sender=sent.append)
    return f, sent


def events(batch):
    return [etree.fromstring(e.encode()) for e in batch]


def test_parse_description():
    d = parse_description(desc())
    assert d['STATUS'] == 'Being controlled'
    assert d['COUNCIL AREA'] == 'Singleton'
    assert d['SIZE'] == '12 ha'


def test_parse_incidents_kinds_levels_and_geometry():
    incs = {i['id']: i for i in parse_incidents(feed())}
    a = incs['690724']
    assert (a['kind'], a['level']) == ('fire', 'advice')
    assert a['point'] == (-32.005, 150.005)
    assert len(a['rings']) == 1 and a['rings'][0][0] == a['rings'][0][-1]
    assert a['rings'][0][0] == [-32.0, 150.0]  # lat, lon
    assert (incs['690800']['kind'], incs['690800']['level']) == ('other', 'controlled')
    assert (incs['690801']['kind'], incs['690801']['level']) == ('hr', 'active')
    assert icon_path(a).endswith('/Fires/fire_advice.png')


def test_markers_polygons_and_deletes(tmp_path):
    f, sent = make(tmp_path)
    f.update(feed(), now=NOW)
    evs = events(sent[0])
    types = [e.get('type') for e in evs]
    assert types.count('b-m-p-s-m') == 3 and types.count('u-d-f') == 1
    marker = next(e for e in evs if e.get('uid') == 'forewarned.fires.nsw.690724')
    assert marker.find('detail/contact').get('callsign') == 'Appletree (Advice)'
    assert marker.find('detail/usericon').get('iconsetpath').endswith('fire_advice.png')
    assert 'COMMISSION RD' in marker.findtext('detail/remarks')
    poly = next(e for e in evs if e.get('type') == 'u-d-f')
    assert len(poly.findall('detail/link')) == 5

    # Polygon gone, one incident gone: both deleted
    nxt = feed(with_poly=False)
    nxt['features'] = nxt['features'][:2]
    f.update(nxt, now=NOW)
    deletes = [e.find('detail/link').get('uid') for e in events(sent[1]) if e.get('type') == 't-x-d-d']
    assert sorted(deletes) == ['forewarned.fires.nsw.690724.poly0', 'forewarned.fires.nsw.690801']


def chats(batch):
    return [e.find('detail/remarks').text for e in events(batch) if e.get('type') == 'b-t-f']


def test_chat_only_for_watch_and_act_and_above(tmp_path):
    f, sent = make(tmp_path)
    f.update(feed('Advice'), now=NOW)
    assert chats(sent[-1]) == []
    f.update(feed('Watch and Act'), now=NOW)
    assert chats(sent[-1]) == ['[RFS WATCH AND ACT] Appletree\nLocation: COMMISSION RD, BULGA 2330\n'
                               'Status: Being controlled\nSize: 12 ha']
    f.update(feed('Emergency Warning'), now=NOW)
    assert chats(sent[-1])[0].startswith('[RFS EMERGENCY WARNING] Appletree')
    f.update(feed('Emergency Warning'), now=NOW)
    assert chats(sent[-1]) == []
    f.update(feed('Watch and Act'), now=NOW)
    assert chats(sent[-1])[0].startswith('[RFS DOWNGRADED TO WATCH AND ACT]')
    f.update(feed('Advice'), now=NOW)
    assert chats(sent[-1])[0].startswith('[RFS DOWNGRADED TO ADVICE]')
    f.update(feed('Watch and Act'), now=NOW)
    gone = feed()
    gone['features'] = gone['features'][1:]
    f.update(gone, now=NOW)
    assert chats(sent[-1])[0].startswith('[RFS NO LONGER LISTED] Appletree')


def test_state_survives_restart_and_chat_off(tmp_path):
    f, sent = make(tmp_path, chat=False)
    f.update(feed('Emergency Warning'), now=NOW)
    assert chats(sent[-1]) == []
    g, sent2 = make(tmp_path)
    g.update(feed('Emergency Warning'), now=NOW)
    assert chats(sent2[-1]) == []  # chat was off, but the level was remembered
    assert g.state['sender_uid'] == f.state['sender_uid']


def test_failed_send_keeps_state(tmp_path):
    def boom(_):
        raise OSError('down')
    f = FireFeed({'host': 'tak'}, str(tmp_path), sender=boom)
    try:
        f.update(feed('Watch and Act'), now=NOW)
    except OSError:
        pass
    assert f.state['incidents'] == {}


def test_live_sample_parses():
    import json
    import os
    path = os.environ.get('RFS_SAMPLE')
    if not path:
        return
    incs = parse_incidents(json.load(open(path)))
    assert incs and all(i['point'] for i in incs)
