# -*- coding: utf-8 -*-
"""Boots the Flask app for real and fires requests through every route, to
catch import-time crashes and route-level regressions before they reach a
real deploy. Run from the data.clementine-player.org directory:

    PYTHONPATH=tests/fakes python3 tests/smoke_test.py

PYTHONPATH=tests/fakes shadows google.cloud.ndb and google.cloud.tasks_v2
with in-memory fakes (see tests/fakes/google/cloud/) so this doesn't need
real GCP credentials or network access.
"""
import datetime
import os
import sys
import traceback
import xml.etree.ElementTree as ET
from unittest import mock

os.environ.setdefault('GOOGLE_CLOUD_PROJECT', 'fake-project')

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, APP_DIR)

import main  # noqa: E402
import models  # noqa: E402

print('import main: OK, app = %r' % (main.app,))

failures = []


def check(label, condition):
  print('%-55s -> %s' % (label, 'OK' if condition else 'FAILED'))
  if not condition:
    failures.append(label)


client = main.app.test_client()

# Seed some Version entities the way the (now-stubbed) /versions POST used
# to, directly through the model, to exercise /sparkle and /sparkle-windows
# against real data.
with main.ndb_client.context():
  models.Version(
      platform='mac', revision='r1', version='1.4.1',
      download_link='https://example.com/clementine.dmg',
      signature='c2lnbmF0dXJl', bundle_size=123456,
      changelog_link='https://example.com/changelog', min_version='10.14',
  ).put()
  models.Version(
      platform='windows', revision='r1', version='1.4.1',
      download_link='https://example.com/ClementineSetup.exe',
  ).put()

resp = client.get('/sparkle')
check('/sparkle -> 200', resp.status_code == 200)
check('/sparkle contains version', b'1.4.1' in resp.data)
check('/sparkle contains minimumSystemVersion', b'10.14' in resp.data)
check('/sparkle has a real RFC 2822 pubDate (not a crash)',
      b'pubDate' in resp.data and b'-0000' in resp.data)

# Sparkle 2's feed, as Clementine's tools/mac-update writes it: for macOS 26,
# builds 278 and then 290, stored in that order; for 27, build 1000. The feed
# should list the most recent update for each macOS, most recent first.
with main.ndb_client.context():
  for number, min_macos, day in ((278, '26.0', 1), (290, '26.0', 5),
                                 (1000, '27.0', 12)):
    models.MacUpdate(
        id='4096.1.4.1.2.%d' % number, build='4096.1.4.1.2.%d' % number,
        version='1.4.1-%d-gabcdef' % number, min_macos=min_macos,
        download_url='https://example.com/clementine-1.4.1-%d-gabcdef.dmg' % number,
        ed_signature='c2lnbmF0dXJl%d' % number, length=91773184 + number,
        notes=['Lyrics & more in %d' % number, 'A <b>bold</b> claim'],
        published=datetime.datetime(2026, 10, day, 9, 0),
    ).put()

resp = client.get('/sparkle2')
check('/sparkle2 -> 200', resp.status_code == 200)
SPARKLE = '{http://www.andymatuschak.org/xml-namespaces/sparkle}'
try:
  items = ET.fromstring(resp.data).findall('channel/item')
except ET.ParseError:
  items = []
check('/sparkle2 lists the newest update for each macOS, newest first',
      [i.findtext(SPARKLE + 'version') for i in items]
      == ['4096.1.4.1.2.1000', '4096.1.4.1.2.290'])
check("/sparkle2 doesn't list the old feed's Versions",
      b'example.com/clementine.dmg' not in resp.data)
if items:
  newest = items[0]
  enclosure = newest.find('enclosure')
  check('/sparkle2 has the short version',
        newest.findtext(SPARKLE + 'shortVersionString') == '1.4.1-1000-gabcdef')
  check('/sparkle2 has the minimum macOS',
        newest.findtext(SPARKLE + 'minimumSystemVersion') == '27.0')
  check('/sparkle2 gives the notes as plain text, as written',
        newest.findtext('description')
        == '\u2022 Lyrics & more in 1000\n\u2022 A <b>bold</b> claim')
  check('/sparkle2 marks the notes plain text',
        newest.find('description').get(SPARKLE + 'format') == 'plain-text')
  check('/sparkle2 enclosure has the EdDSA signature',
        enclosure.get(SPARKLE + 'edSignature') == 'c2lnbmF0dXJl1000')
  check("/sparkle2 enclosure length is the DMG's size",
        enclosure.get('length') == str(91773184 + 1000))
  check('/sparkle2 enclosure links the DMG', enclosure.get('url')
        == 'https://example.com/clementine-1.4.1-1000-gabcdef.dmg')

