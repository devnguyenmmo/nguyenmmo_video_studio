#!/usr/bin/env python3
"""
Muse.ai (Meta AI VM / Hatch) Full Python Client
Reconstructed from HTTPToolkit_2026-10-22_08-22.har

Implements:
1. Temporary email & OTP retrieval via generator.email
2. Muse.ai AYMH redirect cycle & Native Email OTP Authentication
3. Meta OIDC session bootstrap (auth.meta.com/hatch/session/bootstrap/)
4. Hatch VM lifecycle (vm/wake, api/session, api/auth/check, api/hatch/token)
5. WebSocket client for wss://hatch.metaaivm.com/v1/noise using:
   - Noise_XX_25519_AESGCM_SHA256 handshake
   - Protobuf framing (NoiseTransportFrame, ServiceRequest/Response, ServiceFrame)
   - HTTP-over-Noise RPC & NDJSON streaming (chat.subscribe, chat.stream, chat.history, etc.)
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html as html_lib
import json
import os
import re
import secrets
import struct
import tempfile
import shutil
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

try:
    import zstandard as zstd
except ImportError:
    zstd = None

try:
    import websockets
except ImportError:
    websockets = None

try:
    from curl_cffi import requests as curl_requests
except ImportError:
    curl_requests = None


def create_http_session() -> Any:
    """Create a Chrome-impersonating HTTP session (via curl_cffi) to pass Meta/AYMH TLS checks."""
    if curl_requests is not None:
        return curl_requests.Session(impersonate="chrome")
    return requests.Session()


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/155.0.0.0 Safari/537.36"
)

HATCH_SHARED_LB_HOST = "hatch.metaaivm.com"
NOISE_WS_PATH = "/v1/noise"
HATCH_APP_ID = "hatch-web"
NOISE_PROTOCOL_NAME = b"Noise_XX_25519_AESGCM_SHA256"
MAX_NOISE_CHUNK_PAYLOAD = 65489


# ============================================================================
# 1. Minimal Protobuf Wire Format Helpers (No compiled _pb2 dependencies)
# ============================================================================

def _encode_varint(value: int) -> bytes:
    """Encode an int64/uint64 as a protobuf base-128 varint."""
    if value < 0:
        value += 1 << 64
    out = bytearray()
    while value > 0x7F:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value & 0x7F)
    return bytes(out)


def _decode_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    """Decode a varint from buf at pos, returning (unsigned_value, new_pos)."""
    result = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise ValueError("Truncated protobuf varint")
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift >= 64:
            raise ValueError("Protobuf varint overflow")


def _to_signed_int64(val: int) -> int:
    return val - (1 << 64) if val >= (1 << 63) else val


def pb_field_varint(field_num: int, val: int) -> bytes:
    if val == 0:
        return b""
    return _encode_varint((field_num << 3) | 0) + _encode_varint(val)


def pb_field_bytes(field_num: int, data: bytes) -> bytes:
    if not data:
        return b""
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(data)) + data


def pb_field_str(field_num: int, text: str) -> bytes:
    if not text:
        return b""
    raw = text.encode("utf-8")
    return pb_field_bytes(field_num, raw)


def pb_parse_fields(buf: bytes) -> Dict[int, List[Tuple[int, Any]]]:
    """Parse a protobuf message into {field_number: [(wire_type, value), ...]}."""
    fields: Dict[int, List[Tuple[int, Any]]] = {}
    pos = 0
    n = len(buf)
    while pos < n:
        tag, pos = _decode_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            val, pos = _decode_varint(buf, pos)
        elif wire_type == 1:
            val = buf[pos : pos + 8]
            pos += 8
        elif wire_type == 2:
            length, pos = _decode_varint(buf, pos)
            val = buf[pos : pos + length]
            pos += length
        elif wire_type == 5:
            val = buf[pos : pos + 4]
            pos += 4
        else:
            raise ValueError(f"Unsupported protobuf wire type {wire_type}")
        fields.setdefault(field_num, []).append((wire_type, val))
    return fields


# ============================================================================
# 2. Protobuf Schemas for Muse / Hatch Noise Transport
# ============================================================================
# From js421.js:
# - ingress_rev_proxy.NoiseTransportFrame:
#     optional int64 chunk_id = 1;
#     optional uint32 chunk_index = 2;
#     optional uint32 total_chunks = 3;
#     optional bytes payload = 4;
# - hatch.noise.ServiceRequest:
#     ServiceType service = 1; (0=DAEMON, 1=SENTINEL, 2=VAULT, 3=AUTHD, 4=SSH_ACCESS)
#     bytes payload = 2;
# - hatch.noise.ServiceResponse:
#     bytes payload = 1;
# - hatch.noise.ServiceFrame:
#     int64 stream_id = 1;
#     oneof kind {
#       ApplicationRequest request = 2;
#       ApplicationResponse response = 3;
#       BodyChunk body_chunk = 4;
#       Reset reset = 5;
#     }

SERVICE_TYPE_MAP = {
    "daemon": 0,
    "sentinel": 1,
    "vault": 2,
    "authd": 3,
    "ssh_access": 4,
}


def encode_noise_client_nonce_msg1(client_nonce_32: bytes) -> bytes:
    """Encode Message 1 payload: protobuf field 1 (bytes) containing 32-byte nonce."""
    if len(client_nonce_32) != 32:
        raise ValueError("Noise client nonce must be exactly 32 bytes")
    return pb_field_bytes(1, client_nonce_32)


def encode_noise_transport_frame(
    chunk_id: int, chunk_index: int, total_chunks: int, payload: bytes
) -> bytes:
    """
    Encode ingress_rev_proxy.NoiseTransportFrame.
    Note: fields in NoiseTransportFrame are proto3 `optional`, so explicit presence
    allows encoding even 0 values, though pb_field_varint omits 0 which proto3
    decodes as 0 anyway (as seen in js421.js line 101: `t.chunkIndex ?? 0`).
    """
    return (
        pb_field_varint(1, chunk_id)
        + pb_field_varint(2, chunk_index)
        + pb_field_varint(3, total_chunks)
        + pb_field_bytes(4, payload)
    )


def decode_noise_transport_frame(data: bytes) -> Tuple[int, int, int, bytes]:
    fields = pb_parse_fields(data)
    chunk_id = _to_signed_int64(fields[1][0][1]) if 1 in fields else 0
    chunk_index = fields[2][0][1] if 2 in fields else 0
    total_chunks = fields[3][0][1] if 3 in fields else 1
    payload = fields[4][0][1] if 4 in fields else b""
    return chunk_id, chunk_index, total_chunks, payload


def encode_header(key: str, value: str) -> bytes:
    return pb_field_str(1, key) + pb_field_str(2, value)


def encode_application_request(
    verb: str,
    path: str,
    headers: List[Tuple[str, str]],
    body: bytes,
    end_body: bool = True,
) -> bytes:
    out = bytearray()
    out += pb_field_str(1, verb)
    out += pb_field_str(2, path)
    for k, v in headers:
        out += pb_field_bytes(3, encode_header(k, v))
    out += pb_field_bytes(4, body)
    if end_body:
        out += pb_field_varint(5, 1)
    return bytes(out)


def encode_service_frame_request(stream_id: int, app_req_bytes: bytes) -> bytes:
    return pb_field_varint(1, stream_id) + pb_field_bytes(2, app_req_bytes)


def encode_service_request(service: int, service_frame_bytes: bytes) -> bytes:
    return pb_field_varint(1, service) + pb_field_bytes(2, service_frame_bytes)


@dataclass
class DecodedServiceFrame:
    stream_id: int
    kind: str  # "response", "bodyChunk", "reset"
    status: int = 0
    headers: List[Tuple[str, str]] = field(default_factory=list)
    body: bytes = b""
    end_body: bool = False
    reset_code: int = 0
    reset_reason: str = ""


def decode_service_response(raw_service_response: bytes) -> DecodedServiceFrame:
    resp_fields = pb_parse_fields(raw_service_response)
    payload = resp_fields.get(1, [(2, b"")])[0][1]
    if not payload:
        raise ValueError("Empty ServiceResponse payload")
    sf_fields = pb_parse_fields(payload)
    stream_id = _to_signed_int64(sf_fields[1][0][1]) if 1 in sf_fields else 0

    if 3 in sf_fields:  # ApplicationResponse
        ar_fields = pb_parse_fields(sf_fields[3][0][1])
        status = ar_fields[1][0][1] if 1 in ar_fields else 0
        headers: List[Tuple[str, str]] = []
        for _, h_bytes in ar_fields.get(2, []):
            hf = pb_parse_fields(h_bytes)
            hk = hf[1][0][1].decode("utf-8", "replace") if 1 in hf else ""
            hv = hf[2][0][1].decode("utf-8", "replace") if 2 in hf else ""
            headers.append((hk, hv))
        body = ar_fields[3][0][1] if 3 in ar_fields else b""
        end_body = bool(ar_fields[4][0][1]) if 4 in ar_fields else False
        return DecodedServiceFrame(
            stream_id=stream_id,
            kind="response",
            status=status,
            headers=headers,
            body=body,
            end_body=end_body,
        )
    elif 4 in sf_fields:  # BodyChunk
        bc_fields = pb_parse_fields(sf_fields[4][0][1])
        data = bc_fields[1][0][1] if 1 in bc_fields else b""
        end_body = bool(bc_fields[2][0][1]) if 2 in bc_fields else False
        return DecodedServiceFrame(
            stream_id=stream_id,
            kind="bodyChunk",
            body=data,
            end_body=end_body,
        )
    elif 5 in sf_fields:  # Reset
        rs_fields = pb_parse_fields(sf_fields[5][0][1])
        code = rs_fields[1][0][1] if 1 in rs_fields else 0
        reason = rs_fields[2][0][1].decode("utf-8", "replace") if 2 in rs_fields else ""
        return DecodedServiceFrame(
            stream_id=stream_id,
            kind="reset",
            reset_code=code,
            reset_reason=reason,
        )
    else:
        raise ValueError(f"Unknown ServiceFrame kind in fields: {list(sf_fields.keys())}")


# ============================================================================
# 3. Noise_XX_25519_AESGCM_SHA256 Implementation (Matches js421.js)
# ============================================================================

def _hmac_sha256(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.sha256).digest()


def _hkdf2(chaining_key: bytes, input_key_material: bytes) -> Tuple[bytes, bytes]:
    temp_key = _hmac_sha256(chaining_key, input_key_material)
    out1 = _hmac_sha256(temp_key, b"\x01")
    out2 = _hmac_sha256(temp_key, out1 + b"\x02")
    return out1, out2


def _noise_nonce(n: int) -> bytes:
    """12-byte AES-GCM IV: 4 zero bytes + 8-byte big-endian counter (js421.js `E(e)`)."""
    return b"\x00\x00\x00\x00" + struct.pack(">Q", n)


class CipherState:
    def __init__(self, key: Optional[bytes] = None) -> None:
        self._aesgcm: Optional[AESGCM] = AESGCM(key) if key is not None else None
        self._nonce: int = 0

    def initialize_key(self, key: bytes) -> None:
        self._aesgcm = AESGCM(key)
        self._nonce = 0

    def has_key(self) -> bool:
        return self._aesgcm is not None

    def encrypt_with_ad(self, ad: bytes, plaintext: bytes) -> bytes:
        if self._aesgcm is None:
            return plaintext
        iv = _noise_nonce(self._nonce)
        self._nonce += 1
        return self._aesgcm.encrypt(iv, plaintext, ad)

    def decrypt_with_ad(self, ad: bytes, ciphertext: bytes) -> bytes:
        if self._aesgcm is None:
            return ciphertext
        iv = _noise_nonce(self._nonce)
        self._nonce += 1
        return self._aesgcm.decrypt(iv, ciphertext, ad)


class SymmetricState:
    def __init__(self) -> None:
        init_bytes = NOISE_PROTOCOL_NAME.ljust(32, b"\x00")
        self.h: bytes = init_bytes
        self.ck: bytes = init_bytes
        self.cipher = CipherState()
        # Empty prologue mixHash(new Uint8Array(0))
        self.mix_hash(b"")

    def mix_hash(self, data: bytes) -> None:
        self.h = hashlib.sha256(self.h + data).digest()

    def mix_key(self, ikm: bytes) -> None:
        self.ck, k = _hkdf2(self.ck, ikm)
        self.cipher.initialize_key(k)

    def encrypt_and_hash(self, plaintext: bytes) -> bytes:
        ciphertext = self.cipher.encrypt_with_ad(self.h, plaintext)
        self.mix_hash(ciphertext)
        return ciphertext

    def decrypt_and_hash(self, ciphertext: bytes) -> bytes:
        plaintext = self.cipher.decrypt_with_ad(self.h, ciphertext)
        self.mix_hash(ciphertext)
        return plaintext

    def split(self) -> Tuple[CipherState, CipherState]:
        k1, k2 = _hkdf2(self.ck, b"")
        return CipherState(k1), CipherState(k2)


class NoiseXXInitiator:
    """Initiator for Noise_XX_25519_AESGCM_SHA256."""

    def __init__(self) -> None:
        self.sym = SymmetricState()
        self.e_priv: Optional[X25519PrivateKey] = None
        self.e_pub: Optional[bytes] = None
        self.s_priv: Optional[X25519PrivateKey] = None
        self.s_pub: Optional[bytes] = None
        self.re_pub: Optional[bytes] = None
        self.rs_pub: Optional[bytes] = None

    def write_message_1(self, payload: bytes = b"") -> bytes:
        self.e_priv = X25519PrivateKey.generate()
        self.e_pub = self.e_priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        self.sym.mix_hash(self.e_pub)
        enc_payload = self.sym.encrypt_and_hash(payload)
        return self.e_pub + enc_payload

    def read_message_2(self, msg2: bytes) -> bytes:
        if len(msg2) < 96:
            raise ValueError(f"NoiseXX: message 2 too short ({len(msg2)} < 96)")
        assert self.e_priv is not None
        self.re_pub = msg2[:32]
        self.sym.mix_hash(self.re_pub)

        dh_ee = self.e_priv.exchange(X25519PublicKey.from_public_bytes(self.re_pub))
        self.sym.mix_key(dh_ee)

        self.rs_pub = self.sym.decrypt_and_hash(msg2[32:80])
        dh_es = self.e_priv.exchange(X25519PublicKey.from_public_bytes(self.rs_pub))
        self.sym.mix_key(dh_es)

        payload2 = self.sym.decrypt_and_hash(msg2[80:])
        return payload2

    def write_message_3(self, payload: bytes = b"") -> bytes:
        assert self.re_pub is not None
        self.s_priv = X25519PrivateKey.generate()
        self.s_pub = self.s_priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        enc_s = self.sym.encrypt_and_hash(self.s_pub)

        dh_se = self.s_priv.exchange(X25519PublicKey.from_public_bytes(self.re_pub))
        self.sym.mix_key(dh_se)

        enc_payload = self.sym.encrypt_and_hash(payload)
        return enc_s + enc_payload

    def split(self) -> Tuple[CipherState, CipherState]:
        return self.sym.split()


class NoiseTransport:
    """Framing & encryption layer over split Noise CipherStates."""

    def __init__(self, send_cipher: CipherState, recv_cipher: CipherState) -> None:
        self.send_cipher = send_cipher
        self.recv_cipher = recv_cipher
        self._next_stream_id = 1
        self._assemblies: Dict[int, Dict[int, bytes]] = {}
        self._assembly_totals: Dict[int, int] = {}

    def encrypt_http_request(
        self,
        http_method: str,
        path: str,
        body: bytes = b"",
        service: str = "daemon",
        extra_headers: Optional[List[Tuple[str, str]]] = None,
    ) -> Tuple[int, List[bytes]]:
        stream_id = self._next_stream_id
        self._next_stream_id += 1

        headers: List[Tuple[str, str]] = []
        if http_method.upper() != "GET" and body:
            headers.append(("Content-Type", "application/json"))
        headers.append(("x-request-id", str(uuid.uuid4())))
        headers.append(("x-app-id", HATCH_APP_ID))
        headers.append(("Accept-Language", "en-US"))
        if service in ("daemon", "sentinel"):
            headers.append(("Accept-Encoding", "identity"))
        if extra_headers:
            headers.extend(extra_headers)

        app_req = encode_application_request(
            verb=http_method.upper(),
            path=path,
            headers=headers,
            body=body,
            end_body=True,
        )
        sf = encode_service_frame_request(stream_id, app_req)
        svc_enum = SERVICE_TYPE_MAP.get(service, 0)
        svc_req = encode_service_request(svc_enum, sf)

        # Chunk into NoiseTransportFrame(s) of <= 65489 bytes
        chunk_id = struct.unpack("<q", secrets.token_bytes(8))[0]
        total_chunks = max(1, (len(svc_req) + MAX_NOISE_CHUNK_PAYLOAD - 1) // MAX_NOISE_CHUNK_PAYLOAD)
        encrypted_frames: List[bytes] = []
        for idx in range(total_chunks):
            part = svc_req[idx * MAX_NOISE_CHUNK_PAYLOAD : (idx + 1) * MAX_NOISE_CHUNK_PAYLOAD]
            tf = encode_noise_transport_frame(chunk_id, idx, total_chunks, part)
            encrypted_frames.append(self.send_cipher.encrypt_with_ad(b"", tf))

        return stream_id, encrypted_frames

    def decrypt_frame(self, encrypted_ws_frame: bytes) -> Optional[DecodedServiceFrame]:
        plaintext = self.recv_cipher.decrypt_with_ad(b"", encrypted_ws_frame)
        chunk_id, chunk_index, total_chunks, payload = decode_noise_transport_frame(plaintext)
        if total_chunks == 1 and chunk_index == 0:
            full_payload = payload
        else:
            bucket = self._assemblies.setdefault(chunk_id, {})
            self._assembly_totals[chunk_id] = total_chunks
            bucket[chunk_index] = payload
            if len(bucket) < total_chunks:
                return None
            full_payload = b"".join(bucket[i] for i in range(total_chunks))
            del self._assemblies[chunk_id]
            del self._assembly_totals[chunk_id]

        return decode_service_response(full_payload)


# ============================================================================
# 4. Generator.email Temporary Inbox & OTP Extractor
# ============================================================================

class GeneratorEmailClient:
    """Fetches temporary inbox and extracts Meta/Muse 6-digit OTP code from generator.email."""

    def __init__(self, session: Optional[Any] = None) -> None:
        self.sess = session or create_http_session()
        self.sess.headers.update(
            {
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }
        )

    def generate_new_email(self, fallback_domain: str = "songsan.business") -> str:
        """
        Generates a fresh temporary email on generator.email (either from the homepage
        `#email_ch_text` element or using a random username on `fallback_domain`) and
        initializes its inbox session cookies.
        """
        domain = fallback_domain
        try:
            resp = self.sess.get("https://generator.email/", timeout=15)
            m = re.search(r'id=["\']email_ch_text["\'][^>]*>([^<]+@([^<]+))<', resp.text)
            if m:
                domain = m.group(2).strip()
        except Exception:
            pass
        rand_user = f"museuser{secrets.token_hex(4)}"
        email = f"{rand_user}@{domain}"
        self.open_inbox(email)
        return email

    INBOX_ERRORS = (TimeoutError, ConnectionError, requests.exceptions.RequestException) + (
        (curl_requests.exceptions.RequestException,) if curl_requests is not None else ())

    def open_inbox(self, email: str, timeout: float = 20) -> str:
        """
        Navigate to https://generator.email/<email>.
        Sets cookies: inbox_n, inbox_ctx, __Host-ab_hp, surl and follows redirect to /inbox<N>/.
        """
        user, domain = email.strip().split("@", 1)
        self.sess.cookies.set("surl", f"{domain}/{user}", domain="generator.email", path="/")
        url = f"https://generator.email/{email.strip()}"
        transient = (TimeoutError, ConnectionError, requests.exceptions.Timeout, requests.exceptions.ConnectionError)
        if curl_requests is not None:
            transient += (curl_requests.exceptions.Timeout, curl_requests.exceptions.ConnectionError)
        deadline = time.monotonic() + timeout
        last = None
        for attempt in range(5):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                resp = self.sess.get(url, allow_redirects=True, timeout=remaining)
            except transient as exc:
                last = exc
            else:
                if resp.status_code not in (429, 502, 503, 504):
                    resp.raise_for_status()
                    return resp.text
                last = requests.HTTPError(f"HTTP {resp.status_code}", response=resp)
            if attempt < 4:
                time.sleep(min(1.2 * (attempt + 1), max(0.0, deadline - time.monotonic())))
        raise last or TimeoutError("Hết thời gian mở hộp thư.")

    @classmethod
    def extract_all_otps_from_html(cls, html: str) -> List[str]:
        """Extract all 6-digit login or registration confirmation codes from generator.email inbox HTML."""
        # Match labelled codes only; arbitrary six-digit numbers can be dates or message IDs.
        digits = r"(?<![0-9])([0-9](?:\s*[0-9]){5})(?!\s*[0-9])"
        patterns = [
            r"Use\s+(?:the\s+)?code\s*[:：\-–]?\s*" + digits + r"\s+to",
            r"\b(?:login|log[ -]?in|sign[ -]?in|confirmation|verification|security|authentication|one[ -]time)"
            r"\s+code\b\s*(?:(?:is)\b\s*)?[:：\-–]?\s*" + digits,
            r"Mã\s+(?:xác\s+minh|xác\s+nhận|đăng\s+nhập|bảo\s+mật)\s*[:：\-–]?\s*" + digits,
            digits + r"\s+is\s+your\s+(?:Meta|Muse)\b",
        ]
        clean = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1\s*>", " ", html)
        text = html_lib.unescape(re.sub(r"<[^>]+>", " ", clean))
        text = text.translate(dict.fromkeys([*range(0x200B, 0x2010), 0xFEFF]))
        found: List[str] = []
        matches = [match for pattern in patterns for match in re.finditer(pattern, text, re.IGNORECASE)]
        for match in sorted(matches, key=lambda item: item.start()):
            code = re.sub(r"\s+", "", match.group(1))
            if code not in found:
                found.append(code)
        # Preserve the provider's known unlabelled code box without scanning scripts/styles.
        for match in re.finditer(r"letter-spacing:\s*2px;\s*padding:\s*16px[\"']>\s*([0-9]{6})\s*</div>", clean, re.IGNORECASE):
            if match.group(1) not in found:
                found.append(match.group(1))
        return found

    @classmethod
    def extract_otp_from_html(cls, html: str) -> Optional[str]:
        """Extract the first 6-digit login or registration confirmation code from generator.email inbox HTML."""
        codes = cls.extract_all_otps_from_html(html)
        return codes[0] if codes else None

    def poll_for_otp(
        self,
        email: str,
        timeout_sec: int = 60,
        poll_interval: float = 2.0,
        ignore_codes: Optional[set] = None,
    ) -> str:
        """Poll generator.email until a new 6-digit Meta OTP (not in `ignore_codes`) arrives."""
        ignored = set(ignore_codes or ())
        deadline = time.monotonic() + timeout_sec
        last_error = None
        successful_reads = stale_reads = network_errors = 0
        self.otp_diagnostics = None
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                html = self.open_inbox(email, timeout=min(20.0, remaining))
            except self.INBOX_ERRORS as exc:
                last_error = exc
                network_errors += 1
            else:
                last_error = None
                successful_reads += 1
                codes = self.extract_all_otps_from_html(html)
                if codes:
                    stale_reads += 1
                for code in codes:
                    if code not in ignored:
                        return code
            time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
        if successful_reads == 0:
            reason = "Không đọc được hộp thư do lỗi kết nối."
        elif stale_reads:
            reason = "Chỉ tìm thấy mã OTP cũ đã có trước khi gửi yêu cầu; chưa tìm thấy mã mới."
        else:
            reason = "Đọc được hộp thư nhưng chưa tìm thấy mã OTP phù hợp; cần kiểm tra thư đến và định dạng thư."
        self.otp_diagnostics = (f"Sau {timeout_sec} giây: {reason} "
                                f"Đọc thành công {successful_reads} lượt, lỗi mạng {network_errors} lượt.")
        raise TimeoutError(self.otp_diagnostics) from last_error


# ============================================================================
# 5. Muse.ai HTTP Authentication & VM Lifecycle Client
# ============================================================================

@dataclass
class GatewayInitData:
    gateway_url: str
    vm_name: str
    auth_token: str
    noise_notary_token: str
    raw: Dict[str, Any]


class MuseClient:
    """
    Reproduces the full HTTP authentication, Meta OIDC bootstrap, and VM lifecycle
    captured in HTTPToolkit_2026-10-22_08-22.har.
    """

    def __init__(self, session: Optional[Any] = None) -> None:
        self.sess = session or create_http_session()
        self.sess.headers.update(
            {
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
        self.waterfall_id: str = str(uuid.uuid4())
        self.csrf_token: Optional[str] = None
        self.frl_access_token: Optional[str] = None
        self.frl_account_id: Optional[str] = None
        self.gateway_init: Optional[GatewayInitData] = None
        self.viewer_id: Optional[str] = None
        self.abra_access_token: Optional[str] = None
        self.session_binding_id: Optional[str] = None

    # --- Step 1: Initial AYMH Redirect Cycle (Entries 25..31) ---
    def init_aymh_session(self) -> str:
        """
        GET https://muse.ai/ -> follows redirect cycle across:
          auth.muse.ai/aymh/ -> facebook.com/aymh/redirect-cycle/ ->
          instagram.com/aymh/redirect-cycle/ -> auth.meta.com/aymh/redirect-cycle/ ->
          auth.muse.ai/aymh/ -> https://muse.ai/?aymh_complete=1
        Sets the initial `datr` cookie on `.muse.ai`.
        """
        nav_headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
            "Sec-Fetch-Site": "none",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-User": "?1",
            "Sec-Fetch-Dest": "document",
            "Upgrade-Insecure-Requests": "1",
        }
        resp = self.sess.get("https://muse.ai/", headers=nav_headers, allow_redirects=True, timeout=20)
        resp.raise_for_status()
        return str(resp.url)

    @staticmethod
    def _api_headers(extra: Optional[Dict[str, str]] = None, referer: str = "https://muse.ai/") -> Dict[str, str]:
        base = {
            "Accept": "*/*",
            "Origin": "https://muse.ai",
            "Referer": referer,
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        }
        if extra:
            base.update(extra)
        return base

    # --- Step 2: Consent & Native Auth Restart (Entries 95..96) ---
    def restart_native_auth(self) -> Dict[str, Any]:
        """
        POST https://muse.ai/api/auth/native/restart
        Initializes CSRF token and hatch_native_auth_* cookies.
        """
        self.sess.get(
            "https://muse.ai/api/consent/status",
            headers=self._api_headers(referer="https://muse.ai/?aymh_complete=1"),
            timeout=15,
        )
        headers = self._api_headers(
            {
                "X-Hatch-Waterfall-Id": self.waterfall_id,
                "Content-Type": "application/json",
            },
            referer="https://muse.ai/?aymh_complete=1",
        )
        resp = self.sess.post("https://muse.ai/api/auth/native/restart", json={}, headers=headers, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        self.csrf_token = data["csrf_token"]
        self.tos_content_version = (data.get("tos") or {}).get(
            "content_version", "ntp_welcome:hatch_v5_f2_muse+docs_v1"
        )
        return data

    # --- Step 3: Send Caa Event & Request Email OTP (Entries 110..112) ---
    def send_caa_event(self, event_name: str, event_category: str, event_step: str) -> Dict[str, Any]:
        payload = {
            "events": [
                {
                    "table": "caa_login_client_events_rl",
                    "event_name": event_name,
                    "event_category": event_category,
                    "event_flow": "login_manual",
                    "event_step": event_step,
                    "extra_client_data": {"is_native": "1"},
                    "waterfall_id": self.waterfall_id,
                    "client_time_ms": int(time.time() * 1000),
                }
            ]
        }
        resp = self.sess.post(
            "https://muse.ai/api/auth/caa-events",
            json=payload,
            headers=self._api_headers({"Content-Type": "application/json"}),
            timeout=15,
        )
        return resp.json() if resp.content else {}

    def send_otp(self, email: str, region: str = "US") -> Dict[str, Any]:
        """
        POST https://muse.ai/api/auth/native/send-otp
        Triggers OTP email to `email` and updates `hatch_native_auth_state` cookie.
        """
        if not self.csrf_token:
            raise RuntimeError("Call restart_native_auth() before send_otp()")
        headers = self._api_headers(
            {
                "X-Hatch-Waterfall-Id": self.waterfall_id,
                "X-Hatch-CSRF-Token": self.csrf_token,
                "X-Hatch-Caa-Reg-Entry-Point": "login_home",
                "Content-Type": "application/json",
            }
        )
        payload = {"contact_point": email.strip(), "region": region}
        resp = self.sess.post("https://muse.ai/api/auth/native/send-otp", json=payload, headers=headers, timeout=15)
        resp.raise_for_status()
        return resp.json()

    # --- Step 4: Confirm OTP & Complete New Account Registration if needed (Entry 369 & Bundle 85) ---
    def confirm_otp(self, otp_code: str, remember_device: bool = True) -> Dict[str, Any]:
        """
        POST https://muse.ai/api/auth/native/confirm-otp
        Sets `hatch_sess` & `__Host-hatch_one_tap` cookies and returns `frl_access_token`.
        If the email is a new account (`registration_state == "completion_required"`),
        automatically calls `complete_registration()` (`POST /api/auth/native/register-completion`).
        """
        if not self.csrf_token:
            raise RuntimeError("CSRF token missing")
        headers = self._api_headers(
            {
                "X-Hatch-Waterfall-Id": self.waterfall_id,
                "X-Hatch-CSRF-Token": self.csrf_token,
                "X-Hatch-Caa-Reg-Entry-Point": "login_home",
                "Content-Type": "application/json",
            }
        )
        payload = {"otp_code": otp_code.strip(), "remember_device": remember_device}
        resp = self.sess.post("https://muse.ai/api/auth/native/confirm-otp", json=payload, headers=headers, timeout=15)
        resp.raise_for_status()
        data = resp.json()

        if data.get("registration_state") == "completion_required":
            tos_ver = (data.get("tos") or {}).get("content_version") or getattr(
                self, "tos_content_version", "ntp_welcome:hatch_v5_f2_muse+docs_v1"
            )
            data = self.complete_registration(
                tos_content_version=tos_ver,
                requires_name=bool(data.get("requires_name", True)),
                remember_device=remember_device,
            )

        meta_sess = data.get("auth_meta_session") or {}
        self.frl_access_token = meta_sess.get("frl_access_token")
        self.frl_account_id = meta_sess.get("frl_account_id")
        return data

    def complete_registration(
        self,
        tos_content_version: str = "ntp_welcome:hatch_v5_f2_muse+docs_v1",
        date_of_birth: str = "1996-05-15",
        first_name: str = "Alex",
        last_name: str = "Morgan",
        requires_name: bool = True,
        remember_device: bool = True,
    ) -> Dict[str, Any]:
        """
        POST https://muse.ai/api/auth/native/register-completion (from Bundle 85 `aW`)
        Completes new account creation for a fresh email after OTP verification.
        """
        headers = self._api_headers(
            {
                "X-Hatch-Waterfall-Id": self.waterfall_id,
                "X-Hatch-CSRF-Token": self.csrf_token or "",
                "X-Hatch-Caa-Reg-Entry-Point": "login_home",
                "Content-Type": "application/json",
            }
        )
        payload: Dict[str, Any] = {
            "date_of_birth": date_of_birth,
            "tos_content_version": tos_content_version,
            "remember_device": remember_device,
        }
        if requires_name:
            payload["first_name"] = first_name
            payload["last_name"] = last_name

        resp = self.sess.post(
            "https://muse.ai/api/auth/native/register-completion",
            json=payload,
            headers=headers,
            timeout=20,
        )
        resp.raise_for_status()
        return resp.json()

    # --- Step 5: Bootstrap OIDC Session on auth.meta.com & Extract Gateway Init (Entries 394..487) ---
    @staticmethod
    def parse_gateway_init_from_html(html: str) -> Optional[GatewayInitData]:
        """Extract window.__HATCH_GATEWAY_INIT__ JSON object from muse.ai HTML."""
        marker = "window.__HATCH_GATEWAY_INIT__="
        idx = html.find(marker)
        if idx < 0:
            return None
        start = idx + len(marker)
        end = html.find(";window.__HATCH_GATEWAY_ON_INIT__", start)
        if end < 0:
            # Fallback brace matching
            end = html.find("};", start)
            if end < 0:
                return None
            end += 1
        raw_json = html[start:end]
        if '\\"' in raw_json:
            raw_json = raw_json.encode("utf-8").decode("unicode_escape")
        obj = json.loads(raw_json)
        return GatewayInitData(
            gateway_url=obj["gatewayUrl"],
            vm_name=obj["vmName"],
            auth_token=obj["authToken"],
            noise_notary_token=obj.get("noiseNotaryToken", ""),
            raw=obj,
        )

    def bootstrap_meta_session(self) -> Optional[GatewayInitData]:
        """
        POST https://auth.meta.com/hatch/session/bootstrap/ with frl_access_token
        -> 302 GET https://auth.meta.com/oidc/callback/?code=...&state=...
        -> 302 GET https://muse.ai/ (extracts window.__HATCH_GATEWAY_INIT__)
        -> POST https://muse.ai/api/auth/save-account
        -> GET https://muse.ai/access
        """
        if not self.frl_access_token:
            raise RuntimeError("frl_access_token missing; call confirm_otp() first")

        headers = {
            "Origin": "https://muse.ai",
            "Referer": "https://muse.ai/",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-User": "?1",
            "Sec-Fetch-Dest": "document",
            "Upgrade-Insecure-Requests": "1",
        }
        resp = self.sess.post(
            "https://auth.meta.com/hatch/session/bootstrap/",
            data={"frl_access_token": self.frl_access_token},
            headers=headers,
            allow_redirects=True,
            timeout=20,
        )
        resp.raise_for_status()
        self.gateway_init = self.parse_gateway_init_from_html(resp.text)

        # Save account & visit /access as the web app does (entries 485, 487)
        self.sess.post(
            "https://muse.ai/api/auth/save-account",
            headers=self._api_headers(),
            timeout=15,
        )
        access_resp = self.sess.get(
            "https://muse.ai/access",
            headers={
                "Referer": "https://muse.ai/",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Sec-Fetch-Site": "same-origin",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "document",
                "Upgrade-Insecure-Requests": "1",
            },
            allow_redirects=True,
            timeout=20,
        )
        self.last_access_path = f"{urllib.parse.urlsplit(access_resp.url).path} (HTTP {access_resp.status_code})"
        if access_resp.ok:
            gw = self.parse_gateway_init_from_html(access_resp.text)
            if gw:
                self.gateway_init = gw

        return self.gateway_init

    # --- Step 6: Wake VM, Check Session & Auth Check (Entries 492..503, 617) ---
    def wake_vm(self, vm_id: Optional[str] = None, retry_count: int = 0, *, timeout: float = 15) -> Dict[str, Any]:
        """POST https://muse.ai/api/hatch/vm/wake"""
        target_vm = vm_id or (self.gateway_init.vm_name if self.gateway_init else None)
        if not target_vm:
            raise ValueError("vm_id is required")
        payload = {
            "vm_id": target_vm,
            "retry_count": retry_count,
            "connect_attempt_id": str(uuid.uuid4()),
        }
        resp = self.sess.post(
            "https://muse.ai/api/hatch/vm/wake",
            json=payload,
            headers=self._api_headers({"Content-Type": "application/json"}),
            timeout=timeout,
        )
        resp.raise_for_status()
        try:
            return resp.json()
        except ValueError:
            raise ValueError(f"Muse trả dữ liệu không phải JSON khi khởi động máy ảo (HTTP {resp.status_code}).") from None

    def get_vm_session(self, vm_state: str = "live", *, timeout: float = 15) -> Dict[str, Any]:
        """
        GET https://muse.ai/api/session?vm_state=live
        Sets `hatch_vml` cookie and returns VM state ("RUNNING") and endpoint_url.
        """
        resp = self.sess.get(
            "https://muse.ai/api/session",
            params={"vm_state": vm_state},
            headers=self._api_headers(),
            timeout=timeout,
        )
        resp.raise_for_status()
        return resp.json()

    def check_auth(self) -> Dict[str, Any]:
        """
        POST https://muse.ai/api/auth/check
        Returns {"ok": True, "access_token": "ABRA...", "session_binding_id": "...", "viewer_id": "...", "outcome": "validated"}
        """
        resp = self.sess.post(
            "https://muse.ai/api/auth/check",
            headers=self._api_headers(),
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        self.abra_access_token = data.get("access_token")
        self.session_binding_id = data.get("session_binding_id")
        self.viewer_id = data.get("viewer_id")
        return data

    def refresh_gateway_token(
        self, gateway_url: Optional[str] = None, vm_name: Optional[str] = None, force_refresh: bool = False
    ) -> Dict[str, Any]:
        """
        POST https://muse.ai/api/hatch/token (from js428.js line 98)
        Fetches a fresh authToken and notary_token for the Noise WebSocket gateway.
        """
        gw = gateway_url or (self.gateway_init.gateway_url if self.gateway_init else None)
        vm = vm_name or (self.gateway_init.vm_name if self.gateway_init else None)
        if not gw:
            raise ValueError("gateway_url is required")
        body: Dict[str, Any] = {"vmAddress": gw}
        if vm:
            body["vmName"] = vm
        if force_refresh:
            body["force_refresh"] = True
        resp = self.sess.post(
            "https://muse.ai/api/hatch/token",
            json=body,
            headers=self._api_headers({"Content-Type": "application/json"}),
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        if self.gateway_init:
            self.gateway_init.auth_token = data.get("token", self.gateway_init.auth_token)
            if data.get("notary_token"):
                self.gateway_init.noise_notary_token = data["notary_token"]
        return data

    def build_noise_ws_url(self, request_id: Optional[str] = None) -> str:
        """
        Build wss://hatch.metaaivm.com/v1/noise?... URL matching `wsUrl` in js428.js.
        """
        if not self.gateway_init:
            raise RuntimeError("gateway_init not populated")
        req_id = request_id or str(uuid.uuid4())
        params = [
            ("vm_id", self.gateway_init.vm_name),
            ("auth_token", self.gateway_init.auth_token),
        ]
        if self.gateway_init.noise_notary_token:
            params.append(("notary_token", self.gateway_init.noise_notary_token))
        params.append(("app_id", HATCH_APP_ID))
        params.append(("request_id", req_id))
        query = "&".join(f"{k}={urllib.parse.quote(v, safe='')}" for k, v in params)
        return f"wss://{HATCH_SHARED_LB_HOST}{NOISE_WS_PATH}?{query}"

    @staticmethod
    def parse_subscription_response(text: str) -> Dict[str, Any]:
        """Read the server-action result referenced by RSC record 0 (usage.har)."""
        records: Dict[str, Any] = {}
        for line in text.splitlines():
            key, separator, value = line.partition(":")
            if separator:
                try:
                    records[key] = json.loads(value)
                except json.JSONDecodeError:
                    continue
        root = records.get("0")
        reference = root.get("a") if isinstance(root, dict) else None
        result = records.get(reference[2:]) if isinstance(reference, str) and reference.startswith("$@") else reference
        if not isinstance(result, dict) or result.get("success") is not True:
            raise ValueError("Muse không trả hạn mức hợp lệ; kiểm tra phiên đăng nhập hoặc phiên bản server action.")
        subscription = result.get("subscription")
        if not isinstance(subscription, dict) or not isinstance(subscription.get("usage"), dict):
            raise ValueError("Muse trả schema hạn mức chưa được hỗ trợ.")
        return subscription

    _SUBSCRIPTION_ACTION_ID: str = "40034617c46db812e70eec8e362677944a0a532adf"
    _INVITE_REVEAL_ACTION_ID: str = "400d8de32bc3c8f0d272d1c40b97bc6e5930a10a0b"
    _INVITE_CONFIRM_ACTION_ID: str = "404fcd34963453e5d71e4ce95bf14d4ba6f3fa900e"

    @staticmethod
    def parse_server_action_response(text: str) -> Dict[str, Any]:
        records = {}
        for line in text.splitlines():
            key, separator, value = line.partition(":")
            if separator:
                try:
                    records[key] = json.loads(value)
                except json.JSONDecodeError:
                    continue
        root = records.get("0")
        reference = root.get("a") if isinstance(root, dict) else None
        result = records.get(reference[2:]) if isinstance(reference, str) and reference.startswith("$@") else reference
        if not isinstance(result, dict):
            raise ValueError("Muse trả phản hồi server action không hợp lệ.")
        return result

    def reveal_invite_code(self) -> Optional[Dict[str, Any]]:
        if not self.viewer_id or not self.session_binding_id:
            raise ValueError("Thiếu định danh phiên để mở mã invite.")
        payload = json.dumps(
            [{"viewerId": self.viewer_id, "sessionBindingId": self.session_binding_id}],
            separators=(",", ":"),
        )
        response = self.sess.post(
            "https://muse.ai/",
            headers=self._api_headers({
                "Accept": "text/x-component",
                "Content-Type": "text/plain;charset=UTF-8",
                "Next-Action": self._INVITE_REVEAL_ACTION_ID,
            }),
            data=payload,
            timeout=25,
            allow_redirects=False,
        )
        response.raise_for_status()
        if "text/x-component" not in response.headers.get("Content-Type", ""):
            raise ValueError("Muse trả phản hồi mở mã invite không hợp lệ.")
        result = self.parse_server_action_response(response.text)
        if result.get("success") is not True:
            raise ValueError("Muse không xác nhận mở mã invite.")
        if result.get("isRevealed") is True:
            return None
        if result.get("isRevealed") is not False:
            raise ValueError("Muse trả trạng thái mở mã invite không hợp lệ.")

        response = self.sess.post(
            "https://muse.ai/api/hatch/invite",
            headers=self._api_headers({"Content-Type": "application/json"}),
            timeout=15,
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("code"), str) or not data["code"].strip():
            raise ValueError("Muse không trả mã invite sau khi mở mã.")
        result = self._confirm_invite_reveal(payload)
        if result.get("success") is not True or result.get("isRevealed") is not True:
            raise ValueError("Muse không xác nhận đã mở mã invite.")
        return None

    def _confirm_invite_reveal(self, payload: str) -> Dict[str, Any]:
        response = self.sess.post(
            "https://muse.ai/",
            headers=self._api_headers({
                "Accept": "text/x-component",
                "Content-Type": "text/plain;charset=UTF-8",
                "Next-Action": self._INVITE_CONFIRM_ACTION_ID,
            }),
            data=payload,
            timeout=25,
            allow_redirects=False,
        )
        response.raise_for_status()
        if "text/x-component" not in response.headers.get("Content-Type", ""):
            raise ValueError("Muse trả phản hồi xác nhận mã invite không hợp lệ.")
        return self.parse_server_action_response(response.text)


    def _discover_subscription_action_id(self) -> Optional[str]:
        """Dynamically locate fetchSubscriptionAction's Next-Action hash from muse.ai JS chunks."""
        try:
            html = self.sess.get("https://muse.ai/", timeout=15).text
            scripts = list(dict.fromkeys(re.findall(r"/_next/static/[^\"'<>]+\.js", html)))
            extra: List[str] = []
            for s in scripts:
                r = self.sess.get("https://muse.ai" + s, timeout=15)
                if r.status_code != 200:
                    continue
                m = re.search(r'createServerReference\)\("([0-9a-f]{40,42})"[^)]+"fetchSubscriptionAction"\)', r.text)
                if m:
                    MuseClient._SUBSCRIPTION_ACTION_ID = m.group(1)
                    return m.group(1)
                for c in re.findall(r"(?:static/chunks/|[0-9a-z_-]{8,20}\.js)[0-9a-z_.-]*", r.text):
                    path = "/_next/" + c if c.startswith("static/") else "/_next/static/chunks/" + c
                    if path.endswith(".js") and path not in scripts and path not in extra:
                        extra.append(path)
            for s in extra:
                r = self.sess.get("https://muse.ai" + s, timeout=15)
                if r.status_code == 200 and "fetchSubscriptionAction" in r.text:
                    m = re.search(r'createServerReference\)\("([0-9a-f]{40,42})"[^)]+"fetchSubscriptionAction"\)', r.text)
                    if m:
                        MuseClient._SUBSCRIPTION_ACTION_ID = m.group(1)
                        return m.group(1)
        except Exception:
            pass
        return None

    def get_invite(self) -> Dict[str, Any]:
        def fetch():
            last = None
            for attempt in range(3):
                try:
                    response = self.sess.get("https://muse.ai/api/hatch/invite", headers=self._api_headers(), timeout=15)
                    if response.status_code in (429, 502, 503, 504) and attempt < 2:
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    response.raise_for_status()
                    break
                except (TimeoutError, ConnectionError) as exc:
                    last = exc
                    if attempt < 2:
                        time.sleep(1.5 * (attempt + 1))
            else:
                raise last if last else ValueError("Không đọc được mã invite.")
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("Invalid invite response")
            code, remaining = data.get("code"), data.get("uses_remaining")
            if code is not None and not isinstance(code, str):
                raise ValueError("Invalid invite code")
            if remaining is not None and (type(remaining) is not int or remaining < 0):
                raise ValueError("Invalid invite remaining uses")
            state = data.get("invite_state")
            if state is not None and not isinstance(state, str):
                raise ValueError("Invalid invite state")
            return {"code": code.strip() if code else None, "uses_remaining": remaining, "state": state}

        data = fetch()
        if not data["code"] and data["state"] == "ELIGIBLE":
            revealed = self.reveal_invite_code()
            if revealed is not None:
                return revealed
            data = fetch()
        if not data["code"] and data["state"] == "ELIGIBLE":
            raise ValueError("Muse did not return an invite code after reveal")
        return data

    def get_subscription(self) -> Dict[str, Any]:
        """Fetch account usage using the read-only Next server action from usage.har."""
        for attempt in range(2):
            response = self.sess.post(
                "https://muse.ai/",
                headers=self._api_headers({
                    "Accept": "text/x-component",
                    "Content-Type": "text/plain;charset=UTF-8",
                    "Next-Action": self._SUBSCRIPTION_ACTION_ID,
                }),
                data='[{"includeAgreement":true}]',
                timeout=25,
                allow_redirects=False,
            )
            if attempt == 0 and (response.status_code == 404 or response.headers.get("x-nextjs-action-not-found") == "1"):
                if self._discover_subscription_action_id():
                    continue
            response.raise_for_status()
            break
        if response.status_code != 200 or "text/x-component" not in response.headers.get("Content-Type", ""):
            raise ValueError("Không đọc được hạn mức Muse; phiên hết hạn hoặc server action đã thay đổi.")
        return self.parse_subscription_response(response.text)

    def save_session(self, path: str = "muse_session.json") -> None:
        """Persist HTTP cookies and GatewayInitData to disk for fast session reuse."""
        cookies_dict = self.sess.cookies.get_dict() if hasattr(self.sess.cookies, "get_dict") else dict(self.sess.cookies)
        payload = {
            "cookies": cookies_dict,
            "gateway_init": self.gateway_init.raw if self.gateway_init else None,
            "saved_at": time.time(),
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)

    def load_session(self, path: str = "muse_session.json") -> bool:
        """Load persisted HTTP cookies and GatewayInitData and verify session validity."""
        if not os.path.exists(path):
            return False
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            # check_auth() below is the real expiry test; file age is not one, so a
            # session older than a day keeps working until Muse refuses it.
            for k, v in (data.get("cookies") or {}).items():
                self.sess.cookies.set(k, v, domain="muse.ai", path="/")
            gw_raw = data.get("gateway_init")
            if isinstance(gw_raw, dict) and gw_raw.get("vmName"):
                self.gateway_init = GatewayInitData(
                    gateway_url=gw_raw["gatewayUrl"],
                    vm_name=gw_raw["vmName"],
                    auth_token=gw_raw["authToken"],
                    noise_notary_token=gw_raw.get("noiseNotaryToken", ""),
                    raw=gw_raw,
                )
            chk = self.check_auth()
            if chk.get("ok") and self.gateway_init:
                # Refresh gateway token or re-fetch muse.ai home HTML to ensure fresh JWT
                home_resp = self.sess.get(
                    "https://muse.ai/",
                    headers={
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                        "Sec-Fetch-Site": "same-origin",
                        "Sec-Fetch-Mode": "navigate",
                        "Sec-Fetch-Dest": "document",
                    },
                    timeout=15,
                )
                if home_resp.ok:
                    fresh_gw = self.parse_gateway_init_from_html(home_resp.text)
                    if fresh_gw:
                        self.gateway_init = fresh_gw
                return True
        except Exception:
            pass
        return False


# ============================================================================
# 6. Async WebSocket Client for Hatch Noise Protocol (Entries 531, 558)
# ============================================================================

class MediaUploadError(ValueError):
    pass


class MuseChatHistoryError(RuntimeError):
    pass


class MuseMediaError(RuntimeError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Muse media failed: HTTP {status}")


class StreamResetError(ConnectionResetError, RuntimeError):
    """Raised when a multiplexed Noise stream is reset by peer (e.g. HTTP/2 RST_STREAM)."""

    def __init__(self, stream_id: int, code: int = 0, reason: str = "") -> None:
        self.stream_id = stream_id
        self.code = code
        self.reason = reason
        super().__init__(f"Stream {stream_id} reset: code={code} reason={reason}")


class MuseNoiseWebSocketClient:
    """
    Async WebSocket client that connects to `wss://hatch.metaaivm.com/v1/noise`,
    executes the `Noise_XX_25519_AESGCM_SHA256` 3-message handshake, and multiplexes
    encrypted HTTP-over-Noise requests and NDJSON event subscriptions.
    """

    def __init__(
        self,
        ws_url: str,
        user_agent: str = DEFAULT_USER_AGENT,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.ws_url = ws_url
        self.user_agent = user_agent
        self.on_event = on_event
        self.ws: Any = None
        self.transport: Optional[NoiseTransport] = None
        self.server_static_public_key: Optional[bytes] = None
        self.attestation_payload: Optional[bytes] = None
        self._pending: Dict[int, asyncio.Future] = {}
        self._stream_buffers: Dict[int, bytearray] = {}
        self._stream_modes: Dict[int, str] = {}
        self._stream_compression: Dict[int, str] = {}
        self._binary_streams: Dict[int, dict] = {}
        self._recv_task: Optional[asyncio.Task] = None

    async def connect(self, session_id: Optional[str] = None) -> None:
        if websockets is None:
            raise RuntimeError("Please install `websockets` package")
        last_exc: Optional[Exception] = None
        for attempt in range(5):
            if attempt > 0:
                await asyncio.sleep(1.5 * attempt)
                self.ws_url = re.sub(r"request_id=[0-9a-fA-F-]+", f"request_id={uuid.uuid4()}", self.ws_url)
            try:
                self.ws = await websockets.connect(
                    self.ws_url,
                    origin="https://muse.ai",
                    user_agent_header=self.user_agent,
                    max_size=16 * 1024 * 1024,
                    open_timeout=20.0,
                )
                await self._perform_handshake()
                self._event_listeners = []
                self._pending, self._stream_modes, self._stream_buffers = {}, {}, {}
                if session_id is not None:
                    self.active_session_id = session_id
                    self._bound_chat_session = session_id
                self._recv_task = asyncio.create_task(self._receive_loop())
                return
            except Exception as exc:
                last_exc = exc
                if self.ws is not None:
                    try:
                        await self.ws.close()
                    except Exception:
                        pass
                    self.ws = None
        if last_exc is not None:
            raise last_exc

    async def _perform_handshake(self) -> None:
        initiator = NoiseXXInitiator()
        # Message 1: 32B ephemeral key + 34B protobuf client nonce (66 bytes total)
        client_nonce = secrets.token_bytes(32)
        msg1_payload = encode_noise_client_nonce_msg1(client_nonce)
        msg1 = initiator.write_message_1(msg1_payload)
        await self.ws.send(msg1)

        # Message 2: server ephemeral (32B) + encrypted static (48B) + encrypted attestation
        msg2 = await asyncio.wait_for(self.ws.recv(), timeout=10.0)
        if isinstance(msg2, str):
            msg2 = msg2.encode("latin1")
        self.attestation_payload = initiator.read_message_2(msg2)
        self.server_static_public_key = initiator.rs_pub

        # Message 3: encrypted client static (48B) + encrypted empty payload (16B) = 64 bytes
        msg3 = initiator.write_message_3(b"")
        await self.ws.send(msg3)

        send_cipher, recv_cipher = initiator.split()
        self.transport = NoiseTransport(send_cipher, recv_cipher)

    async def _receive_loop(self) -> None:
        assert self.transport is not None
        error = RuntimeError("Muse connection closed before acknowledgement")
        try:
            async for raw_msg in self.ws:
                if not isinstance(raw_msg, (bytes, bytearray)):
                    continue
                frame = self.transport.decrypt_frame(bytes(raw_msg))
                if frame is None:
                    continue
                self._handle_decoded_frame(frame)
        except Exception as exc:
            error = exc
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(error)

    def _handle_decoded_frame(self, frame: DecodedServiceFrame) -> None:
        sid = frame.stream_id
        fut = self._pending.get(sid)
        mode = self._stream_modes.get(sid, "json")

        if mode == 'discard':
            if frame.end_body or frame.kind == 'reset':
                self._stream_modes.pop(sid, None)
            return
        transfer = self._binary_streams.get(sid)
        if transfer is not None:
            if not fut or fut.done():
                return
            try:
                if frame.kind == "reset":
                    raise StreamResetError(sid, frame.reset_code, frame.reset_reason)
                if frame.kind == "response":
                    if not 200 <= frame.status < 300:
                        raise MuseMediaError(frame.status)
                    encoding = dict((k.lower(), v.lower()) for k, v in frame.headers).get("content-encoding", "identity")
                    if encoding != "identity":
                        raise RuntimeError(f"Unsupported media encoding: {encoding}")
                    transfer["status"] = frame.status
                if frame.kind in ("response", "bodyChunk"):
                    if "status" not in transfer:
                        raise RuntimeError("Muse media body arrived without response headers")
                    transfer["size"] += len(frame.body)
                    if transfer["size"] > transfer["limit"]:
                        raise RuntimeError("Muse media exceeds download size limit")
                    transfer["sink"].write(frame.body)
                    if frame.end_body:
                        fut.set_result({"status": transfer["status"], "size": transfer["size"]})
            except Exception as exc:
                fut.set_exception(exc)
            return

        if frame.kind == "reset":
            if fut and not fut.done():
                fut.set_exception(
                    StreamResetError(sid, frame.reset_code, frame.reset_reason)
                )
            self._pending.pop(sid, None)
            self._stream_modes.pop(sid, None)
            self._stream_buffers.pop(sid, None)
            self._stream_compression.pop(sid, None)
            return

        if frame.kind == "response":
            encoding = "identity"
            for k, v in frame.headers:
                if k.lower() == "content-encoding":
                    encoding = v.strip().lower()
            self._stream_compression[sid] = encoding
            self._stream_buffers[sid] = bytearray(frame.body)

            if mode in ("subscription", "chat_stream"):
                if not 200 <= frame.status < 300:
                    if fut and not fut.done():
                        fut.set_exception(RuntimeError(f"Muse subscription failed: HTTP {frame.status}"))
                    self._pending.pop(sid, None)
                    return
                # HTTP headers do not acknowledge a prompt or identify its chat.
                self._process_subscription_buffer(sid, end_body=frame.end_body)
                return

            if mode == "binary":
                if frame.end_body:
                    self._finalize_binary_response(sid, frame.status)
                return

            if frame.end_body:
                self._finalize_buffered_response(sid, frame.status)

        elif frame.kind == "bodyChunk":
            buf = self._stream_buffers.setdefault(sid, bytearray())
            buf.extend(frame.body)
            if mode in ("subscription", "chat_stream"):
                self._process_subscription_buffer(sid, end_body=frame.end_body)
            elif mode == "binary":
                if frame.end_body:
                    self._finalize_binary_response(sid, 200)
            elif frame.end_body:
                self._finalize_buffered_response(sid, 200)

    def _finalize_binary_response(self, sid: int, status: int) -> None:
        fut = self._pending.pop(sid, None)
        raw_bytes = bytes(self._stream_buffers.pop(sid, b""))
        encoding = self._stream_compression.pop(sid, "identity")
        if encoding == "zstd" and raw_bytes and zstd is not None:
            dctx = zstd.ZstdDecompressor()
            raw_bytes = dctx.decompress(raw_bytes, max_output_size=64 * 1024 * 1024)
        if fut and not fut.done():
            fut.set_result({"status": status, "data": raw_bytes})

    def _finalize_buffered_response(self, sid: int, status: int) -> None:
        fut = self._pending.pop(sid, None)
        raw_bytes = bytes(self._stream_buffers.pop(sid, b""))
        encoding = self._stream_compression.pop(sid, "identity")
        if encoding == "zstd" and raw_bytes and zstd is not None:
            dctx = zstd.ZstdDecompressor()
            raw_bytes = dctx.decompress(raw_bytes, max_output_size=16 * 1024 * 1024)
        if fut and not fut.done():
            text = raw_bytes.decode("utf-8", "replace")
            try:
                parsed = json.loads(text) if text else None
            except json.JSONDecodeError:
                parsed = text
            fut.set_result({"status": status, "data": parsed})

    def _process_subscription_buffer(self, sid: int, *, end_body: bool = False) -> None:
        buf = self._stream_buffers.get(sid, bytearray())
        fut = self._pending.get(sid)
        while buf:
            idx = buf.find(b"\n")
            partial = idx < 0 and not end_body
            if partial and (not fut or fut.done()):
                break
            if idx < 0:
                idx = len(buf)
            line = bytes(buf[:idx]).decode("utf-8", "replace").strip()
            if not line:
                del buf[: idx + 1]
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                if partial:
                    break
                record = None
            del buf[: idx + 1]
            if not isinstance(record, dict):
                if fut and not fut.done():
                    fut.set_exception(RuntimeError("Invalid Muse subscription record"))
                continue
            is_event = "event" in record or "event_name" in record or record.get("type") == "event"
            if not is_event:
                if fut and not fut.done():
                    ack = record
                    for key in ("data", "result", "payload", None):
                        if ack.get("ok") is False or ack.get("status") == "err" or ack.get("error"):
                            fut.set_exception(RuntimeError("Muse subscription acknowledgement failed"))
                            break
                        if key is not None and isinstance(ack.get(key), dict):
                            ack = ack[key]
                    else:
                        fut.set_result(ack)
                continue
            if fut and not fut.done() and self._stream_modes.get(sid) != "chat_stream":
                fut.set_result({})
            if self.on_event:
                self.on_event(record)
            for listener in list(getattr(self, "_event_listeners", [])):
                try:
                    listener(record)
                except Exception:
                    pass
        if end_body:
            if fut and not fut.done():
                fut.set_exception(RuntimeError("Muse subscription ended before acknowledgement"))
            self._pending.pop(sid, None)
            self._stream_buffers.pop(sid, None)
            self._stream_modes.pop(sid, None)
            self._stream_compression.pop(sid, None)

    @staticmethod
    def normalize_workspace_raw_path(uri_or_path: str) -> Tuple[str, Dict[str, str]]:
        """
        Port of `toHatchGatewayRawApiPath` (Bundle 413 module 826972 & Bundle 423 module 848424):
        Converts a `sandbox://workspace/...`, `/home/hatch/workspace/...`, `/workspace/...`,
        or signed URL (`https://.../fs/raw/workspace/...?media_grant=...`) into
        `(raw_path, query_params)` suitable for `GET /fs/raw/{*path}`.
        """
        raw = uri_or_path.strip()
        query_params: Dict[str, str] = {}
        if "?" in raw:
            base, qs = raw.split("?", 1)
            qs = qs.split("#", 1)[0]
            for k, v in urllib.parse.parse_qsl(qs):
                if k not in query_params:
                    query_params[k] = v
            raw = base

        if raw.startswith(("http://", "https://")):
            parsed = urllib.parse.urlparse(raw)
            raw = parsed.path

        for prefix in ("sandbox://", "file://"):
            if raw.startswith(prefix):
                raw = raw[len(prefix) :]

        raw = raw.replace("\\", "/")
        parts = [urllib.parse.unquote(p) for p in raw.split("/") if p and p not in (".", "..")]
        if "workspace" in parts:
            idx = parts.index("workspace")
            parts = parts[idx:]
        elif len(parts) >= 3 and parts[0] in ("home", "Users"):
            parts = parts[2:]
        return "/".join(parts), query_params

    @classmethod
    def extract_video_paths_from_payload(cls, obj: Any, media_kind: str = "video") -> List[str]:
        """
        Port of `extractMediaResources` (Bundle 424) + `normalizeChatWidgetPayloads` (Bundle 425):
        Recursively extracts all generated video (`*.mp4`, `*.webm`, `*.mov`) workspace paths
        from `delta.message_done`, `delta.text_append`, `message.assistant`, or `chat.history`
        payloads (including `widgets`, `presentations`, `resources`, `transcript`, and markdown).
        """
        extensions = (".png", ".jpg", ".jpeg", ".webp") if media_kind == "image" else (".mp4", ".webm", ".mov", ".mkv")
        found: List[str] = []
        seen_norm = set()

        def _add_candidate(candidate: Any, is_video_hint: bool = False) -> None:
            if not isinstance(candidate, str):
                return
            s = candidate.strip()
            if not s:
                return
            lower = s.split("?", 1)[0].lower()
            is_video_ext = lower.endswith(extensions)
            if not (is_video_ext or (is_video_hint and ("workspace/" in s or s.startswith("sandbox://")))):
                return
            norm_key, _ = cls.normalize_workspace_raw_path(s)
            key = norm_key or s
            if key not in seen_norm:
                seen_norm.add(key)
                found.append(s)

        def _walk(node: Any, video_ctx: bool = False) -> None:
            if isinstance(node, dict):
                kind = str(node.get("kind") or node.get("type") or node.get("file_type") or node.get("media_type") or "").lower()
                mime = str(node.get("mime_type") or node.get("mime") or node.get("mimeType") or "").lower()
                is_vid = video_ctx or kind == media_kind or mime.startswith(media_kind + "/")
                if media_kind == "image" and (kind == "video" or mime.startswith("video/")):
                    return

                variants = node.get("variants")
                original = variants.get("original") if isinstance(variants, dict) else None
                prefer_original = False
                if media_kind == "image" and original:
                    original_paths = cls.extract_video_paths_from_payload(
                        {"type": "image", "output": original}, media_kind="image")
                    prefer_original = bool(original_paths)
                    for candidate in original_paths:
                        _add_candidate(candidate, is_video_hint=True)

                # Do not let a preview URL replace the original image artifact.
                if not prefer_original:
                    for key in ("download_url", "downloadUrl", "content_url", "contentUrl",
                                "uri", "path", "url", "file_path", "media_url"):
                        if key in node:
                            _add_candidate(node[key], is_video_hint=is_vid)
                    if media_kind != "image" and original:
                        _add_candidate(original, is_video_hint=is_vid)

                # Check tool_call file_paths / media_paths
                for list_key in ("file_paths", "media_paths"):
                    if isinstance(node.get(list_key), list):
                        for item in node[list_key]:
                            _add_candidate(item, is_video_hint=is_vid)

                # Check widgets[].data.videos[]
                media_list = "images" if media_kind == "image" else "videos"
                if isinstance(node.get(media_list), list):
                    for v_item in node[media_list]:
                        _walk(v_item, video_ctx=True)

                for k, v in node.items():
                    if prefer_original and k in ("variants", "uri", "path", "url", "file_path", "media_url",
                                                 "download_url", "content_url", "downloadUrl", "contentUrl",
                                                 "thumbnail", "preview"):
                        continue
                    if k in ("transcript", "output", "stdout") and isinstance(v, str) and v.startswith("{"):
                        try:
                            _walk(json.loads(v), video_ctx=is_vid)
                            continue
                        except Exception:
                            pass
                    _walk(v, video_ctx=is_vid)

            elif isinstance(node, list):
                for item in node:
                    _walk(item, video_ctx=video_ctx)
            elif isinstance(node, str):
                if node.lstrip().startswith(("{", "[")):
                    try:
                        _walk(json.loads(node), video_ctx=video_ctx)
                        return
                    except ValueError:
                        pass
                if not re.search(r"\s", node):
                    _add_candidate(node, is_video_hint=video_ctx)
                # Check markdown/sandbox links: sandbox://workspace/...mp4 or /home/hatch/workspace/...mp4
                for m in re.finditer(
                    r"(?:sandbox://[^\s\"')>\]]+|(?:/home/hatch/workspace/|/workspace/|workspace/)[^\s\"')>\]]+)",
                    node,
                ):
                    _add_candidate(m.group(0), is_video_hint=video_ctx)

        _walk(obj)
        return found

    async def request(
        self,
        http_method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        service: str = "daemon",
        stream_mode: str = "json",
        timeout: float = 30.0,
    ) -> Any:
        assert self.transport is not None
        if http_method.upper() == "GET" and params:
            qs = urllib.parse.urlencode(params)
            path = f"{path}?{qs}"
            body = b""
        elif http_method.upper() != "GET" and params is not None:
            body = json.dumps(params).encode("utf-8")
        else:
            body = b""

        stream_id, frames = self.transport.encrypt_http_request(
            http_method=http_method,
            path=path,
            body=body,
            service=service,
        )
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._pending[stream_id] = fut
        self._stream_modes[stream_id] = "chat_stream" if path == "/chat/stream" and stream_mode == "subscription" else stream_mode

        for f in frames:
            await self.ws.send(f)

        return await asyncio.wait_for(fut, timeout=timeout)

    # --- High-level Hatch VM RPC Methods (from js409.js & js456.js) ---
    async def check_health(self) -> Any:
        return await self.request("GET", "/health")

    async def get_identity(self) -> Any:
        return await self.request("GET", "/identity")

    async def start_onboarding(self, timezone: str = "Asia/Bangkok") -> Any:
        """
        Matches `onboarding.pages.start` (`POST /onboarding/pages`) sent immediately
        after Noise handshake in HAR Entry 601.
        """
        return await self.request("POST", "/onboarding/pages", {"timezone": timezone})

    async def register_capabilities(self, device_id: Optional[str] = None) -> Any:
        """
        Matches `client.register_capabilities` (`POST /client/register-capabilities`)
        in Bundle 456 (`buildHatchClientCapabilities`). Registers `"video"` widget
        rendering support so Muse Spark returns video widgets on generation.
        """
        supported_presentations = [
            "file",
            "image",
            "video",
            "audio",
            "slides",
            "html",
            "letter",
            "local_map",
            "navigation",
            "navigation.scheduled_task",
            "idea",
            "idea_group",
            "image_options",
            "shopping_results",
            "shopping_results_v2",
            "shopping_cart",
            "hotel_results",
            "space_build_completed",
            "space_proposal",
            "browser_task",
            "text_with_button",
            "complimentary_subscription",
            "generic_list",
            "internal_link_action_card",
            "external_link",
            "professional_consent",
            "avatar_share",
            "voice_options",
        ]
        payload = {
            "client_id": device_id or str(uuid.uuid4()),
            "platform": "web",
            "display_name": "Muse Web",
            "version": "0.0.0",
            "capabilities": {
                "data_sources": {},
                "device_commands": {},
                "hatch_app_commands": {},
                "rendering": {
                    "supported_presentations": supported_presentations,
                    "supported_inline_presentations": ["option"],
                    "supported_text_entities": ["ads_entity"],
                },
            },
        }
        return await self.request("POST", "/client/register-capabilities", payload)

    async def subscribe_navigation(self) -> Any:
        return await self.request("POST", "/navigation/subscribe", {}, stream_mode="subscription")

    async def get_chat_history(self, session_id: Optional[str] = None, retries: int = 2) -> Any:
        params: Dict[str, Any] = {}
        if session_id:
            params["session_id"] = session_id
        last_exc: Optional[Exception] = None
        for attempt in range(max(1, retries)):
            try:
                response = await self.request("GET", "/chat/history", params=params)
                body = response
                for key in (None, "data", "result"):
                    if key is not None and isinstance(body, dict) and isinstance(body.get(key), dict):
                        body = body[key]
                    if isinstance(body, dict) and (body.get("ok") is False or body.get("error")):
                        raise MuseChatHistoryError("Muse chat history retrieval failed")
                return response
            except Exception as exc:
                last_exc = exc
                if attempt + 1 >= retries:
                    break
                if isinstance(exc, (StreamResetError, ConnectionError)) or "reset" in str(exc).lower():
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                raise
        if last_exc is not None:
            raise last_exc
        raise MuseChatHistoryError("Muse chat history retrieval failed")

    async def subscribe_chat(self, session_id: Optional[str] = None, draft: bool = False) -> Any:
        capabilities = [
            "hotel_results",
            "chat_cancel",
            "delta_stream",
            "custom_reactions",
            "custom_reactions_facebook_thumbs_up_v1",
            "voice_reply_captions",
            "voice_user_live_transcript",
        ]
        if draft and not session_id:
            payload: Dict[str, Any] = {"capabilities": capabilities}
        else:
            payload = {
                "after_stream_seq": None,
                "after_chat_event_seq": None,
                "capabilities": capabilities,
            }
            if session_id:
                payload["session_id"] = session_id
        return await self.request("POST", "/chat/subscribe", payload, stream_mode="subscription")

    async def initialize_session(
        self,
        timezone: str = "Asia/Bangkok",
        new_chat: bool = True,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Executes the post-handshake initialization sequence observed in HAR Entry 601 & Bundle 456:
        1. `onboarding.pages.start` (`POST /onboarding/pages`)
        2. `client.register_capabilities` (`POST /client/register-capabilities`)
        3. `navigation.subscribe` (`POST /navigation/subscribe`)
        4. `chat.subscribe` (`POST /chat/subscribe` — unscoped until the draft's first message is acknowledged)
        5. `chat.history` (`GET /chat/history` — skipped on fresh draft chat unless continuing an existing chat)
        """
        if new_chat and not session_id:
            session_id = str(uuid.uuid4())
        self.active_session_id: Optional[str] = session_id
        self._draft_session_id = session_id if new_chat else None

        results: Dict[str, Any] = {"session_id": session_id, "new_chat": new_chat}
        steps: List[Tuple[str, Any]] = [
            ("onboarding", self.start_onboarding(timezone=timezone)),
            ("capabilities", self.register_capabilities()),
            ("navigation_sub", self.subscribe_navigation()),
            # On New Chat ("draft" route in Bundle 456), subscribe with draft=True first;
            # thread-scoped subscribe(session_id=...) happens right after POST /chat/stream creates the thread.
            ("chat_sub", self.subscribe_chat(session_id=None if new_chat else session_id, draft=new_chat)),
        ]
        if not new_chat:
            steps.append(("chat_history", self.get_chat_history(session_id=session_id)))

        for name, coro in steps:
            try:
                results[name] = await coro
            except Exception as exc:
                results[name] = {"error": str(exc)}
        return results

    async def send_chat_message(
        self,
        text: str,
        image_paths: Optional[List[str]] = None,
        session_id: Optional[str] = None,
        node_id: Optional[str] = None,
        file_paths: Optional[List[str]] = None,
    ) -> Any:
        """
        Send a chat / video generation prompt via POST /chat/stream.
        Matches `buildAttachmentItems` in bundle 425 & `chat.stream` in bundle 456:
        - Attached images are encoded as `{"type": "image", "mime_type": ..., "data_base64": ..., "filename": ...}`
        - Prompt text is encoded as `{"type": "text", "text": ...}`
        - Large payloads (e.g. 2.9 MB in HAR WS 531 frames 160-204) are automatically split
          into 65,489-byte NoiseTransportFrame chunks.
        """
        import mimetypes

        items: List[Dict[str, Any]] = []
        for img_path in image_paths or []:
            with open(img_path, "rb") as f:
                raw_bytes = f.read()
            ext = os.path.splitext(img_path)[1].lower()
            if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n") or ext == ".png":
                mime_type = "image/png"
            elif raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP" or ext == ".webp":
                mime_type = "image/webp"
            elif raw_bytes.startswith(b"\xff\xd8\xff") or ext in (".jpg", ".jpeg"):
                mime_type = "image/jpeg"
            else:
                mime_type, _ = mimetypes.guess_type(img_path)
            b64 = base64.b64encode(raw_bytes).decode("ascii")
            items.append(
                {
                    "type": "image",
                    "mime_type": mime_type or "image/jpeg",
                    "data_base64": b64,
                    "filename": os.path.basename(img_path),
                }
            )
        for local_path in file_paths or []:
            # Muse buildAttachmentItems uses file_ref plus chunked fs.write for large media.
            filename = os.path.basename(local_path)
            remote = f"workspace/user/files/{uuid.uuid4().hex}_{filename}"
            size, offset = os.path.getsize(local_path), 0
            if not size:
                raise ValueError("Empty source attachment")
            with open(local_path, "rb") as stream:
                while chunk := stream.read(524288):
                    response = await self.request("POST", "/fs/write", {
                        "path": remote, "data_base64": base64.b64encode(chunk).decode("ascii"),
                        "overwrite": offset == 0, "append": offset != 0, "create_parent": offset == 0})
                    data = response.get("data", response) if isinstance(response, dict) else None
                    if (not isinstance(data, dict) or data.get("ok") is False or data.get("error")
                            or isinstance(response.get("status"), int) and response["status"] >= 400):
                        raise MediaUploadError("Muse không nhận tệp tham chiếu tại /fs/write; chưa gửi prompt.")
                    offset += len(chunk)
            stat = await self.request("POST", "/fs/stat", {"path": remote})
            data = stat.get("data", stat) if isinstance(stat, dict) else None
            result = data.get("result", data) if isinstance(data, dict) else None
            if not isinstance(result, dict) or result.get("kind") != "file" or result.get("size") != size:
                raise MediaUploadError("Muse chưa xác nhận đủ dữ liệu tệp tại /fs/stat; chưa gửi prompt.")
            items.append({"type": "file_ref", "mime_type": mimetypes.guess_type(filename)[0]
                          or "application/octet-stream", "path": remote, "filename": filename})
            if not hasattr(self, "_input_media_paths"):
                self._input_media_paths = set()
            self._input_media_paths.add(self.normalize_workspace_raw_path(remote)[0])
            if not hasattr(self, "_uploaded_files"):
                self._uploaded_files = {}
            self._uploaded_files[os.path.abspath(local_path)] = remote
        if text.strip():
            items.append({"type": "text", "text": text})

        capabilities = [
            "video_file_ref_ingest",
            "hotel_results",
            "chat_cancel",
            "delta_stream",
            "custom_reactions",
            "custom_reactions_facebook_thumbs_up_v1",
        ]
        payload: Dict[str, Any] = {
            "items": items,
            "node_id": node_id or str(uuid.uuid4()),
            "capabilities": capabilities,
        }
        if session_id:
            payload["session_id"] = session_id
        return await self.request("POST", "/chat/stream", payload, stream_mode="subscription", timeout=120.0)

    async def download_raw_file_to(self, remote_path, sink, timeout=180.0, max_bytes=512 * 1024 * 1024):
        """Write uncompressed chunks directly to a file; never buffer a whole video in RAM."""
        norm_path, params = self.normalize_workspace_raw_path(remote_path)
        path = '/fs/raw/' + '/'.join(urllib.parse.quote(segment, safe='') for segment in norm_path.split('/'))
        if params:
            path += '?' + urllib.parse.urlencode(params)
        sid, frames = self.transport.encrypt_http_request('GET', path, service='daemon')
        future = asyncio.get_running_loop().create_future()
        self._pending[sid] = future
        self._binary_streams[sid] = {'sink': sink, 'size': 0, 'limit': max_bytes}
        try:
            for frame in frames:
                await self.ws.send(frame)
            return await asyncio.wait_for(future, timeout)
        finally:
            self._pending.pop(sid, None)
            self._binary_streams.pop(sid, None)
            # Ignore late chunks after timeout until this media connection closes.
            self._stream_modes[sid] = 'discard'

    async def download_raw_file(self, remote_path: str, timeout: float = 120.0, retries: int = 3) -> bytes:
        """
        Download a generated video or workspace file via `fs.raw` (`GET /fs/raw/{*path}`),
        matching WS 558 in HAR (16KB BodyChunk stream).
        """
        norm_path, query_params = self.normalize_workspace_raw_path(remote_path)
        clean_path = "/".join(
            urllib.parse.quote(seg, safe="") for seg in norm_path.lstrip("/").split("/") if seg
        )
        last_exc: Optional[Exception] = None
        for attempt in range(max(1, retries)):
            try:
                res = await self.request(
                    "GET",
                    f"/fs/raw/{clean_path}",
                    params=query_params or None,
                    service="daemon",
                    stream_mode="binary",
                    timeout=timeout,
                )
                return res["data"]
            except Exception as exc:
                last_exc = exc
                if attempt + 1 >= retries:
                    break
                if isinstance(exc, (StreamResetError, ConnectionError, asyncio.TimeoutError)) or "reset" in str(exc).lower() or "ConnectionClosed" in type(exc).__name__:
                    await asyncio.sleep(1.0 * (attempt + 1))
                    continue
                raise
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"Failed to download {remote_path}")

    async def generate_video(
        self,
        prompt: str,
        image_paths: Optional[List[str]] = None,
        output_mp4_path: Optional[str] = "generated_video.mp4",
        muse_http_client: Optional[MuseClient] = None,
        timeout: float = 1200.0,
        new_chat: bool = True,
        session_id: Optional[str] = None,
        on_progress: Optional[Callable[[str], None]] = None,
        file_paths: Optional[List[str]] = None,
        send_prompt: bool = True,
        media_kind: str = "video",
        retrieval_only: bool = False,
        expected_text_end: Optional[str] = None,
        terminal_text: Optional[Callable[[str], bool]] = None,
        no_video_response: bool = False,
    ) -> Dict[str, Any]:
        """
        Full video creation & download pipeline over the Noise WebSocket:
        1. Allocates a fresh `session_id` (UUIDv4) when `new_chat=True` so the prompt runs in a brand-new chat thread.
        2. Registers an event listener for `delta.message_start`, `delta.text_append`,
           `delta.message_done`, and `message.assistant`.
        3. Sends the prompt + optional base64 images via `send_chat_message` (`POST /chat/stream` with `session_id`).
        4. Runs a periodic 30-second VM keepalive (`wake_vm`, `get_vm_session`, `check_auth`)
           while `Muse Spark` renders the video (~120-150 seconds in HAR).
        5. Extracts the generated `.mp4` path from `delta.message_done` (or `chat.history` fallback)
           and downloads the binary video via `download_raw_file` (`GET /fs/raw/{*path}`).
        """
        if media_kind not in ("video", "image"):
            raise ValueError("Unsupported media kind")
        extract_paths = lambda obj: self.extract_video_paths_from_payload(obj, media_kind=media_kind)
        if not hasattr(self, "_event_listeners"):
            self._event_listeners: List[Callable[[Dict[str, Any]], None]] = []
        collected_tool_calls, collected_tool_results = {}, {}
        runtime_diagnostics = {"stream_events": {}, "history": {}, "errors": []}

        def record_error(source, exc):
            if len(runtime_diagnostics["errors"]) < 8:
                runtime_diagnostics["errors"].append({"source": source, "type": type(exc).__name__})

        native_tool_events = ("delta.tool_start", "delta.tool_done", "tool_call.started", "tool_call.completed")
        progress_events = set()

        def report_tool_progress(call_id, event):
            if not on_progress or (call_id, event) in progress_events:
                return
            progress_events.add((call_id, event))
            call = collected_tool_calls[call_id]
            name = str(call.get('name') or call.get('tool_type') or '').lower()
            args = json.dumps(call.get('arguments', {}), ensure_ascii=False).lower()
            done = event in ('delta.tool_done', 'tool_call.completed')
            if 'ffmpeg' in args and ('concat' in args or 'filter_complex' in args):
                message = 'Muse: đang ghép nội dung'
            elif any(word in name for word in ('generate', 'render', 'media')):
                message = 'Muse: đã nhận phản hồi tạo nội dung' if done else 'Muse: đang tạo nội dung'
            elif 'ffprobe' in args:
                message = 'Muse: đang kiểm tra tệp'
            elif any(word in name for word in ('search', 'memory', 'namespace')):
                message = 'Muse: đang chuẩn bị'
            else:
                message = 'Muse: đang xử lý'
            on_progress(message)

        def collect_tool_calls(node):
            # Only structured runtime calls, never assistant prose/JSON claims.
            if isinstance(node, dict):
                event = node.get("event") or node.get("event_name") or node.get("type")
                if event == "delta.presentation":
                    # Presentation data describes outputs, not native tool execution.
                    return
                if event in native_tool_events:
                    payload = node.get("payload") if isinstance(node.get("payload"), dict) else node
                    call_id = payload.get("tool_id") or payload.get("message_id") or node.get("message_id")
                    if isinstance(call_id, str) and call_id:
                        previous = collected_tool_calls.get(call_id, {})
                        request = payload.get("request", previous.get("request", {}))
                        if isinstance(request, str):
                            try:
                                request = json.loads(request)
                            except ValueError:
                                request = {}
                        if not isinstance(request, dict):
                            request = {}
                        arguments = request.get("metadata", request)
                        collected_tool_calls[call_id] = {
                            "id": call_id, "name": payload.get("name") or previous.get("name"),
                            "tool_type": payload.get("tool_type") or previous.get("tool_type", ""),
                            "request": request, "arguments": arguments if isinstance(arguments, dict) else {},
                            "uploaded_files": previous.get("uploaded_files", dict(getattr(self, "_uploaded_files", {})))}
                        if event in ("delta.tool_done", "tool_call.completed") and "result" in payload:
                            collected_tool_results[call_id] = payload["result"]
                        report_tool_progress(call_id, event)
                calls = node.get("tool_calls", [])
                if isinstance(calls, list):
                    for call in calls:
                        if (isinstance(call, dict) and isinstance(call.get("id"), str) and call["id"]
                                and isinstance(call.get("function"), dict)):
                            function = call["function"]
                            arguments = function.get("arguments")
                            if isinstance(arguments, str):
                                try:
                                    arguments = json.loads(arguments)
                                except ValueError:
                                    continue
                            if isinstance(arguments, dict):
                                previous = collected_tool_calls.get(call["id"], {})
                                collected_tool_calls[call["id"]] = {
                                    "id": call["id"], "name": function.get("name"), "arguments": arguments,
                                    "uploaded_files": previous.get("uploaded_files", dict(getattr(self, "_uploaded_files", {})))}
                                # Keep upload provenance when later turns reattach the same local files.
                if node.get("role") == "tool" and node.get("tool_call_id") and "content" in node:
                    collected_tool_results[node["tool_call_id"]] = node["content"]
                for value in node.values():
                    if isinstance(value, (dict, list)):
                        collect_tool_calls(value)
            elif isinstance(node, list):
                for item in node:
                    collect_tool_calls(item)

        def collect_paths(payload):
            if isinstance(payload, list):
                for event in payload:
                    collect_paths(event)
                return
            if not isinstance(payload, dict):
                return
            collect_tool_calls(payload)
            event_name = payload.get("event") or payload.get("event_name") or payload.get("type")
            sources = []
            if payload.get("role") == "tool":
                sources.append(payload.get("content"))
            elif event_name in native_tool_events:
                body = payload.get("payload") if isinstance(payload.get("payload"), dict) else payload
                sources.append(body.get("result") if isinstance(body, dict) else None)
            else:
                sources.append(payload)
            for source in sources:
                for path in extract_paths(source):
                    key = self.normalize_workspace_raw_path(path)[0] or path
                    if key not in baseline_videos and key not in collected_norm_keys and key not in getattr(self, "_input_media_paths", set()):
                        collected_norm_keys.add(key)
                        collected_video_paths.append(path)

        active_session_id: Optional[str] = session_id
        if new_chat and not active_session_id:
            active_session_id = str(uuid.uuid4())
        if new_chat:
            self._bound_chat_session = None
        elif getattr(self, "_bound_chat_session", None) not in (None, active_session_id):
            raise ValueError("Continuation session differs from the bound chat")
        if not isinstance(active_session_id, str) or not active_session_id.strip():
            raise ValueError("A dedicated chat session_id is required")
        self.active_session_id = active_session_id
        claim = getattr(self, "claim_session", None)
        if claim is not None:
            claim(active_session_id)

        loop = asyncio.get_running_loop()
        done_future: asyncio.Future = loop.create_future()
        collected_video_paths: List[str] = []
        collected_norm_keys: set = set()
        assistant_text_parts: List[str] = []
        streamed_text_by_id: Dict[str, List[str]] = {}
        last_message_id: Optional[str] = None
        previous_ids = set(getattr(self, "_completed_video_turn_ids", set()))
        baseline_events = set()
        baseline_videos = set()

        def history_events(history):
            body, envelope = history, []
            for key in ("data", "result"):
                if isinstance(body, dict) and isinstance(body.get(key), dict):
                    body = body[key]
                    envelope.append(key)
            if not in_scope(history, scoped_history=True):
                return []
            events = body.get("chat_events") if isinstance(body, dict) else None
            rows = [event for event in events if isinstance(event, dict)] if isinstance(events, list) else []
            counts = {}
            for event in rows:
                name = event.get("event_name") or event.get("event") or event.get("role") or "unknown"
                name = str(name)[:100]
                counts[name] = counts.get(name, 0) + 1
            runtime_diagnostics["history"] = {
                "envelope": envelope, "keys": sorted(body)[:20] if isinstance(body, dict) else [],
                "event_counts": counts, "rows": len(rows)}
            return rows

        def is_assistant(event):
            return event.get("role") == "assistant" or event.get("event_name") == "message.assistant"

        def assistant_text(event):
            payload = event.get("payload")
            payload = payload if isinstance(payload, dict) else {}
            # Display text may be a truncated preview; prefer the full raw message.
            return next((value for value in (event.get("text"), payload.get("text"),
                                             event.get("display_text"), payload.get("display_text"))
                         if isinstance(value, str) and value.strip()), None)

        def in_scope(event, *, scoped_history=False):
            nodes = [event]
            sids, lanes = set(), set()
            for node in nodes:
                for key in ("session_id",):
                    if isinstance(node.get(key), str) and node[key]:
                        sids.add(node[key])
                for key in ("stream_lane", "transcript_surface"):
                    if isinstance(node.get(key), str):
                        lanes.add(node[key])
                nodes.extend(node[key] for key in ("payload", "data", "result") if isinstance(node.get(key), dict))
            if "subagent" in lanes or any(sid != active_session_id for sid in sids):
                return False
            # Unscoped account broadcasts are not evidence; thread history is explicitly requested by ID.
            return bool(sids) or scoped_history

        seen_stream_events = set()

        def event_key(event):
            return event.get("message_id") or json.dumps(event, sort_keys=True, ensure_ascii=False)

        retrieval = getattr(self, "_media_retrieval_state", {})
        resume_retrieval = (not send_prompt or retrieval_only) and retrieval.get("session_id") == active_session_id and retrieval.get("media_kind") == media_kind
        returned_message_id = retrieval.get("message_id") if resume_retrieval else None
        if resume_retrieval:
            baseline_events.update(retrieval["baseline_events"])
            baseline_videos.update(retrieval["baseline_videos"])
            if media_kind == "video":
                baseline_videos.update(getattr(self, "_completed_media_paths", set()))
            previous_ids = set(retrieval["previous_ids"])
            collected_tool_calls.update(retrieval["tool_calls"])
            collected_tool_results.update(retrieval["tool_results"])
        draft = active_session_id is not None and active_session_id == getattr(self, "_draft_session_id", None)
        if retrieval_only and (not resume_retrieval or file_paths or image_paths):
            raise ValueError("Artifact retrieval requires the original media turn and no new uploads")
        if not new_chat and send_prompt and not draft and not resume_retrieval:
            if not active_session_id:
                raise ValueError("Continuation requires session_id")
            baseline = await self.get_chat_history(session_id=active_session_id)
            for event in history_events(baseline):
                if isinstance(event, dict):
                    baseline_events.add(event_key(event))
                    if event.get("message_id"):
                        previous_ids.add(event["message_id"])
            baseline_videos.update(self.normalize_workspace_raw_path(p)[0] or p for p in extract_paths(baseline))
            baseline_videos.update(getattr(self, "_completed_media_paths", set()))
        elif not resume_retrieval:
            baseline_videos.update(getattr(self, "_completed_media_paths", set()))
        if media_kind == "image":
            baseline_videos.update(getattr(self, "_input_media_paths", set()))
            self._input_image_names = getattr(self, "_input_image_names", set()) | {
                os.path.basename(p) for p in (image_paths or []) + (file_paths or [])}

        history_status = None

        def current_history(history):
            nonlocal history_status
            events = [event for event in history_events(history)
                      if (is_assistant(event) or event.get("role") == "tool"
                          or event.get("event_name") in native_tool_events + ("delta.presentation",))
                      and in_scope(event, scoped_history=True)
                      and event_key(event) not in baseline_events
                      and (event.get("message_id") not in previous_ids
                           or (not send_prompt and event.get("message_id") == returned_message_id))]
            latest = next((event for event in reversed(events) if is_assistant(event)), {})
            payload = latest.get("payload")
            history_status = latest.get("status") or (payload.get("status") if isinstance(payload, dict) else None)
            return [event for event in events
                    if event.get("event_name") in native_tool_events + ("delta.presentation",)
                    or (event.get("status") or (event.get("payload", {}).get("status")
                        if isinstance(event.get("payload"), dict) else None)) not in ("running", "pending", "streaming")]

        artifact_grace = {"since": None}

        def completion_ready(status=None, text=None):
            if status in ("failed", "error", "blocked", "cancelled"):
                return True
            if no_video_response and status in ("completed", "done"):
                return True
            if text is None:
                text = "\n".join(("".join(assistant_text_parts), "".join(streamed_text_by_id.get(last_message_id, []))))
            if terminal_text and terminal_text(text):
                return True
            if expected_text_end and expected_text_end not in text:
                return False
            # Message completion is not render completion; a download needs an artifact.
            if not output_mp4_path or collected_video_paths:
                return True
            if media_kind != "image":
                return False
            # Muse sends a short preamble message before it invokes the image tool, so a
            # finished message is not a finished render. Keep waiting for the artifact, but
            # stop once the turn has reported a terminal status for the grace period.
            if status not in ("completed", "done"):
                return False
            now = time.monotonic()
            if artifact_grace["since"] is None:
                artifact_grace["since"] = now
                return False
            return now - artifact_grace["since"] >= getattr(self, "_artifact_grace", 150.0)

        def _collect_stream_event(record: Dict[str, Any]) -> None:
            nonlocal last_message_id
            if not isinstance(record, dict):
                return
            ev_name = record.get("event") or record.get("event_name") or record.get("type")
            counts = runtime_diagnostics["stream_events"]
            name = str(ev_name)[:100]
            counts[name] = counts.get(name, 0) + 1
            payload = record.get("payload") if isinstance(record.get("payload"), dict) else record
            if not in_scope(record):
                return
            mid = payload.get("message_id") or record.get("message_id")
            if mid in previous_ids:
                return
            if not new_chat and not mid and last_message_id is None and ev_name != "delta.presentation":
                return
            seq = record.get("seq", payload.get("seq", payload.get("chat_event_seq")))
            if type(seq) is int:
                key = (ev_name, mid, seq)
                if key in seen_stream_events:
                    return
                seen_stream_events.add(key)
            if ev_name == "delta.presentation":
                collect_paths(dict(record, event=ev_name))
            elif ev_name in ("message.assistant", "delta.message_done"):
                collect_tool_calls(payload)
                collect_paths(record)
            elif ev_name == "message.tool":
                collect_paths(dict(payload, role="tool"))
            elif ev_name in native_tool_events:
                collect_paths(dict(record, event=ev_name))
            if ((not send_prompt or output_mp4_path) and collected_video_paths
                    and not done_future.done() and completion_ready()):
                done_future.set_result({"status": "completed", "message_id": mid or last_message_id})

            if ev_name == "delta.message_start":
                mid = payload.get("message_id")
                if isinstance(mid, str) and mid:
                    last_message_id = mid
            elif ev_name == "delta.text_append":
                lane = payload.get("stream_lane") or payload.get("transcript_surface")
                if lane != "subagent":
                    txt = payload.get("text") or payload.get("delta") or ""
                    if isinstance(txt, str) and txt:
                        assistant_text_parts.append(txt)
                        text_id = mid or last_message_id
                        if isinstance(text_id, str) and text_id:
                            streamed_text_by_id.setdefault(text_id, []).append(txt)
                            if (expected_text_end and expected_text_end in "".join(streamed_text_by_id[text_id])
                                    and not done_future.done()
                                    and completion_ready(text="".join(streamed_text_by_id[text_id]))):
                                done_future.set_result({"status": "completed", "message_id": text_id})
            elif ev_name == "message.assistant":
                text = assistant_text(record)
                if isinstance(text, str) and text:
                    streamed = "".join(assistant_text_parts)
                    if not (streamed.startswith(text) and len(streamed) > len(text)):
                        assistant_text_parts[:] = [text]
            elif ev_name == "delta.message_done":
                lane = payload.get("stream_lane") or payload.get("transcript_surface")
                if lane == "subagent":
                    return
                mid = payload.get("message_id")
                if isinstance(mid, str) and mid:
                    last_message_id = mid
                text = assistant_text(payload) or "".join(streamed_text_by_id.get(mid or last_message_id, [])) or "".join(assistant_text_parts)
                if not done_future.done() and completion_ready(payload.get("status"), text):
                    done_future.set_result(payload)

        def _on_stream_event(record):
            try:
                _collect_stream_event(record)
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                record_error("stream_collector", exc)

        self._event_listeners.append(_on_stream_event)

        def receive_stopped(task):
            if not done_future.done():
                done_future.set_exception(ConnectionError("Muse connection closed while waiting for media"))

        receive_task = getattr(self, "_recv_task", None)
        if receive_task is not None:
            receive_task.add_done_callback(receive_stopped)

        chat_ready = not send_prompt

        async def _keepalive_loop() -> None:
            nonlocal last_message_id
            while not done_future.done():
                await asyncio.sleep(15.0)
                if done_future.done():
                    break
                if muse_http_client is not None:
                    try:
                        await asyncio.to_thread(muse_http_client.wake_vm)
                        await asyncio.to_thread(muse_http_client.get_vm_session, "live")
                        await asyncio.to_thread(muse_http_client.check_auth)
                    except Exception:
                        pass
                # Do not poll a draft before its chat identity is acknowledged.
                if not chat_ready:
                    continue
                # Also poll thread chat.history in case any delta frame raced with thread subscription
                try:
                    hist = await self.get_chat_history(session_id=active_session_id)
                    events = current_history(hist)
                    collect_paths(events)
                    if ((not send_prompt or output_mp4_path) and collected_video_paths
                            and not done_future.done() and completion_ready()):
                        done_future.set_result({"status": "completed", "message_id": last_message_id})
                    if events:
                        for ev in reversed(events):
                            if is_assistant(ev) and assistant_text(ev):
                                last_message_id = ev.get("message_id") or last_message_id
                                text = str(assistant_text(ev))
                                streamed = "".join(streamed_text_by_id.get(last_message_id, []))
                                assistant_text_parts[:] = [streamed if len(streamed) > len(text) else text]
                                if not done_future.done() and completion_ready(history_status):
                                    done_future.set_result({"status": history_status or "completed", "message_id": last_message_id})
                                break
                except Exception as exc:
                    record_error("history_poll", exc)
                    if isinstance(exc, ConnectionError) or "ConnectionClosed" in type(exc).__name__:
                        if not done_future.done():
                            done_future.set_exception(exc)
                        return

        keepalive_task = asyncio.create_task(_keepalive_loop())
        try:
            if on_progress:
                if not send_prompt:
                    on_progress("Đang chờ ảnh khung mẫu trong cùng phiên Muse; không gửi lệnh tạo mới…" if media_kind == "image" else
                                "Đang chờ file video trong cùng phiên Muse; không gửi lệnh tạo mới…")
                elif image_paths:
                    total_kb = sum(os.path.getsize(p) for p in image_paths if os.path.exists(p)) // 1024
                    on_progress(f"Đang tải {len(image_paths)} ảnh tham chiếu ({total_kb} KB) và gửi kịch bản lên Muse…")
                else:
                    on_progress("Đang gửi kịch bản lên Muse…")
            # 1. Send POST /chat/stream with the fresh session_id first (creates the thread on the VM)
            stream_ack = await self.send_chat_message(
                prompt,
                image_paths=image_paths,
                session_id=active_session_id,
                file_paths=file_paths,
            ) if send_prompt else {}
            if send_prompt:
                ack = stream_ack
                for key in ("data", "result", "payload"):
                    if isinstance(ack, dict) and isinstance(ack.get(key), dict):
                        ack = ack[key]
                ack_sid = ack.get("session_id") if isinstance(ack, dict) else None
                fresh_chat = new_chat or draft
                if fresh_chat and (not isinstance(ack_sid, str) or not ack_sid.strip()):
                    raise ValueError("Muse did not acknowledge a dedicated chat; refusing continuation")
                if isinstance(ack_sid, str) and ack_sid.strip():
                    if (getattr(self, "_bound_chat_session", None) or not fresh_chat) and ack_sid != active_session_id:
                        raise ValueError("Muse changed the bound chat session; refusing cross-job continuation")
                    if claim is not None:
                        claim(ack_sid)
                    active_session_id = ack_sid
                    self.active_session_id = active_session_id
                self._bound_chat_session = active_session_id
                self._draft_session_id = None
                chat_ready = True
            if on_progress and send_prompt:
                if image_paths:
                    on_progress(f"Đã tải lên {len(image_paths)} ảnh tham chiếu thành công; Muse đang tạo video…")
                else:
                    on_progress("Đã gửi yêu cầu; Muse đang tạo khung mẫu…" if media_kind == "image" else
                                "Đang tạo video...")
            # 2. Immediately subscribe to the newly created thread session_id (matches aV(g) in Bundle 456)
            if active_session_id:
                try:
                    await self.subscribe_chat(session_id=active_session_id)
                except Exception as exc:
                    record_error("chat_subscribe", exc)
                    if isinstance(exc, ConnectionError) or "ConnectionClosed" in type(exc).__name__:
                        raise
            if not send_prompt:
                try:
                    events = current_history(await self.get_chat_history(session_id=active_session_id))
                    collect_paths(events)
                    for event in reversed(events):
                        if is_assistant(event) and assistant_text(event):
                            assistant_text_parts[:] = [str(assistant_text(event))]
                            last_message_id = event.get("message_id") or last_message_id
                            break
                    if ((collected_video_paths or assistant_text_parts) and not done_future.done()
                            and history_status in ('completed', 'done', 'failed', 'error', 'blocked', 'cancelled')
                            and completion_ready(history_status)):
                        done_future.set_result({"status": history_status or "completed", "message_id": last_message_id})
                except Exception as exc:
                    record_error("history_initial", exc)
            try:
                wait_deadline = time.monotonic() + timeout
                while True:
                    remaining = wait_deadline - time.monotonic()
                    if remaining <= 0:
                        raise asyncio.TimeoutError()
                    try:
                        done_payload = await asyncio.wait_for(asyncio.shield(done_future), timeout=min(15.0, remaining))
                        break
                    except asyncio.TimeoutError:
                        # An image turn that reported completion without attaching anything
                        # must expire on its own clock: chat history may never mention an
                        # artifact, so waiting for another event would burn the whole budget.
                        if (artifact_grace["since"] is not None and not collected_video_paths
                                and media_kind == "image" and output_mp4_path
                                and time.monotonic() - artifact_grace["since"] >= getattr(self, "_artifact_grace", 150.0)):
                            done_payload = {"status": "completed", "message_id": last_message_id}
                            break
                        if not active_session_id:
                            continue
                        try:
                            history = await asyncio.wait_for(self.get_chat_history(session_id=active_session_id),
                                                             timeout=min(10.0, max(0.1, wait_deadline - time.monotonic())))
                            events = current_history(history)
                            collect_paths(events)
                            if history_status in ('completed', 'done', 'failed', 'error', 'blocked', 'cancelled'):
                                for event in reversed(events):
                                    if is_assistant(event) and assistant_text(event):
                                        assistant_text_parts[:] = [str(assistant_text(event))]
                                        last_message_id = event.get('message_id') or last_message_id
                                        break
                                if not completion_ready(history_status):
                                    continue
                                done_payload = {'status': history_status, 'message_id': last_message_id}
                                break
                        except MuseChatHistoryError as exc:
                            record_error('history_progress', exc)
                            if on_progress:
                                on_progress("Muse chưa trả lịch sử chat; đang thử đọc lại cùng phiên…")
                        except (TimeoutError, ConnectionError) as exc:
                            record_error('history_progress', exc)
            except asyncio.TimeoutError:
                if not collected_video_paths and active_session_id:
                    try:
                        events = current_history(await self.get_chat_history(session_id=active_session_id))
                        collect_paths(events)
                    except Exception as exc:
                        record_error("history_timeout", exc)
                if not collected_video_paths:
                    raise
                done_payload = {"status": "completed", "message_id": last_message_id}
        finally:
            # Keep the original turn boundary even when waiting times out or disconnects.
            self._media_retrieval_state = {
                "session_id": active_session_id, "media_kind": media_kind, "message_id": last_message_id,
                "baseline_events": set(baseline_events), "baseline_videos": set(baseline_videos),
                "previous_ids": set(previous_ids), "tool_calls": dict(collected_tool_calls),
                "tool_results": dict(collected_tool_results),
                "input_image_fingerprints": retrieval.get("input_image_fingerprints", ()) if resume_retrieval else ()}
            if receive_task is not None:
                receive_task.remove_done_callback(receive_stopped)
            keepalive_task.cancel()
            await asyncio.gather(keepalive_task, return_exceptions=True)
            if not done_future.done():
                done_future.cancel()
            elif not done_future.cancelled():
                done_future.exception()
            if _on_stream_event in self._event_listeners:
                self._event_listeners.remove(_on_stream_event)

        # Recover final text as well as media; always re-check history because a
        # finished video may arrive after the first done event or only in history.
        # Never reuse an earlier turn's artifacts.
        try:
            deadline_poll = time.monotonic() + min(20.0, max(0.0, timeout - 1.0))
            while time.monotonic() < deadline_poll:
                events = current_history(await self.get_chat_history(session_id=active_session_id))
                collect_paths(events)

                for event in reversed(events):
                    if is_assistant(event) and assistant_text(event):
                        text = str(assistant_text(event))
                        message_id = event.get("message_id")
                        streamed = "".join(assistant_text_parts)
                        same_message = bool(message_id) and message_id == last_message_id
                        if not (same_message and streamed.startswith(text) and len(streamed) > len(text)):
                            assistant_text_parts[:] = [text]
                        last_message_id = message_id or last_message_id
                        break
                if ((collected_video_paths and assistant_text_parts)
                        or (assistant_text_parts and (not output_mp4_path or no_video_response))
                        or (terminal_text and terminal_text("".join(assistant_text_parts)))
                        or done_payload.get("status") in ("failed", "error", "blocked", "cancelled")):
                    break
                await asyncio.sleep(5.0)
        except Exception as exc:
            record_error("history_final", exc)
        streamed_text = "".join(streamed_text_by_id.get(last_message_id, []))
        history_text = "".join(assistant_text_parts)
        # Only reconcile the same message; never borrow a longer reply from an earlier turn.
        use_stream = bool(streamed_text) and len(streamed_text) > len(history_text)
        runtime_diagnostics["response_text"] = {
            "message_id": last_message_id, "stream_chars": len(streamed_text),
            "collected_chars": len(history_text), "selected": "stream" if use_stream else "collected"}
        if use_stream:
            assistant_text_parts[:] = [streamed_text]
        self._media_retrieval_state = {
            "session_id": active_session_id, "media_kind": media_kind, "message_id": last_message_id,
            "baseline_events": set(baseline_events), "baseline_videos": set(baseline_videos),
            "previous_ids": set(previous_ids), "tool_calls": dict(collected_tool_calls),
            "tool_results": dict(collected_tool_results)}
        saved_files: List[str] = []
        saved_paths: List[str] = []
        missing_video_paths: List[str] = []
        input_fingerprints = set(retrieval.get("input_image_fingerprints", ())) if resume_retrieval else set()
        sample_fingerprints = set()
        if media_kind == "image":
            from PIL import Image, ImageOps
            for path in (image_paths or []) + (file_paths or []):
                if os.path.splitext(path)[1].lower() in (".png", ".jpg", ".jpeg", ".webp"):
                    with Image.open(path) as source:
                        normalized = ImageOps.exif_transpose(source).convert("RGB")
                        input_fingerprints.add((normalized.size, hashlib.sha256(normalized.tobytes()).digest()))
            self._media_retrieval_state["input_image_fingerprints"] = input_fingerprints
            suffix = ".png"
        else:
            suffix = ".mp4"
        if collected_video_paths and output_mp4_path:
            # Open a dedicated media channel (like WS 558 in HAR) if muse_http_client is provided,
            # or download directly on the current Noise WebSocket connection.
            media_client = self
            opened_separate_media_ws = False
            if muse_http_client is not None and muse_http_client.gateway_init is not None:
                try:
                    media_ws_url = muse_http_client.build_noise_ws_url(
                        request_id="job-" + str(getattr(self, "_bound_chat_session", "media")) + "-media")
                    media_client = MuseNoiseWebSocketClient(media_ws_url)
                    await media_client.connect()
                    opened_separate_media_ws = True
                except Exception:
                    media_client = self

            try:
                for idx, remote_video_path in enumerate(collected_video_paths):
                    if media_kind == "image":
                        remote_name = self.normalize_workspace_raw_path(remote_video_path)[0].rsplit("/", 1)[-1]
                        if remote_name in getattr(self, "_input_image_names", set()):
                            continue
                    if media_kind == 'video':
                        with tempfile.TemporaryDirectory(prefix='muse-generated-') as temporary:
                            downloaded = os.path.join(temporary, 'video.mp4')
                            try:
                                try:
                                    with open(downloaded, 'wb') as stream:
                                        await media_client.download_raw_file_to(remote_video_path, stream)
                                except Exception:
                                    if not opened_separate_media_ws or media_client is self:
                                        raise
                                    with open(downloaded, 'wb') as stream:
                                        await self.download_raw_file_to(remote_video_path, stream)
                            except MuseMediaError as exc:
                                if exc.status != 404:
                                    raise
                                missing_video_paths.append(remote_video_path)
                                continue
                            with open(downloaded, 'rb') as stream:
                                header = stream.read(12)
                                stream.seek(0)
                                digest = hashlib.file_digest(stream, 'sha256').digest()
                            if header[4:8] != b'ftyp' and not header.startswith(b'\x1a\x45\xdf\xa3'):
                                continue
                            fingerprints = getattr(self, '_video_fingerprints', {})
                            key = (active_session_id, os.path.dirname(os.path.abspath(output_mp4_path)), digest)
                            target_path = fingerprints.get(key)
                            if not target_path or not os.path.isfile(target_path):
                                target_path = (output_mp4_path if not saved_files
                                               else f'{os.path.splitext(output_mp4_path)[0]}_{len(saved_files) + 1}.mp4')
                                shutil.move(downloaded, target_path)
                                fingerprints[key] = target_path
                                self._video_fingerprints = fingerprints
                            if target_path not in saved_files:
                                saved_files.append(target_path)
                                saved_paths.append(remote_video_path)
                        continue
                    try:
                        video_bytes = await media_client.download_raw_file(remote_video_path, timeout=180.0)
                    except Exception:
                        if opened_separate_media_ws and media_client is not self:
                            video_bytes = await self.download_raw_file(remote_video_path, timeout=180.0)
                        else:
                            raise
                    if media_kind == "image":
                        import io
                        from PIL import Image, ImageOps
                        with Image.open(io.BytesIO(video_bytes)) as sample:
                            if sample.format not in ("PNG", "JPEG", "WEBP") or sample.width * sample.height > 36_000_000:
                                raise ValueError("Invalid generated sample image")
                            if len(video_bytes) > 20 * 1024 * 1024:
                                raise ValueError("Generated sample exceeds 20 MiB")
                            sample.load()
                            normalized = ImageOps.exif_transpose(sample).convert("RGB")
                            fingerprint = (normalized.size, hashlib.sha256(normalized.tobytes()).digest())
                            if fingerprint in sample_fingerprints or fingerprint in input_fingerprints:
                                continue
                            if normalized.width < 256 or normalized.height < 256:
                                raise ValueError("Generated sample resolution is too small")
                            sample_fingerprints.add(fingerprint)
                            buffer = io.BytesIO()
                            normalized.save(buffer, "PNG")
                            video_bytes = buffer.getvalue()
                    target_path = (
                        output_mp4_path
                        if not saved_files
                        else f"{os.path.splitext(output_mp4_path)[0]}_{len(saved_files) + 1}{suffix}"
                    )
                    with open(target_path, "wb") as f:
                        f.write(video_bytes)
                    saved_files.append(target_path)
                    saved_paths.append(remote_video_path)
            finally:
                if opened_separate_media_ws:
                    await media_client.close()

        if missing_video_paths:
            runtime_diagnostics['missing_video_paths'] = missing_video_paths
            if not saved_files:
                raise MuseMediaError(404)
        if last_message_id and saved_files:
            self._completed_video_turn_ids = previous_ids | {last_message_id}
        self._completed_media_paths = getattr(self, "_completed_media_paths", set()) | {
            self.normalize_workspace_raw_path(path)[0] or path for path in saved_paths}
        return {
            "session_id": active_session_id,
            "stream_ack": stream_ack,
            "message_id": last_message_id,
            "status": (done_payload.get("status") if done_payload.get("status") in ("failed", "error", "blocked", "cancelled")
                       else history_status or done_payload.get("status") or "completed"),
            "text": "".join(assistant_text_parts),
            "video_paths": (saved_paths if output_mp4_path else collected_video_paths) if media_kind == "video" else [],
            "image_paths": (saved_paths if output_mp4_path else collected_video_paths) if media_kind == "image" else [],
            "tool_calls": [dict(call, result=collected_tool_results.get(call["id"]))
                           for call in collected_tool_calls.values()],
            "uploaded_files": dict(getattr(self, "_uploaded_files", {})),
            "runtime_diagnostics": runtime_diagnostics,
            "saved_files": saved_files,
        }

    async def close(self) -> None:
        if self._recv_task:
            self._recv_task.cancel()
        if self.ws:
            await self.ws.close()


# ============================================================================
# 7. Self-Test & HAR Verification Suite
# ============================================================================

def verify_against_har(har_path: str) -> None:
    """
    Verifies all parsers, URL builders, and Noise_XX_25519_AESGCM_SHA256 + Protobuf
    framing against the actual captured entries in HTTPToolkit_2026-10-22_08-22.har.
    """
    print(f"[*] Loading HAR file: {har_path}")
    with open(har_path, "r", encoding="utf-8") as f:
        har = json.load(f)
    entries = har["log"]["entries"]
    print(f"[+] Loaded {len(entries)} HAR entries.")

    # 1. Verify OTP extraction from generator.email HTML (Entries 150, 237)
    inbox_html_150 = entries[150]["response"]["content"]["text"]
    inbox_html_237 = entries[237]["response"]["content"]["text"]
    otp_150 = GeneratorEmailClient.extract_otp_from_html(inbox_html_150)
    otp_237 = GeneratorEmailClient.extract_otp_from_html(inbox_html_237)
    sent_otp_body = json.loads(entries[369]["request"]["postData"]["text"])
    assert otp_150 == "063876" == otp_237 == sent_otp_body["otp_code"]
    print(f"[+] Verified generator.email OTP extraction: {otp_150} (matches Entry 369 confirm-otp)")

    # 2. Verify __HATCH_GATEWAY_INIT__ extraction from Entry 397 & Entry 507 (GET https://muse.ai/)
    home_html_397 = entries[397]["response"]["content"]["text"]
    gw_init_397 = MuseClient.parse_gateway_init_from_html(home_html_397)
    assert gw_init_397 is not None
    assert gw_init_397.vm_name == "aab7e350-e7bd-4e91-9ec4-62747f6bf881"

    home_html_507 = entries[507]["response"]["content"]["text"]
    gw_init_507 = MuseClient.parse_gateway_init_from_html(home_html_507)
    assert gw_init_507 is not None
    assert gw_init_507.vm_name == "aab7e350-e7bd-4e91-9ec4-62747f6bf881"
    assert gw_init_507.auth_token.startswith("s0:eyJ0eXAiOiJKV1QiLCJhbGciOiJFZERTQSI")
    assert gw_init_507.noise_notary_token.startswith("endorsement.v1.")
    print(f"[+] Verified __HATCH_GATEWAY_INIT__ parser: vm_id={gw_init_507.vm_name}")

    # 3. Verify WebSocket URL builder matches Entry 531 (which uses Entry 507 gateway init)
    client = MuseClient()
    client.gateway_init = gw_init_507
    built_ws = client.build_noise_ws_url(request_id="7cb08dae-bd75-43f2-9cb7-57a970175722")
    har_ws_531 = entries[531]["request"]["url"]
    p_built = urllib.parse.parse_qs(urllib.parse.urlparse(built_ws).query)
    p_har = urllib.parse.parse_qs(urllib.parse.urlparse(har_ws_531).query)
    assert p_built["vm_id"] == p_har["vm_id"]
    assert p_built["auth_token"] == p_har["auth_token"]
    assert p_built["notary_token"] == p_har["notary_token"]
    assert p_built["app_id"] == p_har["app_id"] == ["hatch-web"]
    assert p_built["request_id"] == p_har["request_id"]
    print("[+] Verified Noise WebSocket URL builder matches Entry 531 (exact match on all query params)")

    # 4. Verify Noise_XX_25519_AESGCM_SHA256 Message 1 structure against Entry 531 WS frame 0
    ws_msgs_531 = entries[531]["_webSocketMessages"]
    har_msg1 = base64.b64decode(ws_msgs_531[0]["data"])
    assert len(har_msg1) == 66
    # First 32 bytes = ephemeral X25519 pubkey, next 34 bytes = protobuf {1: 32-byte nonce}
    assert har_msg1[32:34] == b"\x0a\x20"
    print(f"[+] Verified HAR WS Message 1 wire format: {len(har_msg1)} bytes (32B pubkey + 0x0a20 + 32B nonce)")

    # 5. Verify full end-to-end Noise_XX_25519_AESGCM_SHA256 handshake + NoiseTransport framing
    init = NoiseXXInitiator()
    resp_sym = SymmetricState()

    msg1 = init.write_message_1(encode_noise_client_nonce_msg1(secrets.token_bytes(32)))
    assert len(msg1) == 66

    # Simulate responder (Server) processing msg1 and producing msg2 (166 bytes as in HAR)
    re_c = msg1[:32]
    resp_sym.mix_hash(re_c)
    _ = resp_sym.decrypt_and_hash(msg1[32:])

    s_e_priv = X25519PrivateKey.generate()
    s_e_pub = s_e_priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    s_s_priv = X25519PrivateKey.generate()
    s_s_pub = s_s_priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)

    resp_sym.mix_hash(s_e_pub)
    resp_sym.mix_key(s_e_priv.exchange(X25519PublicKey.from_public_bytes(re_c)))
    enc_s_s = resp_sym.encrypt_and_hash(s_s_pub)
    resp_sym.mix_key(s_s_priv.exchange(X25519PublicKey.from_public_bytes(re_c)))
    fake_attestation = secrets.token_bytes(70)  # 32 + 48 + (70+16) = 166 bytes, matching HAR!
    enc_att = resp_sym.encrypt_and_hash(fake_attestation)
    msg2 = s_e_pub + enc_s_s + enc_att
    assert len(msg2) == 166

    dec_att = init.read_message_2(msg2)
    assert dec_att == fake_attestation
    assert init.rs_pub == s_s_pub

    msg3 = init.write_message_3(b"")
    assert len(msg3) == 64  # Matches HAR WS frame 2 (64 bytes)!

    # Responder reads msg3
    c_s_pub = resp_sym.decrypt_and_hash(msg3[:48])
    resp_sym.mix_key(s_e_priv.exchange(X25519PublicKey.from_public_bytes(c_s_pub)))
    payload3 = resp_sym.decrypt_and_hash(msg3[48:])
    assert payload3 == b""

    c_send, c_recv = init.split()
    s_recv, s_send = resp_sym.split()

    c_transport = NoiseTransport(c_send, c_recv)
    s_transport = NoiseTransport(s_send, s_recv)

    # Test encrypting an HTTP request on client and decrypting on server, and vice versa
    sid, frames = c_transport.encrypt_http_request(
        "POST", "/chat/stream", body=json.dumps({"items": [{"type": "text", "text": "Hello"}]}).encode()
    )
    assert sid == 1 and len(frames) == 1

    # Server sends back a ServiceResponse wrapping an ApplicationResponse
    app_resp_pb = (
        pb_field_varint(1, 200)
        + pb_field_bytes(2, encode_header("content-type", "application/json"))
        + pb_field_bytes(3, b'{"ok":true,"result":{"message_id":"msg_123"}}')
        + pb_field_varint(4, 1)
    )
    sf_resp_pb = pb_field_varint(1, sid) + pb_field_bytes(3, app_resp_pb)
    svc_resp_pb = pb_field_bytes(1, sf_resp_pb)
    tf_resp_pb = encode_noise_transport_frame(999, 0, 1, svc_resp_pb)
    enc_srv_frame = s_send.encrypt_with_ad(b"", tf_resp_pb)

    decoded = c_transport.decrypt_frame(enc_srv_frame)
    assert decoded is not None
    assert decoded.stream_id == 1
    assert decoded.kind == "response"
    assert decoded.status == 200
    assert json.loads(decoded.body.decode())["result"]["message_id"] == "msg_123"
    print("[+] Verified Noise_XX_25519_AESGCM_SHA256 handshake (66B -> 166B -> 64B) & Protobuf transport framing!")

    # 6. Verify video widget / resource path extraction & fs.raw path normalization
    sample_done_event = {
        "type": "event",
        "event": "delta.message_done",
        "payload": {
            "message_id": "assistant-msg-a508db1d-e0c7-4436-b691-b6529b63b119",
            "status": "completed",
            "widgets": [
                {
                    "widget_id": "widget-ae81f2aa-4f90-5f52-9791-3aec7aaf42ba",
                    "kind": "video",
                    "data": {
                        "videos": [
                            {
                                "path": "sandbox://workspace/outputs/muse_spark_video_1.mp4",
                                "label": "muse_spark_video_1.mp4",
                                "mime": "video/mp4",
                                "missing": False,
                            }
                        ]
                    },
                }
            ],
            "resources": [
                {
                    "kind": "video",
                    "uri": "sandbox://workspace/outputs/muse_spark_video_1.mp4",
                    "mime_type": "video/mp4",
                }
            ],
        },
    }
    extracted_paths = MuseNoiseWebSocketClient.extract_video_paths_from_payload(sample_done_event)
    assert extracted_paths == ["sandbox://workspace/outputs/muse_spark_video_1.mp4"]
    raw_path, q_params = MuseNoiseWebSocketClient.normalize_workspace_raw_path(extracted_paths[0])
    assert raw_path == "workspace/outputs/muse_spark_video_1.mp4" and q_params == {}
    print(f"[+] Verified video widget/resource path extraction & fs.raw path normalization: /fs/raw/{raw_path}")


DEFAULT_LONG_VIDEO_PROMPT = (
    "Tạo một video điện ảnh chất lượng cao dài 10 giây (10s cinematic 4K, 60fps): "
    "Một chú mèo lông vàng cam mắt xanh ngọc đang thong thả bước đi uyển chuyển trong 10 giây trên con phố cổ lát đá cuội "
    "dưới cơn mưa phùn nhẹ lúc hoàng hôn. Ánh đèn neon ấm áp từ những quán cà phê nhỏ hai bên đường phản chiếu "
    "lung linh trên các vũng nước mưa, từng giọt mưa rơi nhẹ làm gợn sóng mặt nước. "
    "Góc máy thấp (low-angle tracking shot) di chuyển mượt mà theo bước chân của chú mèo suốt 10 giây, "
    "hiệu ứng xóa phông chiều sâu trường ảnh (shallow depth of field, bokeh mượt mà), "
    "ánh sáng volumetric huyền ảo, chi tiết bộ lông ướt nhẹ sống động và chân thực."
)


def run_full_flow_interactive(
    email: str,
    prompt: Optional[str] = None,
    image_paths: Optional[List[str]] = None,
    output_mp4: str = "generated_video.mp4",
    fresh_login: bool = False,
    new_chat: bool = True,
    session_id: Optional[str] = None,
) -> None:
    """
    Execute the complete end-to-end pipeline from Login -> VM Wake -> Noise WebSocket
    -> New Chat Thread -> Video Generation -> Downloading the generated `.mp4` file:
      1. AYMH redirect cycle (`muse.ai` -> `auth.muse.ai` -> `facebook.com` -> `instagram.com` -> `auth.meta.com`)
      2. Native auth restart & OTP request (`/api/auth/native/restart`, `/api/auth/native/send-otp`)
      3. Automatic 6-digit OTP polling from `generator.email` & `/api/auth/native/confirm-otp`
      4. Meta OIDC session bootstrap (`auth.meta.com/hatch/session/bootstrap/`) & `__HATCH_GATEWAY_INIT__` extraction
      5. Hatch VM wake & session readiness check (`/api/hatch/vm/wake`, `/api/session?vm_state=live`, `/api/auth/check`)
      6. Noise_XX_25519_AESGCM_SHA256 WebSocket connection (`wss://hatch.metaaivm.com/v1/noise`) +
         New Chat initialization (`onboarding.pages.start`, `client.register_capabilities`, `chat.subscribe` with fresh `session_id`)
      7. Video generation in New Chat via `POST /chat/stream` + `.mp4` binary download via `GET /fs/raw/{*path}`
    """
    muse = MuseClient()
    mail = GeneratorEmailClient()

    reused_session = False
    if not fresh_login and email.lower() != "auto" and muse.load_session():
        reused_session = True
        gw_init = muse.gateway_init
        assert gw_init is not None
        print(f"[1-5/7] Reused active authenticated session from muse_session.json (VM: {gw_init.vm_name})")

    if not reused_session:
        if not email or email.lower() == "auto":
            print("[0/7] Generating fresh temporary email on generator.email...")
            email = mail.generate_new_email()
            print(f"      Generated email: {email}")

        print(f"[1/7] Initializing AYMH redirect cycle on muse.ai...")
        final_url = muse.init_aymh_session()
        print(f"      Landed on: {final_url}")

        print(f"[2/7] Starting native auth flow (/api/auth/native/restart)...")
        restart_info = muse.restart_native_auth()
        print(f"      CSRF token: {muse.csrf_token} | flow_state: {restart_info.get('flow_state')}")

        # Snapshot any old OTP codes already in the inbox so we only accept the newly sent OTP
        existing_otps = set(mail.extract_all_otps_from_html(mail.open_inbox(email)))
        if existing_otps:
            print(f"      Ignoring pre-existing OTP(s) in {email}: {existing_otps}")

        print(f"[3/7] Requesting OTP for {email} (/api/auth/native/send-otp)...")
        muse.send_caa_event("contactpoint_page_shown", "contactpoint_page_interaction", "contactpoint")
        otp_req = muse.send_otp(email)
        print(f"      Response: {otp_req}")

        print(f"[4/7] Polling generator.email for new 6-digit OTP...")
        otp_code = mail.poll_for_otp(email, timeout_sec=60, ignore_codes=existing_otps)
        print(f"      Extracted OTP: {otp_code}")

        confirm_res = muse.confirm_otp(otp_code)
        print(f"      OTP confirmed! redirect_to={confirm_res.get('redirect_to')}")

        print(f"[5/7] Bootstrapping OIDC session on auth.meta.com...")
        gw_init = muse.bootstrap_meta_session()
        if not gw_init:
            raise RuntimeError("Failed to extract __HATCH_GATEWAY_INIT__ from muse.ai")
        print(f"      VM Assigned: {gw_init.vm_name} ({gw_init.gateway_url})")
        muse.save_session()

    print(f"[6/7] Waking VM & checking live session...")
    wake_res = muse.wake_vm()
    sess_res = muse.get_vm_session()
    auth_res = muse.check_auth()
    print(f"      Wake: {wake_res} | VM State: {sess_res.get('vm_state')} | Auth outcome: {auth_res.get('outcome')}")

    ws_url = muse.build_noise_ws_url()
    print(f"      Noise WebSocket URL ready: {ws_url[:90]}...")

    async def _ws_pipeline() -> None:
        ws_client = MuseNoiseWebSocketClient(
            ws_url,
            on_event=lambda ev: print(f"      [WS Event] {json.dumps(ev, ensure_ascii=False)[:160]}"),
        )
        await ws_client.connect()
        print("      [+] Noise_XX_25519_AESGCM_SHA256 WebSocket connected!")

        chat_session_id = session_id or (str(uuid.uuid4()) if new_chat else None)
        if chat_session_id:
            print(f"      [+] Created brand-new New Chat thread (session_id={chat_session_id})")

        init_res = await ws_client.initialize_session(new_chat=new_chat, session_id=chat_session_id)
        print(
            f"      [+] Initialized VM session (new_chat={new_chat}, session_id={init_res.get('session_id')}): "
            f"{list(init_res.keys())}"
        )

        if prompt:
            print(
                f"[7/7] Sending video generation prompt in New Chat ({len(prompt)} chars, "
                f"session_id={chat_session_id}): {prompt[:110]!r}... (images={image_paths or []})"
            )
            gen_res = await ws_client.generate_video(
                prompt=prompt,
                image_paths=image_paths,
                output_mp4_path=output_mp4,
                muse_http_client=muse,
                new_chat=new_chat,
                session_id=chat_session_id,
            )
            print(
                f"      [+] Generation finished! session_id={gen_res['session_id']} | "
                f"status={gen_res['status']} | message_id={gen_res['message_id']}"
            )
            print(f"      [+] Remote video paths: {gen_res['video_paths']}")
            print(f"      [+] Saved MP4 files: {gen_res['saved_files']}")
        else:
            print("[7/7] No --prompt specified; session initialized and ready.")

        await ws_client.close()

    asyncio.run(_ws_pipeline())


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Muse.ai End-to-End Client (Login -> Noise_XX WebSocket -> New Chat Video Generation -> MP4 Download)"
    )
    parser.add_argument(
        "--verify-har",
        action="store_true",
        help="Run offline verification against the HAR file instead of live execution",
    )
    parser.add_argument(
        "--har",
        default="",
        help="Path to HAR file for offline verification",
    )
    parser.add_argument(
        "--email",
        default=None,
        help="Generator.email address",
    )
    parser.add_argument(
        "--fresh-login",
        action="store_true",
        help="Force a fresh OTP login instead of reusing muse_session.json",
    )
    parser.add_argument(
        "--continue-main-chat",
        action="store_true",
        help="Append to the main chat history instead of starting a fresh New Chat thread (default: New Chat)",
    )
    parser.add_argument(
        "--session-id",
        help="Explicit chat thread session_id (UUIDv4) to use; defaults to a newly generated UUIDv4 for New Chat",
    )
    parser.add_argument(
        "--prompt",
        default=DEFAULT_LONG_VIDEO_PROMPT,
        help="Prompt text to send for video generation after login",
    )
    parser.add_argument(
        "--prompt-file",
        help="Path to a UTF-8 text file containing a long video generation prompt",
    )
    parser.add_argument(
        "--image",
        action="append",
        dest="images",
        help="Optional path(s) to reference image(s) to attach to the video prompt (can be passed multiple times)",
    )
    parser.add_argument(
        "--output",
        default="generated_video_10s_newchat.mp4",
        help="Output file path for the downloaded .mp4 video (default: generated_video_10s_newchat.mp4)",
    )
    args = parser.parse_args()

    if args.verify_har:
        verify_against_har(args.har)
    else:
        final_prompt = args.prompt
        if args.prompt_file:
            with open(args.prompt_file, "r", encoding="utf-8") as pf:
                final_prompt = pf.read()
        run_full_flow_interactive(
            email=args.email,
            prompt=final_prompt,
            image_paths=args.images,
            output_mp4=args.output,
            fresh_login=args.fresh_login,
            new_chat=not args.continue_main_chat,
            session_id=args.session_id,
        )
