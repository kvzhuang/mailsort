"""拿 mailsort 的規則去判斷 SaneBox 已分好的信，比較一致程度（唯讀，不動信、不寫規則）。"""
import collections
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import mailsort as ms

DAYS = int(sys.argv[1]) if len(sys.argv) > 1 else 30
cfg = ms.load_config()
gm, db = ms.connect(cfg), ms.DB()


def judge(box):
    gm.select(box)
    msgs = gm.messages(gm.search("SINCE", ms._imap_date(DAYS)))
    res = collections.Counter()
    reasons = collections.Counter()
    senders = collections.defaultdict(lambda: [0, "", ""])
    for m in msgs:
        v, why = ms.classify(m, cfg, db, gm.user)
        res[v] += 1
        reasons[(v, why)] += 1
        s = senders[m.sender]
        s[0] += 1
        s[1], s[2] = v, m.subject[:40]
    return msgs, res, reasons, senders


for box, sane_says in (("@SaneLater", "later"), ("INBOX", "inbox")):
    msgs, res, reasons, senders = judge(box)
    print(f"\n═══ {box}（SaneBox 判定 = {sane_says}）近 {DAYS} 天 {len(msgs)} 封，寄件者 {len(senders)} 位")
    for (v, why), n in reasons.most_common():
        print(f"  mailsort → {v:9} {n:5} 封  （{why}）")
    agree = res["inbox"] if sane_says == "inbox" else len(msgs) - res["inbox"]
    print(f"  一致：{agree}/{len(msgs)}（{agree * 100 // max(len(msgs), 1)}%）")
    if sane_says == "later":
        missed = sorted(((c, s, sub) for s, (c, v, sub) in senders.items() if v == "inbox"), reverse=True)
        print(f"  ↳ SaneBox 分走、但 mailsort 會留在收件匣的寄件者 {len(missed)} 位，前 25 名：")
        for c, s, sub in missed[:25]:
            print(f"     {c:4} 封  {s[:38]:38} 例：{sub}")
    else:
        wrong = sorted(((c, s, v, sub) for s, (c, v, sub) in senders.items() if v != "inbox"), reverse=True)
        print(f"  ↳ SaneBox 留在收件匣、但 mailsort 會分走的寄件者 {len(wrong)} 位：")
        for c, s, v, sub in wrong[:25]:
            print(f"     {c:4} 封  {s[:38]:38} → {v:5} 例：{sub}")
gm.close()