resp = client.get('/sparkle-windows')
check('/sparkle-windows -> 200', resp.status_code == 200)
check('/sparkle-windows contains version', b'1.4.1' in resp.data)

resp = client.get('/versions')
check('/versions stub -> 410 Gone', resp.status_code == 410)

resp = client.get('/')
check('/ -> 302 redirect to www', resp.status_code == 302
      and resp.headers['Location'] == 'http://www.clementine-player.org/')

resp = client.get('/.well-known/acme-challenge/xyz')
check('/.well-known/acme-challenge GET -> 302 to builds.', resp.status_code == 302
      and resp.headers['Location'] == 'https://builds.clementine-player.org/.well-known/acme-challenge/xyz')

resp = client.post('/.well-known/acme-challenge/xyz')
check('/.well-known/acme-challenge POST -> 302 to builds.', resp.status_code == 302)

resp = client.get('/oauth?port=1234&code=abcd')
check('/oauth -> redirect with code', resp.status_code == 302
      and resp.headers['Location'] == 'http://localhost:1234/?code=abcd')

resp = client.get('/skydrive?state=5678&code=efgh')
check('/skydrive (legacy) -> redirect using state as port', resp.status_code == 302
      and resp.headers['Location'] == 'http://localhost:5678/?code=efgh')

resp = client.get('/geolocate')
check('/geolocate without headers -> 404', resp.status_code == 404)

resp = client.get('/geolocate', headers={
    'X-Appengine-City': 'Mountain View',
    'X-Appengine-Citylatlong': '37.386,-122.084',
    'X-Appengine-Country': 'US',
})
check('/geolocate with headers -> 200 JSON', resp.status_code == 200
      and resp.get_json()['city'] == 'Mountain View')

with mock.patch.object(main.requests, 'get') as mock_get:
  mock_get.return_value.status_code = 200
  mock_get.return_value.json.return_value = [
      {'name': 'Clementine 1.4.1', 'assets': [
          {'name': 'clementine.deb', 'download_count': 10},
          {'name': 'clementine.rpm', 'download_count': 5},
          {'name': 'clementine.exe', 'download_count': 20},
      ]},
  ]
  resp = client.get('/downloadcount')
  check('/downloadcount -> 200', resp.status_code == 200)
  check('/downloadcount includes Linux total', b'Linux total' in resp.data)

with mock.patch.object(main.requests, 'get') as mock_get:
  mock_get.return_value.status_code = 200
  mock_get.return_value.text = '{"bio": "hello"}'
  resp = client.get('/fetchbio?artist=X&lang=EN')
  check('/fetchbio -> 200 proxied', resp.status_code == 200 and b'hello' in resp.data)
  check('/fetchbio calls the bio backend once', mock_get.call_count == 1)
  resp2 = client.get('/fetchbio?artist=%20x%20&lang=en')
  check('/fetchbio normalizes case/whitespace in cache key', mock_get.call_count == 1)
  check('/fetchbio cached response still correct', b'hello' in resp2.data)
  bio_entity = main.Cache.get_by_id('bio/x/en')
  check('/fetchbio writes naive UTC expires_at ~30d ahead',
        bio_entity is not None
        and isinstance(bio_entity.expires_at, datetime.datetime)
        and bio_entity.expires_at.tzinfo is None
        and abs((bio_entity.expires_at - datetime.datetime.fromtimestamp(
            bio_entity.fetched_at + 60 * 60 * 24 * 30,
            tz=datetime.timezone.utc).replace(tzinfo=None)).total_seconds()) < 1)

with mock.patch.object(main.requests, 'get') as mock_get:
  mock_get.return_value.status_code = 200
  mock_get.return_value.text = '[{"url": "u", "width": 1, "height": 1}]'
  resp = client.get('/fetchimages?artist=Queen')
  check('/fetchimages -> 200 proxied', resp.status_code == 200 and b'"url"' in resp.data)
  resp2 = client.get('/fetchimages?artist=%20queen%20')
  check('/fetchimages normalizes case/whitespace in cache key', mock_get.call_count == 1)
  check('/fetchimages cached response still correct', b'"url"' in resp2.data)
  img_entity = main.Cache.get_by_id('images-v3/queen')
  check('/fetchimages stores normalized key with expires_at',
        img_entity is not None
        and isinstance(img_entity.expires_at, datetime.datetime)
        and img_entity.expires_at.tzinfo is None)

  # Verify 30-day TTL: 29 days old stays cached, 31 days old re-fetches.
  now = img_entity.fetched_at
  main._local_cache.clear()
  with mock.patch.object(main.time, 'time', return_value=now + 60 * 60 * 24 * 29):
    client.get('/fetchimages?artist=queen')
  check('/fetchimages entry still fresh after 29 days', mock_get.call_count == 1)
  main._local_cache.clear()
  with mock.patch.object(main.time, 'time', return_value=now + 60 * 60 * 24 * 31):
    client.get('/fetchimages?artist=queen')
  check('/fetchimages entry expires after 30 days', mock_get.call_count == 2)

