"""Secret masking: ``sensitive_attributes``, value patterns and names."""

from __future__ import annotations

import base64
import re
from itertools import pairwise
from typing import Any

MASK = "(sensitive)"

_VALUE_PATTERNS = [
    re.compile(p)
    for p in (
        r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA)[0-9A-Z]{16}\b",  # AWS access key id
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----",  # PEM
        r"\bgh[pousr]_[A-Za-z0-9]{30,}\b",  # GitHub
        r"\bxox[abprs]-[A-Za-z0-9-]{10,}",  # Slack
        r"\bsk_(?:live|test)_[A-Za-z0-9]{16,}",  # Stripe
        r"\bglpat-[A-Za-z0-9_-]{20,}",  # GitLab
    )
]

# What follows ``password=`` when it only points to the secret, in forms that are hardly ever a password:
# upper case variables with "_", dotted expressions, dynamic references, Helm values and commands that read a
# secret store. Any other shape, or anything literal next to it, hides the value.
_VARIABLE = r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+"
_REFERENCE = (
    rf"""(?P<quote>["']?)(?:\$(?:{_VARIABLE}|\{{(?:{_VARIABLE}|[A-Za-z_]\w*(?:\.\w+)+)\}})|%{_VARIABLE}%"""
    r"""|\{\{(?:resolve:(?:ssm|ssm-secure|secretsmanager):[^{}"'\s]+|\s*\.[A-Za-z][\w.]*\s*)\}\}"""
    r"""|\$\((?:aws (?:ssm|secretsmanager)|gcloud secrets|az keyvault|vault (?:read|kv)) [^()<>|;&`\n]*\))"""
    r"""(?P=quote)(?=[\s;&]|\Z|\\n|\\?["'](?:[\s;&,\]}]|\Z))"""
)
_ASSIGNED = rf"""[ \t]*=(?!=(?:\s|\Z))[ \t]*(?!(?-i:{_REFERENCE}))[^\s;&]"""

# Google forms and connection strings, each with a lower case text that every match contains:
# cheap to discard on large states.
_GATED_PATTERNS = [
    (needle, re.compile(p))
    for needle, p in (
        ("aiza", r"AIza[0-9A-Za-z_-]{35}"),  # API key
        ("gocspx-", r"GOCSPX-[A-Za-z0-9_-]{20,}"),  # OAuth client secret
        ("ya29.", r"ya29\.[A-Za-z0-9_.-]{20,}"),  # access token
        ("passw", rf"(?i)(?:password|passwd){_ASSIGNED}"),
        ("pwd", rf"(?i)(?:^|;)\s*pwd{_ASSIGNED}"),  # ODBC
        # Signed Cloud Storage link, whatever separates or escapes its parameters
        ("goog", r"(?i)(?:X-Goog-Signature|GoogleAccessId)(?:=|%(?:25)*3D|\\+u003d|&#(?:61|x3d);)[^&\s]"),
    )
]

_DOTTED_RUN = re.compile(r"[A-Za-z0-9_.-]+")
_JWT_HEAD = re.compile(r"\beyJ")

# Passwords inside an address, matched against the text that precedes an "@".
# Database schemes (with or without ``+driver``) and JDBC, whose passwords may hold "/", "?" or "#":
_DATABASE_ADDRESS = [
    re.compile(p)
    for p in (
        r"(?i)\b(?:postgres(?:ql)?|mysql|mariadb|mongodb|amqps?|rediss?|sqlserver|mssql)(?:\+[a-z0-9_]+)?"
        r":(?:\\?/){2}[^\s:/@]*:",
        r"(?i)\bjdbc:[a-z0-9:+.-]{1,40}//[^\s:/@]*:",
        r"(?i)\bjdbc:oracle:[a-z0-9]{1,10}:[^\s/@:]+/",
    )
]
# Any other scheme: stricter, so that an "@" in a path or a query does not count.
_ANY_ADDRESS = re.compile(r""":(?:\\?/){2}[^\s:/?#@"']*:[^\s/?#@"']+\Z""")
# Go database addresses have no scheme: ``user:password@tcp(host)/db`` or ``user:password@/db``.
_GO_NETWORK = re.compile(r"@(?:tcp6?|udp|unix)[(/]")
_GO_LOCAL_BREAK = "/\"'"  # none of these between ``user:password`` and "@/"

