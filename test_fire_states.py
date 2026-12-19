"""Tests for the multi-state fire feeds: CAP-AU parsing, CAP-to-dispatch merging and each state adapter.
Run: python -m pytest test_fire_states.py   (FIRE_LIVE=1 also runs every adapter against the live feeds)"""
import json
import os
from datetime import datetime, timezone

from lxml import etree

from src import fire_feed as ff

NOW = datetime(2026, 12, 19, 6, 0, tzinfo=timezone.utc)


def cap_alert(identifier, headline, params=(), polygon=None, circle=None, incidents='', ns='cap:', msg='Alert'):
    p = ''.join('<{0}parameter><{0}valueName>{1}</{0}valueName><{0}value>{2}</{0}value></{0}parameter>'.format(ns, k, v)
                for k, v in params)
    area = ''
    if polygon or circle:
        area = '<{0}area><{0}areaDesc>x</{0}areaDesc>{1}{2}</{0}area>'.format(
            ns, '<{0}polygon>{1}</{0}polygon>'.format(ns, polygon) if polygon else '',
            '<{0}circle>{1}</{0}circle>'.format(ns, circle) if circle else '')
    inc = '<{0}incidents>{1}</{0}incidents>'.format(ns, incidents) if incidents else ''
    return ('<{0}alert><{0}identifier>{1}</{0}identifier><{0}msgType>{5}</{0}msgType>{4}<{0}info>'
            '<{0}event>Bushfire</{0}event><{0}headline>{2}</{0}headline><{0}description>desc</{0}description>'
            '{3}{6}</{0}info></{0}alert>').format(ns, identifier, headline, p, inc, msg, area)


def edxl(*alerts):
    return ('<EDXLDistribution xmlns="urn:oasis:names:tc:emergency:EDXL:DE:1.0" '
            'xmlns:cap="urn:oasis:names:tc:emergency:cap:1.2"><contentObject><xmlContent><embeddedXMLContent>'
            + ''.join(alerts) + '</embeddedXMLContent></xmlContent></contentObject></EDXLDistribution>').encode()


def atom(*alerts):
    entries = ''.join('<entry><content type="text/xml">%s</content></entry>' % a.replace(
        '<alert>', '<alert xmlns="urn:oasis:names:tc:emergency:cap:1.2">', 1) for a in alerts)
    return ('<feed xmlns="http://www.w3.org/2005/Atom">' + entries + '</feed>').encode()


SQUARE = '-34.0,150.0 -34.0,150.1 -34.1,150.1 -34.1,150.0 -34.0,150.0'


def test_parse_cap_feed_wrappers_and_levels():
    alerts = ff.parse_cap_feed(edxl(
        cap_alert('a1', 'Bushfire Watch and Act - Somewhere', polygon=SQUARE),
        cap_alert('a2', 'Fire', params=[('AlertLevel', 'Emergency Warning')], circle='-27.5,153.0 0'),
        cap_alert('a3', 'Old', msg='Cancel')))
    assert [a['identifier'] for a in alerts] == ['a1', 'a2']  # cancellations dropped
    assert alerts[0]['level'] == 'watchact' and alerts[0]['point'] == (-34.05, 150.05)
    assert alerts[1]['level'] == 'emergency' and alerts[1]['point'] == (-27.5, 153.0)
    sa = ff.parse_cap_feed(atom(cap_alert('F1-2026', 'GRASS FIRE', params=[('WarningLevel', 'Advice')], ns='')))
    assert sa[0]['level'] == 'advice' and sa[0]['identifier'] == 'F1-2026'


def incident(ident, point, level='active', key=None):
    return ff.make_incident(ident, 'Inc %s' % ident, point, 'fire', level, [('Status', 'Going')], key=key)


def test_merge_by_key_polygon_distance_and_standalone():
    incs = [incident('1', (-34.05, 150.05)), incident('2', (-27.0, 153.0), key='CAD9'),
            incident('3', (-30.0, 145.0))]
    alerts = ff.parse_cap_feed(edxl(
        cap_alert('p', 'Bushfire Advice - in polygon', polygon=SQUARE),
        cap_alert('k', 'Bushfire Watch and Act - by id', params=[('CAD_ID', 'CAD9')], circle='-20,140 0'),
        cap_alert('d', 'Smoke', circle='-30.01,145.01 0'),
        cap_alert('s', 'Bushfire Emergency Warning - alone', circle='-12,131 0')))
    out = ff.merge_alerts(incs, alerts, link=lambda a: a['params'].get('CAD_ID'))
    by = {i['id']: i for i in out}
    assert by['1']['level'] == 'advice' and len(by['1']['areas']) == 1
    assert by['2']['level'] == 'watchact'
    assert by['3']['level'] == 'active' and ('Alert', 'Smoke') in by['3']['fields']  # no level, still merged
    alone = by['cap-s']
    assert alone['level'] == 'emergency' and alone['point'] == (-12.0, 131.0)


