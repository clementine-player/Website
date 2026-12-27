# -*- coding: utf-8 -*-
"""POST /push: passes a push from someone's Clementine on to their iPhone.

Only the project may hold the key that Apple's push service (APNs) takes
pushes to Clementine Remote with, so Clementine can't send them itself. The
push says nothing this server can read: Clementine seals it with a key only
the phone has. See "Waking a phone" in Clementine's docs/remote-protocol.md.

This stores nothing, and never logs a phone's token. App Engine's own request
log does have each caller's address and the time.
"""

import base64
import binascii
import collections
import hashlib
import ipaddress
import json
import logging
import os
import re
import threading
import time
from typing import TypeGuard

import google_crc32c
import httpx
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from flask import Blueprint, jsonify, request
from flask.typing import ResponseReturnValue
from google.cloud import kms

from singleflight import SingleFlight

# The app pushes go to. Fixed, so this can't push to any other.
TOPIC = 'org.clementine-player.remote'

PRODUCTION_HOST = 'https://api.push.apple.com'
SANDBOX_HOST = 'https://api.sandbox.push.apple.com'

MAX_BODY_BYTES = 2048
MAX_NUDGE_BYTES = 256
# Apple's tokens are 32 bytes today, and it says not to count on that.
TOKEN_RE = re.compile(r'(?:[0-9a-f]{2}){16,256}')

# Apple refuses a provider token over an hour old, and one made less than 20
# minutes after the last.
PROVIDER_TOKEN_SECONDS = 40 * 60
# How long Apple keeps a push for a phone it can't reach.
EXPIRY_SECONDS = 24 * 60 * 60

# Per hour and per worker process. A home's phones share its address.
PUSHES_PER_TOKEN = 20
PUSHES_PER_ADDRESS = 100
# Tokens Apple doesn't know, from one address. Clementine forgets one as soon as
# it's told, so only someone making them up gets near this.
GONE_PER_ADDRESS = 10

# For each of connecting, sending and waiting for the answer. A push can take
# all three twice, and signing before that, and gunicorn kills a worker that's
# busy for 30 seconds.
APNS_TIMEOUT_SECONDS = 3
KMS_TIMEOUT_SECONDS = 5

# httpx logs each URL it fetches, and these have the phone's token in them.
logging.getLogger('httpx').setLevel(logging.WARNING)

blueprint = Blueprint('push', __name__)