cache_props = main.Cache._properties()
check('Cache.fetched_at is unindexed', cache_props['fetched_at'].indexed is False)
check('Cache.expires_at is unindexed', cache_props['expires_at'].indexed is False)

with mock.patch.object(main.requests, 'get') as mock_get:
  mock_get.return_value.status_code = 502
  mock_get.return_value.text = 'oops: upstream down'
  resp = client.get('/fetchimages?artist=Y')
  check('/fetchimages passes a backend error status through', resp.status_code == 502)
  client.get('/fetchimages?artist=Y')
  check('/fetchimages does not cache backend errors', mock_get.call_count == 2)

with mock.patch.object(main.requests, 'get', side_effect=main.requests.RequestException('timeout')):
  resp = client.get('/fetchimages?artist=Z')
  check('/fetchimages backend unreachable -> 502', resp.status_code == 502)

resp = client.get('/rainymood')
check('/rainymood -> 302 to the Cloudflare-cached bucket URL', resp.status_code == 302
      and resp.headers['Location'] == 'https://cloud.clementine-player.org/RainyMood.mp3')
check('/rainymood still counts plays', any(
    t['task']['app_engine_http_request']['body'] == b'key=rain'
    for t in main.tasks_v2.TASKS))

resp = client.get('/icecast-directory')
check('/icecast-directory -> 302 redirect to xiph', resp.status_code == 302
      and resp.headers['Location'] == main.ICECAST_URL)

# Task/cron endpoints: rejected without the App-Engine-only headers that
# prove the request came from Cloud Tasks/Cron, not the public internet
# (the gen2 replacement for login:admin on these routes).
resp = client.post('/_tasks/counters', data={'key': 'Clementine'})
check('/_tasks/counters without queue header -> 403', resp.status_code == 403)

resp = client.post('/_tasks/counters', data={'key': 'Clementine'},
                    headers={'X-AppEngine-QueueName': 'default'})
check('/_tasks/counters with queue header -> 200', resp.status_code == 200)
with main.ndb_client.context():
  counter = models.Counter.get_by_id('Clementine')
  check('/_tasks/counters incremented the counter', counter is not None and counter.count == 1)

resp = client.get('/_tasks/snapshot')
check('/_tasks/snapshot GET without cron header -> 403', resp.status_code == 403)

resp = client.get('/_tasks/snapshot', headers={'X-Appengine-Cron': 'true'})
check('/_tasks/snapshot GET with cron header -> 200 (enqueues)', resp.status_code == 200)
check('snapshot cron enqueued a task', any(
    t['task']['app_engine_http_request']['relative_uri'] == '/_tasks/snapshot'
    for t in main.tasks_v2.TASKS))

os.environ['GAE_VERSION'] = 'test-version'
client.get('/icecast-directory')
del os.environ['GAE_VERSION']
check('tasks are routed back to the version that enqueued them',
      main.tasks_v2.TASKS[-1]['task']['app_engine_http_request'].get('app_engine_routing')
      == {'service': 'default', 'version': 'test-version'})

resp = client.post('/_tasks/snapshot')
check('/_tasks/snapshot POST without queue header -> 403', resp.status_code == 403)

resp = client.post('/_tasks/snapshot', headers={'X-AppEngine-QueueName': 'default'})
check('/_tasks/snapshot POST with queue header -> 200', resp.status_code == 200)
with main.ndb_client.context():
  snapshots = models.CounterSnapshot.query().fetch()
  check('snapshot POST wrote a CounterSnapshot', len(snapshots) == 1
        and snapshots[0].count == 1)

resp = client.get('/_tasks/rainymood', headers={'X-Appengine-Cron': 'true'})
check('/_tasks/rainymood health check is gone -> 404', resp.status_code == 404)

if failures:
  print('\nFAILURES: %r' % (failures,))
  sys.exit(1)
else:
  print('\nAll checks OK.')