def test_merge_never_lowers_level():
    inc = incident('1', (-34.05, 150.05), level='watchact')
    out = ff.merge_alerts([inc], ff.parse_cap_feed(edxl(cap_alert('a', 'Bushfire Advice', polygon=SQUARE))))
    assert out[0]['level'] == 'watchact'


def test_qld_escad_with_cap():
    escad = {'features': [{'type': 'Feature', 'geometry': {'type': 'Point', 'coordinates': [153.0, -27.5]},
                           'properties': {'Master_Incident_Number': 'QF5-1', 'GroupedType': 'FIRE VEGETATION',
                                          'CurrentStatus': 'Going', 'Locality': 'MOUNT COOT-THA', 'Location': 'Sir Samuel Griffith Dr',
                                          'VehiclesAssigned': 2, 'VehiclesOnRoute': 1, 'VehiclesOnScene': 3,
                                          'LastUpdate': 1797567026000}},
                          {'type': 'Feature', 'geometry': {'type': 'Point', 'coordinates': [152.0, -27.0]},
                           'properties': {'Master_Incident_Number': 'QF5-2', 'GroupedType': 'RESCUE ROAD CRASH',
                                          'CurrentStatus': 'Patrolled', 'Locality': 'GATTON'}}]}
    cap = edxl(cap_alert('q', 'Bushfire Watch and Act - Mount Coot-tha',
                         params=[('AlertLevel', 'Watch and Act')], circle='-27.51,153.01 0'))
    incs = {i['id']: i for i in ff.build_qld({'escad': json.dumps(escad).encode(), 'cap': cap})}
    fire = incs['QF5-1']
    assert (fire['kind'], fire['level']) == ('fire', 'watchact')
    assert fire['title'] == 'Fire Vegetation - Mount Coot-tha'
    assert ('Vehicles', '2 assigned, 1 on route, 3 on scene') in fire['fields']
    assert (incs['QF5-2']['kind'], incs['QF5-2']['level']) == ('other', 'controlled')


def test_sa_links_cap_by_incident_id():
    sa = [{'id': 'F2612190058', 'agency': 'CFS', 'reported': {'date': '19/12/2026', 'time': '11:41'},
           'location': {'name': 'TARPEENA', 'coordinates': {'lat': '-37.6', 'lon': '140.8'}, 'fbd': 'LOWER SOUTH EAST'},
           'incident': {'type': 'GRASS FIRE', 'status': 'Going', 'level': 'L1'}, 'resources': {'ground': 4, 'aircraft': 1}}]
    cap = atom(cap_alert('F2612190058-2026-12-19T11:44:26+10:30', 'GRASS FIRE : TARPEENA', ns='',
                         params=[('WarningLevel', 'Advice'), ('CallToAction', 'Avoid Smoke')], circle='-10,120 0'))
    incs = ff.build_sa({'incidents': json.dumps(sa).encode(), 'cap': cap})
    assert len(incs) == 1 and incs[0]['level'] == 'advice'
    assert ('Action', 'Avoid Smoke') in incs[0]['fields'] and ('Resources', '4 ground, 1 aircraft') in incs[0]['fields']


def test_wa_links_cap_by_cad_id():
    wa = {'incidents': [{'cad-id': '836004', 'id': 'x', 'incident-type': 'Bushfire', 'incident-status': 'On scene',
                         'location': {'latitude': -33.5, 'longitude': 116.2, 'value': 'MCALINDEN'},
                         'lga': ['SHIRE OF BOYUP BROOK']}]}
    cap = edxl(cap_alert('w', 'Bushfire Watch and Act MONITOR CONDITIONS - MCALINDEN',
                         params=[('CAD_ID', '836004 ')], polygon='-33.0,116.0 -33.0,116.1 -33.1,116.1 -33.0,116.0'))
    incs = ff.build_wa({'incidents': json.dumps(wa).encode(), 'cap': cap})
    assert len(incs) == 1 and incs[0]['level'] == 'watchact' and len(incs[0]['areas']) == 1


