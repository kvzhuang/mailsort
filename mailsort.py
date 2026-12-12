#!/usr/bin/env python3
"""mailsort：類似 SaneBox 的 Gmail 自動分類（IMAP + Gmail 標籤擴充）。

原則：
- 只加標籤、移出收件匣，絕不刪信；所有信都找得回來。
- 判斷不了的信預設留在收件匣（寧可漏分，也不要藏起重要的信）。
- 信件內容不離開這台機器：只讀信件標頭（寄件者、主旨、清單標頭），不讀內文。
- 會學習：你把信拖回收件匣、或手動丟進 @Later/@News/@BlackHole，下次同一個寄件者就照做。

指令：
  check            登入測試，列出 Gmail 的特殊資料夾
  preview [天數]   列出收件匣最近幾天的信「會被怎麼分」，不動信、不記錄
  once             跑一輪（依 config.toml 的 mode 決定試跑或正式）
  daemon           持續執行（systemd 用）
  digest           立刻傳一份摘要到 Telegram
  rule <寄件者或@網域> <inbox|later|news|blackhole|forget>   手動設定規則
  rules            列出目前學到的規則
  autoread         列出「沒讀就被自動標已讀」的寄件者計數
  autoread reset <寄件者>   把某個寄件者的計數歸零
"""
import datetime as dt
import email
import email.header
import email.utils
import imaplib
import json
import os
import re
import sqlite3
import sys
import time
import tomllib
import traceback
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.environ.get("MAILSORT_CONFIG", os.path.join(HERE, "config.toml"))
ENV_PATH = os.environ.get("MAILSORT_ENV", os.path.join(HERE, ".env"))
DB_PATH = os.environ.get("MAILSORT_DB", os.path.join(HERE, "mailsort.db"))
TZ = dt.timezone(dt.timedelta(hours=8))   # 台北

VERDICTS = ("inbox", "later", "news", "blackhole")
LEARN_WINDOW_DAYS = 30      # 手動分類的學習範圍
RESCUE_WINDOW_DAYS = 14     # 偵測「被拖回收件匣」的範圍
CONTACTS_DAYS = 365         # 從寄件備份收集聯絡人的範圍
HEADER_FIELDS = ("FROM", "TO", "CC", "SUBJECT", "DATE", "LIST-UNSUBSCRIBE", "LIST-ID",
                 "PRECEDENCE", "AUTO-SUBMITTED", "X-AUTO-RESPONSE-SUPPRESS")

AUTOMATED_RE = re.compile(
    r"^(no[-_.]?reply|do[-_.]?not[-_.]?reply|donotreply|notifications?|notify|"
    r"mailer[-_.]daemon|postmaster|bounces?|automated|news(letter)?|"
    r"marketing|promo(tions?)?)([-_.+][^@]*)?@", re.I)

# 內建保護：這類信不管寄件者是誰都留在收件匣（驗證碼、資安通知被藏起來會出事）
KEEP_SUBJECT_RE = re.compile(
    r"驗證碼|認證碼|確認碼|動態密碼|一次性密碼|\bOTP\b|\bverif(y|ying|ication)\b|驗證您|驗證你|"
    r"security code|confirmation code|passcode|通行密鑰|passkey|"
    r"安全性快訊|安全警示|security alert|登入.{0,6}(通知|成功|提醒|警示|連結)|新的登入|"
    r"magic link|sign[- ]?in link|(public|ssh|gpg|deploy) key (was )?added|新增.{0,6}金鑰|"
    r"\bsign[- ]?in\b|\blog[- ]?in\b|"
    r"重設密碼|密碼重設|密碼.{0,4}(變更|修改)|password|"
    r"account information has been|帳戶資訊.{0,6}(變更|更新)|2-step|two-factor|2FA", re.I)


def now():
    return dt.datetime.now(TZ)


