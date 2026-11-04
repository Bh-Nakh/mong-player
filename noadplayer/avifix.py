"""헤더가 비표준인 AVI(H.264)를 원본 수정·복사 없이 재생하게 한다.

PotEncoder 등이 만든 일부 AVI 는 프레임이 표준 방식(4바이트 길이 + NAL)인데 헤더에는 표준 avcC 상자 없이
[2바이트 길이][SPS][2바이트 길이][PPS] 만 들어 있다. ffmpeg 디코더는 첫 바이트가 1 이 아니면 프레임을 시작 코드
방식으로 읽으려 해서 영상이 한 프레임도 나오지 않는다 (소리만 난다).

헤더의 그 부분을 표준 avcC 로 고쳐 쓰고, 늘어난 만큼 헤더 뒤 JUNK 여백을 줄여 파일 크기와 나머지 위치를 그대로 둔다.
고친 헤더 + 원본 나머지를 mpv 에 가상 스트림(mongavi://)으로 넘기므로 원본은 건드리지 않는다.
"""
import os
import struct
from urllib.parse import quote, unquote

SCHEME = "mongavi"
_HEAD_MAX = 256 * 1024
_AVC1 = (b"avc1", b"AVC1")


def uri_for(path):
    return f"{SCHEME}://{quote(os.path.abspath(path), safe='')}"


def path_of(uri):
    return unquote(uri[len(SCHEME) + 3:])


def _chunks(buf, start, end):
    """buf[start:end] 안의 (fourcc, 데이터 시작, 데이터 크기, 청크 끝) 을 차례로 준다 (LIST 는 안으로 들어가지 않음)."""
    p = start
    while p + 8 <= end:
        tag, size = buf[p:p + 4], struct.unpack_from("<I", buf, p + 4)[0]
        yield tag, p + 8, size, p + 8 + size + (size & 1)
        p += 8 + size + (size & 1)


def _parse_param_sets(extra):
    """[2바이트 길이][NAL]... → (SPS 목록, PPS 목록). 모양이 다르면 None."""
    sps, pps, p = [], [], 0
    while p + 2 <= len(extra):
        n = struct.unpack_from(">H", extra, p)[0]
        nal = extra[p + 2:p + 2 + n]
        if n < 4 or len(nal) != n:
            return None
        kind = nal[0] & 0x1F
        if kind not in (7, 8):
            return None
        (sps if kind == 7 else pps).append(nal)
        p += 2 + n
    return (sps, pps) if p == len(extra) and sps and pps and len(sps) < 32 and len(pps) < 256 else None


def _build_avcc(sps, pps):
    out = bytes([1, sps[0][1], sps[0][2], sps[0][3], 0xFF, 0xE0 | len(sps)])
    out += b"".join(struct.pack(">H", len(s)) + s for s in sps)
    out += bytes([len(pps)]) + b"".join(struct.pack(">H", len(s)) + s for s in pps)
    return out


def _frames_are_length_prefixed(buf, movi_data, end):
    """movi 안 첫 영상 프레임이 4바이트 길이 접두(AVCC)인지 본다. 시작 코드(Annex B)면 고칠 필요가 없다."""
    p, seen = movi_data + 4, 0                        # 'movi' 글자 다음부터
    while p + 8 <= end and seen < 200:
        tag, size = buf[p:p + 4], struct.unpack_from("<I", buf, p + 4)[0]
        if tag == b"LIST":
            p += 12
            continue
        if tag[2:] in (b"dc", b"db") and size >= 5:
            frame = buf[p + 8:p + 8 + size]
            if len(frame) < size:
                return None                           # 읽어 둔 범위를 넘어감 — 판단 못 함
            if frame[:3] == b"\x00\x00\x01" or frame[:4] == b"\x00\x00\x00\x01":
                return False
            q = 0
            while q + 4 <= len(frame):
                n = struct.unpack_from(">I", frame, q)[0]
                q += 4 + n
            return q == len(frame)
        p += 8 + size + (size & 1)
        seen += 1
    return None


