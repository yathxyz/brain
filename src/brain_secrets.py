"""Well-known credential shapes. The service refuses a write that matches,
and the session importer redacts matches before sending: brain is shared and
backed up, so a secret written there is hard to take back."""

import re

SECRETS = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|AGE-SECRET-KEY-1[0-9A-Z]{20,}"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\bgh[pousr]_[A-Za-z0-9]{36,}"
    r"|\bgithub_pat_[A-Za-z0-9_]{40,}"
    r"|\bglpat-[A-Za-z0-9_-]{20,}"
    r"|\bsk-(?:ant-|proj-|or-)?[A-Za-z0-9_-]{32,}"
    r"|\bxox[abposr]-[A-Za-z0-9-]{10,}"
    r"|\bhf_[A-Za-z0-9]{30,}"
    # Read from the start of a run of these letters to the first eyJ in it, and
    # never backwards: a long run with many of them is read once.
    r"|(?<![A-Za-z0-9_-])(?:(?!\beyJ)[A-Za-z0-9_-])*+eyJ[A-Za-z0-9_-]{10,}+\.eyJ[A-Za-z0-9_-]{10,}+\."
)


# A private key as text shows it. The service refuses a write for its first line
# alone; masking has to take the key too: up to its END line, or, if the text
# is cut, what follows BEGIN and can be a key's. Prose about these lines stays.
PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----"
    r"(?:(?:(?!-----BEGIN )[\s\S])*?-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----"
    r"|(?:(?:\\+[rn]|[\s>|\"'+,])*+(?:(?:Proc-Type|DEK-Info|Version|Comment): [^\n\\]*+|[A-Za-z0-9+/=]{16,}+))*+)")

# What stands where a value would, and is none: a variable, a placeholder, code
# that fetches the value.
NO_VALUE = (r"(?!\\?[\"']?(?-i:\$[{(]|\$[A-Z_][A-Z0-9_]*+(?![\w-])|<[a-zA-Z]))"
            r"(?![a-z_][a-z_.]*+(?:\[[\w\"'.:-]*+\]|\(\)))(?![a-z]++[._][a-z_.]*+\()")
VALUE = (r"(?:(\")[^\"\n]{8,}+(?=\")|(')[^'\n]{8,}+(?=')"
         r"|(\\?[\"']?)(?:[^\s\"'&,;\\]|\\(?![\"'])){8,})")

# What only looks like a credential. Too broad to refuse a note over, but
# imported logs are not read before they are sent, so these are masked there,
# keeping what names the value.
LIKELY = [
    (re.compile(r"(://[^/\s:@'\"]*:)[^/\s@'\"]+@"), r"\1[redacted]@"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/-]{16,}=*"), r"\1[redacted]"),
    (re.compile(r"(?i)(\bauthorization\\?[\"']?[ \t]*+[:=][ \t]*+\\?[\"']?(?:basic|bearer|token)[ \t]++)"
                + NO_VALUE + r"[^\s\"',;\\]{8,}"), r"\1[redacted]"),
    # A name may have words before these (DB_PASSWORD, clientSecret), not after:
    # `author` and `tokenizer` name no secret. The value is on the same line, or
    # in JSON on the next.
    (re.compile(r"(?i)((?:password|passwd|passphrase|secret|token"
                r"|(?:api|access|private|signing|encryption|master|account)[_-]?key"
                r"|(?<![a-z0-9])(?:pgpass|pass|pwd|auth))(?:[_-]?key(?:[_-]base)?)?(?:_?\d{1,3})?"
                r"\\?[\"']?(?:[ \t]*+[=:][ \t]*+|(?<=\")\s*+:\s*+(?=\")))" + NO_VALUE + VALUE), r"\1\2\3\4[redacted]"),
    # As a command's option. A plain word after it is prose.
    (re.compile(r"(?i)((?<![\w-])--?[\w-]*(?:password|passphrase|secret|token|(?:api|access)-?key)[ \t]++)"
                r"(?![a-z]++(?![\w-])|[-/~.])" + NO_VALUE + VALUE), r"\1\2\3\4[redacted]"),
    (re.compile(r"\b[MNO][A-Za-z\d_-]{23,27}\.[\w-]{6}\.[\w-]{27,}"), "[redacted]"),
    (re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{42,43}=(?![A-Za-z0-9+/=])"), "[redacted]"),
    (re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{48,}(?![0-9a-fA-F])"), "[redacted]"),
]


def without_key(match):
    """What stays of a private key: nothing. Prose between two such lines, which holds none, does."""
    return "[redacted]" if re.search(r"[A-Za-z0-9+/]{16}", match[0]) else match[0]


def redact(text):
    text = SECRETS.sub("[redacted]", PRIVATE_KEY.sub(without_key, text))
    for pattern, replacement in LIKELY:
        text = pattern.sub(replacement, text)
    return text
