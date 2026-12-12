import os
import struct
import tempfile
import threading
import unittest

import clothscan
from clothscan import RAW_LEN, ROLL_LEN, SERVICE_LEN, inspect

FIXED = bytes((i * 37 + 11) % 256 for i in range(RAW_LEN))


def make_raw(seed):
    return bytes((seed * 131 + i * 17 + 5) % 256 for i in range(RAW_LEN))


def read_roll(path):
    with open(path, "rb") as f:
        blob = f.read()
    assert len(blob) == ROLL_LEN
    rev = struct.unpack(">Q", blob[:8])[0]
    raw = blob[8:8 + RAW_LEN]
    service = blob[8 + RAW_LEN:]
    return rev, raw, service


def regular_file_total(directory):
    total = 0
    for name in os.listdir(directory):
        p = os.path.join(directory, name)
        if os.path.isfile(p):
            total += os.path.getsize(p)
    return total


class BasicStationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_empty_station(self):
        with clothscan.open(self.tmp) as st:
            self.assertIsNone(st.current())
            self.assertIsNone(st.compact())
        self.assertEqual(os.listdir(self.tmp), [])

    def test_put_versions_and_current(self):
        st = clothscan.open(self.tmp)
        self.assertEqual(st.put(bytes(RAW_LEN)), 1)
        self.assertEqual(st.put(FIXED), 2)
        snap = st.current()
        self.assertEqual(snap[0], 2)
        self.assertEqual(snap[1], FIXED)
        self.assertEqual(snap[2], next(i for i, v in enumerate(FIXED) if v >= 128))

    def test_no_over_limit_point(self):
        st = clothscan.open(self.tmp)
        st.put(bytes([127] * RAW_LEN))
        self.assertIsNone(st.current()[2])

    def test_bad_length_keeps_state(self):
        st = clothscan.open(self.tmp)
        st.put(FIXED)
        for bad in (b"", b"x" * (RAW_LEN - 1), b"x" * (RAW_LEN + 1)):
            with self.assertRaises(ValueError):
                st.put(bad)
        rev, raw, _ = st.current()
        self.assertEqual(rev, 1)
        self.assertEqual(raw, FIXED)

    def test_reopen_keeps_latest(self):
        st = clothscan.open(self.tmp)
        st.put(make_raw(1))
        st.put(make_raw(2))
        st.close()
        st2 = clothscan.open(self.tmp)
        rev, raw, _ = st2.current()
        self.assertEqual(rev, 2)
        self.assertEqual(raw, make_raw(2))
        self.assertEqual(st2.put(make_raw(3)), 3)


class CompactTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_compact_layout_and_total(self):
        st = clothscan.open(self.tmp)
        st.put(make_raw(7))
        st.put(FIXED)
        rev = st.compact()
        self.assertEqual(rev, 2)
        self.assertEqual(regular_file_total(self.tmp), ROLL_LEN)
        names = os.listdir(self.tmp)
        self.assertEqual(names, ["roll"])
        r_rev, r_raw, r_service = read_roll(os.path.join(self.tmp, "roll"))
        self.assertEqual(r_rev, 2)
        self.assertEqual(r_raw, FIXED)
        self.assertEqual(r_service, clothscan.build_service(FIXED))

    def test_reopen_after_compact_continues_version(self):
        st = clothscan.open(self.tmp)
        st.put(FIXED)
        st.compact()
        st.put(make_raw(4))
        st.close()
        st2 = clothscan.open(self.tmp)
        rev, raw, _ = st2.current()
        self.assertEqual(rev, 2)
        self.assertEqual(raw, make_raw(4))
        self.assertEqual(st2.put(make_raw(5)), 3)
        st2.compact()
        self.assertEqual(regular_file_total(self.tmp), ROLL_LEN)

    def test_compact_twice_keeps_single_roll(self):
        st = clothscan.open(self.tmp)
        st.put(make_raw(1))
        st.compact()
        st.put(make_raw(2))
        st.put(make_raw(3))
        self.assertEqual(st.compact(), 3)
        self.assertEqual(regular_file_total(self.tmp), ROLL_LEN)
        st.close()
        st2 = clothscan.open(self.tmp)
        self.assertEqual(st2.current()[0], 3)


class HalfWrittenTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_half_written_pause_allows_concurrent_put(self):
        st = clothscan.open(self.tmp, half_written=self._on_pause)
        st.put(make_raw(1))  # v1 将被压实
        st.put(FIXED)        # v2 暂停期间现场签收下一幅
        self.paused = threading.Event()
        self.release = threading.Event()
        self.error = []

        def do_compact():
            try:
                self.compacted_rev = st.compact()
            except BaseException as exc:  # noqa: BLE001
                self.error.append(exc)

        t = threading.Thread(target=do_compact)
        t.start()
        self.assertTrue(self.paused.wait(5))

        # 暂停期间：下一幅可签收并读回新版。
        self.assertEqual(st.put(make_raw(9)), 3)
        rev, raw, _ = st.current()
        self.assertEqual(rev, 3)
        self.assertEqual(raw, make_raw(9))

        self.release.set()
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(self.error, [])
        self.assertEqual(self.compacted_rev, 2)  # 交出的仍是暂停时的版

        r_rev, r_raw, r_service = read_roll(os.path.join(self.tmp, "roll"))
        self.assertEqual(r_rev, 2)
        self.assertEqual(r_raw, FIXED)

        # 卷 + 日志共存；重开后最新版为 3。
        st.close()
        st2 = clothscan.open(self.tmp)
        rev, raw, _ = st2.current()
        self.assertEqual(rev, 3)
        self.assertEqual(raw, make_raw(9))
        self.assertEqual(st2.put(make_raw(10)), 4)

    def _on_pause(self):
        self.paused.set()
        self.release.wait(5)

    def test_half_written_sees_exact_half_on_disk(self):
        seen_sizes = []

        def hook():
            tmps = [n for n in os.listdir(self.tmp) if n.startswith(".roll.tmp.")]
            self.assertEqual(len(tmps), 1)
            seen_sizes.append(os.path.getsize(os.path.join(self.tmp, tmps[0])))

        st = clothscan.open(self.tmp, half_written=hook)
        st.put(FIXED)
        st.compact()
        # 8 字节版号 + 前 2048 原数字节，后 2048 与服务区尚未写入。
        self.assertEqual(seen_sizes, [8 + 2048])
        self.assertEqual(regular_file_total(self.tmp), ROLL_LEN)


class InspectTests(unittest.TestCase):
    def test_full_scan_roundtrip(self):
        raw = make_raw(6)
        service = clothscan.build_service(raw)
        rev, got, point = inspect(42, raw, service)
        self.assertEqual(rev, 42)
        self.assertEqual(got, raw)
        self.assertEqual(point, next(i for i, v in enumerate(raw) if v >= 128))

    def test_missing_byte_every_position(self):
        for seed in (0, 3, 12):
            raw = make_raw(seed)
            service = clothscan.build_service(raw)
            for pos in range(0, RAW_LEN, 137):
                scan = raw[:pos] + raw[pos + 1:]
                self.assertEqual(len(scan), RAW_LEN - 1)
                rev, got, point = inspect(9, scan, service)
                self.assertEqual(got, raw, f"seed={seed} pos={pos}")
                self.assertEqual(rev, 9)

    def test_missing_first_and_last(self):
        raw = FIXED
        service = clothscan.build_service(raw)
        self.assertEqual(inspect(1, raw[1:], service)[1], raw)
        self.assertEqual(inspect(1, raw[:-1], service)[1], raw)

    def test_spec_ab_scenario(self):
        # 甲幅：00 01 96 30 07 77 开头；乙幅：01 96 30 07 77 开头。
        a = bytes([0x00, 0x01, 0x96, 0x30, 0x07, 0x77]) + bytes(RAW_LEN - 6)
        b = bytes([0x01, 0x96, 0x30, 0x07, 0x77]) + bytes(RAW_LEN - 5)
        sa, sb = clothscan.build_service(a), clothscan.build_service(b)

        scan_a = a[1:]   # 甲卷漏读首点
        scan_b = b[:-1]  # 乙卷漏读末点（末点为零）
        self.assertEqual(scan_a, scan_b)  # 两次实读完全相同

        rev_a, raw_a, point_a = inspect(1, scan_a, sa)
        rev_b, raw_b, point_b = inspect(1, scan_b, sb)
        self.assertEqual(raw_a, a)
        self.assertEqual(raw_b, b)
        # 甲卷报第 2 点（零基下标 2），乙卷报第 1 点（零基下标 1）。
        self.assertEqual(point_a, 2)
        self.assertEqual(point_b, 1)

    def test_bad_inputs(self):
        raw = make_raw(2)
        service = clothscan.build_service(raw)
        with self.assertRaises(ValueError):
            inspect(1, b"x" * 10, service)
        with self.assertRaises(ValueError):
            inspect(1, raw, service[:-1] + bytes([service[-1] ^ 0xFF]))
        with self.assertRaises(ValueError):
            inspect(0, raw, service)
        # 完整走带但服务区被篡改。
        bad_service = bytes([service[0] ^ 0x01]) + service[1:]
        with self.assertRaises(ValueError):
            inspect(1, raw, bad_service)

    def test_roll_taken_away_is_self_sufficient(self):
        with tempfile.TemporaryDirectory() as d:
            st = clothscan.open(d)
            st.put(FIXED)
            st.compact()
            st.close()
            rev, raw, service = read_roll(os.path.join(d, "roll"))
        # 目录已带走，仅凭卷上三样输入即可复验。
        expected_point = next((i for i, v in enumerate(raw) if v >= 128), None)
        scan_full = raw
        scan_dropped = raw[:100] + raw[101:]
        self.assertEqual(inspect(rev, scan_full, service), (rev, raw, expected_point))
        self.assertEqual(inspect(rev, scan_dropped, service)[1], raw)


class CrashTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_torn_tail_record_is_dropped_whole(self):
        st = clothscan.open(self.tmp)
        st.put(make_raw(1))
        st.put(make_raw(2))
        st.close()
        journal = os.path.join(self.tmp, "journal")
        size = os.path.getsize(journal)
        with open(journal, "r+b") as f:
            f.truncate(size - 7)  # 强停留下半笔
        st2 = clothscan.open(self.tmp)
        rev, raw, _ = st2.current()
        self.assertEqual(rev, 1)  # 末笔整笔缺席
        self.assertEqual(raw, make_raw(1))
        self.assertEqual(st2.put(make_raw(3)), 2)
        # 重建后的日志再经强停重开，新签收必须完整保留。
        st2.put(make_raw(4))
        st2.close()
        st3 = clothscan.open(self.tmp)
        rev, raw, _ = st3.current()
        self.assertEqual((rev, raw), (3, make_raw(4)))
        st3.compact()
        self.assertEqual(regular_file_total(self.tmp), ROLL_LEN)

    def test_acknowledged_put_survives_reopen(self):
        st = clothscan.open(self.tmp)
        for s in range(5):
            st.put(make_raw(s))
        st.close()
        st2 = clothscan.open(self.tmp)
        rev, raw, _ = st2.current()
        self.assertEqual((rev, raw), (5, make_raw(4)))

    def test_interrupted_first_compact_leaves_no_roll(self):
        st = clothscan.open(self.tmp)
        st.put(FIXED)
        st.close()

        def boom():
            raise RuntimeError("simulated kill at half roll")

        st_hook = clothscan.open(self.tmp, half_written=boom)
        with self.assertRaises(RuntimeError):
            st_hook.compact()
        st_hook.close()
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "roll")))
        self.assertEqual(
            [n for n in os.listdir(self.tmp) if not n.startswith(".")], ["journal"]
        )
        # 重开：数据仍在，可重新压实。
        st2 = clothscan.open(self.tmp)
        self.assertEqual(st2.current()[0], 1)
        self.assertEqual(st2.compact(), 1)
        self.assertEqual(regular_file_total(self.tmp), ROLL_LEN)

    def test_interrupted_second_compact_keeps_previous_roll(self):
        st = clothscan.open(self.tmp)
        st.put(make_raw(1))
        st.compact()
        st.put(make_raw(2))

        # 模拟在半幅处被强停：临时卷残留、正式卷仍是上一次完整卷。
        tmp = os.path.join(self.tmp, ".roll.tmp.dead")
        with open(tmp, "wb") as f:
            f.write(b"\x00" * (8 + 2048))
        st2 = clothscan.open(self.tmp)  # 重开清理临时卷
        self.assertFalse(os.path.exists(tmp))
        rev, raw, _ = st2.current()
        self.assertEqual(rev, 2)  # 日志中的新签收保留
        r_rev, r_raw, _ = read_roll(os.path.join(self.tmp, "roll"))
        self.assertEqual((r_rev, r_raw), (1, make_raw(1)))
        self.assertEqual(st2.compact(), 2)

    def test_corrupted_roll_detected(self):
        st = clothscan.open(self.tmp)
        st.put(FIXED)
        st.compact()
        st.close()
        with open(os.path.join(self.tmp, "roll"), "r+b") as f:
            f.seek(100)
            f.write(b"\xff")
        with self.assertRaises(ValueError):
            clothscan.open(self.tmp)


class ThreadingTests(unittest.TestCase):
    def test_concurrent_puts(self):
        with tempfile.TemporaryDirectory() as d:
            st = clothscan.open(d)
            n_threads, per_thread = 8, 25
            errors = []

            def worker(tid):
                try:
                    for i in range(per_thread):
                        raw = bytes([tid, i % 256]) + bytes(RAW_LEN - 2)
                        st.put(raw)
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(t,)) for t in range(n_threads)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            self.assertEqual(errors, [])
            self.assertEqual(st.current()[0], n_threads * per_thread)
            st.compact()
            st.close()
            st2 = clothscan.open(d)
            self.assertEqual(st2.current()[0], n_threads * per_thread)
            self.assertEqual(
                sorted(os.listdir(d)),
                ["roll"],
            )


if __name__ == "__main__":
    unittest.main()