def test_tas_kml_reversed_coordinates():
    desc = ('&lt;table&gt;&lt;tr&gt;&lt;th&gt;Alert Level&lt;/th&gt;&lt;td&gt;&lt;img src=&quot;x&quot;/&gt;Watch and Act&lt;/td&gt;&lt;/tr&gt;'
            '&lt;tr&gt;&lt;th&gt;Type&lt;/th&gt;&lt;td&gt;VEGETATION FIRE&lt;/td&gt;&lt;/tr&gt;'
            '&lt;tr&gt;&lt;th&gt;Status&lt;/th&gt;&lt;td&gt;Going&lt;/td&gt;&lt;/tr&gt;&lt;/table&gt;')
    kml = ('<kml><Document><Placemark id="26052153"><name>Queens Walk, NEW TOWN</name><description>%s</description>'
           '<Point><coordinates>-42.86,147.32</coordinates></Point></Placemark></Document></kml>' % desc)
    incs = ff.build_tas({'kml': kml.encode()})
    assert incs[0]['point'] == (-42.86, 147.32) and incs[0]['level'] == 'watchact'
    assert ('Status', 'Going') in incs[0]['fields']


def test_act_skips_ambulance_and_nsw():
    act = [{'title': 'AMBULANCE RESPONSE - O\'CONNOR', 'state': 'ACT', 'guid': '1',
            'description': 'Agency: Ambulance<br />Status: On Scene', 'point': {'coordinates': ['-35.2', '149.1']}},
           {'title': 'Appletree', 'state': 'NSW', 'guid': '2', 'description': 'x',
            'point': {'coordinates': ['-32', '150']}},
           {'title': 'GRASS FIRE - HUME', 'state': 'ACT', 'guid': '3',
            'description': 'Type: GRASS FIRE<br />Status: Units On Route<br />Agency: ACT Rural Fire Service',
            'point': {'coordinates': ['-35.38', '149.16']}}]
    incs = ff.build_act({'incidents': json.dumps(act).encode()})
    assert [i['id'] for i in incs] == ['act-3']
    assert incs[0]['point'] == (-35.38, 149.16) and (incs[0]['kind'], incs[0]['level']) == ('fire', 'active')


def test_vic_incidents_warnings_and_recent_burn_areas():
    def feat(props, geom):
        return {'type': 'Feature', 'properties': props, 'geometry': geom}
    ring = [[145.0, -37.5], [145.01, -37.5], [145.01, -37.51], [145.0, -37.51], [145.0, -37.5]]
    osom = {'features': [
        feat({'feedType': 'incident', 'id': '1', 'sourceTitle': 'Whittlesea', 'category1': 'Fire',
              'category2': 'Bushfire', 'status': 'Not Yet Under Control', 'sizeFmt': '12 Ha.'},
             {'type': 'Point', 'coordinates': [145.005, -37.505]}),
        feat({'feedType': 'warning', 'id': '9', 'category1': 'Watch and Act', 'text': 'WATCH AND ACT - BUSHFIRE\nx'},
             {'type': 'Polygon', 'coordinates': [ring]}),
        feat({'feedType': 'burn-area', 'id': 'b', 'updated': '2026-12-18T00:00:00.000Z'},
             {'type': 'Polygon', 'coordinates': [ring]}),
        feat({'feedType': 'burn-area', 'id': 'old', 'updated': '2026-09-01T00:00:00.000Z'},
             {'type': 'Polygon', 'coordinates': [ring]})]}
    incs = ff.build_vic({'osom': json.dumps(osom).encode()}, NOW)
    assert len(incs) == 1
    assert incs[0]['level'] == 'watchact' and len(incs[0]['rings']) == 1 and len(incs[0]['areas']) == 1


def test_state_channels_are_separate(tmp_path):
    sent = []
    sa = [{'id': 'F1', 'agency': 'CFS', 'location': {'name': 'X', 'coordinates': {'lat': '-35', 'lon': '138'}},
           'incident': {'type': 'GRASS FIRE', 'status': 'Going'}}]
    feed = ff.FireFeed({'host': 'tak', 'cert_dir': '/c'}, str(tmp_path), 'SA', sender=sent.append)
    assert feed.channel == 'Fires-SA' and feed.cert.replace('\\', '/') == '/c/fires-sa.pem'
    feed.update({'incidents': json.dumps(sa).encode(), 'cap': atom()}, now=NOW)
    marker = etree.fromstring(sent[0][0].encode())
    assert marker.get('uid') == 'forewarned.fires.sa.F1'
    assert 'SA CFS and MFS' in marker.findtext('detail/remarks')


def test_live_feeds():
    if not os.environ.get('FIRE_LIVE'):
        return
    for state in ff.STATES:
        feed = ff.FireFeed({'host': 'x'}, '.', state, sender=lambda e: None)
        data = feed.collect()
        incs = ff.BUILDERS[state](data, NOW) if state == 'VIC' else ff.BUILDERS[state](data)
        assert all(-45 < i['point'][0] < -9 and 112 < i['point'][1] < 155 for i in incs), state
