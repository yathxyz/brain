"""Wire-level constants shared by the terminal and the sign-in relay."""

import base64
import hashlib
import re
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

TTL = 300
# 32 bytes, base64url without padding: the last character has two zero pad bits.
STATE_RE = re.compile(r"[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]")
# The provider's authorization code is opaque printable ASCII, including spaces.
CODE_RE = re.compile(r"[\x20-\x7e]{1,2048}")


def confirmation_code(state):
    digest = hashlib.sha256(state.encode("ascii")).digest()
    short = base64.b32encode(digest)[:6].decode("ascii")
    return f"{short[:3]}-{short[3:]}"


class _NoRedirect(HTTPRedirectHandler):
    # Only the configured endpoint may receive credentials or vouch for them.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def direct_opener():
    return build_opener(ProxyHandler({}), _NoRedirect())


def static_opener():
    """For static tokens: through the environment's proxy, which may be the only way out, and to no other address."""
    return build_opener(_NoRedirect())
