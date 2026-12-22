"""Minimal fake of google.cloud.kms for local smoke testing.

Signs with a key made for the test, as Cloud KMS does with the ones it holds:
an ECDSA P-256 signature of the digest, in DER.
"""

import types

import google_crc32c
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import Prehashed

KEY = ec.generate_private_key(ec.SECP256R1())
SIGNED_WITH = []


class KeyManagementServiceClient(object):
  def asymmetric_sign(self, request, retry, timeout):
    digest = request['digest']['sha256']
    assert request['digest_crc32c'] == google_crc32c.value(digest)
    SIGNED_WITH.append(request['name'])
    signature = KEY.sign(digest, ec.ECDSA(Prehashed(hashes.SHA256())))
    return types.SimpleNamespace(
        name=request['name'], signature=signature,
        signature_crc32c=google_crc32c.value(signature),
        verified_digest_crc32c=True)
