# -*- coding: utf-8 -*-
"""Boots the Flask app for real and fires requests through every route, to
catch import-time crashes and route-level regressions before they reach a
real deploy. Run from the data.clementine-player.org directory:

    PYTHONPATH=tests/fakes python3 tests/smoke_test.py

PYTHONPATH=tests/fakes shadows google.cloud.ndb and google.cloud.tasks_v2
with in-memory fakes (see tests/fakes/google/cloud/) so this doesn't need
real GCP credentials or network access.
"""
import base64
import datetime
import json
import os
import sys
import threading
import time
import traceback
import xml.etree.ElementTree as ET
from concurrent import futures
from unittest import mock

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

os.environ.setdefault('GOOGLE_CLOUD_PROJECT', 'fake-project')
os.environ['APNS_TEAM_ID'] = 'TEAM'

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
  img_entity = main.Cache.get_by_id('images-v4/queen')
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

# /push, with Apple's end played by a function.
PHONE = 'ab' * 32
NUDGE = 'ICEiIyQl'


def push_body(**changes):
  return dict({'token': PHONE, 'sandbox': False, 'nudge': NUDGE}, **changes)


def apple(answer):
  """Has the push services answer as answer(request) does, as if just
  deployed. Returns the requests they get."""
  requests_seen = []

  def handle(req):
    requests_seen.append(req)
    result = answer(req)
    if isinstance(result, Exception):
      raise result
    return result

  main.push.limiter = main.push.RateLimiter()
  main.push.production = main.push.Apns(main.push.PRODUCTION_HOST, 'PRODKEY', 'kms/prod')
  main.push.sandbox = main.push.Apns(main.push.SANDBOX_HOST, 'SANDKEY', 'kms/sand')
  for apns in (main.push.production, main.push.sandbox):
    apns._http = httpx.Client(base_url=apns._http.base_url,
                              transport=httpx.MockTransport(handle))
  return requests_seen


def decode(part):
  return base64.urlsafe_b64decode(part + '=' * (-len(part) % 4))


resp = client.post('/push', json=push_body())
check('/push before the keys are set up -> 503', resp.status_code == 503)

seen = apple(lambda req: httpx.Response(200))
resp = client.post('/push', json=push_body())
check('/push -> 200', resp.status_code == 200)
check('/push went to the production service',
      str(seen[0].url) == 'https://api.push.apple.com/3/device/' + PHONE)
check('/push is a background push to the app',
      seen[0].headers['apns-topic'] == 'org.clementine-player.remote'
      and seen[0].headers['apns-push-type'] == 'background'
      and seen[0].headers['apns-priority'] == '5')
check('/push passes the nudge on', json.loads(seen[0].content)
      == {'aps': {'content-available': 1}, 'n': NUDGE})
header, claims, signature = (
    seen[0].headers['authorization'].removeprefix('bearer ').split('.'))
check('provider token names the key and team',
      json.loads(decode(header)) == {'alg': 'ES256', 'kid': 'PRODKEY'}
      and json.loads(decode(claims))['iss'] == 'TEAM')
raw = decode(signature)
try:
  main.push.kms.KEY.public_key().verify(
      encode_dss_signature(int.from_bytes(raw[:32], 'big'),
                           int.from_bytes(raw[32:], 'big')),
      ('%s.%s' % (header, claims)).encode(), ec.ECDSA(hashes.SHA256()))
  check('provider token is signed', len(raw) == 64)
except InvalidSignature:
  check('provider token is signed', False)

client.post('/push', json=push_body())
check('the provider token is used again',
      seen[1].headers['authorization'] == seen[0].headers['authorization'])
later = time.time() + main.push.PROVIDER_TOKEN_SECONDS
with mock.patch.object(main.push.time, 'time', lambda: later):
  client.post('/push', json=push_body())
check('and replaced before Apple would refuse it',
      seen[2].headers['authorization'] != seen[0].headers['authorization'])



def tokens_asked_for_together(count):
  """What count threads get if they all want a token while one is signed."""
  apns = main.push.Apns(main.push.PRODUCTION_HOST, 'PRODKEY', 'kms/prod')
  signing, signed = threading.Event(), threading.Event()
  waiting = threading.Semaphore(0)

  class WatchedFuture(futures.Future):
    def result(self, timeout=None):
      waiting.release()
      return super().result(timeout)

  def sign(*args):
    signing.set()
    assert signed.wait(10)
    return b'signature'

  with (mock.patch('singleflight.Future', WatchedFuture),
        mock.patch.object(main.push, '_kms_sign', side_effect=sign) as kms_sign,
        futures.ThreadPoolExecutor(count) as pool):
    try:
      first = pool.submit(apns._authorization)
      assert signing.wait(10)
      others = [pool.submit(apns._authorization) for _ in range(count - 1)]
      for _ in others:
        assert waiting.acquire(timeout=10)
    finally:
      signed.set()
  return {f.result() for f in (first, *others)}, kms_sign.call_count


