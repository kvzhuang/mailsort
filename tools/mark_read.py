"""把指定的 Gmail 標籤／資料夾裡的未讀信全部標成已讀（只改已讀狀態，不移動、不刪除）。

用法：python3 tools/mark_read.py "@SaneArchive" "@SaneLater"
"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import mailsort as ms

BATCH = 2000


def ranges(uids):
    """[1,2,3,7,8] → '1:3,7:8'，讓指令短一點。"""
    out, start, prev = [], None, None
    for u in sorted(uids):
        if start is None:
            start = prev = u
        elif u == prev + 1:
            prev = u
        else:
            out.append(f"{start}:{prev}" if start != prev else str(start))
            start = prev = u
    if start is not None:
        out.append(f"{start}:{prev}" if start != prev else str(start))
    return ",".join(out)


cfg = ms.load_config()
gm = ms.connect(cfg)
for box in sys.argv[1:]:
    gm.select(box, readonly=False)
    unseen = gm.search("UNSEEN")
    t0 = time.time()
    for i in range(0, len(unseen), BATCH):
        chunk = unseen[i:i + BATCH]
        gm._ok(*gm.imap.uid("STORE", ranges(chunk), "+FLAGS.SILENT", "(\\Seen)"), "標成已讀")
        print(f"  {box}：{min(i + BATCH, len(unseen))}/{len(unseen)}", flush=True)
    left = len(gm.search("UNSEEN"))
    print(f"{box}：標了 {len(unseen)} 封，剩下未讀 {left} 封（{time.time() - t0:.0f} 秒）", flush=True)
gm.close()
