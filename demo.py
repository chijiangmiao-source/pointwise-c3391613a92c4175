"""clothscan 现场可复跑演示。

覆盖：甲/乙两空站签收、题面同实读异结论的漏字节复验、半幅停机期间
并发签收下一幅、压实后目录合计 4120 字节、以及模拟强停后重开接续。
"""

import os
import shutil
import struct
import tempfile
import threading

import clothscan

RAW_LEN = clothscan.RAW_LEN
ROLL_LEN = clothscan.ROLL_LEN


def banner(title):
    print("\n=== " + title + " ===")


def regular_file_total(directory):
    return sum(
        os.path.getsize(os.path.join(directory, n))
        for n in os.listdir(directory)
        if os.path.isfile(os.path.join(directory, n))
    )


def main():
    root = tempfile.mkdtemp(prefix="clothscan-demo-")
    try:
        dir_a = os.path.join(root, "station_a")
        dir_b = os.path.join(root, "station_b")
        os.makedirs(dir_a)
        os.makedirs(dir_b)

        # 1) 两处空站各自签收第 1 版。
        banner("签收：两处空站各自第 1 版")
        raw_a = bytes([0x00, 0x01, 0x96, 0x30, 0x07, 0x77]) + bytes(RAW_LEN - 6)
        raw_b = bytes([0x01, 0x96, 0x30, 0x07, 0x77]) + bytes(RAW_LEN - 5)
        st_a = clothscan.open(dir_a)
        st_b = clothscan.open(dir_b)
        print("甲站版号:", st_a.put(raw_a))
        print("乙站版号:", st_b.put(raw_b))
        print("甲 current 点号:", st_a.current()[2], " 乙 current 点号:", st_b.current()[2])

        # 2) 压实交卷，卷被取走后仅凭卷上三样东西复验。
        banner("压实交卷并取走 roll")
        st_a.compact()
        st_b.compact()
        st_a.close()
        st_b.close()
        print("甲目录普通文件合计:", regular_file_total(dir_a), "字节")
        print("乙目录普通文件合计:", regular_file_total(dir_b), "字节")

        def take_roll(d):
            with open(os.path.join(d, "roll"), "rb") as f:
                blob = f.read()
            rev = struct.unpack(">Q", blob[:8])[0]
            raw = blob[8:8 + RAW_LEN]
            service = blob[8 + RAW_LEN:]
            return rev, raw, service

        rev_a, roll_raw_a, svc_a = take_roll(dir_a)
        rev_b, roll_raw_b, svc_b = take_roll(dir_b)

        # 3) 甲卷漏读首点、乙卷漏读末点：两次实读完全相同。
        banner("离站复验：相同实读，结论不同")
        scan_a = roll_raw_a[1:]    # 漏首点
        scan_b = roll_raw_b[:-1]   # 漏末点（末点为零）
        print("两次实读长度:", len(scan_a), " 完全相同:", scan_a == scan_b)
        out_a = clothscan.inspect(rev_a, scan_a, svc_a)
        out_b = clothscan.inspect(rev_b, scan_b, svc_b)
        print("甲卷复验 -> 版号", out_a[0], " 报点(零基)", out_a[2],
              " 原数逐字节还原:", out_a[1] == raw_a)
        print("乙卷复验 -> 版号", out_b[0], " 报点(零基)", out_b[2],
              " 原数逐字节还原:", out_b[1] == raw_b)
        assert out_a[2] == 2 and out_b[2] == 1

        # 4) 半幅停机：放行前另一线程签收下一幅并读回新版。
        banner("半幅停机位置：暂停期间并发签收下一幅")
        dir_c = os.path.join(root, "station_c")
        paused = threading.Event()
        release = threading.Event()

        def hook():
            paused.set()
            release.wait(10)

        st_c = clothscan.open(dir_c, half_written=hook)
        first = bytes((i * 7) % 256 for i in range(RAW_LEN))
        second = bytes((i * 13 + 3) % 256 for i in range(RAW_LEN))
        st_c.put(first)

        compacted = []

        def do_compact():
            compacted.append(st_c.compact())

        t = threading.Thread(target=do_compact)
        t.start()
        assert paused.wait(10)
        tmps = [n for n in os.listdir(dir_c) if n.startswith(".roll.tmp.")]
        tmp = os.path.join(dir_c, tmps[0])
        print("暂停时临时卷长度:", os.path.getsize(tmp), "(= 8 版号 + 2048 半幅)")
        next_rev = st_c.put(second)
        print("暂停期间签收下一幅 -> 新版号:", next_rev, " current 版号:", st_c.current()[0])
        release.set()
        t.join(10)
        print("放行后交出的版号:", compacted[0], "(仍是暂停时的第 1 版)")
        st_c.close()

        # 5) 模拟强停：截坏日志末笔后重开，未回执末笔整笔缺席。
        banner("强停恢复：半笔签收整笔缺席，已回执签收保留")
        journal = os.path.join(dir_c, "journal")
        size = os.path.getsize(journal)
        with open(journal, "r+b") as f:
            f.truncate(size - 11)
        st_re = clothscan.open(dir_c)
        print("重开后 current 版号:", st_re.current()[0], "(第 2 版半笔缺席)")
        print("重开后继续签收版号:", st_re.put(second))
        st_re.compact()
        st_re.close()
        print("最终目录:", sorted(os.listdir(dir_c)),
              " 普通文件合计:", regular_file_total(dir_c), "字节")
        assert regular_file_total(dir_c) == ROLL_LEN

        # 6) 重开已压实目录，版号继续递增。
        st_final = clothscan.open(dir_c)
        print("已压实目录重开，再签收版号:", st_final.put(first))
        st_final.close()

        print("\n全部演示断言通过。")
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