def log(*a):
    print(now().strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


# ── 設定 ─────────────────────────────────────────────────────────────────────

def load_env(path):
    vals = {}
    path = os.path.expanduser(path)
    if not os.path.exists(path):
        return vals
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            vals[k.strip()] = v.strip().strip('"').strip("'")
    return vals


def load_config():
    if not os.path.exists(CONFIG_PATH):
        raise SystemExit(f"找不到 {CONFIG_PATH}。請先執行：cp config.example.toml config.toml")
    with open(CONFIG_PATH, "rb") as f:
        cfg = tomllib.load(f)
    cfg.setdefault("mode", "dry-run")
    cfg.setdefault("poll_seconds", 180)
    cfg.setdefault("first_run_days", 7)
    cfg.setdefault("digest_time", "08:00")
    cfg.setdefault("default_verdict", "inbox")
    cfg.setdefault("labels", {})
    for k, v in (("later", "@Later"), ("news", "@News"), ("blackhole", "@BlackHole")):
        cfg["labels"].setdefault(k, v)
    ai = cfg.setdefault("always_inbox", {})
    ai["senders"] = [s.lower() for s in ai.get("senders", [])]
    ai["domains"] = [d.lower().lstrip("@") for d in ai.get("domains", [])]
    ai["subject_keywords"] = [k.lower() for k in ai.get("subject_keywords", [])]
    if cfg["mode"] not in ("dry-run", "live"):
        raise SystemExit(f"config.toml 的 mode 只能是 dry-run 或 live，目前是 {cfg['mode']!r}")
    if cfg["default_verdict"] not in VERDICTS:
        raise SystemExit("config.toml 的 default_verdict 只能是 inbox/later/news/blackhole")
    return cfg


# ── 資料庫 ───────────────────────────────────────────────────────────────────

class DB:
    def __init__(self, path=None):
        self.c = sqlite3.connect(path or DB_PATH)
        self.c.row_factory = sqlite3.Row
        self.c.executescript("""
        CREATE TABLE IF NOT EXISTS rules(      -- 寄件者或 @網域 → 分類
            key TEXT PRIMARY KEY, verdict TEXT NOT NULL, source TEXT, updated TEXT);
        CREATE TABLE IF NOT EXISTS contacts(   -- 我寄過信的對象
            addr TEXT PRIMARY KEY, last_seen TEXT);
        CREATE TABLE IF NOT EXISTS moves(      -- 我們分類過的信（含試跑）
            msgid TEXT PRIMARY KEY, sender TEXT, subject TEXT, verdict TEXT, reason TEXT,
            at TEXT, dry INTEGER, rescued INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS events(     -- 已學過的手動動作，避免重複學習
            key TEXT PRIMARY KEY, at TEXT);
        CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS autoread_count(  -- 寄件者的信被我們自動標已讀（你沒讀）的次數
            sender TEXT PRIMARY KEY, count INTEGER NOT NULL, updated TEXT);
        CREATE TABLE IF NOT EXISTS autoread_marked( -- 我們標已讀的信，用來分辨「你讀的」還是「我們標的」
            msgid TEXT PRIMARY KEY, sender TEXT, how TEXT, at TEXT);
        """)
        self.c.commit()

    # ── 自動已讀計數 ──
    def autoread_count(self, sender):
        r = self.c.execute("SELECT count FROM autoread_count WHERE sender=?", (sender,)).fetchone()
        return r["count"] if r else 0

    def bump_autoread(self, sender):
        self.c.execute("INSERT INTO autoread_count VALUES(?,1,?) ON CONFLICT(sender) DO UPDATE "
                       "SET count=count+1, updated=excluded.updated", (sender, now().isoformat()))
        self.c.commit()
        return self.autoread_count(sender)

    def reset_autoread(self, sender):
        n = self.c.execute("DELETE FROM autoread_count WHERE sender=?", (sender,)).rowcount
        self.c.commit()
        return n > 0

    def mark_autoread(self, msgid, sender, how):
        self.c.execute("INSERT OR IGNORE INTO autoread_marked VALUES(?,?,?,?)",
                       (msgid, sender, how, now().isoformat()))
        self.c.commit()

    def we_marked(self, msgid):
        return self.c.execute("SELECT 1 FROM autoread_marked WHERE msgid=?", (msgid,)).fetchone() is not None

    def get(self, key, default=None):
        r = self.c.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default

    def set(self, key, value):
        self.c.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (key, str(value)))
        self.c.commit()

    def rule(self, key):
        r = self.c.execute("SELECT verdict FROM rules WHERE key=?", (key,)).fetchone()
        return r["verdict"] if r else None

    def set_rule(self, key, verdict, source):
        self.c.execute("INSERT OR REPLACE INTO rules VALUES(?,?,?,?)",
                       (key, verdict, source, now().isoformat()))
        self.c.commit()

    def forget_rule(self, key):
        self.c.execute("DELETE FROM rules WHERE key=?", (key,))
        self.c.commit()

    def is_contact(self, addr):
        return self.c.execute("SELECT 1 FROM contacts WHERE addr=?", (addr,)).fetchone() is not None

    def add_contacts(self, addrs):
        ts = now().isoformat()
        self.c.executemany("INSERT OR REPLACE INTO contacts VALUES(?,?)", [(a, ts) for a in addrs])
        self.c.commit()

    def record_move(self, msgid, sender, subject, verdict, reason, dry):
        self.c.execute("INSERT OR IGNORE INTO moves(msgid,sender,subject,verdict,reason,at,dry)"
                       " VALUES(?,?,?,?,?,?,?)",
                       (msgid, sender, subject, verdict, reason, now().isoformat(), int(dry)))
        self.c.commit()

    def event_seen(self, key):
        if self.c.execute("SELECT 1 FROM events WHERE key=?", (key,)).fetchone():
            return True
        self.c.execute("INSERT INTO events VALUES(?,?)", (key, now().isoformat()))
        self.c.commit()
        return False


