"""GIT-BROKER-PUSH-POLICY-1128 — pkt-line parser for git-receive-pack (pure).

The command-section half of the push gate (option B2, owner Tim 11-28): the
API is a git smart-HTTP proxy, and BEFORE forwarding a receive-pack body it
must see the command list ``<old-oid> <new-oid> <refname>`` (first command
carries ``\\0<capabilities>``) so it can enforce refname policy, no-delete,
no-tags and the size cap. This module is PURE: no I/O, no DB, no logging of
bodies, no dependency on the broker or the routers. The parent brief (item 2
onward) wires it into services/stack_git_broker.py and routers/stack_git.py.

Git protocol facts (git protocol v1/v2 receive-pack request body; UNVERIFIED
against a live git — brief 6 proves it): the body is pkt-lines — optional
``shallow <oid>`` lines, then the commands, each line prefixed by 4 hex
digits = total length INCLUDING those 4 bytes, ending with the flush packet
``0000``; with the push-options capability a SECOND pkt section (option
lines, flush) follows the first flush, then the raw PACK data (binary, may
be huge, may arrive chunked). Command lines may or may not end with LF:
accept both. oids are 40 hex (sha1) or 64 hex (sha256); the zero oid is all
"0". A push certificate starts with ``push-cert\\0...`` — refused.

Contract (binding): ParseError; ZERO_OIDS;
parse_receive_pack_commands(prefix: bytes) -> ParsedPush(commands=[Cmd(old,
new, ref)], caps=set[str], complete=bool, consumed=int), tolerant of a
partial buffer (complete=False until the flush packet is seen);
build_report_status(denied, caps) -> bytes; short_oid(oid) = first 8 chars.

Truncation vs corruption: a declared length that runs past the end of the
buffer is a TRUNCATED read (complete=False, consumed = start of that line)
as long as the length itself is <= GIT_MAX_COMMAND_SECTION_BYTES — a
length above the section cap can never be a valid line inside a legal
command section, so it is corruption (ParseError) even on a partial
buffer. The caller reads at most GIT_MAX_COMMAND_SECTION_BYTES before the
flush, so a legal line is always within the cap.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

GIT_MAX_COMMAND_SECTION_BYTES = 64 * 1024  # CONTRACT constant
GIT_MAX_COMMANDS = 1024
ZERO_OIDS = ("0" * 40, "0" * 64)
_HEX = set(b"0123456789abcdefABCDEF")


class ParseError(Exception):
    """The command section is corrupt (never anything else from this module)."""


@dataclass(frozen=True)
class Cmd:
    old: str
    new: str
    ref: str


@dataclass(frozen=True)
class ParsedPush:
    commands: list[Cmd]
    caps: set[str]
    complete: bool
    consumed: int


def _pkt(payload: bytes) -> bytes:
    n = len(payload) + 4
    return f"{n:04x}".encode("ascii") + payload


def short_oid(oid: str) -> str:
    return oid[:8]


def _is_zero_oid(oid: str) -> bool:
    return oid in ZERO_OIDS


def _check_refname(ref: str) -> None:
    """Refname rules from C7/FACTS: control char, space, '..', '@{',
    trailing '/', '.lock', backslash, or an embedded NUL are refused."""
    if not ref:
        raise ParseError("empty refname")
    if any((ord(c) < 32 or ord(c) == 127 or c == " ") for c in ref):
        raise ParseError("refname has a control char or space")
    if "\\" in ref:
        raise ParseError("refname has a backslash")
    if "\x00" in ref:
        raise ParseError("refname has a NUL")
    if ".." in ref:
        raise ParseError("refname has '..'")
    if "@{" in ref:
        raise ParseError("refname has '@{'")
    if ref.endswith("/"):
        raise ParseError("refname has a trailing '/'")
    if ref.endswith(".lock"):
        raise ParseError("refname has a '.lock' suffix")
    if "/" not in ref or ref.startswith("/") or "//" in ref:
        raise ParseError("refname is not a fully-qualified ref")


def _check_oid(oid: bytes, label: str) -> str:
    s = oid.decode("ascii", "replace")
    if len(s) not in (40, 64):
        raise ParseError(f"{label} oid has wrong length")
    if any(b not in _HEX for b in oid):
        raise ParseError(f"{label} oid is not hex")
    return s


def parse_receive_pack_commands(prefix: bytes) -> ParsedPush:
    """Parse the receive-pack command section out of a (possibly partial)
    request-body prefix. Returns complete=False with consumed = byte offset
    of the first byte that is not yet provably present, so the caller can
    read more and call again on the longer buffer. Raises ParseError ONLY
    on corruption (see the module docstring for the truncation rule)."""
    commands: list[Cmd] = []
    caps: set[str] = set()
    offset = 0
    total = len(prefix)
    while True:
        if offset + 4 > total:
            return ParsedPush(commands=commands, caps=caps, complete=False,
                              consumed=offset)
        len_field = prefix[offset:offset + 4]
        if len_field == b"0000":  # flush packet: the command section is done
            return ParsedPush(commands=commands, caps=caps, complete=True,
                              consumed=offset + 4)
        if len_field in (b"0001", b"0002"):
            raise ParseError("delim or response-end packet in command section")
        try:
            length = int(len_field, 16)
        except ValueError:
            raise ParseError("non-hex length field")
        if length < 4:
            raise ParseError("length field below 4")
        if length > GIT_MAX_COMMAND_SECTION_BYTES:
            raise ParseError("length field above the command-section cap")
        if offset >= GIT_MAX_COMMAND_SECTION_BYTES:
            raise ParseError("command section above the cap (no flush in cap)")
        if offset + length > GIT_MAX_COMMAND_SECTION_BYTES:
            raise ParseError("packet would end past the command-section cap")
        if offset + length > total:
            # truncated read: the rest of this packet may still be coming
            return ParsedPush(commands=commands, caps=caps, complete=False,
                              consumed=offset)
        content = prefix[offset + 4:offset + length]
        offset += length
        if offset > GIT_MAX_COMMAND_SECTION_BYTES:
            raise ParseError("command section above cap")
        if content.strip(b"\n") == b"":  # keep-alive packet (all LFs)
            continue
        if content.startswith(b"shallow "):
            oid = content[8:].rstrip(b"\n")
            _check_oid(oid, "shallow")
            continue
        if content.startswith(b"push-cert"):
            raise ParseError("push-cert refused")
        # a command line: "<old> <new> <ref>[\0caps][\n]"
        body = content[:-1] if content.endswith(b"\n") else content
        caps_part: Optional[bytes] = None
        if b"\x00" in body:
            if commands:
                # the capability separator is legal ONLY on the first command
                raise ParseError("NUL outside the first-line separator")
            body, _, caps_part = body.partition(b"\x00")
            if b"\x00" in caps_part:
                raise ParseError("second NUL on the first command line")
        parts = body.split(b" ", 2)
        if len(parts) != 3:
            raise ParseError("command line has wrong field count")
        old_b, new_b, ref_b = parts
        old = _check_oid(old_b, "old")
        new = _check_oid(new_b, "new")
        if len(old) != len(new):
            raise ParseError("oid formats mixed in one command")
        ref = ref_b.decode("ascii", "replace")
        _check_refname(ref)
        if caps_part is not None:
            # git separates the capability list with SP after the NUL
            for tok in caps_part.split():
                if tok:
                    caps.add(tok.decode("ascii", "replace"))
        commands.append(Cmd(old=old, new=new, ref=ref))
        if len(commands) > GIT_MAX_COMMANDS:
            raise ParseError("more than GIT_MAX_COMMANDS commands")


def build_report_status(denied: list[tuple[str, str]],
                        caps: set[str]) -> bytes:
    """report-status body for a denied push: ``unpack ok\\n`` then one
    ``ng <ref> <reason>\\n`` per denied command, then flush — wrapped in
    side-band-64k band-1 packets when the client asked for side-band-64k."""
    # F-8 (FIX-BROKER-SMALL-1130). ROOT CAUSE, measured against REAL git 2.43.0
    # (`git http-backend` + a real `git push`): the report-status body is a
    # PKT-LINE SECTION — every line (``unpack ok``, each ``ng ...``) is its OWN
    # packet and the section ends with a ``0000`` flush. The old builder emitted
    # the lines as ONE RAW TEXT BLOB with a literal ``0000`` inside it, so the
    # client's report parser read the ASCII ``unpa`` as a length field and git
    # printed ``fatal: protocol error: bad line length character: unpa`` +
    # ``the remote end hung up unexpectedly`` instead of ``[remote rejected]``.
    # When the client negotiated side-band (EITHER ``side-band-64k`` OR the
    # legacy ``side-band``) that whole section goes inside ONE band-1 packet
    # followed by an OUTER flush — which is byte-for-byte the shape REAL git
    # receive-pack itself sends (captured: ``0048\\x01 000e unpack ok\\n 0031
    # ng ... \\n 0000`` + ``0000``). UNWRAPPED (no side-band negotiated) the
    # section is sent framed, NOT as raw text.
    framed = b"".join(_pkt(line + b"\n")
                      for line in [b"unpack ok"] +
                      [f"ng {ref} {reason}".encode("ascii", "replace")
                       for ref, reason in denied]) + b"0000"
    if "side-band-64k" in caps or "side-band" in caps:
        return _pkt(b"\x01" + framed) + b"0000"
    return framed
