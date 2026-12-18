"""Telegram saruna ar Edgaru:
  • atbilde (Reply) uz bota ziņu ar jautājumu -> GPT atbild, zinot visu par šo sludinājumu un tirgu
  • ss.com / ss.lv saite -> pilns vērtējums
  • ekrānuzņēmums vai iekopēts sludinājuma teksts (FB u.c.) -> vērtējums
  • pogas ✅ Nopirku (-> pirkumu tabula) / 👎 Neinteresē
  • brīva ziņa -> GPT nosaka nolūku: jautājums par pēdējo sludinājumu / tirgus jautājums no datubāzes /
    iekopēts sludinājums / mērķa cena / atskaite; nesaprotot — pasaka, ko saprata, un rāda iespējas
  • pēc restarta (deploy) apstrādā ziņas, kas atnākušas pēdējās 30 min
Atbild TIKAI uz TELEGRAM_CHAT_ID; citiem — klusums.
"""
from __future__ import annotations

import html
import json
import logging
import re
import threading
import time
from datetime import timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy import BigInteger, Column, DateTime, Integer, String, Table, Text, delete, select, update

from . import config, db, dealer, guide, inventory, parser, telegram
from .deals import CONDITION_LV, CONF_LV, MAX_NEW_RATIO, MIN_MARGIN, MIN_PROFIT, DealEngine, age_line, gen_line, hybrid_lines, shop_line
from .http import Client

log = logging.getLogger(__name__)

tg_messages = Table(
    "tg_messages", db.metadata,
    Column("message_id", BigInteger, primary_key=True),
    Column("ss_id", String(40)),
    Column("kind", String(20)),          # listing | answer | purchase | text
    Column("ref", Integer),              # purchase id
    Column("sent_at", DateTime),
)

# Diagnostika: bots pats raksta savu stāvokli (Claude var lasīt ar read-only lomu; Railway žurnālu nav)
bot_status = Table(
    "bot_status", db.metadata,
    Column("key", String(40), primary_key=True),
    Column("value", Text),
    Column("updated_at", DateTime),
)
WATCHDOG_SECONDS = 60
STUCK_SECONDS = 180       # getUpdates long-poll ir 30 s — ja >3 min nav cikla, pavediens ir iesprūdis

SS_URL = re.compile(r"https?://(?:www\.|m\.)?ss\.(?:com|lv)(/msg/[^\s?#]+\.html)", re.I)
VINTED_URL = re.compile(r"https?://(?:www\.)?vinted\.[a-z.]+/items/(\d+)(?:-([\w-]+))?", re.I)
MINE_RE = re.compile(r"\b(mans|manējais|manejais|mana|manu|savs|savu|мой|моё|мое)\b", re.I)
BUY_SELL_RE = re.compile(r"^\s*(nopirku|paņēmu|panemu|ieraksti pirkumu:?|pārdevu|pardevu|atdevu)\s+(.+?)\s+"
                         r"(?:(\d{1,2})\.(\d{1,2})\.?\s+)?(?:par|pa|за)\s*(\d+(?:[.,]\d{1,2})?)\s*(?:€|eur\w*)?"
                         r"\s*(?:[:\n]\s*(.+?))?\s*$",
                         re.I | re.S)
# detaļas pēc cenas: "… par 80: i7-6700HQ, GTX 960M, 8GB DDR4" (vai katra jaunā rindā)
PARTS_RE = re.compile(r"(?:\bpar|\bpa|за)\s*\d+(?:[.,]\d{1,2})?\s*(?:€|eur\w*)?\s*[:\n]\s*(.+)$", re.I | re.S)
ARCHIVE_RE = re.compile(r"^\s*(/no_?jauna|s[āa]kam\s+(visu\s+)?no\s+jauna|arhiv[ēe]\w*\s+(visus\s+)?pirkumus)\b", re.I)
TYPE_LV = {"laptop": "💻 portatīvais", "desktop": "🖥 stacionārais"}


# "nopirku portatīvo/šodien/vakar Asus …" — šie vārdi nav preces nosaukums
FILLER_RE = re.compile(r"^(?:\s*(?:portat[iī]v\w*|stacion[āa]r\w*|dator\w*|klēpjdator\w*|šodien|sodien|vakar|"
                       r"aizvakar|pirkumu:?|vienu|jaunu|lietotu)\b)+", re.I)


def split_parts(raw: Optional[str]) -> List[str]:
    return [p.strip(" .-•*") for p in re.split(r"[,;\n+]", raw or "") if p.strip(" .-•*")]


SOLD_RE = re.compile(r"\b(pārdev|pardev|atdev|продал|отдал)", re.I)
SALE_PRICE_RE = re.compile(r"(?:\bpar|\bpa|\bза)\s*(\d+(?:[.,]\d{1,2})?)", re.I)
FB_URL = re.compile(r"facebook\.com|fb\.com|fb\.me", re.I)
PRICE_RE = re.compile(r"(\d[\d\s.,]{0,7})\s*(?:€|eur|eiro)", re.I)

HELP = (
    "👋 <b>Ko es protu</b> — raksti brīvi, sapratīšu:\n"
    "• <b>Jautājums par sludinājumu</b> — atbildi uz manu ziņu vai vienkārši raksti "
    "(„par cik kaulēties?” — pieņemšu, ka par pēdējo)\n"
    "• <b>Tirgus</b> — „cik maksā RTX 3060?”, „pa cik pārdot ThinkPad T480?”\n"
    "• <b>ss.com saite</b>, <b>ekrānuzņēmums</b> vai iekopēts sludinājums ar cenu — novērtēšu\n"
    "• 🛍 <b>Vinted</b> ekrānuzņēmums — rēķinu ar nodevu un piegādi, saku, cik piedāvāt (atsevišķa bāze)\n"
    "• <b>Mērķa cena</b> — „paziņo, ja NVMe 1TB zem 50 €”\n"
    "• <b>Atskaite</b> — „kā gāja šonedēļ?”\n"
    "• <b>Pirkums</b> — „nopirku Toshiba NVMe 512GB par 42,50” (var pielikt datumu)\n"
    "• <b>Pirkums ar detaļām</b> — „nopirku portatīvo Asus N551VW par 80: i7-6700HQ, GTX 960M, 8GB DDR4, "
    "SSD 500GB” — pašizmaksu sadalu pa detaļām; detaļas var pārdot atsevišķi\n"
    "• <b>Sākam no jauna</b> — vecos pirkumus nolieku arhīvā (paliek lasīšanai, uzskaitē neskaitās)\n"
    "• <b>Pārdevu</b> — „pārdevu &lt;saite vai prece&gt; par 350” — rēķinu peļņu\n"
    "• <b>Mans sludinājums</b> + ss.com saite — neziņoju, nejaucu statistikā, sasaistu ar pirkumu\n"
    "• ✅ <b>Nopirku</b> / 👎 <b>Neinteresē</b> pogas zem sludinājumiem\n"
)

MARKET_SYSTEM = (
    "Tu esi Edgara palīgs lietotas datortehnikas tālākpārdošanā Rīgā. Tev ir dati no viņa ss.com datubāzes "
    "(privātie sludinājumi; 'pazudis' ≈ pārdots, 'dienas' = cik ilgi bija ievietots) un cenu ceļvedis. "
    "Edgara noteikumi: pērk, ja peļņa ≥ {margin:.0f}%, mazlietotu ne dārgāk par {ratio:.0f}% no jaunas cenas. "
    "Atbildi LATVISKI, uzrunā ar 'tu', īsi (līdz ~10 rindām), ar konkrētiem skaitļiem: tipiskā cena, cik ātri "
    "pārdodas, par cik pirkt (≈ mediāna/1.2), par cik likt pārdošanā. Detaļas un portatīvos/datorus ar to pašu "
    "detaļu vērtē ATSEVIŠĶI (videokarte ≠ portatīvais ar to). Ja datu maz vai nav — saki godīgi un "
    "iesaki precīzāku vaicājumu. Bez Markdown virsrakstiem; treknrakstu drīkst ar **."
)
# Vinted pircēja aizsardzības nodeva: 0,70 € + 5 % (34,17 → 36,58 €; 20,00 → 21,70 €)
VINTED_FEE_FIXED, VINTED_FEE_PCT = 0.70, 0.05
# piegāde pakomāts→pakomāts (Latvijas Pasts / DPD, 2026): XS ~1,7–2,5, S ~2,1–3, M ~2,9–4, L ~3,8–5
VINTED_SHIPPING = {"ram": 2.0, "storage": 2.0, "cpu": 2.0, "cooler": 2.5, "gpu": 2.5, "motherboard": 2.5,
                   "psu": 3.0, "laptop": 3.5, "monitor": 5.0, "case": 5.0, "desktop": 5.0, "bundle": 5.0}