def patched_header(path):
    """고친 헤더 바이트(= 원본의 맨 앞 movi 직전까지와 같은 길이)를 돌려준다. 고칠 필요가 없거나 못 고치면 None."""
    if os.path.splitext(path)[1].lower() != ".avi":
        return None
    try:
        with open(path, "rb") as f:
            buf = f.read(_HEAD_MAX)
    except OSError:
        return None
    if buf[:4] != b"RIFF" or buf[8:12] != b"AVI ":
        return None
    hdrl = junk = movi = None
    for tag, data, size, end in _chunks(buf, 12, len(buf)):
        if tag == b"LIST" and buf[data:data + 4] == b"hdrl":
            hdrl = (data - 8, end)
        elif tag == b"JUNK" and hdrl and not movi:
            junk = (data - 8, size, end)
        elif tag == b"LIST" and buf[data:data + 4] == b"movi":
            movi = data - 8
            break
    if not (hdrl and junk and movi and hdrl[1] <= junk[0] and junk[2] <= movi):
        return None
    strl_off = strf = None
    for tag, data, size, end in _chunks(buf, hdrl[0] + 12, hdrl[1]):
        if tag != b"LIST" or buf[data:data + 4] != b"strl":
            continue
        kids = list(_chunks(buf, data + 4, end))
        strh = next((k for k in kids if k[0] == b"strh"), None)
        sf = next((k for k in kids if k[0] == b"strf"), None)
        if strh and sf and buf[strh[1]:strh[1] + 4] == b"vids" and buf[strh[1] + 4:strh[1] + 8] in _AVC1:
            strl_off, strf = data - 8, sf
            break
    if not strf:
        return None
    _, sdata, ssize, send = strf
    if ssize <= 40 or buf[sdata + 16:sdata + 20] not in _AVC1:
        return None
    extra = buf[sdata + 40:sdata + ssize]
    if extra[:1] == b"\x01":                          # 이미 표준 avcC
        return None
    sets = _parse_param_sets(extra)
    if not sets or _frames_are_length_prefixed(buf, movi + 8, len(buf)) is not True:
        return None
    avcc = _build_avcc(*sets)
    new_size = 40 + len(avcc)
    delta = (8 + new_size + (new_size & 1)) - (8 + ssize + (ssize & 1))
    jstart, jsize, jend = junk
    if delta <= 0 or jsize < delta:
        return None                                   # 여백이 모자라면 위치가 밀려 고칠 수 없다
    head = bytearray(buf[:sdata - 8])
    head += b"strf" + struct.pack("<I", new_size) + buf[sdata:sdata + 40] + avcc + b"\x00" * (new_size & 1)
    struct.pack_into("<I", head, sdata, new_size)     # BITMAPINFOHEADER.biSize
    head += buf[send:jstart]
    new_jsize = jsize - delta
    head += b"JUNK" + struct.pack("<I", new_jsize) + b"\x00" * (new_jsize + (new_jsize & 1))
    head += buf[jend:movi]
    for off in (hdrl[0], strl_off):                   # 늘어난 만큼 hdrl·strl LIST 크기 보정
        struct.pack_into("<I", head, off + 4, struct.unpack_from("<I", head, off + 4)[0] + delta)
    return bytes(head) if len(head) == movi else None


class FixedStream:
    """mpv 스트림 프로토콜: 고친 헤더 + 원본 나머지."""

    def __init__(self, path, head):
        self._f = open(path, "rb")
        self._head = head
        self.size = os.path.getsize(path)
        self._pos = 0

    def read(self, n):
        h = len(self._head)
        if self._pos < h:
            data = self._head[self._pos:self._pos + n]
            if len(data) < n:                         # 헤더 끝을 넘어서 이어 읽기
                self._f.seek(self._pos + len(data))
                data += self._f.read(n - len(data))
        else:
            self._f.seek(self._pos)
            data = self._f.read(n)
        self._pos += len(data)
        return data

    def seek(self, pos):
        self._pos = max(0, min(pos, self.size))
        return self._pos

    def close(self):
        self._f.close()
