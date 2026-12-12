# -*- coding: utf-8 -*-
"""mailsort 測試：IMAP 回應解析、分類規則、以及用假 Gmail 跑完整流程（試跑／正式／學習／摘要）。"""
import email
import os
import sys
import tempfile

TMP = tempfile.mkdtemp()
os.environ["MAILSORT_DB"] = os.path.join(TMP, "t.db")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import mailsort as ms

fails = 0


def check(name, cond, extra=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        fails += 1


# ── 1. 解析 Gmail 的 FETCH 回應 ─────────────────────────────────────────────
hdr1 = b"From: =?UTF-8?B?5Y+w5YyX6YqA6KGM?= <news@bank.example>\r\nSubject: Hello\r\nList-Unsubscribe: <mailto:u@x>\r\n\r\n"
data = [
    (b'1 (X-GM-MSGID 1786000000000000001 X-GM-LABELS ("\\\\Inbox" "\\\\Important" "@Later") UID 345 '
     b'FLAGS (\\Seen) BODY[HEADER.FIELDS (FROM SUBJECT LIST-UNSUBSCRIBE)] {%d}' % len(hdr1), hdr1),
    b')',
    # Gmail 有時把 UID 放在 literal 之後
    (b'2 (X-GM-MSGID 1786000000000000002 X-GM-LABELS (\\Inbox) FLAGS (\\Flagged) BODY[HEADER.FIELDS (FROM)] {20}',
     b"From: a@b.example\r\n\r\n"),
    b' UID 346)',
    # 只有中繼資料、沒有標頭（headers=False）
    b'3 (X-GM-MSGID 1786000000000000003 X-GM-LABELS () UID 347 FLAGS ())',
]
r = ms.parse_fetch(data)
check("解析 3 封", len(r) == 3, [x["uid"] for x in r])
check("UID/MSGID", r[0]["uid"] == 345 and r[0]["msgid"] == "1786000000000000001")
check("標籤（含跳脫的反斜線）", r[0]["labels"] == ["\\Inbox", "\\Important", "@Later"], r[0]["labels"])
check("UID 在 literal 之後也抓得到", r[1]["uid"] == 346 and r[1]["flags"] == ["\\Flagged"], r[1])
check("沒有標頭的回應", r[2]["uid"] == 347 and r[2]["labels"] == [] and r[2]["body"] == b"")
m = ms.Msg(345, "1", r[0]["labels"], r[0]["flags"], ms.parse_headers(r[0]["body"]))
check("寄件者 MIME 解碼", m.sender == "news@bank.example" and m.domain == "bank.example", m.sender)
raw_utf8 = "From: 銀行 <no-reply@bank.example>\r\nSubject: 您的驗證碼為 123456\r\n\r\n".encode()
mime = b"From: no-reply@bank.example\r\nSubject: =?UTF-8?B?5oKo55qE6amX6K2J56K854K6IDEyMzQ1Ng==?=\r\n\r\n"
check("直接 UTF-8 的中文主旨不會變亂碼",
      ms.Msg(1, "a", [], [], ms.parse_headers(raw_utf8)).subject == "您的驗證碼為 123456")
check("MIME 編碼的中文主旨正確解碼",
      ms.Msg(1, "b", [], [], ms.parse_headers(mime)).subject == "您的驗證碼為 123456",
      ms.Msg(1, "b", [], [], ms.parse_headers(mime)).subject)
check("星號偵測", ms.Msg(1, "2", [], ["\\Flagged"], ms.parse_headers(b"From: a@b\r\n\r\n")).starred)

# ── 2. 分類規則 ─────────────────────────────────────────────────────────────
CFG = {"mode": "dry-run", "poll_seconds": 1, "first_run_days": 7, "digest_time": "08:00",
       "default_verdict": "inbox",
       "labels": {"later": "@Later", "news": "@News", "blackhole": "@BlackHole"},
       "always_inbox": {"senders": ["boss@work.example"], "domains": ["gov.tw"], "subject_keywords": ["發票"]}}
db = ms.DB()


def msg(frm, subject="hi", extra="", labels=(), flags=()):
    raw = f"From: {frm}\r\nSubject: {subject}\r\n{extra}\r\n".encode()
    return ms.Msg(1, "x", list(labels), list(flags), ms.parse_headers(raw))


def v(m):
    return ms.classify(m, CFG, db, me="me@gmail.com")


db.add_contacts(["friend@mail.example"])
check("電子報 → news", v(msg("deals@shop.example", extra="List-Unsubscribe: <x>\r\n"))[0] == "news")
check("List-Id → news", v(msg("x@list.example", extra="List-Id: <a.b>\r\n"))[0] == "news")
check("Precedence: bulk → news", v(msg("x@bulk.example", extra="Precedence: bulk\r\n"))[0] == "news")
check("noreply → later", v(msg("no-reply@service.example"))[0] == "later")
check("Auto-Submitted → later", v(msg("robot@ci.example", extra="Auto-Submitted: auto-generated\r\n"))[0] == "later")
check("陌生人 → 留收件匣（保守預設）", v(msg("stranger@else.example"))[0] == "inbox")
check("寄過信的人 → 收件匣，即使有清單標頭",
      v(msg("friend@mail.example", extra="List-Unsubscribe: <x>\r\n"))[0] == "inbox")
check("設定寄件者 → 收件匣", v(msg("Boss <BOSS@work.example>", extra="List-Id: <x>\r\n"))[0] == "inbox")
check("設定網域 → 收件匣", v(msg("noreply@gov.tw"))[0] == "inbox")
check("設定主旨關鍵字 → 收件匣", v(msg("noreply@shop.example", "您的電子發票"))[0] == "inbox")
check("驗證碼不被藏起來", v(msg("no-reply@bank.example", "您的驗證碼為 123456"))[0] == "inbox")
check("交易驗證信留收件匣",
      v(msg("do-not-reply@exchange.example", "Card Transaction Verification Link"))[0] == "inbox")
check("信箱驗證信留收件匣",
      v(msg("noreply@verify.example", "Verify your email to create your account", "List-Unsubscribe: <x>\r\n"))[0] == "inbox")
for subj in ("行動銀行 APP 登入成功通知", "網路銀行登入通知", "添加通行密鑰成功", "Email confirmation code",
             "Confirm your login to the VPN Unlimited", "Your Apple Account information has been updated",
             "個人 Microsoft 帳戶密碼重設"):
    check(f"保護：{subj}", v(msg("noreply@x.example", subj, "List-Unsubscribe: <x>\r\n"))[0] == "inbox")
for subj in ("你的魔法登入連結已經準備好了！", "Your magic link to sign in", "[GitHub] A new public key was added to your account",
             "[GitHub] A new SSH key was added", "已新增一把安全金鑰"):
    check(f"保護（12/9 補）：{subj}", v(msg("noreply@x.example", subj, "List-Unsubscribe: <x>\r\n"))[0] == "inbox")
check("不保護：應用程式存取權限更新（使用者手動丟 @Later）",
      v(msg("noreply@x.example", "應用程式對你帳戶的存取權限已更新", "List-Unsubscribe: <x>\r\n"))[0] == "news")
for subj in ("商品出貨通知", "PChome 24h購物 - 購物心得大募集", "我們已收到你的訂單"):
    check(f"不誤保護：{subj}", v(msg("noreply@x.example", subj, "List-Unsubscribe: <x>\r\n"))[0] == "news")
check("英文 security alert 也保護", v(msg("no-reply@accounts.example", "Security alert for your account"))[0] == "inbox")
check("星號 → 收件匣", v(msg("no-reply@x.example", flags=["\\Flagged"]))[0] == "inbox")
check("自己寄的 → 收件匣", v(msg("me@gmail.com", extra="List-Id: <x>\r\n"))[0] == "inbox")
db.set_rule("@spam.example", "blackhole", "測試")
check("網域規則", v(msg("a@spam.example"))[0] == "blackhole")
db.set_rule("deals@shop.example", "inbox", "測試")
check("學到的規則優先於清單標頭", v(msg("deals@shop.example", extra="List-Unsubscribe: <x>\r\n"))[0] == "inbox")
check("info@ 不再被當成自動通知", v(msg("info@smallshop.example"))[0] == "inbox")
db.forget_rule("deals@shop.example")
db.forget_rule("@spam.example")


# ── 3. 用假 Gmail 跑完整流程 ────────────────────────────────────────────────
class FakeGmail:
    """模擬 Gmail：每封信有一組標籤，\\Inbox 決定在不在收件匣。"""
    def __init__(self):
        self.user = "me@gmail.com"
        self.msgs = {}          # uid -> {"msgid","labels":set,"hdr":bytes}
        self.names = ["INBOX", "[Gmail]/寄件備份"]
        self.special = {"\\Sent": "[Gmail]/寄件備份", "_names": self.names}
        self.cur = None
        self.moves = []

    def add(self, uid, frm, subject, extra="", labels=("\\Inbox",)):
        self.msgs[uid] = {"msgid": str(9000 + uid), "labels": set(labels),
                          "hdr": f"From: {frm}\r\nTo: me@gmail.com\r\nSubject: {subject}\r\n{extra}\r\n".encode()}

    def add_sent(self, uid, to):
        self.msgs[uid] = {"msgid": str(9000 + uid), "labels": {"\\Sent"},
                          "hdr": f"From: me@gmail.com\r\nTo: {to}\r\nSubject: re\r\n\r\n".encode()}

    def has_mailbox(self, n):
        return n in self.names

    def ensure_label(self, n):
        if n not in self.names:
            self.names.append(n)

    def _in(self, uid):
        lab = self.msgs[uid]["labels"]
        return {"INBOX": "\\Inbox" in lab, "[Gmail]/寄件備份": "\\Sent" in lab}.get(self.cur, self.cur in lab)

    def select(self, name, readonly=True):
        self.cur, self.readonly = name, readonly
        return 1

    def search(self, *c):
        uids = sorted(u for u in self.msgs if self._in(u))
        if c and c[0] == "UID":
            lo = int(c[1].split(":")[0])
            uids = [u for u in uids if u >= lo] or ([max(uids)] if uids else [])
        return uids

    def fetch(self, uids, headers=True):
        return [{"uid": u, "msgid": self.msgs[u]["msgid"], "labels": sorted(self.msgs[u]["labels"]),
                 "flags": ["\\Seen"] if self.msgs[u].get("seen") else [],
                 "body": self.msgs[u]["hdr"] if headers else b""} for u in uids]

    def seen_newer_than(self, hours):
        return [u for u in self.search() if self.msgs[u].get("seen") and self.msgs[u].get("age", 0) < hours]

    def messages(self, uids):
        return [ms.Msg(r["uid"], r["msgid"], r["labels"], r["flags"], ms.parse_headers(r["body"]))
                for r in self.fetch(uids)]

    def unread_older_than(self, hours):
        return [u for u in self.search() if not self.msgs[u].get("seen") and self.msgs[u].get("age", 0) > hours]

    def mark_seen(self, uids):
        assert not self.readonly, "標已讀時資料夾不可以是唯讀"
        for u in uids:
            self.msgs[u]["seen"] = True

    def move(self, uid, label):
        assert not self.readonly, "正式模式移信時收件匣不可以是唯讀"
        self.msgs[uid]["labels"].add(label)
        self.msgs[uid]["labels"].discard("\\Inbox")
        self.moves.append((uid, label))


os.environ["MAILSORT_DB"] = os.path.join(TMP, "flow.db")
db = ms.DB(os.environ["MAILSORT_DB"])
gm = FakeGmail()
gm.add_sent(1, "Friend <friend@mail.example>")
gm.add(10, "friend@mail.example", "週末吃飯？")
gm.add(11, "deals@shop.example", "雙12 全館五折", "List-Unsubscribe: <x>\r\n")
gm.add(12, "no-reply@cloud.example", "Your invoice is ready")
gm.add(13, "stranger@else.example", "請問一下")
gm.add(14, "no-reply@bank.example", "您的驗證碼為 123456")
sent = []

cfg = dict(CFG, always_inbox={"senders": [], "domains": [], "subject_keywords": []})
cfg["mode"] = "dry-run"
s = ms.Sorter(gm, db, cfg, notify=sent.append)
s.cycle()
check("試跑：一封信都沒動", gm.moves == [] and all("\\Inbox" in gm.msgs[u]["labels"] for u in (10, 11, 12, 13, 14)))
check("試跑：標籤有建立（方便你手動教它）", all(gm.has_mailbox(x) for x in ("@Later", "@News", "@BlackHole")))
rows = {r["sender"]: r["verdict"] for r in db.c.execute("SELECT * FROM moves")}
check("試跑：記錄「會被移走」的信", rows == {"deals@shop.example": "news", "no-reply@cloud.example": "later"}, rows)
check("聯絡人從寄件備份學到", db.is_contact("friend@mail.example"))
text = s.digest_text(ms.now() - ms.dt.timedelta(hours=1))
check("試跑摘要有標註、有列出信件",
      "試跑" in text and "deals@shop.example" in text and "no-reply@cloud.example" in text, text.replace("\n", " | ")[:200])

# 切換成正式模式：舊信不會被重複處理，新信會真的移走
cfg["mode"] = "live"
s = ms.Sorter(gm, db, cfg, notify=sent.append)
gm.add(20, "promo@store.example", "新品上市", "List-Id: <store>\r\n")
gm.add(21, "notifications@app.example", "You have a new follower")
gm.add(22, "friend@mail.example", "照片給你")
s.cycle()
check("正式：新信真的被移走", sorted(gm.moves) == [(20, "@News"), (21, "@Later")], gm.moves)
check("正式：試跑時看過的舊信不重複處理", 11 not in [u for u, _ in gm.moves])
check("正式：朋友的信留在收件匣", "\\Inbox" in gm.msgs[22]["labels"])
check("正式：被移走的信仍存在（沒有刪除）", "@News" in gm.msgs[20]["labels"])

# 移動失敗（信同時在收件匣和標籤裡，2026-12-07 真實 Gmail 發生過）不可以被當成「你拖回來」
gm.msgs[20]["labels"].add("\\Inbox")               # 模擬：@News 標籤還在，但沒移出收件匣
learned = s.learn(scan_labels=False)
check("移動失敗不會被誤學成「拖回收件匣」", not any(x[0] == "promo@store.example" for x in learned)
      and db.rule("promo@store.example") is None, learned)
gm.msgs[20]["labels"].discard("\\Inbox")

# 學習 1：你把 @Later 的信拖回收件匣 → 以後這個寄件者留在收件匣
gm.msgs[21]["labels"].discard("@Later")
gm.msgs[21]["labels"].add("\\Inbox")
learned = s.learn()
check("學到：拖回收件匣 → inbox", ("notifications@app.example", "inbox", "你把信拖回收件匣") in learned, learned)
gm.add(23, "notifications@app.example", "Another follower")
s.process_inbox()
check("同一個寄件者的新信留在收件匣", "\\Inbox" in gm.msgs[23]["labels"])

# 學習 2：你手動把陌生人的信丟進 @BlackHole → 以後直接進黑洞
gm.msgs[13]["labels"] = {"@BlackHole"}
learned = s.learn()
check("學到：手動丟黑洞 → blackhole", ("stranger@else.example", "blackhole", "你手動放進 @BlackHole") in learned, learned)
check("同一個手動動作不會重複學", s.learn() == [])
gm.add(24, "stranger@else.example", "再問一次")
s.process_inbox()
check("黑洞寄件者的新信直接進 @BlackHole", (24, "@BlackHole") in gm.moves)

# 驗證碼永遠不會被移走
gm.add(25, "no-reply@bank.example", "您的驗證碼為 654321")
s.process_inbox()
check("驗證碼信件留在收件匣", "\\Inbox" in gm.msgs[25]["labels"])

# 摘要：只在設定的時間後傳一次
db.set("digest_date", "")
s.cfg["digest_time"] = "00:00"
check("到時間會傳摘要", s.maybe_digest() is True and sent)
check("同一天不會重複傳", s.maybe_digest() is False)
check("正式摘要不再標註試跑", "試跑" not in sent[-1] and "@News" in sent[-1], sent[-1][:120].replace("\n", " | "))

# 節流：標籤掃描每 learn_label_seconds 才做一次，「拖回收件匣」每輪都做
s.cfg["learn_label_seconds"] = 600
db.set("label_scan_at", ms.now().isoformat())
gm.add(30, "newsletter@weekly.example", "本週精選")
gm.msgs[30]["labels"] = {"@News"}                   # 你手動丟進 @News
gm.add(31, "promo@mall.example", "限時特賣", "List-Id: <mall>\r\n")
s.cycle()                                          # 這輪會把 31 移到 @News
gm.msgs[31]["labels"] = {"\\Inbox"}                # 你馬上又拖回收件匣
s.cycle()
check("節流期間不掃標籤（手動丟進 @News 的還沒學）", db.rule("newsletter@weekly.example") is None)
check("節流期間仍偵測「拖回收件匣」", db.rule("promo@mall.example") == "inbox")
db.set("label_scan_at", (ms.now() - ms.dt.timedelta(seconds=601)).isoformat())
s.cycle()
check("時間到就掃描標籤並學到", db.rule("newsletter@weekly.example") == "news")

# 寄件者自動已讀計數：同一寄件者累積 3 次「沒讀、被逾時標已讀」→ 新信送達就標已讀，分類照舊
s.cfg["auto_read"] = {"news": 24, "later": 24}
s.cfg["auto_read_sender_threshold"] = 3
spam = "deals@mall.example"
for i, uid in enumerate((50, 51, 52)):
    gm.add(uid, spam, f"特價 {i}", labels=("@News",)); gm.msgs[uid]["age"] = 30
    db.set("auto_read_at", "")
    s.auto_read()
    check(f"第 {i + 1} 次逾時標已讀 → 計數 {i + 1}", db.autoread_count(spam) == i + 1, db.autoread_count(spam))
check("逾時標已讀的信有記錄是「我們標的」", db.we_marked(gm.msgs[50]["msgid"]))
gm.add(53, spam, "又一封特價", "List-Unsubscribe: <x>\r\n")
s.process_inbox()
check("達門檻：新信送達就已讀", gm.msgs[53].get("seen") is True)
check("達門檻：分類照舊（仍進 @News、移出收件匣）", "@News" in gm.msgs[53]["labels"] and "\\Inbox" not in gm.msgs[53]["labels"])
check("送達即已讀的信也記錄是「我們標的」", db.we_marked(gm.msgs[53]["msgid"]))
db.set("auto_read_at", "")
s.auto_read()
check("我們送達即已讀的信，不會被誤當成「你讀了」而歸零", db.autoread_count(spam) == 3, db.autoread_count(spam))
gm.add(54, "other@shop.example", "未達門檻", "List-Unsubscribe: <x>\r\n")
s.process_inbox()
check("未達門檻的寄件者照常未讀", not gm.msgs[54].get("seen"))
gm.add(55, "keep@ok.example", "留收件匣的信", "")
s.process_inbox()
db.c.execute("INSERT OR REPLACE INTO autoread_count VALUES('keep@ok.example', 9, '')"); db.c.commit()
gm.add(56, "keep@ok.example", "又一封留收件匣", "")
s.process_inbox()
check("留在收件匣的信，就算計數達標也不自動已讀", not gm.msgs[56].get("seen") and "\\Inbox" in gm.msgs[56]["labels"])
# 你自己讀了 → 歸零
gm.add(57, spam, "你點開看了", labels=("@News",)); gm.msgs[57]["age"] = 2; gm.msgs[57]["seen"] = True
db.set("auto_read_at", "")
s.auto_read()
check("你自己讀了他的信 → 計數歸零", db.autoread_count(spam) == 0)
gm.add(58, spam, "歸零後的新信", "List-Unsubscribe: <x>\r\n")
s.process_inbox()
check("歸零後新信不再送達即已讀", not gm.msgs[58].get("seen"))
s.cfg["auto_read_sender_threshold"] = 0
db.c.execute("INSERT OR REPLACE INTO autoread_count VALUES(?, 9, '')", (spam,)); db.c.commit()
gm.add(59, spam, "門檻 0 停用", "List-Unsubscribe: <x>\r\n")
s.process_inbox()
check("門檻設 0 = 停用", not gm.msgs[59].get("seen"))
s.cfg["auto_read_sender_threshold"] = 3

# 關閉每日摘要：digest_time 留空就不傳；手動 digest（force）仍可用
s.cfg["digest_time"] = ""
db.set("digest_date", "")
before = len(sent)
check("digest_time 留空不傳摘要", s.maybe_digest() is False and len(sent) == before)
check("關閉時手動 digest 仍可傳", s.maybe_digest(force=True) is True and len(sent) == before + 1)
s.cfg["digest_time"] = "00:00"

# 自動標已讀：@News 裡超過 24 小時未讀 → 已讀；未滿 24 小時、或在別的標籤的不動
s.cfg["auto_read"] = {"news": 24}
gm.add(40, "a@n.example", "舊電子報", labels=("@News",)); gm.msgs[40]["age"] = 30
gm.add(41, "b@n.example", "新電子報", labels=("@News",)); gm.msgs[41]["age"] = 2
gm.add(42, "c@l.example", "舊的稍後再看", labels=("@Later",)); gm.msgs[42]["age"] = 30
db.set("auto_read_at", "")
n = s.auto_read()
check("超過 24 小時的 @News 標成已讀", gm.msgs[40].get("seen") is True, n)
check("未滿 24 小時的不動", not gm.msgs[41].get("seen"))
check("沒設定的標籤（@Later）不動", not gm.msgs[42].get("seen"))
gm.msgs[41]["age"] = 25
check("一小時內不會重複檢查", s.auto_read() == 0 and not gm.msgs[41].get("seen"))
check("時間到再檢查就會處理", s.auto_read(force=True) == 1 and gm.msgs[41].get("seen"))
s.cfg["mode"] = "dry-run"
gm.add(43, "d@n.example", "試跑", labels=("@News",)); gm.msgs[43]["age"] = 99
check("試跑模式不標已讀", s.auto_read(force=True) == 0 and not gm.msgs[43].get("seen"))
s.cfg["mode"] = "live"
check("UID 範圍壓縮", ms.uid_ranges([7, 1, 2, 3, 9, 8, 20]) == "1:3,7:9,20")

# 指令：rule
ms.DB_PATH = os.environ["MAILSORT_DB"]
ms.cmd_rule(["@news.example", "news"])
check("rule 指令", db.rule("@news.example") == "news")
ms.cmd_rule(["@news.example", "forget"])
check("rule forget", db.rule("@news.example") is None)

print("ALL OK" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
