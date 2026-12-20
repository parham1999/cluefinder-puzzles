"""Telegram review bot for new puzzles — always on, without a server.

GitHub Actions keeps this script running for ~5h40m at a time and it restarts itself
(plus an hourly safety trigger), so it is listening almost all the time. It long-polls
Telegram, so a ✅ / ❌ tap is answered within a second or two.

It owns three files (the generator never writes them, so the two never conflict):
  state/decisions.json  — approve / reject decisions (yours or automatic)
  state/telegram.json   — Telegram update offset
  feed/puzzles.json     — the signed, encrypted file the phones download
"""
import json, os, re, subprocess, sys, time, urllib.request

sys.path.insert(0, os.path.dirname(__file__))
import puzzlecrypt as pc
from common import *  # noqa: F401,F403

DIFF_FA = {1: "آسان", 2: "متوسط", 3: "سخت"}
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", str(5 * 3600 + 40 * 60)))
PULL_EVERY = 120          # fetch new puzzles from the generator every 2 minutes
PUBLISH_EVERY = 1800      # re-check automatic approvals every 30 minutes


# ── message text ───────────────────────────────────────────────────────────────
# Monthly batch: new puzzles are sent for review once a month, on this day, from this hour (UTC).
BATCH_DAY = int(os.environ.get("BATCH_DAY", "15"))
BATCH_HOUR_UTC = 8          # 08:30 UTC = 12:00 Tehran
BATCH_MINUTE_UTC = 30


def publish_time(e):
    """Unreviewed puzzles go live REVIEW_DAYS after they were sent to you,
    or 3 days before their date if that is sooner (never before they were sent, unless the date is that close)."""
    sent = e.get("sent") or (e["created"] if e.get("tg") else None)
    by_review = sent + REVIEW_DAYS * 86400 if sent else float("inf")
    by_day = int(dt.datetime.combine(day_date(e["day"]), dt.time(), dt.timezone.utc).timestamp()) - 3 * 86400
    return min(by_review, by_day)


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def review_text(entry, plain, status_line=None):
    fa, en = plain["content"]["fa"], plain["content"]["en"]
    d = day_date(entry["day"])
    lines = [
        f"🧩 معمای شمارهٔ {fa_digits(entry['day'])} — {jalali(d)} ({d.isoformat()})",
        f"📂 {CAT_FA.get(plain['category'], plain['category'])} · {DIFF_FA.get(plain['difficulty'], '')}",
        "",
        f"✅ جواب: <b>{esc(fa['answer'])}</b>  |  {esc(en['answer'])}",
        "",
    ]
    lines += [f"{fa_digits(i + 1)}. {esc(c)}" for i, c in enumerate(fa["clues"])]
    lines += ["", f"💡 {esc(fa['explanation'])}", "", "🇬🇧 " + " / ".join(esc(c) for c in en["clues"]), ""]
    lines.append(status_line or f"⏳ اگر کاری نکنی، {fa_digits(REVIEW_DAYS)} روز بعد خودکار تأیید می‌شود.")
    return "\n".join(lines)[:4000]


def buttons(entry):
    return {"inline_keyboard": [[{"text": "✅ تأیید", "callback_data": f"a:{entry['day']}:{entry['rev']}"},
                                 {"text": "❌ رد", "callback_data": f"r:{entry['day']}:{entry['rev']}"}]]}


def send_for_review(entry, plain):
    """Used by the generator for each new puzzle."""
    r = tg("sendMessage", chat_id=chat_id(), text=review_text(entry, plain), parse_mode="HTML", reply_markup=buttons(entry))
    return r.get("result", {}).get("message_id") if r.get("ok") else None


STATUS_LINE = {"approved": "✅ تأیید شد (تا قبل از روزش می‌توانی نظرت را عوض کنی)",
               "rejected": "❌ رد شد — یک معمای تازه جایش ساخته می‌شود. (تا قبل از روزش می‌توانی نظرت را عوض کنی)",
               "auto": "✅ خودکار تأیید شد (بدون بررسی؛ هنوز می‌توانی ردش کنی)"}


def git(*args):
    if os.environ.get("DRY_RUN"):
        return True
    return subprocess.run(["git", *args]).returncode == 0


