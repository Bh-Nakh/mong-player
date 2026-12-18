"""헤더가 비표준인 AVI(H.264)를 원본 수정·복사 없이 재생하게 한다.

PotEncoder 등이 만든 일부 AVI 는 프레임이 표준 방식(4바이트 길이 + NAL)인데 헤더에는 표준 avcC 상자 없이
[2바이트 길이][SPS][2바이트 길이][PPS] 만 들어 있다. ffmpeg 디코더는 첫 바이트가 1 이 아니면 프레임을 시작 코드
방식으로 읽으려 해서 영상이 한 프레임도 나오지 않는다 (소리만 난다).

헤더의 그 부분을 표준 avcC 로 고쳐 쓰고, 늘어난 만큼 헤더 뒤 JUNK 여백을 줄여 파일 크기와 나머지 위치를 그대로 둔다.
고친 헤더 + 원본 나머지를 mpv 에 가상 스트림(mongavi://)으로 넘기므로 원본은 건드리지 않는다.

확장자는 .avi 인데 속은 ASF(WMV) 인 PotEncoder 파일도 같은 문제가 있다 — ASF 영상 스트림의 BITMAPINFOHEADER 뒤를
avcC 로 고치고, 늘어난 만큼 헤더 안 Padding 객체를 줄여 헤더 길이를 그대로 둔다.
"""
import os
import struct
import uuid
from urllib.parse import quote, unquote

SCHEME = "mongavi"
_HEAD_MAX = 256 * 1024
_AVC1 = (b"avc1", b"AVC1")
_EXTS = (".avi", ".wmv", ".asf")


def _guid(s):
    return uuid.UUID(s).bytes_le


_ASF_HEADER = _guid("75B22630-668E-11CF-A6D9-00AA0062CE6C")
_ASF_FILE_PROPS = _guid("8CABDCA1-A947-11CF-8EE4-00C00C205365")
_ASF_STREAM_PROPS = _guid("B7DC0791-A9B7-11CF-8EE6-00C00C205365")
_ASF_VIDEO = _guid("BC19EFC0-5B4D-11CF-A8FD-00805F5C442B")
_ASF_PADDING = _guid("1806D474-CADF-4509-A4BA-9AABCB96AAE8")
_ASF_DATA = _guid("75B22636-668E-11CF-A6D9-00AA0062CE6C")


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
    """고친 헤더 바이트(= 원본의 같은 길이 앞부분을 대신함)를 돌려준다. 고칠 필요가 없거나 못 고치면 None.
    확장자가 .avi 여도 속은 ASF(WMV) 인 파일이 있어 내용으로 구분한다."""
    if os.path.splitext(path)[1].lower() not in _EXTS:
        return None
    try:
        with open(path, "rb") as f:
            buf = f.read(_HEAD_MAX)
    except OSError:
        return None
    if buf[:16] == _ASF_HEADER:
        try:
            return _asf_patch(buf)
        except (struct.error, IndexError, ValueError):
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


def _vlen(buf, p, kind):
    """ASF 가변 길이 필드(0=없음, 1=1, 2=2, 3=4바이트) → (값, 다음 위치)."""
    if kind == 0:
        return 0, p
    fmt, n = {1: ("<B", 1), 2: ("<H", 2), 3: ("<I", 4)}[kind]
    return struct.unpack_from(fmt, buf, p)[0], p + n


def _asf_first_frame(buf, data_obj, pkt_size, stream):
    """ASF 데이터에서 stream 의 첫 프레임(미디어 객체 맨 앞) 조각 → (프레임 크기, 조각 바이트). 못 찾으면 None."""
    pkt = data_obj + 50
    for _ in range(64):
        if pkt + pkt_size > len(buf):
            return None
        p, end = pkt, pkt + pkt_size
        ec = buf[p]
        if ec & 0x80:
            if ec & 0x60:                                 # 오류 정정 데이터 길이 형식이 표준과 다름
                return None
            p += 1 + (ec & 0x0F)
        ltf, pf = buf[p], buf[p + 1]
        p += 2
        plen, p = _vlen(buf, p, (ltf >> 5) & 3)
        _, p = _vlen(buf, p, (ltf >> 1) & 3)              # sequence
        pad, p = _vlen(buf, p, (ltf >> 3) & 3)
        p += 6                                            # send time + duration
        if plen:
            end = pkt + plen
        end -= pad
        count, pl_kind = 1, 0
        if ltf & 1:
            count, pl_kind = buf[p] & 0x3F, (buf[p] >> 6) & 3
            p += 1
        for _ in range(count):
            sn = buf[p] & 0x7F
            p += 1
            _, p = _vlen(buf, p, (pf >> 4) & 3)           # media object number
            off, p = _vlen(buf, p, (pf >> 2) & 3)
            rep, p = _vlen(buf, p, pf & 3)
            if rep == 1:                                  # 압축 조각 — 판단하지 않음
                return None
            obj_size = struct.unpack_from("<I", buf, p)[0] if rep >= 8 else 0
            p += rep
            if ltf & 1:
                n, p = _vlen(buf, p, pl_kind)
            else:
                n = end - p
            if sn == stream and off == 0 and n >= 5:
                return obj_size, buf[p:p + n]
            p += n
        pkt += pkt_size
    return None


