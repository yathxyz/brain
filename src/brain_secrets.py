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


# What only looks like a credential. Too broad to refuse a note over, but
# imported logs are not read before they are sent, so these are masked there,
# keeping what names the value.
LIKELY = [
    (re.compile(r"(://[^/\s:@'\"]+:)[^/\s@'\"]+@"), r"\1[redacted]@"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/-]{16,}=*"), r"\1[redacted]"),
    (re.compile(r"(?i)\b((?:pg)?pass(?:word|wd)?|secret|api_?key|access_?key|token|auth)([\"']?\s*[=:]\s*[\"']?)"
                r"[^\s\"'&,;]{8,}"), r"\1\2[redacted]"),
    (re.compile(r"\b[MNO][A-Za-z\d_-]{23,27}\.[\w-]{6}\.[\w-]{27,}"), "[redacted]"),
    (re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{42,43}=(?![A-Za-z0-9+/=])"), "[redacted]"),
    (re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{48,}(?![0-9a-fA-F])"), "[redacted]"),
]


def redact(text):
    text = SECRETS.sub("[redacted]", text)
    for pattern, replacement in LIKELY:
        text = pattern.sub(replacement, text)
    return text
