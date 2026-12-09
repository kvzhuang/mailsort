"""分析正式啟用以來的信：各分類的閱讀率、寄件者行為，找出可能分錯的（唯讀，不動信）。

用法：python3 tools/analyze.py [起始時間，預設 2026-12-07T10:07]
注意：@News 已開自動標已讀（超過 24 小時），那段時間的「已讀」分不出是你讀的還是自動標的，會另外標註。
"""
import collections
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import mailsort as ms

SINCE = sys.argv[1] if len(sys.argv) > 1 else "2026-12-07T10:07"
cfg = ms.load_config()
gm, db = ms.connect(cfg), ms.DB()
auto_read = {k: float(v) for k, v in cfg.get("auto_read", {}).items() if v}
since_ts = time.mktime(time.strptime(SINCE[:16], "%Y-%m-%dT%H:%M"))
days = max(1, int((time.time() - since_ts) / 86400) + 1)


def scan(box, verdict):
    """回傳 [(sender, subject, seen, age_hours, starred, reason)]。"""
    gm.select(box)
    uids = gm.search("SINCE", ms._imap_date(days))
    rows = []
    dates = {}
    for i in range(0, len(uids), 500):
        chunk = ",".join(str(u) for u in uids[i:i + 500])
        for part in gm.imap.uid("FETCH", chunk, "(UID INTERNALDATE)")[1]:
            raw = part[0] if isinstance(part, tuple) else part
            if isinstance(raw, bytes):
                u = ms.re.search(rb"UID (\d+)", raw)
                t = ms.imaplib.Internaldate2tuple(raw)
                if u and t:
                    dates[int(u.group(1))] = time.mktime(t)
    for m in gm.messages(uids):
        ts = dates.get(m.uid, 0)
        if ts < since_ts:
            continue
        reason = ms.classify(m, cfg, db, gm.user)[1] if verdict == "inbox" else ""
        rows.append((m.sender, m.subject[:40], "\\Seen" in m.flags, (time.time() - ts) / 3600, m.starred, reason))
    return rows


result = {"inbox": scan("INBOX", "inbox")}
for v in ("later", "news", "blackhole"):
    if gm.has_mailbox(cfg["labels"][v]):
        result[v] = scan(cfg["labels"][v], v)
gm.close()

print(f"分析期間：{SINCE} 起（約 {(time.time() - since_ts) / 3600:.0f} 小時）\n")
for v, rows in result.items():
    h = auto_read.get(v)
    reliable = [r for r in rows if not h or r[3] < h]
    read = sum(1 for r in reliable if r[2])
    print(f"═══ {v:9} 共 {len(rows):3} 封｜可判斷閱讀的 {len(reliable):3} 封，已讀 {read}（{read * 100 // max(len(reliable), 1)}%）"
          + (f"｜超過 {h:g}h 的已讀可能是自動標的，不計" if h else ""))
    by = collections.defaultdict(lambda: [0, 0, "", ""])
    for s, subj, seen, age, star, reason in reliable:
        b = by[s]
        b[0] += 1
        b[1] += seen
        b[2] = subj
        b[3] = reason
    for s, (n, r, subj, reason) in sorted(by.items(), key=lambda x: (-x[1][0], x[0]))[:30]:
        tag = f"［{reason}］" if reason else ""
        print(f"   {n:2} 封 已讀 {r:2}  {s[:36]:36} {tag}{subj}")
