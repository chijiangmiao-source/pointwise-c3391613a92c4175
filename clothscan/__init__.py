"""clothscan: 检布线采录与离站复验库。

采录进程用 :func:`open` 在一个目录上开空站或接续原站；同一 :class:`Station`
实例可被多个线程共享。每卷由 8 字节大端版号 + 4096 字节原数 + 16 字节
服务区组成（共 4120 字节）。离站读头走带即使漏掉任意一个字节，
:func:`inspect` 也能仅凭卷上版号、服务区和一次实读 bytes 恢复完整原数。
"""

from __future__ import annotations

import hashlib
import os
import struct
import threading
import zlib

_builtin_open = open

__all__ = ["open", "inspect", "Station"]

RAW_LEN = 4096
HALF_LEN = RAW_LEN // 2
SERVICE_LEN = 16
VERSION_LEN = 8
ROLL_LEN = VERSION_LEN + RAW_LEN + SERVICE_LEN  # 4120
_RECORD_LEN = 4 + 8 + 4 + RAW_LEN + 4  # 4116: magic|version|length|raw|crc32
_MAGIC = b"CSJ1"
_JOURNAL_NAME = "journal"
_ROLL_NAME = "roll"
_TMP_PREFIX = ".roll.tmp."
_MAX_VERSION = (1 << 64) - 1

# 服务区布局（共 16 字节）：
#   [0]      全部原数字节之和的低 8 位：漏读时唯一确定漏掉的字节值；
#   [1:9]    61 位素数域上的多项式指纹：每个候选漏点位置可 O(1) 验算；
#   [9:16]   BLAKE2b 截断摘要（7 字节）：确认唯一命中并校验完整走带。
_FIELD_P = (1 << 61) - 1
_FIELD_G = 987_654_321
_FP_LEN = 8
_BLAKE_LEN = 7


def _fingerprint(raw: bytes) -> int:
    """fp(raw) = Σ raw[i] · g^i (mod p)，i 从零基点号起。"""
    acc = 0
    power = 1
    p = _FIELD_P
    g = _FIELD_G
    for value in raw:
        acc = (acc + value * power) % p
        power = (power * g) % p
    return acc


def build_service(raw: bytes) -> bytes:
    """由原数生成 16 字节服务区。"""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != RAW_LEN:
        raise ValueError("raw must be %d bytes" % RAW_LEN)
    checksum = sum(raw) & 0xFF
    fp = _fingerprint(raw).to_bytes(_FP_LEN, "big")
    digest = hashlib.blake2b(raw, digest_size=_BLAKE_LEN).digest()
    return bytes([checksum]) + fp + digest


def _first_over_limit(raw: bytes):
    for i, value in enumerate(raw):
        if value >= 128:
            return i
    return None


def inspect(rev, scan, service):
    """离站复验：仅凭版号、一次走带实读 bytes 和服务区还原完整三元组。

    走带可能完整（4096 字节），也可能在任意位置漏掉恰好一个字节
    （4095 字节，无缺位标记）。返回 ``(版号, 完整原数, 零基点号)``，
    其中点号为首个值 >= 128 的零基下标，无超限点时为 ``None``。
    输入无法通过服务区校验时抛出 :class:`ValueError`。
    """
    if isinstance(rev, bool) or not isinstance(rev, int):
        raise ValueError("rev must be an integer version number")
    if rev < 1 or rev > _MAX_VERSION:
        raise ValueError("rev out of unsigned 64-bit range")
    if not isinstance(scan, (bytes, bytearray)):
        raise ValueError("scan must be bytes")
    if not isinstance(service, (bytes, bytearray)) or len(service) != SERVICE_LEN:
        raise ValueError("service must be %d bytes" % SERVICE_LEN)

    scan = bytes(scan)
    service = bytes(service)
    checksum = service[0]

    if len(scan) == RAW_LEN:
        raw = scan
        if build_service(raw) != service:
            raise ValueError("scan does not match service area")
    elif len(scan) == RAW_LEN - 1:
        # 漏掉的字节值由求和校验位唯一确定（模 256 下 v 唯一）。
        missing = (checksum - (sum(scan) & 0xFF)) & 0xFF
        target_fp = int.from_bytes(service[1:1 + _FP_LEN], "big")
        target_digest = service[1 + _FP_LEN:]

        # fp(原数) 与漏点位置 k 的关系（g 为素数域基）：
        #   fp = Σ_{j<k} s[j]g^j + v·g^k + g·Σ_{j>=k} s[j]g^j
        # 前后缀各做一次线性预处理，即可对每个候选位置 O(1) 验算。
        p, g = _FIELD_P, _FIELD_G
        powers = [1] * RAW_LEN
        for i in range(1, RAW_LEN):
            powers[i] = (powers[i - 1] * g) % p
        prefix = [0] * (RAW_LEN)  # prefix[k] = Σ_{j<k} scan[j]g^j
        for j, value in enumerate(scan):
            prefix[j + 1] = (prefix[j] + value * powers[j]) % p
        suffix = [0] * (RAW_LEN)  # suffix[k] = Σ_{j>=k} scan[j]g^j
        for j in range(len(scan) - 1, -1, -1):
            suffix[j] = (suffix[j + 1] + scan[j] * powers[j]) % p

        raw = None
        for k in range(RAW_LEN):
            candidate_fp = (
                prefix[k] + missing * powers[k] + g * suffix[k]
            ) % p
            if candidate_fp != target_fp:
                continue
            candidate = scan[:k] + bytes([missing]) + scan[k:]
            if hashlib.blake2b(candidate, digest_size=_BLAKE_LEN).digest() == target_digest:
                raw = candidate
                break
        if raw is None:
            raise ValueError("no insertion position matches the service area")
    else:
        raise ValueError("scan length must be %d or %d" % (RAW_LEN, RAW_LEN - 1))

    return rev, raw, _first_over_limit(raw)