# ── 信件標頭解析與分類 ────────────────────────────────────────────────────────

def decode(value):
    if not value:
        return ""
    try:
        return str(email.header.make_header(email.header.decode_header(value)))
    except Exception:
        return str(value)


def parse_headers(raw: bytes):
    """標頭可能是 MIME 編碼（=?UTF-8?B?…?=），也可能直接是 UTF-8 中文（RFC 6532）。
    先用 UTF-8 解成字串再解析，兩種都能正確處理；直接 message_from_bytes 會把後者變亂碼。"""
    return email.message_from_string(raw.decode("utf-8", "replace"))


def addr_of(value):
    return email.utils.parseaddr(decode(value))[1].strip().lower()


def all_addrs(*values):
    out = []
    for _name, a in email.utils.getaddresses([decode(v) for v in values if v]):
        a = a.strip().lower()
        if "@" in a:
            out.append(a)
    return out


class Msg:
    """一封信的分類所需資訊（只有標頭，沒有內文）。"""
    def __init__(self, uid, msgid, labels, flags, headers):
        self.uid = uid
        self.msgid = msgid
        self.labels = labels
        self.flags = flags
        self.h = headers
        self.sender = addr_of(headers.get("From"))
        self.domain = self.sender.rsplit("@", 1)[-1] if "@" in self.sender else ""
        self.subject = decode(headers.get("Subject")).replace("\n", " ").strip()

    @property
    def starred(self):
        return "\\Flagged" in self.flags or "\\Starred" in self.labels


def classify(m, cfg, db, me=""):
    """回傳 (verdict, reason)。verdict ∈ inbox/later/news/blackhole。"""
    ai = cfg["always_inbox"]
    subj = m.subject.lower()
    if not m.sender:
        return "inbox", "沒有寄件者"
    if m.sender == me:
        return "inbox", "自己寄的"
    if m.starred:
        return "inbox", "已加星號"
    if m.sender in ai["senders"] or m.domain in ai["domains"]:
        return "inbox", "設定：一定留在收件匣"
    if any(k and k in subj for k in ai["subject_keywords"]):
        return "inbox", "設定：主旨關鍵字"
    if KEEP_SUBJECT_RE.search(m.subject):
        return "inbox", "驗證碼／資安通知"
    learned = db.rule(m.sender) or db.rule("@" + m.domain)
    if learned:
        return learned, "學到的規則"
    if db.is_contact(m.sender):
        return "inbox", "寄過信給對方"
    h = m.h
    prec = (h.get("Precedence") or "").strip().lower()
    if h.get("List-Unsubscribe") or h.get("List-Id") or prec in ("bulk", "list", "junk"):
        return "news", "電子報／郵件清單"
    auto = (h.get("Auto-Submitted") or "").strip().lower()
    if (auto and auto != "no") or h.get("X-Auto-Response-Suppress") or AUTOMATED_RE.match(m.sender):
        return "later", "自動發送的通知"
    return cfg["default_verdict"], "沒有符合的規則"


# ── Gmail IMAP ──────────────────────────────────────────────────────────────

def _quote(name):
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _imap_date(days):
    d = (dt.date.today() - dt.timedelta(days=days))
    return d.strftime("%d-%b-%Y")


def _tokens(s):
    return [a if a else b for a, b in re.findall(r'"((?:[^"\\]|\\.)*)"|([^\s()]+)', s)]


def uid_ranges(uids):
    """[1,2,3,7,8] → '1:3,7:8'，讓 IMAP 指令短一點。"""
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


def parse_fetch(data):
    """解析 imaplib 的 UID FETCH 回應，回傳 [{uid,msgid,labels,flags,header_bytes}]。"""
    out, cur = [], None
    for part in data:
        if isinstance(part, tuple):
            if cur:
                out.append(cur)
            cur = {"meta": part[0].decode("utf-8", "replace"), "body": part[1]}
        elif isinstance(part, bytes):
            if cur is not None:
                cur["meta"] += " " + part.decode("utf-8", "replace")
                out.append(cur)
                cur = None
            elif part.strip() and part.strip() != b")":
                out.append({"meta": part.decode("utf-8", "replace"), "body": b""})
    if cur:
        out.append(cur)
    res = []
    for c in out:
        meta = c["meta"]
        uid = re.search(r"\bUID (\d+)", meta)
        if not uid:
            continue
        msgid = re.search(r"X-GM-MSGID (\d+)", meta)
        labels = re.search(r"X-GM-LABELS \(([^)]*)\)", meta)
        flags = re.search(r"FLAGS \(([^)]*)\)", meta)
        res.append({
            "uid": int(uid.group(1)),
            "msgid": msgid.group(1) if msgid else None,
            "labels": [t.replace('\\\\', '\\') for t in _tokens(labels.group(1))] if labels else [],
            "flags": flags.group(1).split() if flags else [],
            "body": c["body"] or b"",
        })
    return res


