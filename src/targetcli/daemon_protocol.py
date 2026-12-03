'''
Request and reply framing shared by targetclid and the targetcli client.

This file is part of targetcli.
Copyright (c) 2026 by Red Hat, Inc.

Licensed under the Apache License, Version 2.0 (the "License"); you may
not use this file except in compliance with the License. You may obtain
a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
License for the specific language governing permissions and limitations
under the License.

Requests and replies are framed the same way: MAGIC, any number of
records and a single END tag. Each record is a one-byte tag, a 4-byte
big-endian payload length in bytes, and the UTF-8 encoded payload. Text
that cannot be encoded, such as a lone surrogate from a file name decoded
with surrogateescape, is sent backslash-escaped.

A request carries one COMMAND record per command line, run in order, so
command lines can contain any character. A reply carries the output as
STDOUT and STDERR records in the order it was produced, so the client can
replay stdout and stderr interleaved exactly as the commands wrote them,
followed by one PATH record with the daemon's current path for the
interactive prompt.
Each connection carries one request and its reply.

Clients from before this framing send the bare command line. The daemon
detects them from the first bytes and answers in their format, with a
message asking to update targetcli, instead of waiting for a request
that never comes.
'''

import io
import struct
from itertools import groupby

MAGIC = b'TCD\x02'
COMMAND = b'C'
STDOUT = b'O'
STDERR = b'E'
PATH = b'P'
END = b'.'

_LENGTH = struct.Struct('!I')


class ProtocolError(Exception):
    '''The peer sent something that is not a valid message.'''


class OldClientError(ProtocolError):
    '''The peer is a targetcli client from before this framing.'''


class StreamRecorder(io.TextIOBase):
    '''
    Write-only text stream that appends each write to a shared list as a
    (tag, text) record. encode_reply() merges consecutive records of the
    same stream, so writes here stay cheap however much output there is.
    '''

    def __init__(self, tag, records):
        super().__init__()
        self._tag = tag
        self._records = records

    def writable(self):
        return True

    def write(self, text):
        # Reject what encode_reply() could not join before recording it
        if not isinstance(text, str):
            raise TypeError(f"write() argument must be str, not {type(text).__name__}")
        if text:
            self._records.append((self._tag, text))
        return len(text)


def _encode(records):
    parts = [MAGIC]
    for tag, text in records:
        payload = text.encode(errors='backslashreplace')
        parts += [tag, _LENGTH.pack(len(payload)), payload]
    parts.append(END)
    return b''.join(parts)


def encode_request(commands):
    '''Serialize a list of command lines into a request.'''
    return _encode((COMMAND, command) for command in commands)


def encode_reply(records):
    '''Serialize a list of (tag, text) records into a reply.'''
    return _encode((tag, "".join(text for _, text in group))
                   for tag, group in groupby(records, key=lambda record: record[0]))


def _recv_exact(sock, size, peer):
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise ProtocolError(f"connection closed by {peer}")
        buf += chunk
    return bytes(buf)


def _read_records(sock, tags, peer):
    records = []
    while True:
        tag = _recv_exact(sock, 1, peer)
        if tag == END:
            return records
        if tag not in tags:
            raise ProtocolError(f"unknown record tag {tag!r} from {peer}")
        (length,) = _LENGTH.unpack(_recv_exact(sock, _LENGTH.size, peer))
        try:
            text = _recv_exact(sock, length, peer).decode()
        except UnicodeDecodeError as e:
            raise ProtocolError(f"invalid UTF-8 from {peer}: {e}") from e
        records.append((tag, text))


def encode_old_reply(text):
    '''Serialize text into a reply that clients from before framing show.'''
    payload = text.encode()
    # They read the length as a native int and count characters against
    # it, so keep text ASCII
    return struct.pack('i', len(payload)) + payload


def read_request(sock):
    '''
    Read one request from sock and return its command lines. Raise OldClientError
    as soon as the first bytes show a client from before this framing: it
    sent its whole request and waits for a reply.
    '''
    head = b''
    while len(head) < len(MAGIC):
        head += _recv_exact(sock, 1, "targetcli")
        if not MAGIC.startswith(head):
            raise OldClientError("request from a targetcli older than targetclid")
    return [command for _, command in _read_records(sock, (COMMAND,), "targetcli")]


def read_reply(sock):
    '''Read one reply from sock and return it as a list of (tag, text).'''
    if _recv_exact(sock, len(MAGIC), "targetclid") != MAGIC:
        raise ProtocolError("unexpected reply from targetclid; "
                            "it may be from a different targetcli version, "
                            "please restart targetclid")
    return _read_records(sock, (STDOUT, STDERR, PATH), "targetclid")
