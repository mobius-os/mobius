"""File names that conventionally hold credentials.

One rule for the paths that send workspace files to another person (Store
publication, project copies), so those two guards cannot drift apart. Local
file-access guards (routes/fs.py, contribution review repairs) keep their own
lists of platform-private names. It judges a
single file name; callers decide which path segments to apply it to and
whether to refuse or skip. Content that the name does not reveal is the
caller's content scan's job, and no name rule catches every secret.
"""
from __future__ import annotations

# Bare "credentials" and "secrets" are file names here (for example
# ~/.aws/credentials); folders with those names are judged by their files.
_NAMES = frozenset({
  "credentials", "secrets", ".git-credentials", ".credentials.json",
  ".netrc", ".npmrc", ".pypirc", ".secret-key",
  "id_dsa", "id_ecdsa", "id_ed25519", "id_rsa",
  "credentials.json", "secrets.json", "service-account.json",
  "service-token.txt",
})
# Environment files under any name, private keys (.key may be binary DER),
# and key stores and password databases a text scan cannot read (.jks,
# .keystore, .bks, .jceks, .p12, .pfx, .kdbx) or that have no PEM header
# (.ppk). .pem is text: the content scan finds a private key inside it, and a
# public certificate or CA bundle is ordinary app source.
_SUFFIXES = (
  ".env", ".key", ".ppk",
  ".jks", ".keystore", ".bks", ".jceks", ".p12", ".pfx", ".kdbx",
)


def is_credential_file(name: str) -> bool:
  """Whether one path segment is a conventional credential file name."""
  name = name.casefold()
  return name in _NAMES or name.startswith(".env.") or name.endswith(_SUFFIXES)


def ignore_patterns() -> list[str]:
  """The same rule as Git ignore patterns."""
  return [in_any_case(name) for name in (*sorted(_NAMES), ".env.*", *(f"*{suffix}" for suffix in _SUFFIXES))]


def in_any_case(pattern: str) -> str:
  """A Git ignore pattern that matches its letters in either case, as the
  name rules do; Git itself tells them apart."""
  return "".join(f"[{char.lower()}{char.upper()}]" if char.isalpha() else char for char in pattern)