class Gmail:
    def __init__(self, host, user, password):
        self.user = user.lower()
        self.imap = imaplib.IMAP4_SSL(host, 993, timeout=60)
        self.imap.login(user, password)
        self.special = self._special_folders()

    def close(self):
        try:
            self.imap.logout()
        except Exception:
            pass

    def _ok(self, typ, data, what):
        if typ != "OK":
            raise RuntimeError(f"IMAP {what} 失敗：{data!r}")
        return data

    def _special_folders(self):
        """用 LIST 的特殊用途旗標找資料夾，中文介面的名稱（如 [Gmail]/寄件備份）也找得到。"""
        found = {}
        data = self._ok(*self.imap.list(), "LIST")
        for line in data:
            line = line.decode("utf-8", "replace") if isinstance(line, bytes) else str(line)
            m = re.match(r'\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>.+)$', line)
            if not m:
                continue
            name = m.group("name").strip()
            if name.startswith('"'):
                name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            for flag in m.group("flags").split():
                if flag in ("\\Sent", "\\All", "\\Trash", "\\Junk"):
                    found[flag] = name
            found.setdefault("_names", []).append(name)
        return found

    def has_mailbox(self, name):
        return name in self.special.get("_names", [])

    def ensure_label(self, name):
        if not self.has_mailbox(name):
            typ, data = self.imap.create(_quote(name))
            if typ == "OK":
                self.special.setdefault("_names", []).append(name)
            else:
                log("建立標籤失敗", name, data)

    def select(self, name, readonly=True):
        typ, data = self.imap.select(_quote(name), readonly=readonly)
        self._ok(typ, data, f"SELECT {name}")
        uv = self.imap.response("UIDVALIDITY")[1]
        return int(uv[0]) if uv and uv[0] else 0

    def search(self, *criteria):
        data = self._ok(*self.imap.uid("SEARCH", *criteria), "SEARCH")
        return [int(x) for x in (data[0] or b"").split()]

    def fetch(self, uids, headers=True):
        if not uids:
            return []
        items = "(UID X-GM-MSGID X-GM-LABELS FLAGS"
        if headers:
            items += " BODY.PEEK[HEADER.FIELDS (" + " ".join(HEADER_FIELDS) + ")]"
        items += ")"
        res = []
        for i in range(0, len(uids), 200):
            chunk = ",".join(str(u) for u in uids[i:i + 200])
            res.extend(parse_fetch(self._ok(*self.imap.uid("FETCH", chunk, items), "FETCH")))
        return res

    def messages(self, uids):
        out = []
        for r in self.fetch(uids, headers=True):
            out.append(Msg(r["uid"], r["msgid"], r["labels"], r["flags"], parse_headers(r["body"])))
        return out

    def unread_older_than(self, hours):
        """目前選取的資料夾裡，送達超過 hours 小時、還沒讀的信的 UID。"""
        uids = self.search("UNSEEN")
        cutoff = time.time() - hours * 3600
        old = []
        for i in range(0, len(uids), 500):
            chunk = ",".join(str(u) for u in uids[i:i + 500])
            for part in self._ok(*self.imap.uid("FETCH", chunk, "(UID INTERNALDATE)"), "FETCH"):
                raw = part[0] if isinstance(part, tuple) else part
                if not isinstance(raw, bytes):
                    continue
                uid = re.search(rb"UID (\d+)", raw)
                when = imaplib.Internaldate2tuple(raw)
                if uid and when and time.mktime(when) < cutoff:
                    old.append(int(uid.group(1)))
        return old

    def seen_newer_than(self, hours):
        """目前選取的資料夾裡，送達未滿 hours 小時、已經讀過的信的 UID。"""
        uids = self.search("SEEN", "SINCE", _imap_date(int(hours // 24) + 1))
        cutoff = time.time() - hours * 3600
        out = []
        for i in range(0, len(uids), 500):
            chunk = ",".join(str(u) for u in uids[i:i + 500])
            for part in self._ok(*self.imap.uid("FETCH", chunk, "(UID INTERNALDATE)"), "FETCH"):
                raw = part[0] if isinstance(part, tuple) else part
                if not isinstance(raw, bytes):
                    continue
                uid = re.search(rb"UID (\d+)", raw)
                when = imaplib.Internaldate2tuple(raw)
                if uid and when and time.mktime(when) >= cutoff:
                    out.append(int(uid.group(1)))
        return out

    def mark_seen(self, uids):
        """標成已讀（只改已讀狀態）。"""
        for i in range(0, len(uids), 2000):
            self._ok(*self.imap.uid("STORE", uid_ranges(uids[i:i + 2000]), "+FLAGS.SILENT", "(\\Seen)"),
                     "標成已讀")

    def move(self, uid, label):
        """把信從收件匣移到標籤（= 加上標籤＋移出收件匣，不會刪除，也不改已讀狀態）。
        注意：不能用 STORE -X-GM-LABELS (\\Inbox)：在選取 INBOX 時 Gmail 回 OK 但不會生效，
        信會同時留在收件匣和標籤裡。改用 IMAP MOVE（RFC 6851，Gmail 支援）。"""
        self._ok(*self.imap.uid("MOVE", str(uid), _quote(label)), "移到標籤")


# ── 主要流程 ─────────────────────────────────────────────────────────────────

class Sorter:
    def __init__(self, gm, db, cfg, notify=None):
        self.gm, self.db, self.cfg = gm, db, cfg
        self.notify = notify or (lambda text: None)

    @property
    def dry(self):
        return self.cfg["mode"] != "live"

    def label_for(self, verdict):
        return self.cfg["labels"].get(verdict)

    def ensure_labels(self):
        for v in ("later", "news", "blackhole"):
            self.gm.ensure_label(self.label_for(v))

    def refresh_contacts(self, force=False):
        last = self.db.get("contacts_at")
        if not force and last and now() - dt.datetime.fromisoformat(last) < dt.timedelta(hours=24):
            return 0
        sent = self.gm.special.get("\\Sent")
        if not sent:
            log("找不到寄件備份資料夾，略過聯絡人")
            return 0
        self.gm.select(sent)
        uids = self.gm.search("SINCE", _imap_date(CONTACTS_DAYS))
        addrs = set()
        for r in self.gm.fetch(uids, headers=True):
            hdr = parse_headers(r["body"])
            addrs.update(all_addrs(hdr.get("To"), hdr.get("Cc")))
        addrs.discard(self.gm.user)
        self.db.add_contacts(sorted(addrs))
        self.db.set("contacts_at", now().isoformat())
        log(f"聯絡人更新：{len(addrs)} 位（寄件備份 {len(uids)} 封）")
        return len(addrs)

    def learn(self, scan_labels=True):
        """從你的動作學習。回傳學到的 [(寄件者, verdict, 原因)]。
        scan_labels=False 時只做輕量的「拖回收件匣」偵測，不掃描標籤裡的信。"""
        learned = []
        # 1) 你手動丟進 @Later/@News/@BlackHole 的信（不是我們移的）→ 這個寄件者以後照做
        moved_by_us = {r["msgid"] for r in self.db.c.execute("SELECT msgid FROM moves WHERE dry=0")}
        for verdict in (("later", "news", "blackhole") if scan_labels else ()):
            label = self.label_for(verdict)
            if not self.gm.has_mailbox(label):
                continue
            self.gm.select(label)
            for m in self.gm.messages(self.gm.search("SINCE", _imap_date(LEARN_WINDOW_DAYS))):
                if not m.sender or not m.msgid or m.msgid in moved_by_us:
                    continue
                if self.db.event_seen(f"manual:{m.msgid}:{verdict}"):
                    continue
                self.db.set_rule(m.sender, verdict, "手動分類")
                learned.append((m.sender, verdict, "你手動放進 " + label))
        # 2) 我們移走、但你又拖回收件匣的信 → 這個寄件者以後留在收件匣
        #    在 Gmail 按「移至收件匣」會拿掉原本的標籤，所以要「在收件匣、而且已經沒有我們的標籤」
        #    才算你拖回來的；還帶著標籤的，代表是移動沒成功，不能當成你的意思。
        self.gm.select("INBOX")
        inbox_labels = {r["msgid"]: r["labels"] for r in self.gm.fetch(
            self.gm.search("SINCE", _imap_date(RESCUE_WINDOW_DAYS)), headers=False)}
        since = (now() - dt.timedelta(days=RESCUE_WINDOW_DAYS)).isoformat()
        for row in self.db.c.execute(
                "SELECT msgid, sender, verdict FROM moves WHERE dry=0 AND rescued=0 AND verdict!='inbox' AND at>=?",
                (since,)).fetchall():
            labels = inbox_labels.get(row["msgid"])
            if labels is not None and self.label_for(row["verdict"]) not in labels:
                self.db.c.execute("UPDATE moves SET rescued=1 WHERE msgid=?", (row["msgid"],))
                self.db.set_rule(row["sender"], "inbox", "拖回收件匣")
                learned.append((row["sender"], "inbox", "你把信拖回收件匣"))
        self.db.c.commit()
        for sender, verdict, why in learned:
            log(f"學到：{sender} → {verdict}（{why}）")
        return learned

    def process_inbox(self):
        """分類收件匣裡的新信。回傳 [(Msg, verdict, reason)]。"""
        uv = self.gm.select("INBOX", readonly=self.dry)
        last = int(self.db.get("inbox_last_uid", 0))
        if str(uv) != self.db.get("inbox_uidvalidity"):
            uids = self.gm.search("SINCE", _imap_date(self.cfg["first_run_days"]))
            log(f"首次執行：處理收件匣最近 {self.cfg['first_run_days']} 天的 {len(uids)} 封信")
        else:
            uids = [u for u in self.gm.search("UID", f"{last + 1}:*") if u > last]
        results = []
        for m in self.gm.messages(uids):
            if not m.msgid or self.db.c.execute("SELECT 1 FROM moves WHERE msgid=?", (m.msgid,)).fetchone():
                continue
            verdict, reason = classify(m, self.cfg, self.db, self.gm.user)
            if verdict != "inbox":
                threshold = int(self.cfg.get("auto_read_sender_threshold", 3) or 0)
                if threshold and m.sender and self.db.autoread_count(m.sender) >= threshold:
                    # 這個寄件者的信你已經好幾次都沒讀 → 一進來就標已讀（分類照舊）
                    if not self.dry:
                        self.gm.mark_seen([m.uid])      # 先在收件匣標已讀，再移走（已讀狀態會跟著信）
                        self.db.mark_autoread(m.msgid, m.sender, "送達即已讀")
                    reason += "，送達即已讀"
                if not self.dry:
                    self.gm.move(m.uid, self.label_for(verdict))
                self.db.record_move(m.msgid, m.sender, m.subject, verdict, reason, self.dry)
            results.append((m, verdict, reason))
        # 已移出收件匣的信不會出現在 ALL 裡，所以把這輪處理過的 UID 也算進去
        all_uids = self.gm.search("ALL")
        self.db.set("inbox_last_uid", max(all_uids + uids + [last]))
        self.db.set("inbox_uidvalidity", uv)
        moved = sum(1 for _m, v, _r in results if v != "inbox")
        if results:
            log(f"新信 {len(results)} 封，{'會' if self.dry else '已'}分走 {moved} 封"
                + ("（試跑）" if self.dry else ""))
        return results

    def auto_read(self, force=False):
        """分類標籤裡的未讀信超過設定時數 → 標成已讀。每小時做一次。回傳標了幾封。"""
        rules = {k: float(v) for k, v in self.cfg.get("auto_read", {}).items() if v}
        if not rules or self.dry:
            return 0
        last = self.db.get("auto_read_at")
        if not force and last and (now() - dt.datetime.fromisoformat(last)).total_seconds() < 3600:
            return 0
        threshold = int(self.cfg.get("auto_read_sender_threshold", 3) or 0)
        total = 0
        for verdict, hours in rules.items():
            label = self.label_for(verdict)
            if not label or not self.gm.has_mailbox(label):
                continue
            self.gm.select(label, readonly=False)
            # 1) 你自己讀過的寄件者 → 計數歸零。
            #    只看送達未滿 hours 小時的已讀信：這段時間我們還不會逾時標已讀，
            #    所以「已讀、又不是我們在送達時標的」= 你讀的。
            for m in self.gm.messages(self.gm.seen_newer_than(hours)):
                if m.msgid and not self.db.we_marked(m.msgid) and self.db.reset_autoread(m.sender):
                    log(f"{m.sender}：你讀了他的信，自動已讀計數歸零")
            # 2) 超過時數未讀 → 標已讀，並幫寄件者計數
            old = self.gm.unread_older_than(hours)
            if old:
                msgs = self.gm.messages(old)
                self.gm.mark_seen(old)
                for m in msgs:
                    if not m.msgid:
                        continue
                    self.db.mark_autoread(m.msgid, m.sender, "逾時")
                    n = self.db.bump_autoread(m.sender)
                    if threshold and n == threshold:
                        log(f"{m.sender}：已 {n} 次沒讀就被自動標已讀 → 之後的新信一進來就標已讀")
                log(f"{label}：{len(old)} 封超過 {hours:g} 小時未讀，已標成已讀")
            total += len(old)
        self.db.set("auto_read_at", now().isoformat())
        return total

    def cycle(self):
        self.ensure_labels()
        self.refresh_contacts()
        # 掃描標籤裡的信比較重（信會越積越多），每 learn_label_seconds 才做一次；
        # 「拖回收件匣」只比對信件 ID，每一輪都做
        last = self.db.get("label_scan_at")
        due = (not last or (now() - dt.datetime.fromisoformat(last)).total_seconds()
               >= self.cfg.get("learn_label_seconds", 600))
        self.learn(scan_labels=due)
        if due:
            self.db.set("label_scan_at", now().isoformat())
        self.process_inbox()
        self.auto_read()
        self.maybe_digest()

    # ── 摘要 ──
    def digest_text(self, since):
        rows = self.db.c.execute(
            "SELECT * FROM moves WHERE at>=? AND verdict!='inbox' ORDER BY at", (since.isoformat(),)).fetchall()
        rules = self.db.c.execute(
            "SELECT * FROM rules WHERE updated>=? ORDER BY updated", (since.isoformat(),)).fetchall()
        dry = self.dry
        head = ("📬 mailsort 摘要【試跑：信都沒動】\n以下是「如果正式啟用」會被移走的信：\n" if dry
                else "📬 mailsort 每日摘要\n")
        if not rows and not rules:
            return head + "\n這段時間沒有分走任何信。"
        lines = [head]
        names = {"later": "🕒 稍後再看", "news": "📰 電子報", "blackhole": "🕳 黑洞"}
        for v in ("later", "news", "blackhole"):
            group = [r for r in rows if r["verdict"] == v]
            if not group:
                continue
            lines.append(f"\n{names[v]}（{self.label_for(v)}）{len(group)} 封")
            for r in group[:15]:
                subj = (r["subject"] or "（無主旨）")[:40]
                lines.append(f"• {r['sender']}｜{subj}")
            if len(group) > 15:
                lines.append(f"  …還有 {len(group) - 15} 封")
        if rules:
            lines.append(f"\n🧠 新學到的規則 {len(rules)} 條")
            for r in rules[:10]:
                lines.append(f"• {r['key']} → {r['verdict']}（{r['source']}）")
        if dry:
            lines.append("\n覺得哪封分錯了，告訴我寄件者，我幫你加規則；分得合理的話，"
                         "把 config.toml 的 mode 改成 live 就會正式啟用。")
        text = "\n".join(lines)
        return text[:4000] + ("\n…（太長截斷）" if len(text) > 4000 else "")

    def maybe_digest(self, force=False):
        if not force and not (self.cfg.get("digest_time") or "").strip():
            return False                      # digest_time 留空 = 不傳每日摘要
        hh, mm = (int(x) for x in (self.cfg.get("digest_time") or "08:00").split(":"))
        t = now()
        today = t.date().isoformat()
        if not force and (self.db.get("digest_date") == today or (t.hour, t.minute) < (hh, mm)):
            return False
        last = self.db.get("digest_at")
        since = dt.datetime.fromisoformat(last) if last else t - dt.timedelta(days=1)
        self.notify(self.digest_text(since))
        self.db.set("digest_date", today)
        self.db.set("digest_at", t.isoformat())
        return True


# ── Telegram ────────────────────────────────────────────────────────────────

def make_notifier(cfg):
    env = load_env(cfg.get("telegram", {}).get("env_file", "~/my-claude-telegram-bot/.env"))
    token, chat = env.get("BOT_TOKEN"), env.get("ALLOWED_USER_ID")
    if not token or not chat:
        log("沒有 Telegram 設定，摘要只會印在 log")
        return lambda text: log("[摘要]\n" + text)

    def send(text):
        body = urllib.parse.urlencode({"chat_id": chat, "text": text,
                                       "disable_web_page_preview": "true"}).encode()
        try:
            with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage",
                                        data=body, timeout=20) as r:
                if json.load(r).get("ok"):
                    return
        except Exception as e:
            log("Telegram 傳送失敗：", type(e).__name__)
        log("[摘要]\n" + text)
    return send


# ── 進入點 ──────────────────────────────────────────────────────────────────

def connect(cfg):
    env = load_env(ENV_PATH)
    missing = [k for k in ("IMAP_USER", "IMAP_PASSWORD") if not env.get(k)]
    if missing:
        raise SystemExit(f"{ENV_PATH} 缺少 {', '.join(missing)}。請參考 .env.example 建立。")
    pw = env["IMAP_PASSWORD"].replace(" ", "")   # Google 的應用程式密碼顯示時有空格，去掉也能用
    return Gmail(env.get("IMAP_HOST", "imap.gmail.com"), env["IMAP_USER"], pw)


def cmd_check(cfg):
    gm = connect(cfg)
    print("✅ 登入成功：", gm.user)
    for k in ("\\Sent", "\\All", "\\Trash", "\\Junk"):
        print(f"  {k:7} → {gm.special.get(k, '（找不到）')}")
    print("  目前的分類標籤：", ", ".join(
        f"{cfg['labels'][v]}{'' if gm.has_mailbox(cfg['labels'][v]) else '（尚未建立）'}"
        for v in ("later", "news", "blackhole")))
    gm.select("INBOX")
    print("  收件匣信件數：", len(gm.search("ALL")))
    gm.close()


def cmd_preview(cfg, days):
    gm, db = connect(cfg), DB()
    Sorter(gm, db, cfg).refresh_contacts()
    gm.select("INBOX")
    msgs = gm.messages(gm.search("SINCE", _imap_date(days)))
    counts = {}
    print(f"收件匣最近 {days} 天共 {len(msgs)} 封（只是預覽，不會動信）\n")
    for m in msgs:
        v, why = classify(m, cfg, db, gm.user)
        counts[v] = counts.get(v, 0) + 1
        print(f"{v:9} | {why:12} | {m.sender[:32]:32} | {m.subject[:40]}")
    print("\n統計：", counts)
    gm.close()


def cmd_rule(args):
    if len(args) != 2 or args[1] not in VERDICTS + ("forget",):
        raise SystemExit("用法：rule <寄件者或@網域> <inbox|later|news|blackhole|forget>")
    key, verdict = args[0].lower(), args[1]
    db = DB()
    if verdict == "forget":
        db.forget_rule(key)
        print("已刪除規則：", key)
    else:
        db.set_rule(key, verdict, "手動指令")
        print(f"已設定：{key} → {verdict}")


def cmd_rules():
    rows = DB().c.execute("SELECT * FROM rules ORDER BY verdict, key").fetchall()
    for r in rows:
        print(f"{r['verdict']:9} {r['key']:40} {r['source']}  {r['updated'][:16]}")
    print(f"共 {len(rows)} 條")


def cmd_autoread(args, cfg):
    db = DB()
    if args[:1] == ["reset"] and len(args) == 2:
        print("已歸零：" if db.reset_autoread(args[1].lower()) else "原本就沒有計數：", args[1].lower())
        return
    threshold = int(cfg.get("auto_read_sender_threshold", 3) or 0)
    rows = db.c.execute("SELECT * FROM autoread_count ORDER BY count DESC, sender").fetchall()
    print(f"門檻：{threshold} 次（0 = 停用）。✅ = 已達門檻，新信一進來就標已讀")
    for r in rows:
        mark = "✅" if threshold and r["count"] >= threshold else "  "
        print(f"{mark} {r['count']:3} 次  {r['sender']:40} {r['updated'][:16]}")
    print(f"共 {len(rows)} 位寄件者")


def cmd_daemon(cfg):
    notify = make_notifier(cfg)
    db, gm, auth_failed_at = DB(), None, 0
    log(f"mailsort 啟動，模式：{cfg['mode']}")
    while True:
        try:
            cfg = load_config()                     # 每輪重新讀設定，改完不用重啟
            if gm is None:
                gm = connect(cfg)
                log("已連上 Gmail：", gm.user)
            Sorter(gm, db, cfg, notify).cycle()
        except imaplib.IMAP4.error as e:
            msg = str(e)
            log("IMAP 錯誤：", msg[:200])
            if gm:
                gm.close()
            gm = None
            if "AUTHENTICATIONFAILED" in msg.upper() or "Invalid credentials" in msg:
                if time.time() - auth_failed_at > 6 * 3600:
                    notify("⚠️ mailsort 無法登入 Gmail：應用程式密碼可能被撤銷或打錯了。"
                           "請更新 ~/mailsort/.env 後重啟 mailsort 服務。")
                    auth_failed_at = time.time()
                time.sleep(1800)
                continue
        except SystemExit:
            raise
        except Exception:
            log("錯誤：\n" + traceback.format_exc()[-1500:])
            if gm:
                gm.close()
            gm = None
        time.sleep(cfg.get("poll_seconds", 180))


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "help"
    if cmd in ("rule", "rules"):
        return cmd_rule(argv[2:]) if cmd == "rule" else cmd_rules()
    cfg = load_config()
    if cmd == "check":
        cmd_check(cfg)
    elif cmd == "preview":
        cmd_preview(cfg, int(argv[2]) if len(argv) > 2 else 7)
    elif cmd == "once":
        gm = connect(cfg)
        Sorter(gm, DB(), cfg, make_notifier(cfg)).cycle()
        gm.close()
    elif cmd == "digest":
        gm = connect(cfg)
        Sorter(gm, DB(), cfg, make_notifier(cfg)).maybe_digest(force=True)
        gm.close()
    elif cmd == "daemon":
        cmd_daemon(cfg)
    elif cmd == "autoread":
        cmd_autoread(argv[2:], cfg)
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv)