tokens, times_signed = tokens_asked_for_together(4)
check('requests that need a provider token together share one',
      len(tokens) == 1 and times_signed == 1)

resp = client.post('/push', json=push_body(sandbox=True))
check('/push for a build from Xcode goes to the sandbox',
      resp.status_code == 200
      and seen[3].url.host == 'api.sandbox.push.apple.com'
      and main.push.kms.SIGNED_WITH[-1] == 'kms/sand')

for label, body in (
    ('no token', {'nudge': NUDGE}),
    ('a token that is not hex', push_body(token='../../' * 8)),
    ('a token with a newline', push_body(token=PHONE + '\n')),
    ('no nudge', {'token': PHONE}),
    ('a nudge that is not base64url', push_body(nudge='a b')),
    ('a long nudge', push_body(nudge='A' * 400)),
    ('a sandbox that is not a bool', push_body(sandbox='yes')),
    ('a list', []),
):
  before = len(seen)
  resp = client.post('/push', json=body)
  check('/push with %s -> 400' % label,
        resp.status_code == 400 and len(seen) == before)

before = len(seen)
resp = client.post('/push', json=push_body(extra='A' * 4000))
check('/push with a long body -> 413', resp.status_code == 413 and len(seen) == before)

for status, reason, expected in (
    (410, 'Unregistered', 410),
    (400, 'BadDeviceToken', 410),
    (400, 'DeviceTokenNotForTopic', 410),
    (429, 'TooManyRequests', 429),
    (403, 'InvalidProviderToken', 502),
    (500, 'InternalServerError', 502),
):
  apple(lambda req: httpx.Response(status, json={'reason': reason}))
  resp = client.post('/push', json=push_body())
  check('/push when Apple says %s -> %d' % (reason, expected),
        resp.status_code == expected)

answers = [httpx.RemoteProtocolError('closed'), httpx.Response(200)]
seen = apple(lambda req: answers.pop(0))
resp = client.post('/push', json=push_body())
check('/push tries again on a closed connection',
      resp.status_code == 200 and len(seen) == 2)
seen = apple(lambda req: httpx.ReadTimeout('slow'))
resp = client.post('/push', json=push_body())
check('/push gives up on a slow answer', resp.status_code == 502 and len(seen) == 1)
real = main.push.Apns(main.push.PRODUCTION_HOST, 'PRODKEY', 'kms/prod')._http
check('a push cannot outlast the worker',
      main.push.KMS_TIMEOUT_SECONDS
      + 2 * (real.timeout.connect + real.timeout.write + real.timeout.read) < 30)
apple(lambda req: httpx.ConnectError('down'))
resp = client.post('/push', json=push_body())
check('/push when Apple is unreachable -> 502', resp.status_code == 502)

seen = apple(lambda req: httpx.Response(200))
codes = [client.post('/push', json=push_body()).status_code for _ in range(21)]
check('/push to one phone is limited', codes == [200] * 20 + [429])
check('/push to another phone is not',
      client.post('/push', json=push_body(token='cd' * 32)).status_code == 200)
for i in range(100):
  client.post('/push', json=push_body(token='%064x' % i))
check('/push from one address is limited', len(seen) == main.push.PUSHES_PER_ADDRESS - 1
      and client.post('/push', json=push_body(token='ef' * 32)).status_code == 429)
hour_later = time.time() + 60 * 60
with mock.patch.object(main.push.time, 'time', lambda: hour_later):
  check('and allowed again an hour later',
        client.post('/push', json=push_body()).status_code == 200)



def push_from(address, **changes):
  return client.post('/push', json=push_body(**changes),
                     headers={'X-Appengine-User-Ip': address}).status_code


apple(lambda req: httpx.Response(200))
for i in range(100):
  push_from('2001:db8:0:1::%x' % i, token='%064x' % i)
check('an IPv6 connection counts as one address',
      push_from('2001:db8:0:1:ffff::1', token='cd' * 32) == 429
      and push_from('2001:db8:0:2::1', token='cd' * 32) == 200)

seen = apple(lambda req: httpx.Response(400, json={'reason': 'BadDeviceToken'}))
codes = [push_from('192.0.2.1', token='%064x' % i) for i in range(11)]
check('made up tokens are soon refused',
      codes == [410] * 10 + [429] and len(seen) == 10
      and push_from('192.0.2.2') == 410)

apple(lambda req: httpx.Response(200))
with mock.patch.object(main.push.RateLimiter, 'MAX_KEYS', 10):
  codes = [push_from('192.0.2.%d' % i, token='%064x' % i) for i in range(50)]
  check('many senders do not stop anyone else',
        codes == [200] * 50 and len(main.push.limiter._counts) == 10)

if failures:
  print('\nFAILURES: %r' % (failures,))
  sys.exit(1)
else:
  print('\nAll checks OK.')