class RateLimiter:
  """Counts by key in memory, starting again each hour, so that nothing about
  who was pushed to is stored."""

  WINDOW_SECONDS = 60 * 60
  # Past this many keys in an hour, the oldest are forgotten, so that someone
  # sending from many addresses can neither use up the memory nor stop
  # everyone else's pushes.
  MAX_KEYS = 100000

  def __init__(self) -> None:
    # Guards the counts. See Apns._signing for when there are threads to share
    # them.
    self._lock = threading.Lock()
    self._hour = 0
    self._counts: collections.OrderedDict[bytes, int] = collections.OrderedDict()

  def _count(self, digest: bytes) -> int:
    hour = int(time.time() // self.WINDOW_SECONDS)
    if hour != self._hour:
      self._hour = hour
      self._counts.clear()
    return self._counts.get(digest, 0)

  def reached(self, key: str, limit: int) -> bool:
    """Whether key has been counted limit times."""
    digest = hashlib.sha256(key.encode('utf-8')).digest()
    with self._lock:
      return self._count(digest) >= limit

  def allow(self, key: str, limit: int) -> bool:
    """Counts key, unless it has been counted limit times already."""
    digest = hashlib.sha256(key.encode('utf-8')).digest()
    with self._lock:
      count = self._count(digest)
      if count >= limit:
        return False
      self._counts[digest] = count + 1
      if len(self._counts) > self.MAX_KEYS:
        self._counts.popitem(last=False)
      return True


def _network(address: str) -> str:
  """What to count address as: one IPv6 connection has a whole /64."""
  try:
    ip = ipaddress.ip_address(address)
  except ValueError:
    return address
  if ip.version == 4:
    return str(ip)
  if ip.ipv4_mapped:
    return str(ip.ipv4_mapped)
  return str(ipaddress.ip_network((ip, 64), strict=False))


def _base64url(data: bytes) -> str:
  return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _kms_sign(key_name: str, message: bytes) -> bytes:
  """The ES256 signature of message, as a JWT has it, by a key in Cloud KMS."""
  digest = hashlib.sha256(message).digest()
  response = _kms_client().asymmetric_sign(request={
      'name': key_name,
      'digest': {'sha256': digest},
      'digest_crc32c': google_crc32c.value(digest),
  }, retry=None, timeout=KMS_TIMEOUT_SECONDS)
  if (not response.verified_digest_crc32c
      or response.name != key_name
      or google_crc32c.value(response.signature) != response.signature_crc32c):
    raise RuntimeError('Cloud KMS response was corrupted on the way')
  # KMS answers in DER; a JWT has the two numbers side by side.
  r, s = decode_dss_signature(response.signature)
  return r.to_bytes(32, 'big') + s.to_bytes(32, 'big')


_kms: kms.KeyManagementServiceClient | None = None


def _kms_client() -> kms.KeyManagementServiceClient:
  # Made when first needed, so that a problem with it can't stop the rest of
  # the site starting.
  global _kms
  if _kms is None:
    _kms = kms.KeyManagementServiceClient()
  return _kms


class Apns:
  """One of Apple's two push services, and the key for it."""

  def __init__(self, host: str, key_id: str, kms_key: str) -> None:
    self._key_id = key_id
    self._kms_key = kms_key
    # So that requests that find the token expired together share a new one:
    # Apple refuses tokens that are renewed too often. gunicorn runs each worker
    # with one thread (see app.yaml), so there's only ever one request today.
    # This is for if --threads is added there. Workers are separate processes,
    # each with its own token.
    self._signing = SingleFlight[str]()
    # Only used by _current_token().
    self._token = ''
    self._token_made = 0
    # Connects when it's first used. Threads can share it as it is.
    self._http = httpx.Client(http2=True, base_url=host,
                              timeout=APNS_TIMEOUT_SECONDS)

  def configured(self) -> bool:
    return bool(self._key_id and self._kms_key)

  def _authorization(self) -> str:
    return 'bearer ' + self._signing.do(self._current_token)

  def _current_token(self) -> str:
    """What tells Apple a push is from the project. Call it through _signing."""
    now = int(time.time())
    if not self._token or now - self._token_made >= PROVIDER_TOKEN_SECONDS:
      signed = '.'.join(
          _base64url(json.dumps(part, separators=(',', ':')).encode('utf-8'))
          for part in ({'alg': 'ES256', 'kid': self._key_id},
                       {'iss': os.environ.get('APNS_TEAM_ID', ''), 'iat': now}))
      signature = _kms_sign(self._kms_key, signed.encode('ascii'))
      self._token = signed + '.' + _base64url(signature)
      self._token_made = now
    return self._token

  def send(self, token: str, nudge: str) -> httpx.Response:
    """Returns Apple's httpx.Response. Raises httpx.TransportError if it
    couldn't be reached."""
    headers = {
        'authorization': self._authorization(),
        'apns-topic': TOPIC,
        'apns-push-type': 'background',
        # The only priority Apple allows a background push.
        'apns-priority': '5',
        'apns-expiration': str(int(time.time()) + EXPIRY_SECONDS),
    }
    body = {'aps': {'content-available': 1}, 'n': nudge}
    url = '/3/device/' + token
    try:
      return self._http.post(url, headers=headers, json=body)
    except httpx.TimeoutException:
      # Clementine tries again later. This has other requests to serve.
      raise
    except httpx.TransportError:
      # Apple closes connections that have been idle for a while. If it did
      # get the first one, the phone ignores the second.
      return self._http.post(url, headers=headers, json=body)


limiter = RateLimiter()
production = Apns(PRODUCTION_HOST, os.environ.get('APNS_PRODUCTION_KEY_ID', ''),
                  os.environ.get('APNS_PRODUCTION_KMS_KEY', ''))
sandbox = Apns(SANDBOX_HOST, os.environ.get('APNS_SANDBOX_KEY_ID', ''),
               os.environ.get('APNS_SANDBOX_KMS_KEY', ''))


def _valid_nudge(nudge: object) -> TypeGuard[str]:
  if not isinstance(nudge, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', nudge):
    return False
  try:
    data = base64.urlsafe_b64decode(nudge + '=' * (-len(nudge) % 4))
  except (binascii.Error, ValueError):
    return False
  return len(data) <= MAX_NUDGE_BYTES


def _reason(response: httpx.Response) -> object:
  try:
    return response.json().get('reason')
  except (ValueError, AttributeError):
    return None


@blueprint.route('/push', methods=['POST'])
def push() -> ResponseReturnValue:
  """Takes {"token": hex, "sandbox": bool, "nudge": unpadded base64url}.

  Answers 200 if Apple took the push, 410 if the phone can't be reached with
  that token any more, so that Clementine forgets it, 429 if there have been
  too many, 400 or 413 if the request is wrong, 502 if Apple couldn't take it, and
  503 if this server has no key for it."""
  request.max_content_length = MAX_BODY_BYTES
  body = request.get_json(silent=True)
  if not isinstance(body, dict):
    return jsonify(error='bad request'), 400
  token = body.get('token')
  nudge = body.get('nudge')
  use_sandbox = body.get('sandbox', False)
  if (not isinstance(token, str) or not TOKEN_RE.fullmatch(token)
      or not isinstance(use_sandbox, bool) or not _valid_nudge(nudge)):
    return jsonify(error='bad request'), 400

  apns = sandbox if use_sandbox else production
  if not apns.configured():
    return jsonify(error='not set up'), 503

  # App Engine sets the header itself, over anything the sender put there.
  address = _network(
      request.headers.get('X-Appengine-User-Ip') or request.remote_addr or '')
  # The token is checked before the address is counted, so that a phone pushed
  # to too often doesn't use up what others at its address have.
  if (limiter.reached('gone:%s' % address, GONE_PER_ADDRESS)
      or limiter.reached('token:%s' % token, PUSHES_PER_TOKEN)
      or not limiter.allow('address:%s' % address, PUSHES_PER_ADDRESS)
      or not limiter.allow('token:%s' % token, PUSHES_PER_TOKEN)):
    return jsonify(error='too many'), 429

  try:
    response = apns.send(token, nudge)
  except httpx.TransportError as e:
    # Only the kind of error: its text could have the URL in it.
    logging.warning("Couldn't reach APNs: %s", type(e).__name__)
    return jsonify(error='unavailable'), 502
  except Exception as e:
    logging.error("Couldn't sign for APNs: %s", type(e).__name__)
    return jsonify(error='unavailable'), 502

  if response.status_code == 200:
    return jsonify({})
  reason = _reason(response)
  if response.status_code == 410 or reason in ('BadDeviceToken',
                                               'DeviceTokenNotForTopic'):
    limiter.allow('gone:%s' % address, GONE_PER_ADDRESS)
    return jsonify(error='gone'), 410
  if response.status_code == 429:
    return jsonify(error='too many'), 429
  logging.error('APNs answered %d %s', response.status_code, reason)
  return jsonify(error='unavailable'), 502
