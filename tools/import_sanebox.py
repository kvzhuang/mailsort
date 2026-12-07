"""把 SaneBox 的分類成果轉成 mailsort 的寄件者規則（只寫本機資料庫，不動任何信）。

用法：python3 tools/import_sanebox.py [天數=90] [--apply]
不加 --apply 只顯示計畫。
"""
import collections
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import mailsort as ms

args = [a for a in sys.argv[1:] if not a.startswith("--")]
DAYS = int(args[0]) if args else 90
APPLY = "--apply" in sys.argv
SKIP_DOMAINS = {"sanebox.com"}   # SaneBox 自己的通知，停用後不再寄

cfg = ms.load_config()
gm, db = ms.connect(cfg), ms.DB()


def scan(box):
    gm.select(box)
    out = collections.defaultdict(list)   # sender -> [(verdict, reason, subject)]
    for m in gm.messages(gm.search("SINCE", ms._imap_date(DAYS))):
        if m.sender:
            out[m.sender].append((*ms.classify(m, cfg, db, gm.user), m.subject[:40]))
    return out


later, inbox = scan("@SaneLater"), scan("INBOX")
gm.close()
both = set(later) & set(inbox)

to_later, to_inbox, skipped = [], [], []
for s, items in later.items():
    dom = s.rsplit("@", 1)[-1]
    if s in both or dom in SKIP_DOMAINS or db.rule(s):
        skipped.append(s)
        continue
    # 只補「規則判斷不了、會留在收件匣」的寄件者；已經會被分到 News/Later 的不用動
    if any(why == "沒有符合的規則" for _v, why, _s in items):
        to_later.append((len(items), s, items[-1][2]))
for s, items in inbox.items():
    dom = s.rsplit("@", 1)[-1]
    if s in both or dom in SKIP_DOMAINS or db.rule(s):
        continue
    # 只有被一般規則（清單標頭、自動通知）誤判的才需要補；被內建保護留下的不用
    if any(v != "inbox" for v, _why, _s in items):
        to_inbox.append((len(items), s, items[-1][2]))

print(f"掃描近 {DAYS} 天：@SaneLater 寄件者 {len(later)} 位、收件匣寄件者 {len(inbox)} 位、兩邊都有 {len(both)} 位（略過）")
print(f"\n→ 新增 later 規則 {len(to_later)} 條：")
for n, s, sub in sorted(to_later, reverse=True):
    print(f"   {n:4} 封  {s[:40]:40} 例：{sub}")
print(f"\n→ 新增 inbox 規則 {len(to_inbox)} 條：")
for n, s, sub in sorted(to_inbox, reverse=True):
    print(f"   {n:4} 封  {s[:40]:40} 例：{sub}")
if both:
    print("\n兩邊都出現、不確定而略過的寄件者：", ", ".join(sorted(both)[:15]), "…" if len(both) > 15 else "")

if APPLY:
    for _n, s, _sub in to_later:
        db.set_rule(s, "later", "SaneBox 匯入")
    for _n, s, _sub in to_inbox:
        db.set_rule(s, "inbox", "SaneBox 匯入")
    print(f"\n✅ 已寫入 {len(to_later) + len(to_inbox)} 條規則")
else:
    print("\n（只是計畫，加上 --apply 才會寫入）")