_NAME_SENSITIVE = re.compile(
    r"(?:^|[._\-])(?:password|passwd|secret|token|private_key|api_key|apikey|access_key|"
    r"secret_key|client_secret|credentials?|authorization|connection_string|"
    r"secret_string|secret_binary|bcrypt_hash)(?:$|[._\-])",
    re.IGNORECASE,
)
_NAME_SAFE_SUFFIX = ("_arn", "_id", "_name", "_url", "_uri", "_endpoint", "_policy", "_length")
_NAME_SENSITIVE_EXACT = frozenset({"client_key", "key_string"})  # cluster client key, API key string

_MIN_ENCODED_KEY = 100  # shorter than any encoded private key


def _base64_of(marker: bytes) -> list[str]:
    """The base64 characters that ``marker`` always produces, one text per position within a group."""
    return [
        base64.b64encode(bytes(shift) + marker).decode()[
            (shift * 8 + 5) // 6 : (shift + len(marker)) * 8 // 6
        ]
        for shift in range(3)
    ]


# A private key or a service account key file, encoded: found at any position, without decoding.
_ENCODED_KEY = _base64_of(b"PRIVATE KEY-----") + _base64_of(b'"private_key"')
# What may split an encoded text: escaped line breaks first, then anything outside either alphabet.
_ESCAPED_BREAK = re.compile(r"(?<!\\)\\+[rnt]")  # from the start of a run only: linear
_NOT_BASE64 = re.compile(r"[^A-Za-z0-9+/]+")
_NOT_URL_SAFE_BASE64 = re.compile(r"[^A-Za-z0-9_-]+")
_URL_SAFE_BASE64 = str.maketrans("-_", "+/")

_SECRET_RESOURCE_TYPES = frozenset({"kubernetes_secret", "kubernetes_secret_v1", "kubernetes_secret_v1_data"})
# Types whose free-form attributes may hold an object of kind ``Secret``.
_MANIFEST_TYPES = frozenset(
    {"kubernetes_manifest", "kubernetes_resource", "kubernetes_resources", "kubectl_manifest"}
)
# A manifest written as text (JSON or YAML, escaped or not).
_SECRET_TEXT = re.compile(r"""kind\\*["']?\s*:\s*\\*["']?Secret(?:List)?(?![A-Za-z])""")
_SECRET_FIELDS = ("data", "binary_data", "binaryData", "stringData")
_LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"  # copy of the whole object


def _holds_encoded_key(value: str) -> bool:
    if len(value) < _MIN_ENCODED_KEY:
        return False
    value = _ESCAPED_BREAK.sub("", value)
    joined = _NOT_BASE64.sub("", value)
    if any(mark in joined for mark in _ENCODED_KEY):
        return True
    joined = _NOT_URL_SAFE_BASE64.sub("", value).translate(_URL_SAFE_BASE64)
    return any(mark in joined for mark in _ENCODED_KEY)


def _holds_jwt(value: str) -> bool:
    """``eyJ<8+>.<8+>.`` in linear time."""
    if "eyJ" not in value:
        return False
    for run in _DOTTED_RUN.findall(value):
        parts = run.split(".")
        for head, body, _ in zip(parts, parts[1:], parts[2:], strict=False):
            start = _JWT_HEAD.search(head)
            if start and len(head) - start.end() >= 8 and len(body) >= 8:
                return True
    return False


def _ends_in_credentials(text: str) -> bool:
    """``text`` ends in ``user:password``; linear, unlike the equivalent expression."""
    tail = text[max(text.rfind(char) for char in _GO_LOCAL_BREAK) + 1 :]
    return tail.find(":", 1, len(tail) - 1) >= 0


def _holds_address_password(value: str) -> bool:
    """Linear: each word is read once, never rescanned from every scheme in it."""
    if "@" not in value:
        return False
    for word in value.split():
        network = max((m.start() for m in _GO_NETWORK.finditer(word)), default=0)  # the last one
        if ":" in word[: max(network - 1, 0)]:
            return True
        parts = word.split("@")
        for before, after in pairwise(parts):
            if _ANY_ADDRESS.search(before) or (after.startswith("/") and _ends_in_credentials(before)):
                return True
            for address in _DATABASE_ADDRESS:
                found = address.search(before)
                if found and found.end() < len(before):
                    return True
    return False