def vinted_fee(price: float) -> float:
    return round(VINTED_FEE_FIXED + price * VINTED_FEE_PCT, 2)


CATEGORY_LV = {"noutbooks": "portatīvais", "pc": "dators", "completing-pc": "detaļa"}
BACKLOG_MINUTES = 30  # pēc restarta apstrādājam ziņas, kas atnākušas pēdējās N minūtēs

QA_SYSTEM = (
    "Tu esi Edgara palīgs lietotas datortehnikas pirkšanā un tālākpārdošanā Rīgā. "
    "Edgara noteikumi: pērk tikai, ja peļņa ≥ {margin:.0f}%, mazlietotu — ne dārgāk par {ratio:.0f}% no jaunas cenas, "
    "budžets līdz ~700 €, tikai Rīgā. Atbildi LATVISKI, uzrunā viņu ar 'tu', īsi (līdz ~8 rindām), konkrēti un ar "
    "skaitļiem no dotajiem datiem. Bez Markdown virsrakstiem; treknrakstu drīkst ar **. "
    "Ja datos atbildes nav, saki to godīgi un iesaki, ko pajautāt pārdevējam. Neizdomā specifikācijas."
)


class TgBot:
    def __init__(self, store: db.Store, deals: DealEngine):
        self.store = store
        self.deals = deals
        self.client = Client(delay_min=1, delay_max=2)  # atsevišķs no skrāpja klienta
        self.beat = time.time()
        self.gen = 0
        self.stage = "start"

    # ---------------------------------------------------------- infrastruktūra

    def install(self) -> None:
        telegram.on_sent = self._record

    def _record(self, message_id: int, ss_id: Optional[str], kind: str, ref: Optional[int]) -> None:
        try:
            with self.store.engine.begin() as c:
                c.execute(tg_messages.insert().values(message_id=message_id, ss_id=ss_id, kind=kind,
                                                      ref=ref, sent_at=db.now()))
        except Exception as e:  # dublikāts u.tml. — nav kritiski
            log.debug("tg_messages: %s", e)

    def start_in_thread(self) -> None:
        if not config.TELEGRAM_BOT_TOKEN:
            return
        self.install()
        cid = config.TELEGRAM_CHAT_ID
        self.status("config", f"chat_id len={len(cid)} digits={cid.lstrip('-').isdigit()} "
                              f"token_len={len(config.TELEGRAM_BOT_TOKEN)}")
        self._spawn()
        threading.Thread(target=self.watchdog, daemon=True, name="tgbot-watchdog").start()
        log.info("Telegram saruna ieslēgta")

    def _spawn(self) -> None:
        self.gen += 1
        self.beat = time.time()
        g = self.gen
        threading.Thread(target=self._run_safe, args=(g,), daemon=True, name=f"tgbot-{g}").start()
        self.status("started", f"gen {g}")

    def _run_safe(self, gen: int) -> None:
        try:
            self.run(gen)
        except BaseException:
            import traceback
            self.status("crash", traceback.format_exc()[-1500:])
            log.exception("Telegram pavediens nomira")

    def status(self, key: str, value: str) -> None:
        try:
            with self.store.engine.begin() as c:
                c.execute(delete(bot_status).where(bot_status.c.key == key))
                c.execute(bot_status.insert().values(key=key, value=value[:4000], updated_at=db.now()))
        except Exception as e:
            log.warning("bot_status: %s", e)

    def watchdog(self) -> None:
        """Ik minūti: sirdspuksts DB; ja ziņu cikls iesprūdis — steks DB un jauns pavediens."""
        import sys
        import traceback
        while True:
            time.sleep(WATCHDOG_SECONDS)
            age = time.time() - self.beat
            self.status("heartbeat", f"gen {self.gen} stage={self.stage} beat_age={age:.0f}s "
                                     f"last_tg_error={telegram.last_error}")
            if age > STUCK_SECONDS:
                frames = sys._current_frames()
                stacks = []
                for t in threading.enumerate():
                    if t.name.startswith("tgbot-") and t.name != "tgbot-watchdog" and t.ident in frames:
                        stacks.append(t.name + ":\n" + "".join(traceback.format_stack(frames[t.ident])[-12:]))
                self.status("stuck", f"stage={self.stage} age={age:.0f}s\n" + "\n".join(stacks))
                log.error("Telegram cikls iesprūdis (%s, %.0f s) — palaižu no jauna", self.stage, age)
                self._spawn()

    def run(self, gen: int = 1) -> None:
        try:  # vienreizējs uzskaites restarts (2026-12-18); marķieris neļauj atkārtot
            from . import seed_1218
            seed_1218.seed(self)
        except Exception:
            log.exception("Uzskaites restarts neizdevās")
        # Startā: ziņas, kas atnākušas restarta (deploy) laikā, apstrādājam; senākas izlaižam
        pending = telegram.get_updates(None, timeout=0)
        offset = pending[-1]["update_id"] + 1 if pending else None
        cutoff = time.time() - BACKLOG_MINUTES * 60
        for u in pending:
            # pogas nospiešanai laika nav (ir tikai sākotnējās ziņas laiks) — tās apstrādājam vienmēr
            when = u["message"].get("date", 0) if "message" in u else time.time()
            if when >= cutoff:
                try:
                    self.handle(u)
                except Exception:
                    log.exception("Telegram ziņas apstrāde neizdevās")
        while gen == self.gen:
            self.beat = time.time()
            self.stage = "getUpdates"
            try:
                for u in telegram.get_updates(offset):
                    offset = u["update_id"] + 1
                    self.beat = time.time()
                    self.stage = f"handle {u['update_id']}"
                    self.status("last_update", f"{u['update_id']} keys={sorted(u)} "
                                               f"chat={(u.get('message') or {}).get('chat', {}).get('id')}")
                    try:
                        self.handle(u)
                    except Exception:
                        log.exception("Telegram ziņas apstrāde neizdevās")
                        telegram.send_text("⚠️ Kaut kas nogāja greizi, mēģini vēlreiz.")
            except Exception:
                log.exception("Telegram getUpdates kļūda")
                time.sleep(10)

    @staticmethod
    def _is_owner(chat: Dict[str, Any]) -> bool:
        ok = str(chat.get("id", "")).strip() == str(config.TELEGRAM_CHAT_ID).strip()
        if not ok:  # svešiniekiem — klusums, bet žurnālā redzams (lai kļūda nekad vairs nav neredzama)
            log.warning("Telegram: ziņa no cita čata %s — ignorēju", chat.get("id"))
        return ok

    def handle(self, u: Dict[str, Any]) -> None:
        if "callback_query" in u:
            cq = u["callback_query"]
            if not self._is_owner(cq.get("message", {}).get("chat", {})):
                return
            return self.on_button(cq)
        m = u.get("message") or {}
        if not self._is_owner(m.get("chat", {})):
            return
        log.info("Telegram ziņa: %s", "foto" if m.get("photo") else (m.get("text") or m.get("caption") or "?")[:60])
        text = (m.get("text") or m.get("caption") or "").strip()
        mid = m["message_id"]
        telegram.typing()

        if text.startswith("/start") or text.startswith("/palidziba") or text.startswith("/help"):
            telegram.send_text(HELP)
            return
        if ARCHIVE_RE.match(text):
            n = len({i.purchase_id for i in inventory.active_items(self.store, ("stock", "listed", "sold"))})
            telegram.send_text(
                f"🗂 Nolikt arhīvā visus pašreizējos pirkumus ({n})? Tie paliks datubāzē lasīšanai, bet "
                "uzskaitē, peļņā un pārdošanas meklēšanā vairs neskaitīsies. Pēc tam ieraksti visu no jauna.",
                reply_to=mid, buttons=[[{"text": "✅ Jā, arhivēt", "callback_data": "arch:yes"},
                                        {"text": "Atcelt", "callback_data": "arch:no"}]])
            return
        reply = m.get("reply_to_message")
        if reply:
            ref = self._lookup(reply["message_id"])
            if ref and ref["kind"] == "purchase" and ref["ref"] and _number(text) is not None:
                return self.set_purchase_price(ref["ref"], _number(text), mid)
            paid = _paid(text)
            if ref and ref["kind"] == "purchase" and ref["ref"] and paid is not None:
                # "šo es nopirku pa 200" kā atbilde uz pirkuma ziņu = tā paša pirkuma cena (ne jauns pirkums!)
                return self.set_purchase_price(ref["ref"], paid, mid)
            if ref and ref["ss_id"] and paid is not None and BOUGHT_RE.search(text):
                # atbilde uz sludinājumu: "nopirku par 200" = šis sludinājums, par šo summu
                return self.buy_listing(ref["ss_id"], paid, mid)
            if ref and ref["kind"] == "purchase" and not ref["ss_id"]:
                telegram.send_text("Nesapratu. Lai nomainītu šī pirkuma summu, atbildi ar skaitli, piem. <code>200</code>.",
                                   reply_to=mid)
                return
            if ref and ref["ss_id"]:
                it = self.deals.ai.classify_intent(text, self._title(ref["ss_id"])) if self.deals.ai.enabled else None
                if it and it["intent"] == "correction":
                    return self.correct(ref["ss_id"], text, mid)
                return self.answer(ref["ss_id"], text, mid)
        if m.get("photo"):
            return self.review_screenshot(m["photo"][-1]["file_id"], text, mid)
        doc = m.get("document") or {}
        if (doc.get("mime_type") or "").startswith("image/"):  # attēls nosūtīts kā fails
            return self.review_screenshot(doc["file_id"], text, mid, mime=doc["mime_type"])
        vlink = VINTED_URL.search(text)
        if vlink:
            price = PRICE_RE.search(text)
            if not price:
                telegram.send_text("Vinted lapu atvērt nevaru (tā aizsargāta pret botiem). Atsūti <b>ekrānuzņēmumu</b> "
                                   "(vari pielikt saiti kā parakstu) vai uzraksti cenu, piem. „… 34 €”.", reply_to=mid)
                return
            title = (vlink.group(2) or "").replace("-", " ") or text
            return self.review_vinted(title, text, parser.parse_price(price.group(0).replace("eur", "€")), None,
                                      vlink.group(0), vlink.group(1), mid)
        link = SS_URL.search(text)
        if link and SOLD_RE.search(text):
            m = SALE_PRICE_RE.search(text) or PRICE_RE.search(text)
            if not m:
                telegram.send_text("Par cik pārdevi? Uzraksti, piem. „pārdevu <saite> par 350”.", reply_to=mid)
                return
            return self.mark_mine("https://www.ss.com" + link.group(1), mid,
                                  sold_price=float(re.sub(r"[^\d.,]", "", m.group(1)).replace(",", ".")))
        if link and MINE_RE.search(text):
            return self.mark_mine("https://www.ss.com" + link.group(1), mid)
        if link:
            return self.review_link("https://www.ss.com" + link.group(1), mid)
        if FB_URL.search(text):
            telegram.send_text("Facebook saiti atvērt nevaru (Facebook to aizliedz). Atsūti <b>ekrānuzņēmumu</b> "
                               "vai iekopē sludinājuma tekstu ar cenu — novērtēšu.", reply_to=mid)
            return
        if len(text) > 120 and PRICE_RE.search(text):
            return self.review_text(text, None, mid)  # garš teksts ar cenu = iekopēts sludinājums
        if not text:
            telegram.send_text("Šāda veida ziņu (" + ", ".join(k for k in ("sticker", "voice", "document", "video")
                               if k in m) + ") vēl nesaprotu.\n\n" + HELP, reply_to=mid)
            return
        return self.route(text, mid)

    # ---------------------------------------------------------- brīvas ziņas: ko Edgars grib?

    def last_alert(self) -> Optional[tuple]:
        """Pēdējais sludinājums, ko bots sūtīja -> (ss_id, virsraksts)"""
        L = db.listings
        with self.store.engine.connect() as c:
            r = c.execute(select(tg_messages.c.ss_id, L.c.title).join(L, L.c.ss_id == tg_messages.c.ss_id)
                          .where(tg_messages.c.kind == "listing")
                          .order_by(tg_messages.c.sent_at.desc()).limit(1)).first()
        return (r.ss_id, r.title) if r else None

    def _title(self, ss_id: str) -> Optional[str]:
        with self.store.engine.connect() as c:
            t = c.execute(select(db.listings.c.title).where(db.listings.c.ss_id == ss_id)).scalar()
        return (t or "")[:120] or None

    def correct(self, ss_id: str, text: str, mid: int) -> None:
        """✏️ Edgars labo sludinājuma faktus (pārdevējs sarakstījis nepareizi) -> jauna analīze un vērtējums.
        Labojums glabājas ai_json.edgars_correction un pārspēj sludinājuma tekstu."""
        L = db.listings
        with self.store.engine.connect() as c:
            r = c.execute(select(L).where(L.c.ss_id == ss_id)).first()
        if r is None:
            telegram.send_text("Šo sludinājumu vairs neatrodu datubāzē.", reply_to=mid)
            return
        old = json.loads(r.ai_json or "{}")
        notes = [n for n in (old.get("edgars_correction") or "").split(" | ") if n] + [text.strip()]
        l = db.row_to_listing(r)
        l.description = ((l.description or "") +
                         "\n\n=== VERIFIED BY THE BUYER (Edgars) — these facts are TRUE and OVERRIDE the ad text, "
                         "title and parameters above: " + " | ".join(notes) + " ===")
        facts = self.deals.analyse(l, force=True)
        if not facts:
            telegram.send_text("Neizdevās pārrēķināt (AI kļūda). Pamēģini vēlreiz.", reply_to=mid)
            return
        facts["edgars_correction"] = " | ".join(notes)
        with self.store.engine.begin() as c:
            c.execute(update(L).where(L.c.ss_id == ss_id).values(ai_json=json.dumps(facts, ensure_ascii=False)))
        changed = [f"{k}: {old.get(k)} → {facts.get(k)}" for k in ("model_key", "storage_gb", "ram_gb", "gpu", "cpu",
                                                                     "condition", "defects")
                   if old.get(k) != facts.get(k)]
        telegram.send_text("✏️ Pieņemts labojums" + (":\n" + html.escape("\n".join(changed)) if changed else
                           " (fakti nemainījās — to ņemšu vērā vērtējumā)") + "\nPārrēķinu…", reply_to=mid)
        self._review(l, facts, mid, source="✏️")

    def route(self, text: str, mid: int) -> None:
        # pirkums/pārdošana bez AI (strādā arī, ja OpenAI nav pieejams)
        m = BUY_SELL_RE.match(text)
        if m:
            from datetime import date
            when = f"{date.today().year}-{int(m.group(4)):02d}-{int(m.group(3)):02d}" if m.group(3) else None
            price = float(m.group(5).replace(",", "."))
            if m.group(1).lower().startswith(("nopirk", "paņēm", "panem", "ieraksti")):
                return self.record_purchase(m.group(2).strip(" ,"), price, text, mid, when,
                                            parts=split_parts(m.group(6)))
            return self.record_sale(m.group(2).strip(" ,"), price, when, mid)
        if not self.deals.ai.enabled:
            telegram.send_text(HELP, reply_to=mid)
            return
        last = self.last_alert()
        it = self.deals.ai.classify_intent(text, last[1][:120] if last else None)
        if not it:
            telegram.send_text("Neizdevās saprast (AI kļūda). Pamēģini vēlreiz.\n\n" + HELP, reply_to=mid)
            return
        intent, query, price = it["intent"], (it.get("query") or "").strip(), it.get("price")
        log.info("Telegram nolūks: %s | %s | %s", intent, query, price)
        if intent == "listing_question":
            if not last:
                telegram.send_text("Vēl neesmu sūtījis nevienu sludinājumu. Atsūti ss.com saiti, par kuru jautā.",
                                   reply_to=mid)
                return
            telegram.send_text(f"<i>Pieņemu, ka jautā par pēdējo: {html.escape(last[1][:80])}. "
                               "Par citu — atbildi tieši uz tā ziņu.</i>", reply_to=mid)
            return self.answer(last[0], text, mid)
        if intent == "market_question" and query:
            return self.market_answer(query, text, mid)
        if intent == "evaluate_listing":
            if "vinted" in text.lower():
                p = price or (parser.parse_price(PRICE_RE.search(text).group(0).replace("eur", "€"))
                              if PRICE_RE.search(text) else None)
                if p:
                    return self.review_vinted(text.splitlines()[0][:120], text, float(p), None, None, None, mid)
            return self.review_text(text, price, mid)
        if intent == "set_target" and query:
            return self.set_target_from_text(query, price, mid)
        if intent == "record_purchase":
            if not query or not price:
                telegram.send_text("Lai ierakstītu pirkumu, vajag preci un summu, piem. "
                                   "„nopirku Toshiba NVMe 512GB par 42,50”.", reply_to=mid)
                return
            pm = PARTS_RE.search(text)
            return self.record_purchase(query, float(price), text, mid, it.get("date"),
                                        parts=split_parts(pm.group(1) if pm else None))
        if intent == "record_sale":
            if not query or not price:
                telegram.send_text("Lai ierakstītu pārdošanu, vajag preci un summu, piem. "
                                   "„pārdevu Toshiba NVMe 512GB par 60” vai „pārdevu <ss.com saite> par 350”.",
                                   reply_to=mid)
                return
            return self.record_sale(query, float(price), it.get("date"), mid)
        if intent == "weekly_report":
            from . import report
            telegram.send_text(report.build(self.store, 7), reply_to=mid)
            return
        reply = (it.get("reply_lv") or "").strip()
        if intent in ("market_question", "set_target") and not query:
            reply = "Nesapratu, par kuru preci. Uzraksti precīzāk, piem. „cik maksā RTX 3060 12GB?”"
        telegram.send_text(html.escape(reply) + "\n\n" + HELP if reply else HELP, reply_to=mid)

    def _matching(self, query: str):
        """Privātie sludinājumi (60 d) un ceļveža grupas, kas satur visus vaicājuma vārdus."""
        tokens = [t for t in re.split(r"[\s,/]+", query.lower()) if t]
        def hit(*parts) -> bool:
            blob = " ".join(p or "" for p in parts).lower()
            squashed = blob.replace(" ", "")
            return all(t in blob or t in squashed for t in tokens)
        L = db.listings
        since = db.now() - timedelta(days=60)
        with self.store.engine.connect() as c:
            groups = [g for g in c.execute(select(guide.price_guide)).all() if hit(g.guide_key)]
            rows = [r for r in c.execute(
                select(L.c.title, L.c.model_key, L.c.guide_key, L.c.price, L.c.status, L.c.city, L.c.category,
                       L.c.first_seen, L.c.last_seen, L.c.disappeared_at)
                .where(L.c.is_dealer == 0, L.c.price.isnot(None), L.c.first_seen >= since,
                       L.c.status.in_(["active", "disappeared"]))).all()
                if hit(r.title, r.model_key, r.guide_key)]
        rows.sort(key=lambda r: r.first_seen, reverse=True)
        return groups, rows

    def market_answer(self, query: str, question: str, mid: int) -> None:
        groups, rows = self._matching(query)
        if not groups and not rows:
            telegram.send_text(f"Par „{html.escape(query)}” pēdējās 60 dienās datubāzē nekā nav. "
                               "Pamēģini īsāk/citādi, piem. „3060” vai „t480”.", reply_to=mid)
            return
        ctx = {
            "vaicājums": query,
            "cenu_ceļvedis": [{"grupa": g.guide_key, "sludinājumi": g.n, "mediāna": g.price_median,
                               "min": g.price_min, "max": g.price_max, "pārdodas_dienās": g.days_to_sell,
                               "jauns_LV_no": g.new_min, "pirkt_līdz": g.buy_max,
                               "lētākais_aktīvais": g.cheapest_price} for g in groups[:8]],
            "sludinājumi": [{"kategorija": CATEGORY_LV.get(r.category, r.category),
                             "virsraksts": (r.title or "")[:70], "cena": r.price,
                             "statuss": "pazudis" if r.status == "disappeared" else "aktīvs",
                             "dienas": round(((r.disappeared_at or r.last_seen) - r.first_seen).total_seconds() / 86400, 1)}
                            for r in rows[:40]],
            "kopā_atrasti": len(rows),
        }
        system = MARKET_SYSTEM.format(margin=MIN_MARGIN * 100, ratio=MAX_NEW_RATIO * 100)
        out = self.deals.ai.chat(system, f"DATI:\n{json.dumps(ctx, ensure_ascii=False, default=str)}\n\n"
                                         f"EDGARA JAUTĀJUMS: {question}")
        body = html.escape(out or "Neizdevās atbildēt, pamēģini vēlreiz.")
        body = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", body)
        telegram.send_text(f"📊 {body}\n<i>({len(rows)} sludinājumi, {len(groups)} ceļveža grupas)</i>",
                           reply_to=mid, kind="answer")

    def set_target_from_text(self, query: str, price: Optional[float], mid: int) -> None:
        groups, _ = self._matching(query)
        if price is None:
            telegram.send_text(f"Kāda cena? Piem. „paziņo, ja {html.escape(query)} zem 50 €”.", reply_to=mid)
            return
        if not groups:
            telegram.send_text(f"Ceļvedī nav grupas „{html.escape(query)}”. Grupas veidojas no sludinājumiem "
                               "(piem. „NVMe 1TB”, „RTX 3060 12GB”, „DDR4 16GB (2×8GB)”) — pamēģini tā.",
                               reply_to=mid)
            return
        if len(groups) > 1:
            groups.sort(key=lambda g: -g.n)
            exact = [g for g in groups if g.guide_key.lower() == query.lower()]
            if not exact:
                names = "\n".join(f"• <code>{html.escape(g.guide_key)}</code> ({g.n}×)" for g in groups[:6])
                telegram.send_text(f"Atradu vairākas grupas — kuru domāji?\n{names}\n\n"
                                   f"Uzraksti, piem.: „paziņo, ja {html.escape(groups[0].guide_key)} zem {price:.0f} €”",
                                   reply_to=mid)
                return
            groups = exact
        g = groups[0]
        guide.set_target(self.store, g.guide_key, float(price), "no Telegram")
        telegram.send_text(f"🎯 Iestatīts: <b>{html.escape(g.guide_key)}</b> — paziņošu, ja zem {price:.0f} €. "
                           f"(ss.com mediāna {g.price_median:.0f} €, {g.n} sludinājumi)", reply_to=mid)

    def _lookup(self, message_id: int) -> Optional[Dict[str, Any]]:
        with self.store.engine.connect() as c:
            r = c.execute(select(tg_messages).where(tg_messages.c.message_id == message_id)).first()
        return dict(r._mapping) if r else None

    # ---------------------------------------------------------- jautājumi par sludinājumu

    def context(self, ss_id: str) -> Optional[Dict[str, Any]]:
        L = db.listings
        with self.store.engine.connect() as c:
            r = c.execute(select(L).where(L.c.ss_id == ss_id)).first()
            if r is None:
                return None
            facts = json.loads(r.ai_json or "{}")
            g = c.execute(select(guide.price_guide).where(guide.price_guide.c.guide_key == r.guide_key)).first() \
                if r.guide_key else None
            same = (L.c.guide_key == r.guide_key) if r.guide_key else (L.c.model_key == r.model_key)
            similar = c.execute(select(L.c.price, L.c.status, L.c.is_dealer, L.c.city, L.c.first_seen,
                                       L.c.last_seen, L.c.disappeared_at)
                                .where(same, L.c.ss_id != ss_id, L.c.price.isnot(None),
                                       L.c.status.in_(["active", "disappeared"]))
                                .order_by(L.c.price).limit(20)).all() if (r.guide_key or r.model_key) else []
        new = alt = None
        try:
            if facts.get("search_query"):
                new = self.deals.prices.get(facts["search_query"])
            if facts.get("new_alternative_query"):
                alt = self.deals.prices.get(facts["new_alternative_query"])
        except Exception:
            pass
        return {
            "sludinājums": {"virsraksts": r.title, "cena_eur": r.price, "pilsēta": r.city, "saite": r.url,
                            "statuss": r.status, "redzēts_kopš": str(r.first_seen.date()),
                            "parametri": json.loads(r.params_json or "{}"),
                            "apraksts": (r.description or "")[:1500], "firma": bool(r.is_dealer)},
            "ai_fakti": {k: facts.get(k) for k in ("model_key", "release_year", "cpu", "cpu_generation", "gpu",
                                                   "ram_gb", "ram_type", "storage_gb", "condition", "defects",
                                                   "urgent", "urgency_note", "components")},
            "bota_vērtējums": {"tālākpārdošana_eur": r.resale_est, "peļņa_proc": round((r.margin or 0) * 100),
                               "pārliecība": r.deal_conf, "komentārs": r.deal_note,
                               "pa_daļām": json.loads(r.partout_json) if r.partout_json else None},
            "cenu_ceļvedis": ({"grupa": g.guide_key, "sludinājumi": g.n, "mediāna": g.price_median,
                              "min": g.price_min, "max": g.price_max, "pārdodas_dienās": g.days_to_sell,
                              "pirkt_līdz": g.buy_max} if g else None),
            "līdzīgi_ss_com": [{"cena": s.price, "statuss": "pārdots/pazudis" if s.status == "disappeared" else "aktīvs",
                                "dienas": round(((s.disappeared_at or s.last_seen) - s.first_seen).total_seconds() / 86400, 1),
                                "firma": bool(s.is_dealer), "pilsēta": s.city} for s in similar],
            "jauns_LV": ({"vaicājums": new.query, "no_eur": new.min_price, "piemēri": new.names[:3]}
                         if new and new.n else None),
            "līdzīgs_jauns_LV": ({"vaicājums": alt.query, "no_eur": alt.min_price, "piemēri": alt.names[:3]}
                                 if alt and alt.n else None),
        }

    def answer(self, ss_id: str, question: str, reply_to: int) -> None:
        ctx = self.context(ss_id)
        if ctx is None:
            telegram.send_text("Šo sludinājumu vairs neatrodu datubāzē.", reply_to=reply_to)
            return
        if not self.deals.ai.enabled:
            telegram.send_text("AI nav pieslēgts (OPENAI_API_KEY).", reply_to=reply_to)
            return
        system = QA_SYSTEM.format(margin=MIN_MARGIN * 100, ratio=MAX_NEW_RATIO * 100)
        out = self.deals.ai.chat(system, f"DATI:\n{json.dumps(ctx, ensure_ascii=False, default=str)}\n\n"
                                         f"EDGARA JAUTĀJUMS: {question}")
        body = html.escape(out or "Neizdevās atbildēt, pamēģini vēlreiz.")
        body = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", body)  # Markdown treknraksts -> Telegram HTML
        telegram.send_text("💬 " + body, reply_to=reply_to, ss_id=ss_id, kind="answer")

    # ---------------------------------------------------------- vērtējums pēc pieprasījuma

    def review_link(self, url: str, reply_to: int) -> None:
        L = db.listings
        path = re.search(r"/msg/[^ ]+\.html", url).group(0)
        with self.store.engine.connect() as c:
            r = c.execute(select(L).where(L.c.url.like(f"%{path}"))).first()
        cat = re.search(r"/msg/[a-z]{2}/[^/]+/[^/]+/([^/]+)/", path)
        category = cat.group(1) if cat else "other"
        fresh = None
        if r is not None and r.status == "disappeared":
            # ss.com dzēsta sludinājuma saiti piešķir citam — pārbaudām, vai tas vēl ir tas pats
            page = self.client.get(url)
            fresh = parser.parse_detail(page, url, category) if page else None
            if fresh is not None and fresh.ss_id and fresh.ss_id != r.ss_id:
                r = None
        if r is not None:
            l = db.row_to_listing(r)
            facts = json.loads(r.ai_json) if r.ai_json else None
        else:
            if fresh is None:
                page = self.client.get(url)
                fresh = parser.parse_detail(page, url, category) if page else None
            l = fresh
            if l is None or not l.ss_id:
                telegram.send_text("Neizdevās atvērt sludinājumu (varbūt dzēsts?).", reply_to=reply_to)
                return
            if l.price is None:
                telegram.send_text("Sludinājumā nav cenas — nav ar ko salīdzināt.", reply_to=reply_to)
                return
            l.dealer_score, l.dealer_reasons = dealer.classify(l)
            self.store.insert_listing(l)
            facts = None
        self._review(l, facts, reply_to)

    def review_screenshot(self, file_id: str, caption: str, reply_to: int, mime: str = "image/jpeg") -> None:
        img = telegram.download_file(file_id)
        if not img:
            telegram.send_text("Neizdevās lejupielādēt attēlu.", reply_to=reply_to)
            return
        data = self.deals.ai.read_screenshot(img, mime=mime)
        if not data or not data.get("is_listing"):
            telegram.send_text("Attēlā neatpazinu sludinājumu. Pamēģini ekrānuzņēmumu, kur redzams nosaukums un cena.",
                               reply_to=reply_to)
            return
        text = f"{data['title']}\n{data['text']}\n{caption}"
        vlink = VINTED_URL.search(caption or "")
        if data.get("platform") == "vinted" or vlink or "vinted" in (caption or "").lower():
            if not data.get("price_eur"):
                telegram.send_text("Neredzu cenu ekrānuzņēmumā — uzraksti to, piem. „34 €”.", reply_to=reply_to)
                return
            return self.review_vinted(data["title"], text, float(data["price_eur"]), data.get("price_with_fee_eur"),
                                      vlink.group(0) if vlink else None, vlink.group(1) if vlink else None, reply_to)
        self.review_text(text, data.get("price_eur"), reply_to, title=data["title"], city=data.get("location"))

    # ---------------------------------------------------------- Vinted (atsevišķa bāze)

    def review_vinted(self, title: str, text: str, price: float, price_with_fee: Optional[float],
                      url: Optional[str], item_id: Optional[str], reply_to: int) -> None:
        """🛍 Vinted: pilnās izmaksas (cena + pircēja nodeva + piegāde) pret ss.com tirgu.
        Glabājas ar status="vinted" — nepiedalās ss.com statistikā, ML un ceļvedī."""
        e = html.escape
        fee = round(price_with_fee - price, 2) if price_with_fee and price_with_fee > price else vinted_fee(price)
        ss_id = f"v{item_id or reply_to}"
        L = db.listings
        with self.store.engine.connect() as c:
            known = c.execute(select(L).where(L.c.ss_id == ss_id)).first()
        l = parser.Listing(ss_id=ss_id, category="vinted", url=url or f"vinted:{reply_to}",
                           title=title[:200], description=text[:3000], price=float(price), city=None,
                           params={"Platforma": "Vinted"})
        if known is None:
            self.store.insert_listing(l, status="vinted")
        facts = self.deals.analyse(l, force=True)
        if not facts:
            telegram.send_text("Neizdevās izanalizēt sludinājumu.", reply_to=reply_to)
            return
        ship = VINTED_SHIPPING.get(facts["item_type"], 3.0)
        cost = round(price + fee + ship, 2)
        with self.store.engine.begin() as c:
            c.execute(update(L).where(L.c.ss_id == ss_id).values(params_json=json.dumps(
                {"Platforma": "Vinted", "Vinted cena": price, "nodeva": fee, "piegāde": ship, "kopā": cost},
                ensure_ascii=False)))
        l.price = cost  # vērtējam pret pilnajām izmaksām
        deal = self.deals.evaluate(l, facts)
        specs = [facts.get("model_key") or "", facts.get("cpu") or "",
                 f"{facts['ram_gb']} GB RAM" if facts.get("ram_gb") else "",
                 f"{facts['storage_gb']} GB" if facts.get("storage_gb") else "",
                 CONDITION_LV.get(facts["condition"], facts["condition"])]
        lines = [f"🛍 <b>Vinted</b> · {price:.2f} € + nodeva {fee:.2f} € + piegāde ~{ship:.2f} € = <b>{cost:.2f} €</b>",
                 f"<b>{e(title[:120])}</b>", e(" · ".join(x for x in specs if x))]
        if gen_line(facts):
            lines.append(gen_line(facts))
        if deal is not None:
            if deal.comps:
                lines.append("📊 ss.com " + e(f"{len(deal.comps)} līdzīgi: {min(deal.comps):.0f}–{max(deal.comps):.0f} €")
                             + (f" · jauns LV no {deal.new_min:.0f} €" if deal.new_min else ""))
            if deal.speed:
                lines.append(deal.speed)
            lines.extend(hybrid_lines(deal))
            good = "💰 <b>izdevīgi</b>" if deal.is_good else "📉 nav izdevīgi"
            lines.append(f"{good}: ss.com pārdot ~{deal.resale:.0f} € ({deal.profit:+.0f} €, {deal.margin * 100:+.0f}%)"
                         f" · pārliecība: {CONF_LV.get(deal.confidence, deal.confidence)}")
            # cik var piedāvāt pārdevējam, lai paliek Edgara ≥20% un ≥15 €
            max_cost = min(deal.resale / (1 + MIN_MARGIN), deal.resale - MIN_PROFIT)
            offer = (max_cost - ship - VINTED_FEE_FIXED) / (1 + VINTED_FEE_PCT)
            if offer >= max(5, price * 0.4):
                lines.append(f"🤝 Piedāvā pārdevējam ≤ <b>{offer:.0f} €</b> (tad kopā ~{max_cost:.0f} €, "
                             "paliek ≥20% un ≥15 €)")
            else:
                lines.append("🤝 Peļņai vietas praktiski nav" +
                             (f" (būtu jāpērk ≤ {offer:.0f} €)" if offer >= 1 else ""))
            if deal.verdict:
                lines.append("🤖 " + e(deal.verdict[:300]))
        if facts.get("defects"):
            lines.append("⚠️ " + e(facts["defects"][:150]))
        if url:
            lines.append(f'<a href="{e(url)}">Atvērt Vinted</a>')
        lines.append("<i>💬 Atbildi uz šo ziņu ar jautājumu vai labojumu · ✅ ja nopirki</i>")
        telegram.send_listing(l, "", text="\n".join(lines), reply_to=reply_to)

    def review_text(self, text: str, price: Optional[float], reply_to: int,
                    title: Optional[str] = None, city: Optional[str] = None) -> None:
        if price is None:
            m = PRICE_RE.search(text)
            price = parser.parse_price(m.group(0).replace("eur", "€").replace("eiro", "€")) if m else None
        if not price:
            telegram.send_text("Nevaru atrast cenu — pieraksti to, piem. „250 €”.", reply_to=reply_to)
            return
        if city is None and re.search(r"\br[īi]g[aāuy]|\bриг", text, re.I):
            city = "Rīga"
        l = parser.Listing(ss_id=f"m{reply_to}", category="manual", url=f"manual:{reply_to}",
                           title=(title or text.splitlines()[0])[:200], description=text[:3000],
                           price=float(price), city=city)
        self.store.insert_listing(l, status="manual")  # nepiedalās statistikā un salīdzinājumos
        self._review(l, None, reply_to, source="📋")

    def _review(self, l: parser.Listing, facts: Optional[Dict[str, Any]], reply_to: int, source: str = "🔍") -> None:
        e = html.escape
        if facts is None:
            was_dealer = l.dealer_score
            l.dealer_score = 0  # pēc pieprasījuma vērtējam arī firmas — atzīmēsim ziņā
            facts = self.deals.analyse(l, force=True)
            l.dealer_score = max(l.dealer_score, was_dealer or 0)
        if not facts:
            telegram.send_text("Neizdevās izanalizēt sludinājumu.", reply_to=reply_to)
            return
        deal = self.deals.evaluate(l, facts)
        po = self.deals.evaluate_partout(l, facts) if facts["item_type"] in ("desktop", "bundle") else None
        specs = [facts.get("model_key") or "", facts.get("cpu") or "",
                 f"{facts['ram_gb']} GB RAM" if facts.get("ram_gb") else "",
                 f"{facts['storage_gb']} GB" if facts.get("storage_gb") else "",
                 CONDITION_LV.get(facts["condition"], facts["condition"])]
        lines = [f"{source} <b>Vērtējums</b> · {l.price:.0f} € · {e(l.city or '?')}"
                 + (" · 🏪 firma" if l.is_dealer or facts.get("seller_is_business") else ""),
                 f"<b>{e(l.title[:120])}</b>", e(" · ".join(s for s in specs if s))]
        if gen_line(facts):
            lines.append(gen_line(facts))
        if deal is not None:
            market = []
            if deal.comps:
                market.append(f"ss.com {len(deal.comps)} līdzīgi: {min(deal.comps):.0f}–{max(deal.comps):.0f} €")
            if deal.new_min:
                market.append(f"jauns LV no {deal.new_min:.0f} € ({l.price / deal.new_min * 100:.0f}%)")
            if market:
                lines.append("📊 " + e(" · ".join(market)))
            if deal.speed:
                lines.append(deal.speed)
            lines.extend(hybrid_lines(deal))
            if shop_line(deal):
                lines.append(shop_line(deal))
            good = "💰 <b>izdevīgi</b>" if deal.is_good else "📉 nav izdevīgi"
            lines.append(f"{good}: pārdot ~{deal.resale:.0f} € ({deal.profit:+.0f} €, {deal.margin * 100:+.0f}%)"
                         f" · pārliecība: {CONF_LV.get(deal.confidence, deal.confidence)}")
            if deal.verdict:
                lines.append("🤖 " + e(deal.verdict[:300]))
        if po is not None:
            lines.append(f"🔧 pa daļām ~{po.total:.0f} € ({po.margin * 100:+.0f}%)")
        if facts.get("defects"):
            lines.append("⚠️ " + e(facts["defects"][:150]))
        if facts.get("edgars_correction"):
            lines.append("✏️ tavs labojums: " + e(facts["edgars_correction"][:200]))
        stale = age_line(self.store, l.ss_id) if l.ss_id else None
        if stale:
            lines.append(stale)
        if l.url.startswith("http"):
            lines.append(f'<a href="{e(l.url)}">Atvērt ss.com</a>')
        lines.append("<i>💬 Atbildi uz šo ziņu, ja gribi jautāt sīkāk</i>")
        telegram.send_listing(l, "", text="\n".join(lines), reply_to=reply_to)

    # ---------------------------------------------------------- pogas un pirkumi

    def on_button(self, cq: Dict[str, Any]) -> None:
        action, _, ss_id = (cq.get("data") or "").partition(":")
        if action == "arch":
            if ss_id != "yes":
                telegram.answer_callback(cq["id"], "Atcelts")
                return
            n = inventory.archive_all(self.store)
            telegram.answer_callback(cq["id"], "🗂 Arhivēts")
            telegram.send_text(f"🗂 Arhīvā: {n} pirkumi. Uzskaite tukša — ieraksti, kas tev ir, piem.\n"
                               "<code>nopirku portatīvo Asus N551VW par 80: i7-6700HQ, GTX 960M, 8GB DDR4, SSD 500GB</code>",
                               reply_to=cq.get("message", {}).get("message_id"))
            return
        L = db.listings
        with self.store.engine.connect() as c:
            r = c.execute(select(L).where(L.c.ss_id == ss_id)).first()
        if r is None:
            telegram.answer_callback(cq["id"], "Sludinājums nav atrasts")
            return
        if action == "skip":
            with self.store.engine.begin() as c:
                c.execute(update(L).where(L.c.ss_id == ss_id).values(feedback="skip"))
            telegram.answer_callback(cq["id"], "👎 Atzīmēts: neinteresē")
            return
        if action == "buy":
            telegram.answer_callback(cq["id"], "✅ Pievienots pirkumiem")
            return self.buy_listing(ss_id, None, cq.get("message", {}).get("message_id"))
        telegram.answer_callback(cq["id"])

    def buy_listing(self, ss_id: str, price: Optional[float], reply_to: Optional[int]) -> None:
        """Pirkums no sludinājuma (poga vai atbilde "nopirku par 200"). Ja jau ierakstīts — tikai nomaina cenu."""
        L, P = db.listings, inventory.purchases
        with self.store.engine.connect() as c:
            r = c.execute(select(L).where(L.c.ss_id == ss_id)).first()
            old = c.execute(select(P.c.id).where(P.c.ss_id == ss_id, P.c.archived_at.is_(None))).scalar()
        if r is None:
            telegram.send_text("Šo sludinājumu vairs neatrodu datubāzē.", reply_to=reply_to)
            return
        if old and price is not None:
            return self.set_purchase_price(old, price, reply_to)
        draft = inventory.prefill_from_listing(self.store, r.url) if r.url.startswith("http") else None
        items = (draft or {}).get("items") or [{"name": (r.model_key or r.title or "?")[:200],
                                                "item_type": r.item_type, "guide_key": r.guide_key}]
        paid = price if price is not None else (r.price or 0)
        if r.category == "vinted" and price is None:  # Vinted: cena + nodeva + piegāde
            paid = json.loads(r.params_json or "{}").get("kopā", paid)
        pid = inventory.add_purchase(self.store, title=(r.title or "?")[:200], total_price=paid,
                                     items=items, source_url=r.url if r.url.startswith("http") else None,
                                     ss_id=ss_id if r.url.startswith("http") else None)
        with self.store.engine.begin() as c:
            c.execute(update(L).where(L.c.ss_id == ss_id).values(feedback="bought"))
        try:
            inventory.appraise(self.store, pid, self.deals.ai)
        except Exception:
            log.exception("Pirkuma novērtēšana neizdevās")
        telegram.send_text(
            f"✅ Pievienots pirkumiem: <b>{html.escape((r.title or '')[:80])}</b> par {paid:.0f} € "
            f"({len(items)} {'detaļa' if len(items) == 1 else 'detaļas'}, tirgus cenas novērtētas).\n"
            "Ja samaksāji citu summu — <b>atbildi uz šo ziņu ar summu</b>, piem. <code>210</code>.",
            reply_to=reply_to, kind="purchase", ref=pid)

    def record_purchase(self, name: str, price: float, text: str, mid: int, when: Optional[str] = None,
                        parts: Optional[List[str]] = None) -> None:
        """Pirkums no brīva teksta (ne no paziņojuma) — piem. Vinted, FB, veikalā.
        parts: "… par 80: i7, 8GB DDR4, SSD 500GB" -> iekārta + detaļas, pašizmaksa sadalīta pa tām."""
        from datetime import date
        try:
            bought = date.fromisoformat(when) if when else None
            if bought and bought.year != date.today().year:
                # GPT mēdz paņemt gadu no modeļa ("MacBook 2019 … 24.10") — pirkums ir pēdējo 12 mēn. laikā
                bought = bought.replace(year=date.today().year)
            if bought and bought > date.today():
                bought = bought.replace(year=bought.year - 1)
        except ValueError:
            bought = None
        t = inventory.infer_type(name) or (inventory.infer_type(text.split(":")[0]) if parts else None)
        if t not in ("laptop", "desktop") and parts:
            t = inventory.infer_type(text.split(":")[0].split("\n")[0]) or t
        name = FILLER_RE.sub("", name).strip(" ,") or name
        parts = list(parts or [])
        if t == "laptop":
            # portatīvajam CPU/GPU ir pielodēti — tās nav atsevišķi pārdodamas detaļas, tikai apraksts
            fixed = [p for p in parts if inventory.infer_type(p) in ("cpu", "gpu")]
            parts = [p for p in parts if p not in fixed]
            if fixed:
                name = f"{name} ({', '.join(fixed)})"
        items = [{"name": name, "item_type": t, "guide_key": inventory.item_key(name, t)}]
        for p in parts:
            pt = inventory.infer_type(p)
            items.append({"name": p, "item_type": pt, "guide_key": inventory.item_key(p, pt)})
        device = len(items) > 1
        pid = inventory.add_purchase(self.store, title=name[:200], total_price=price, items=items,
                                     note=text[:300], bought_at=bought, kind="device" if device else None)
        try:
            inventory.appraise(self.store, pid, self.deals.ai)
            if device:
                inventory.split_device_value(self.store, pid)
        except Exception:
            log.exception("Pirkuma novērtēšana neizdevās")
        with self.store.engine.connect() as c:
            its = c.execute(select(inventory.purchase_items).where(
                inventory.purchase_items.c.purchase_id == pid).order_by(inventory.purchase_items.c.id)).all()
        e = html.escape
        if not device:
            it = its[0] if its else None
            mv = getattr(it, "market_value", None) or getattr(it, "est_value", None)
            telegram.send_text(
                f"✅ Pievienots pirkumiem: <b>{e(name[:80])}</b> par {price:.2f} €"
                + (f" ({TYPE_LV[t]})" if t in TYPE_LV else "")
                + (f" · tirgū ~{mv:.0f} €" if mv else "") + ".\n"
                "Ja summa nepareiza — <b>atbildi uz šo ziņu ar summu</b>, piem. <code>40</code>.",
                reply_to=mid, kind="purchase", ref=pid)
            return
        kind = TYPE_LV.get(t, "❓ nezinu, portatīvais vai stacionārais — nākamreiz uzraksti vārdu "
                              "„portatīvais” vai „stacionārais”")
        lines = [f"✅ Pievienots: <b>{e(name[:80])}</b> par {price:.2f} € · {kind}",
                 "Pašizmaksa sadalīta pa detaļām (pēc tirgus vērtības):"]
        for n, it in enumerate(its):
            label = "pamats (korpuss, plate, ekrāns…)" if n == 0 and t == "laptop" else \
                "pamats (korpuss, plate…)" if n == 0 else e(it.name[:50])
            if n == 0:
                label = f"{e(it.name[:40])} — {label}"
            mv = it.est_value if n == 0 and it.est_value else it.market_value
            lines.append(f"  • {label}: {it.cost:.0f} €" + (f" · tirgū ~{mv:.0f} €" if mv else ""))
        lines.append("Pārdodot visu (<code>pārdevu " + e(name[:40]) + " par …</code>) atzīmēšu arī detaļas, kas vēl "
                     "iekšā. Detaļu var pārdot atsevišķi, piem. <code>pārdevu 8GB DDR4 par 30</code>.\n"
                     "Ja summa nepareiza — <b>atbildi uz šo ziņu ar summu</b>.")
        telegram.send_text("\n".join(lines), reply_to=mid, kind="purchase", ref=pid)

    def _find_item(self, name_words: set, guide_key: Optional[str]):
        """Kurš nepārdotais pirkums tas ir: tā pati ceļveža grupa vai ≥2 kopīgi modeļa vārdi."""
        items = inventory.active_items(self.store)
        def score(i) -> int:
            if guide_key and i.guide_key == guide_key:
                return 100
            return len(name_words & set(re.findall(r"[a-z0-9]{2,}", (i.name or "").lower())))
        best = max(items, key=score, default=None)
        return best if best is not None and score(best) >= 2 else None

    def mark_mine(self, url: str, mid: int, sold_price: Optional[float] = None) -> None:
        """"mans sludinājums <saite>": ne paziņojumos, ne statistikā; pirkumu sasaista kā "izlikts".
        sold_price ("pārdevu <saite> par 350"): pirkumu atzīmē kā pārdotu."""
        L = db.listings
        path = re.search(r"/msg/[^ ]+\.html", url).group(0)
        with self.store.engine.connect() as c:
            r = c.execute(select(L).where(L.c.url.like(f"%{path}%")).order_by(L.c.first_seen.desc())).first()
        if r is None:
            telegram.send_text("Šī sludinājuma vēl nav manā datubāzē (jauns sludinājums parādās ~10 min laikā). "
                               "Pamēģini vēlreiz nedaudz vēlāk.", reply_to=mid)
            return
        with self.store.engine.begin() as c:
            c.execute(update(L).where(L.c.ss_id == r.ss_id).values(
                is_dealer=1, dealer_reasons=db.MINE_REASON, feedback="mine"))
        words = set(re.findall(r"[a-z0-9]{2,}", f"{r.model_key or ''} {r.guide_key or ''}".lower()))
        item = self._find_item(words, r.guide_key)
        head = (f"🏷 Atzīmēts kā tavs: <b>{html.escape((r.title or '')[:70])}</b> — "
                "neskaitu tirgus statistikā" + ("" if sold_price else ", nesūtu paziņojumus") + ".")
        if item is None:
            what = "pārdošanu" if sold_price else "to"
            telegram.send_text(
                head + "\n📦 Pirkumos neatradu atbilstošu preci. Ieraksti pirkumu, piem. „nopirku MacBook Pro 16 "
                f"2019 i9 32GB 1TB 24.10 par 270”, un pēc tam atsūti {what} vēlreiz.", reply_to=mid)
            return
        if sold_price:
            return self._sold(item, sold_price, None, mid, head)
        inventory.update_item(self.store, item.id, status="listed", listed_price=r.price)
        telegram.send_text(
            head + f"\n📦 Sasaistīts ar pirkumu <b>{html.escape(item.name[:60])}</b> (pašizmaksa {item.cost:.0f} €) → "
            f"izlikts par {r.price:.0f} € (peļņa ~{(r.price or 0) - (item.cost or 0):+.0f} €).", reply_to=mid)

    def record_sale(self, name: str, price: float, when: Optional[str], mid: int) -> None:
        """"pārdevu Toshiba NVMe par 60" (bez saites)."""
        words = set(re.findall(r"[a-z0-9]{2,}", name.lower()))
        t = inventory.infer_type(name)
        item = self._find_item(words, inventory.item_key(name, t))
        if item is None:
            telegram.send_text(f"Pirkumos neatradu „{html.escape(name[:60])}”. Ieraksti vispirms pirkumu "
                               "(„nopirku … par …”) vai atsūti pārdošanu ar ss.com saiti.", reply_to=mid)
            return
        self._sold(item, price, when, mid, None)

    def _sold(self, item, price: float, when: Optional[str], mid: int, head: Optional[str]) -> None:
        from datetime import date
        try:
            sold_at = date.fromisoformat(when) if when else date.today()
            if sold_at > date.today():
                sold_at = date.today()
        except ValueError:
            sold_at = date.today()
        with self.store.engine.connect() as c:
            bought = c.execute(select(inventory.purchases.c.bought_at).where(
                inventory.purchases.c.id == item.purchase_id)).scalar()
            first = c.execute(select(inventory.purchase_items.c.id).where(
                inventory.purchase_items.c.purchase_id == item.purchase_id)
                .order_by(inventory.purchase_items.c.id).limit(1)).scalar()
        days = f" · {(sold_at - bought).days} d" if bought else ""
        if getattr(item, "p_kind", None) == "device" and item.id == first:
            # visa iekārta: pārdotas arī detaļas, kas vēl iekšā
            rows = inventory.sell_device(self.store, item.purchase_id, price, sold_at)
            cost = sum(c for _, _, c in rows)
            profit = price - cost
            inside = ", ".join(html.escape(n[:30]) for n, _, _ in rows[1:])
            telegram.send_text(
                (head + "\n" if head else "")
                + f"💰 Pārdots: <b>{html.escape(item.name[:60])}</b> par {price:.0f} € "
                f"(pašizmaksa {cost:.0f} € → <b>{profit:+.0f} €</b>, {profit / cost * 100 if cost else 0:+.0f}%{days})"
                + (f"\nKopā ar: {inside}" if inside else ""), reply_to=mid)
            return
        inventory.update_item(self.store, item.id, status="sold", sold_price=price, sold_at=sold_at)
        profit = price - (item.cost or 0)
        telegram.send_text(
            (head + "\n" if head else "")
            + f"💰 Pārdots: <b>{html.escape(item.name[:60])}</b> par {price:.0f} € "
            f"(pašizmaksa {item.cost:.0f} € → <b>{profit:+.0f} €</b>, {profit / item.cost * 100 if item.cost else 0:+.0f}%"
            f"{days}).", reply_to=mid)

    def set_purchase_price(self, purchase_id: int, price: float, reply_to: int) -> None:
        inventory.update_purchase(self.store, purchase_id, total_price=price)
        telegram.send_text(f"👍 Pirkuma cena nomainīta uz {price:.0f} €, pašizmaksa pārdalīta.", reply_to=reply_to)


BOUGHT_RE = re.compile(r"\b(nopirk|paņēm|panem|samaksā|samaksa|iegādāj|купил|взял)", re.I)


def _paid(text: str) -> Optional[float]:
    """Summa no teikuma: "šo es nopirku pa 200", "samaksāju 185 €" (tikai, ja tajā ir viens skaitlis)."""
    t = re.sub(r"\b\d{1,2}\.\d{1,2}\.(\d{2,4})?", " ", text or "")  # datumi 18.12.
    nums = re.findall(r"(?<![\w.,])(\d+(?:[.,]\d{1,2})?)(?![\w.,]*\d)\s*(?:€|eur\w*|eiro)?", t, re.I)
    if len(nums) != 1 or not (BOUGHT_RE.search(t) or re.search(r"(?:\bpar|\bpa|за)\s*\d", t, re.I)):
        return None
    v = float(nums[0].replace(",", "."))
    return v if 0 < v < 20000 else None


def _number(text: str) -> Optional[float]:
    m = re.fullmatch(r"\s*(\d+(?:[.,]\d{1,2})?)\s*(?:€|eur)?\s*", text or "", re.I)
    return float(m.group(1).replace(",", ".")) if m else None