class Bot:
    def __init__(self):
        self.master, self.priv = keys()
        self.state = load_state()
        self.dec = load_decisions()
        self.tgs = load_tg()
        self.tgs.setdefault("msgs", {})
        self.apply_msgs()
        self.dirty = False

    def apply_msgs(self):
        """Telegram message ids of the monthly batch live in telegram.json (the bot's own file)."""
        for e in self.state["entries"]:
            m = self.tgs["msgs"].get(f"{e['day']}:{e['rev']}")
            if m:
                e["tg"], e["sent"] = m

    def batch_due(self, now=None):
        t = dt.datetime.fromtimestamp(now or time.time(), dt.timezone.utc)
        return (t.day == BATCH_DAY and (t.hour, t.minute) >= (BATCH_HOUR_UTC, BATCH_MINUTE_UTC)
                and self.tgs.get("last_batch") != t.strftime("%Y-%m"))

    def send_batch(self):
        """Sends every puzzle that hasn't been sent yet, in date order — once a month."""
        self.pull()
        todo = sorted((e for e in current(self.state).values() if e["status"] == "pending" and not e.get("tg")),
                      key=lambda e: e["day"])
        self.tgs["last_batch"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m")
        if not todo:
            tg("sendMessage", chat_id=chat_id(), text="📬 بستهٔ ماهانه: این ماه معمای تازه‌ای برای بررسی نیست.")
            self.dirty = True
            return
        tg("sendMessage", chat_id=chat_id(), text=(
            f"📬 بستهٔ ماهانهٔ معماها رسید: {fa_digits(len(todo))} معما\n"
            f"هر کدام را که نخواهی رد کن؛ بقیه {fa_digits(REVIEW_DAYS)} روز بعد خودکار تأیید می‌شوند."))
        for e in todo:
            plain = pc.decrypt_entry(self.master, e)
            for _ in range(5):
                res = tg("sendMessage", chat_id=chat_id(), text=review_text(e, plain), parse_mode="HTML",
                         reply_markup=buttons(e))
                if res.get("ok"):
                    mid = res["result"]["message_id"]
                    e["tg"], e["sent"] = mid, int(time.time())
                    self.tgs["msgs"][f"{e['day']}:{e['rev']}"] = [mid, e["sent"]]
                    break
                m = re.search(r'"retry_after":\s*(\d+)', str(res.get("description", "")))
                time.sleep(int(m.group(1)) + 1 if m else 5)
            time.sleep(1.1)                # Telegram allows about one message a second
            self.dirty = True
            if len(self.tgs["msgs"]) % 25 == 0:
                self.save(publish_feed=False)
        tg("sendMessage", chat_id=chat_id(), text=self.status_text(), parse_mode="HTML")

    def find(self, day, rev):
        return next((e for e in self.state["entries"] if e["day"] == day and e["rev"] == rev), None)

    def decide(self, day, rev, status, by, message_id=None):
        """Records a decision (it can be changed later, until the puzzle's day).
        Returns (entry or None, result) — result is "ok", "same", "locked" or "missing"."""
        e = self.find(day, rev)
        if e is None:                      # a brand-new puzzle not pulled yet
            self.pull()
            e = self.find(day, rev)
            if e is None:
                return None, "missing"
        if by != "auto" and day <= today_day():
            return e, "locked"             # already shown to players
        key = f"{day}:{rev}"
        if self.dec.get(key, {}).get("status") == status and e.get("status") == status:
            return e, "same"
        self.dec[key] = {"status": status, "by": by, "at": int(time.time())}
        e.update(status=status, by=by)
        self.dirty = True
        mid = e.get("tg") or message_id
        if mid:
            plain = pc.decrypt_entry(self.master, e)
            line = STATUS_LINE["auto" if by == "auto" else status]
            # Buttons stay, so a wrong tap can be undone.
            tg("editMessageText", chat_id=chat_id(), message_id=mid, text=review_text(e, plain, line),
               parse_mode="HTML", reply_markup=buttons(e))
        return e, "ok"

    def replacement_of(self, e):
        """A newer puzzle made for the same day after this one was rejected (if any)."""
        return next((x for x in self.state["entries"] if x["day"] == e["day"] and x["rev"] > e["rev"]
                     and x["status"] != "rejected"), None)

    def auto_approve(self):
        now = time.time()
        for e in list(current(self.state).values()):
            if e["status"] == "pending" and e.get("created") and now >= publish_time(e):
                self.decide(e["day"], e["rev"], "approved", "auto")

    def ready_until(self, include_pending=False):
        """Last day the app can show, with no gap from today (bundled in the app + approved online)."""
        cur = current(self.state)
        ok = ("approved", "bundled") + (("pending",) if include_pending else ())
        d = today_day()
        while d + 1 <= self.state["bundled_last_day"] or (cur.get(d + 1) or {}).get("status") in ok:
            d += 1
        return d

    def short_status(self):
        d = self.ready_until()
        return f"📦 اپ تا {jalali(day_date(d))} معما دارد ({fa_digits(d - today_day())} روز)"

    def status_text(self):
        cur = current(self.state)
        online = [e for d, e in cur.items() if d > self.state["bundled_last_day"]]
        pend = sum(e["status"] == "pending" and bool(e.get("tg")) for e in online)
        appr = sum(e["status"] == "approved" and e["day"] > today_day() for e in online)
        bundled_left = max(0, self.state["bundled_last_day"] - today_day())
        ready = self.ready_until()
        maybe = self.ready_until(include_pending=True)
        last = max(cur) if cur else 0
        lines = [
            "📊 وضعیت معماها",
            f"امروز: معمای {fa_digits(today_day())} ({jalali(day_date(today_day()))})",
            "",
            f"✅ اپ تا <b>{jalali(day_date(ready))}</b> معما دارد",
            f"   یعنی {fa_digits(ready - today_day())} روز آینده، بدون جای خالی",
            f"   (داخل خود اپ: {fa_digits(bundled_left)} · تأییدشدهٔ آنلاین: {fa_digits(appr)})",
            "",
            f"⏳ در انتظار بررسی تو: {fa_digits(pend)}",
        ]
        if maybe > ready:
            lines.append(f"   اگر این‌ها هم تأیید شوند: تا {jalali(day_date(maybe))}")
        unsent = sum(e["status"] == "pending" and not e.get("tg") for e in online)
        lines.append(f"📬 آمادهٔ ارسال در بستهٔ ماهانهٔ بعدی ({fa_digits(BATCH_DAY)} هر ماه): {fa_digits(unsent)}")
        lines += [f"🛠 ساخته‌شده تا: معمای {fa_digits(last)} ({jalali(day_date(last))})", "",
                  "برای وضعیت: دکمهٔ «📊 وضعیت» پایین صفحه",
                  "برای رد یا تأیید با شماره: بنویس «رد ۱۲۳» یا «تأیید ۱۲۳»"]
        return "\n".join(lines)

    def handle(self, u):
        self.tgs["offset"] = u["update_id"] + 1
        self.dirty = True
        if "callback_query" in u:
            q = u["callback_query"]
            m = re.fullmatch(r"([ar]):(\d+):(\d+)", q.get("data", ""))
            if str(q["from"]["id"]) != chat_id() or not m:
                tg("answerCallbackQuery", callback_query_id=q["id"])
                return
            status = "approved" if m.group(1) == "a" else "rejected"
            # Decide FIRST, then tell the truth about what happened.
            e, res = self.decide(int(m.group(2)), int(m.group(3)), status, "owner",
                                 message_id=q.get("message", {}).get("message_id"))
            if res == "missing":
                note = "⏳ این معما هنوز روی سرور ثبت نشده. یک دقیقه دیگر دوباره بزن."
            elif res == "locked":
                note = "🔒 روز این معما رسیده و به بازیکن‌ها نشان داده شده؛ دیگر قابل تغییر نیست."
            elif res == "same":
                note = "همین الان هم " + ("تأیید" if status == "approved" else "رد") + " شده است."
            else:
                note = ("✅ تأیید شد" if status == "approved" else "❌ رد شد") + "\n" + self.short_status()
            tg("answerCallbackQuery", callback_query_id=q["id"], text=note, show_alert=res in ("missing", "locked"))
            if res == "ok" and status == "approved":
                rep = self.replacement_of(e)
                if rep:
                    tg("sendMessage", chat_id=chat_id(), text=(
                        f"ℹ️ برای روز {fa_digits(e['day'])} قبلاً یک معمای جایگزین ساخته شده بود. "
                        f"اگر می‌خواهی همین معما بماند، معمای جایگزین را رد کن (یا بنویس «رد {fa_digits(e['day'])}»)."))
        elif "message" in u:
            msg = u["message"]
            if str(msg.get("chat", {}).get("id")) != chat_id():
                return
            text = (msg.get("text") or "").strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789"))
            m = re.fullmatch(r"(رد|تایید|تأیید|reject|approve)\s*(\d+)", text, re.I)
            if m:
                day = int(m.group(2))
                live = current(self.state).get(day)
                if live:
                    status = "rejected" if m.group(1).lower() in ("رد", "reject") else "approved"
                    _, res = self.decide(day, live["rev"], status, "owner")
                    txt = ("🔒 روز این معما رسیده؛ دیگر قابل تغییر نیست." if res == "locked"
                           else f"معمای {fa_digits(day)}: {'رد شد ❌' if status == 'rejected' else 'تأیید شد ✅'}\n" + self.short_status())
                    tg("sendMessage", chat_id=chat_id(), text=txt)
                else:
                    tg("sendMessage", chat_id=chat_id(), text=f"معمای شمارهٔ {fa_digits(day)} پیدا نشد.")
            elif text in ("/start", "/status", "وضعیت", "📊 وضعیت"):
                tg("sendMessage", chat_id=chat_id(), text=self.status_text(), parse_mode="HTML",
                   reply_markup={"keyboard": [[{"text": "📊 وضعیت"}]], "resize_keyboard": True, "is_persistent": True})

    def save(self, publish_feed=True):
        save_decisions(self.dec)
        json.dump(self.tgs, open(TG_STATE, "w"))
        if publish_feed:
            publish(self.state, self.priv)
        self.dirty = False
        if os.environ.get("DRY_RUN"):
            return
        git("add", "state/decisions.json", "state/telegram.json", "feed")
        if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode == 0:
            return
        feed_changed = "feed/" in subprocess.run(["git", "diff", "--cached", "--name-only"], capture_output=True, text=True).stdout
        git("commit", "-q", "-m", "review bot")
        for i in range(5):
            if git("pull", "-q", "--rebase", "origin", "main") and git("push", "-q", "origin", "HEAD:main"):
                break
            time.sleep(3 * (i + 1))
        if feed_changed:
            try:
                urllib.request.urlopen(f"https://purge.jsdelivr.net/gh/{os.environ.get('GITHUB_REPOSITORY', '')}@main/feed/puzzles.json", timeout=15).read()
            except Exception:
                pass

    def pull(self):
        if self.dirty:
            self.save(publish_feed=False)
        git("pull", "-q", "--rebase", "origin", "main")
        self.state = load_state()
        self.apply_msgs()


def main():
    bot = Bot()
    end = time.time() + RUN_SECONDS
    last_pull = last_publish = 0
    tg("deleteWebhook")   # long polling needs no webhook
    print(f"listening until {time.strftime('%H:%M', time.gmtime(end))} UTC")
    while time.time() < end:
        now = time.time()
        if now - last_pull > PULL_EVERY:
            bot.pull(); last_pull = now
        r = tg("getUpdates", offset=bot.tgs["offset"], timeout=50, allowed_updates=["message", "callback_query"])
        for u in (r.get("result") or []) if r.get("ok") else []:
            try:
                bot.handle(u)
            except Exception as ex:
                print("update failed:", ex)
        if not r.get("ok"):
            time.sleep(10)
        if bot.batch_due():
            bot.send_batch()
        if bot.dirty or time.time() - last_publish > PUBLISH_EVERY:
            bot.auto_approve()
            bot.save()
            last_publish = time.time()
        if os.environ.get("DRY_RUN"):
            break
    bot.auto_approve()
    bot.save()


if __name__ == "__main__":
    missing = [k for k in ("PUZZLE_MASTER_KEY", "PUZZLE_SIGNING_KEY", "REVIEW_BOT_TOKEN", "REVIEW_CHAT_ID") if not os.environ.get(k)]
    if missing and not os.environ.get("DRY_RUN"):
        print("Secrets not set yet:", ", ".join(missing), "— skipping.")
        sys.exit(0)
    main()