def value_looks_secret(value: str) -> bool:
    lowered = value.lower()
    return (
        any(p.search(value) for p in _VALUE_PATTERNS)
        or any(needle in lowered and p.search(value) for needle, p in _GATED_PATTERNS)
        or _holds_jwt(value)
        or _holds_address_password(value)
        or _holds_encoded_key(value)
    )


def name_looks_secret(key: str) -> bool:
    last = key.rsplit(".", 1)[-1].lower()
    if last.endswith(_NAME_SAFE_SUFFIX):
        return False
    return last in _NAME_SENSITIVE_EXACT or bool(_NAME_SENSITIVE.search(last))


def mask_leaf(key: str, value: str) -> str:
    """Masks a scalar value already converted to text."""
    if value == "" or value == MASK:
        return value
    if value_looks_secret(value) or name_looks_secret(key):
        return MASK
    return value


def _mask_all(value: Any) -> Any:
    """Masks every scalar of a subtree, keeping its keys."""
    if isinstance(value, dict):
        return {k: _mask_all(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_all(v) for v in value]
    return value if value is None or value == "" else MASK


def _mask_secret_object(obj: dict[str, Any]) -> None:
    for name in _SECRET_FIELDS:
        if name in obj:
            obj[name] = _mask_all(obj[name])
    metadata = obj.get("metadata")
    for meta in metadata if isinstance(metadata, list) else [metadata]:
        notes = meta.get("annotations") if isinstance(meta, dict) else None
        if isinstance(notes, dict) and _LAST_APPLIED in notes:
            notes[_LAST_APPLIED] = _mask_all(notes[_LAST_APPLIED])


def _mask_secret_manifests(node: Any) -> Any:
    """Masks the objects of kind ``Secret`` found in ``node``, also when written as text."""
    if isinstance(node, str):
        return MASK if _SECRET_TEXT.search(node) else node
    if isinstance(node, list):
        return [_mask_secret_manifests(child) for child in node]
    if not isinstance(node, dict):
        return node
    if node.get("kind") == "Secret":
        _mask_secret_object(node)
    elif node.get("kind") == "SecretList":
        for item in node.get("items") or []:
            if isinstance(item, dict):
                _mask_secret_object(item)
    return {k: _mask_secret_manifests(v) for k, v in node.items()}


def mask_resource(rtype: str, attrs: Any) -> None:
    """Masks in place what is secret because of the resource type, marked as sensitive or not."""
    if rtype in _MANIFEST_TYPES:
        if isinstance(attrs, dict):
            attrs.update(_mask_secret_manifests(attrs))
    elif rtype in _SECRET_RESOURCE_TYPES and isinstance(attrs, dict):
        _mask_secret_object(attrs)
        for key in attrs:  # flat attributes of states written by Terraform 0.11
            field, _, rest = key.partition(".")
            if (field in _SECRET_FIELDS and rest not in ("", "%")) or key.endswith(_LAST_APPLIED):
                attrs[key] = _mask_all(attrs[key])


def normalize_path(path: list[dict[str, Any]]) -> tuple[str | int, ...]:
    """Converts a ``sensitive_attributes`` path into a tuple of steps."""
    steps: list[str | int] = []
    for step in path:
        value = step.get("value")
        if step.get("type") == "index" and isinstance(value, dict):
            value = value.get("value")
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            continue
        if isinstance(value, float):
            value = int(value) if value.is_integer() else str(value)
        steps.append(value)
    return tuple(steps)


def apply_sensitive_paths(attrs: Any, paths: list[list[dict[str, Any]]]) -> Any:
    """Copies ``attrs`` replacing values at sensitive paths with ``MASK``."""
    import copy

    out = copy.deepcopy(attrs)
    for raw in paths:
        steps = normalize_path(raw)
        if not steps:
            continue
        node: Any = out
        for step in steps[:-1]:
            node = _child(node, step)
            if node is None:
                break
        else:
            _set(node, steps[-1])
    return out


def _child(node: Any, step: str | int) -> Any:
    if isinstance(node, dict):
        return node.get(str(step))
    if isinstance(node, list) and isinstance(step, int) and 0 <= step < len(node):
        return node[step]
    return None


def _set(node: Any, step: str | int) -> None:
    if isinstance(node, dict) and str(step) in node and node[str(step)] is not None:
        node[str(step)] = MASK
    elif isinstance(node, list) and isinstance(step, int) and 0 <= step < len(node):
        node[step] = MASK
