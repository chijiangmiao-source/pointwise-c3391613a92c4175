import os
import random
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import clothscan
from clothscan import RAW_LEN, ROLL_LEN


def test_full_position_matrix():
    random.seed(20261212)
    for trial in range(4):
        raw = bytes(random.randrange(256) for _ in range(RAW_LEN))
        svc = clothscan.build_service(raw)
        assert clothscan.inspect(7, raw, svc)[1] == raw
        for pos in range(RAW_LEN):
            scan = raw[:pos] + raw[pos + 1:]
            rev, got, point = clothscan.inspect(7, scan, svc)
            assert got == raw, (trial, pos)
            expect = next((i for i, v in enumerate(raw) if v >= 128), None)
            assert point == expect
    for raw in (bytes(RAW_LEN), b"\xff" * RAW_LEN,
                bytes([200]) + bytes(RAW_LEN - 1),
                bytes(RAW_LEN - 1) + bytes([200])):
        svc = clothscan.build_service(raw)
        for pos in range(0, RAW_LEN, 97):
            assert clothscan.inspect(1, raw[:pos] + raw[pos + 1:], svc)[1] == raw
    print("全位置恢复矩阵: 4 组 x 4096 位置 + 特殊结构  通过")


def test_concurrent_compact_writers():
    d = tempfile.mkdtemp()
    errors = []
    st = clothscan.open(d, half_written=lambda: time.sleep(0.002))

    def writer(tid):
        try:
            for i in range(50):
                st.put(bytes([tid, i & 255, (i * tid) & 255]) + bytes(RAW_LEN - 3))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def compactor():
        try:
            for _ in range(8):
                st.compact()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(t,)) for t in range(4)]
    threads.append(threading.Thread(target=compactor))
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
        assert not t.is_alive(), "线程挂起"
    assert not errors, errors

    final_rev = st.current()[0]
    assert final_rev == 200
    st.compact()
    st.close()
    total = sum(
        os.path.getsize(os.path.join(d, n))
        for n in os.listdir(d)
        if os.path.isfile(os.path.join(d, n))
    )
    assert total == ROLL_LEN, total
    st2 = clothscan.open(d)
    assert st2.current()[0] == final_rev
    assert st2.put(bytes(RAW_LEN)) == final_rev + 1
    st2.close()
    print("混合并发: 200 笔签收 + 8 次压实无挂起; 重开接续版号", final_rev + 1)


if __name__ == "__main__":
    t0 = time.time()
    test_full_position_matrix()
    test_concurrent_compact_writers()
    print("压力测试全部通过, 用时 %.1fs" % (time.time() - t0))