def _asf_length_prefixed(frame_size, part):
    """프레임이 4바이트 길이 접두(AVCC)인지. 시작 코드면 False. 조각이 프레임 일부면 보이는 데까지만 본다."""
    if part[:3] == b"\x00\x00\x01" or part[:4] == b"\x00\x00\x00\x01":
        return False
    total = frame_size or len(part)
    q = 0
    while q + 5 <= len(part):
        n = struct.unpack_from(">I", part, q)[0]
        if n == 0 or q + 4 + n > total or part[q + 4] & 0x80:      # 길이가 프레임을 넘거나 NAL 금지 비트
            return False
        q += 4 + n
    return q > 0 and (q >= len(part) or q == total)


def _asf_patch(buf):
    """확장자와 상관없이 ASF(WMV) 인 파일. 영상 스트림의 BITMAPINFOHEADER 뒤 [2바이트 길이][SPS][PPS] 를
    표준 avcC 로 바꾸고, 늘어난 만큼 헤더 안 Padding 객체를 줄여 헤더 길이와 나머지 위치를 그대로 둔다."""
    hsize = struct.unpack_from("<Q", buf, 16)[0]
    if hsize + 50 > len(buf) or buf[hsize:hsize + 16] != _ASF_DATA:
        return None
    objs, p = [], 30
    while p + 24 <= hsize:
        size = struct.unpack_from("<Q", buf, p + 16)[0]
        if size < 24 or p + size > hsize:
            return None
        objs.append((buf[p:p + 16], p, size))
        p += size
    fprop = next((o for o in objs if o[0] == _ASF_FILE_PROPS), None)
    pad = next((o for o in objs if o[0] == _ASF_PADDING), None)
    if not fprop or not pad:
        return None
    min_pkt, max_pkt = struct.unpack_from("<II", buf, fprop[1] + 92)
    if min_pkt != max_pkt or not min_pkt:
        return None
    for g, o, size in objs:
        if g != _ASF_STREAM_PROPS or buf[o + 24:o + 40] != _ASF_VIDEO:
            continue
        ts = o + 78                                       # type-specific data
        stream = struct.unpack_from("<H", buf, o + 72)[0] & 0x7F
        fds = struct.unpack_from("<H", buf, ts + 9)[0]
        bi = ts + 11
        if fds <= 40 or buf[bi + 16:bi + 20] not in _AVC1 or bi + fds > o + size:
            return None
        extra = buf[bi + 40:bi + fds]
        if extra[:1] == b"\x01":                      # 이미 표준 avcC
            return None
        sets = _parse_param_sets(extra)
        first = _asf_first_frame(buf, hsize, min_pkt, stream)
        if not sets or not first or not _asf_length_prefixed(*first):
            return None
        avcc = _build_avcc(*sets)
        delta = len(avcc) - len(extra)
        if delta <= 0 or pad[2] - 24 < delta:
            return None                               # 여백이 모자라면 위치가 밀려 고칠 수 없다
        sp = bytearray(buf[o:bi + 40]) + avcc + buf[bi + fds:o + size]
        struct.pack_into("<Q", sp, 16, size + delta)                       # 객체 크기
        struct.pack_into("<I", sp, 64, struct.unpack_from("<I", sp, 64)[0] + delta)   # type-specific 길이
        struct.pack_into("<H", sp, 78 + 9, fds + delta)                    # format data size
        struct.pack_into("<I", sp, 78 + 11, fds + delta)                   # biSize
        new_pad = bytearray(_ASF_PADDING + struct.pack("<Q", pad[2] - delta) + b"\x00" * (pad[2] - 24 - delta))
        head = bytearray(buf[:30])
        for g2, o2, size2 in objs:
            head += sp if o2 == o else new_pad if o2 == pad[1] else buf[o2:o2 + size2]
        head += buf[p:hsize]
        return bytes(head) if len(head) == hsize else None
    return None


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