def _fsync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def open(directory, *, half_written=None):  # noqa: A001 - 题目指定的库 API
    """打开采录站：目录为空时开空站，有原站数据时接续。

    ``half_written`` 为可选的无参回调；本次 :meth:`Station.compact`
    在前 2048 个原数字节已落盘、后 2048 个尚未写入时调用它，用于在
    实卷上复现半幅停机位置。
    """
    return Station(directory, half_written=half_written)


class Station:
    """线程安全的采录站句柄。"""

    def __init__(self, directory, *, half_written=None):
        self._dir = os.fspath(directory)
        if half_written is not None and not callable(half_written):
            raise ValueError("half_written must be a callable taking no arguments")
        self._hook = half_written
        self._lock = threading.RLock()
        self._version = 0
        self._raw = None
        self._journal_fd = None
        self._tmp_seq = 0
        self._journal_complete = True  # 已确认日志末尾为完整记录
        os.makedirs(self._dir, exist_ok=True)
        self._recover()

    # ------------------------------------------------------------------
    # 恢复
    # ------------------------------------------------------------------
    def _recover(self) -> None:
        roll_path = os.path.join(self._dir, _ROLL_NAME)
        journal_path = os.path.join(self._dir, _JOURNAL_NAME)

        # 清理上次压实中断留下的临时卷。
        for name in os.listdir(self._dir):
            if name.startswith(_TMP_PREFIX):
                os.unlink(os.path.join(self._dir, name))
        if os.listdir(self._dir):
            _fsync_dir(self._dir)

        if os.path.exists(roll_path):
            with _builtin_open(roll_path, "rb") as f:
                blob = f.read()
            if len(blob) != ROLL_LEN:
                raise ValueError("roll file is corrupted: length %d" % len(blob))
            self._version = struct.unpack(">Q", blob[:VERSION_LEN])[0]
            self._raw = blob[VERSION_LEN:VERSION_LEN + RAW_LEN]
            if blob[VERSION_LEN + RAW_LEN:] != build_service(self._raw):
                raise ValueError("roll file is corrupted: service area mismatch")

        if os.path.exists(journal_path):
            with _builtin_open(journal_path, "rb") as f:
                data = f.read()
            valid_len = 0
            offset = 0
            while offset + _RECORD_LEN <= len(data):
                record = data[offset:offset + _RECORD_LEN]
                magic = record[:4]
                length = struct.unpack(">I", record[12:16])[0]
                stored_crc = struct.unpack(">I", record[_RECORD_LEN - 4:])[0]
                if (magic != _MAGIC or length != RAW_LEN
                        or zlib.crc32(record[:_RECORD_LEN - 4]) != stored_crc):
                    break
                version = struct.unpack(">Q", record[4:12])[0]
                # 卷已包含的旧版签收直接跳过；只接续更晚的版号。
                if version > self._version:
                    self._version = version
                    self._raw = bytes(record[16:16 + RAW_LEN])
                valid_len = offset + _RECORD_LEN
                offset = valid_len
            # 强停可能留下半笔：整笔缺席，截掉残尾。
            self._journal_complete = True
            if valid_len != len(data):
                with _builtin_open(journal_path, "r+b") as f:
                    f.truncate(valid_len)
                    f.flush()
                    os.fsync(f.fileno())
                self._journal_complete = False  # 下次 append 前需先 O_TRUNC 重建

    # ------------------------------------------------------------------
    # 采录 API
    # ------------------------------------------------------------------
    def put(self, raw):
        """签收一幅按点位排列的 4096 字节原数，返回从 1 起递增的版号。

        长度不符抛 :class:`ValueError`，且版号与已存原数保持不变。
        记录 fsync 落盘后才返回，保证强停后最新已回执签收不丢。
        """
        if not isinstance(raw, (bytes, bytearray)):
            raise ValueError("raw must be %d bytes" % RAW_LEN)
        if len(raw) != RAW_LEN:
            raise ValueError("raw length must be %d, got %d" % (RAW_LEN, len(raw)))
        raw = bytes(raw)
        with self._lock:
            if self._version >= _MAX_VERSION:
                raise OverflowError("unsigned 64-bit version exhausted")
            version = self._version + 1
            payload = (
                _MAGIC
                + struct.pack(">Q", version)
                + struct.pack(">I", RAW_LEN)
                + raw
            )
            record = payload + struct.pack(">I", zlib.crc32(payload) & 0xFFFFFFFF)
            if self._journal_fd is None:
                existed = os.path.exists(os.path.join(self._dir, _JOURNAL_NAME))
                # 恢复时若截过残尾，用 O_TRUNC 重建干净日志，避免 append 到
                # 被截断文件可能产生的尺寸歧义。
                flags = os.O_WRONLY | os.O_CREAT | (
                    os.O_APPEND if self._journal_complete else os.O_TRUNC
                )
                fd = os.open(os.path.join(self._dir, _JOURNAL_NAME), flags, 0o644)
                if not existed:
                    _fsync_dir(self._dir)
                self._journal_fd = fd
                self._journal_complete = True
            _write_all(self._journal_fd, record)
            os.fsync(self._journal_fd)
            self._version = version
            self._raw = raw
            return version

    def current(self):
        """返回同一时点的 ``(版号, 完整原数, 零基点号)`` 快照。

        没有首个值 >= 128 的点时点号为 ``None``；空站返回 ``None``。
        """
        with self._lock:
            if self._raw is None:
                return None
            return self._version, self._raw, _first_over_limit(self._raw)

    def compact(self):
        """把当前版交成单幅卷并返回所交版号；空站返回 ``None``。

        卷文件依次为 8 字节大端版号、4096 字节原数、16 字节服务区。
        写到原数半幅处会触发 ``half_written`` 回调；回调期间不持锁，
        其他线程可继续签收并读回新版，但最终交出的仍是暂停时快照版。
        """
        with self._lock:
            if self._raw is None:
                return None
            snapshot_version = self._version
            snapshot_raw = self._raw
            self._tmp_seq += 1
            tmp_name = "%s%d.%d" % (_TMP_PREFIX, os.getpid(), self._tmp_seq)
            tmp_path = os.path.join(self._dir, tmp_name)
            roll_path = os.path.join(self._dir, _ROLL_NAME)
            journal_path = os.path.join(self._dir, _JOURNAL_NAME)
            hook = self._hook

            # 先把可能存在的日志 fd 关掉，避免压实期间其他线程把签收写进
            # 即将被替换的旧 inode；锁内完成整个卷与日志的切换。
            if self._journal_fd is not None:
                os.close(self._journal_fd)
                self._journal_fd = None

            header = struct.pack(">Q", snapshot_version)
            service = build_service(snapshot_raw)
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            try:
                # 8 字节版号 + 前 2048 个原数字节；此后回调可见半幅停机位置。
                _write_all(fd, header)
                _write_all(fd, snapshot_raw[:HALF_LEN])
                os.fsync(fd)
                if hook is not None:
                    # 唯一的锁释放点：放行前现场可继续签收下一幅；
                    # 此期间不触碰任何文件描述符，回锁后统一处理新签收。
                    self._lock.release()
                    try:
                        hook()
                    finally:
                        self._lock.acquire()
                _write_all(fd, snapshot_raw[HALF_LEN:])
                _write_all(fd, service)
                os.fsync(fd)
            except BaseException:
                os.close(fd)
                try:
                    os.unlink(tmp_path)
                except FileNotFoundError:
                    pass
                # 旧日志文件未被改动；下次 put 重新打开干净的 O_APPEND fd。
                self._journal_complete = True
                raise
            os.close(fd)

            os.rename(tmp_path, roll_path)
            _fsync_dir(self._dir)

            # 日志只保留快照之后的签收；没有则整卷成为唯一普通文件。
            kept = bytearray()
            if os.path.exists(journal_path):
                with _builtin_open(journal_path, "rb") as f:
                    data = f.read()
                offset = 0
                while offset + _RECORD_LEN <= len(data):
                    record = data[offset:offset + _RECORD_LEN]
                    magic = record[:4]
                    length = struct.unpack(">I", record[12:16])[0]
                    stored_crc = struct.unpack(">I", record[_RECORD_LEN - 4:])[0]
                    if (magic != _MAGIC or length != RAW_LEN
                            or zlib.crc32(record[:_RECORD_LEN - 4]) != stored_crc):
                        break
                    rec_version = struct.unpack(">Q", record[4:12])[0]
                    if rec_version > snapshot_version:
                        kept.extend(record)
                    offset += _RECORD_LEN

            if kept:
                fdj = os.open(journal_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
                try:
                    _write_all(fdj, bytes(kept))
                    os.fsync(fdj)
                finally:
                    os.close(fdj)
                self._journal_fd = os.open(
                    journal_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644
                )
            else:
                if os.path.exists(journal_path):
                    os.unlink(journal_path)
            _fsync_dir(self._dir)
            return snapshot_version

    def close(self) -> None:
        with self._lock:
            if self._journal_fd is not None:
                os.close(self._journal_fd)
                self._journal_fd = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
