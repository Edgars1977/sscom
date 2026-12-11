"""OpenAI izsaukumi (httpx, bez SDK). Katrs izsaukums tiek pierakstīts ai_usage tabulā."""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx
from sqlalchemy import Column, Integer, String, Table

from . import db

log = logging.getLogger(__name__)

API_URL = "https://api.openai.com/v1/chat/completions"
MODEL_FAST = os.getenv("OPENAI_MODEL_FAST", "gpt-5.4-nano")   # analīze, nosaukumu pārbaude
MODEL_SMART = os.getenv("OPENAI_MODEL_SMART", "gpt-5.4-mini")  # tālākpārdošanas cenas novērtējums

ai_usage = Table(
    "ai_usage", db.metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("ts", db.DateTime, nullable=False),
    Column("model", String(50), nullable=False),
    Column("purpose", String(30), nullable=False),
    Column("prompt_tokens", Integer, nullable=False, default=0),
    Column("completion_tokens", Integer, nullable=False, default=0),
)

PART_TYPES = ["cpu", "gpu", "motherboard", "ram", "storage", "psu", "cooler", "case", "other"]

ITEM_TYPES = ["desktop", "laptop", "cpu", "gpu", "ram", "motherboard", "psu", "storage",
              "case", "cooler", "monitor", "bundle", "other"]

EXTRACT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "item_type": {"type": "string", "enum": ITEM_TYPES},
        "model_key": {"type": "string", "description":
                      "lowercase canonical model that decides resale value, e.g. 'amd ryzen 5 7500f', "
                      "'lenovo thinkpad t480', 'apple macbook air m1'. GPUs: chip + memory only, WITHOUT board "
                      "partner/series (XFX, Sapphire, ASUS TUF, Gaming OC...), e.g. 'amd radeon rx 9070 xt 16gb', "
                      "'nvidia rtx 3060 12gb'. RAM: 'ddr4 16gb 3200'. "
                      "Laptops: brand + series + model number only, WITHOUT cpu/ram/ssd, e.g. 'dell latitude 5520', "
                      "'lenovo thinkpad t14 gen 2', 'hp probook 450 g8'. "
                      "Self-built desktops: main 'cpu + gpu', e.g. 'ryzen 5 5600 + rtx 3060'."},
        "search_query": {"type": "string", "description":
                         "short query to find the NEW product in a price comparison site, model only, "
                         "e.g. 'Ryzen 5 7500F', 'Radeon RX 9070 XT', 'RTX 3060 12GB', 'MacBook Air M1' "
                         "(GPUs: chip only, no board partner). Empty for custom-built desktops."},
        "new_alternative_query": {"type": "string", "description":
                                  "If this exact model is NO LONGER sold new: the closest CURRENT equivalent sold new "
                                  "in Latvian shops (successor in the same class/series), short search query, e.g. "
                                  "'Dell Latitude 5550' for Latitude 5520, 'Mac mini M4' for Mac mini M2, "
                                  "'RTX 5060 Ti 16GB' for RTX 3070, 'Ryzen 5 9600' for Ryzen 5 3600. If still sold new, "
                                  "repeat search_query. Empty for custom-built desktops."},
        "release_year": {"type": ["integer", "null"], "description": "year this model was first released, best estimate from your knowledge"},
        "cpu": {"type": ["string", "null"]},
        "cpu_generation": {"type": ["string", "null"], "description":
                           "short CPU generation/architecture from your knowledge, e.g. 'Intel 11. paaudze (Tiger Lake)', "
                           "'Intel 8. paaudze (Kaby Lake R)', 'AMD Ryzen 5000 (Zen 3)', 'Apple M1'. Null if no CPU info"},
        "ram_type": {"type": ["string", "null"], "description":
                     "memory type of the device/stick: DDR2, DDR3, DDR3L, DDR4, DDR5, LPDDR4X, LPDDR5... "
                     "from text or from your knowledge of the model/CPU. Null if unknown"},
        "gpu": {"type": ["string", "null"]},
        "ram_gb": {"type": ["integer", "null"]},
        "storage_gb": {"type": ["integer", "null"]},
        "condition": {"type": "string", "enum": ["new", "like_new", "used", "broken", "for_parts"]},
        "defects": {"type": ["string", "null"], "description": "known problems, missing parts, short"},
        "seller_is_business": {"type": "boolean", "description":
                               "true if the text reads like a shop / reseller / company advert"},
        "urgent": {"type": "boolean", "description":
                   "seller signals hurry: must sell fast, urgent, moving away, needs money, today only"},
        "urgency_note": {"type": ["string", "null"]},
        "delivers_to_riga": {"type": "boolean", "description":
                             "seller offers to bring/meet in Riga (not just parcel shipping)"},
        "ram_module_count": {"type": ["integer", "null"], "description":
                             "RAM only: number of memory sticks sold together (2 for '2x8GB', '2 pa 8Gb', 'две планки'); "
                             "1 for 'one stick'/'viena plate'/'одной планкой'. If price is per stick, 1. If only one size is "
                             "stated with no hint of several sticks, assume 1. Null if not RAM."},
        "ram_module_gb": {"type": ["integer", "null"], "description": "RAM only: size of ONE stick in GB (8 for '2x8GB')"},
        "ram_ecc": {"type": "boolean", "description": "RAM only: ECC / registered / RDIMM server memory"},
        "ram_sodimm": {"type": "boolean", "description": "RAM only: SO-DIMM (laptop) memory"},
        "price_per_module": {"type": "boolean", "description":
                             "true if the stated price is per one stick/piece ('par moduli', '/gab', 'за штуку', 'cena par 1')"},
        "components": {"type": "array", "description":
                       "ONLY for desktop PCs/bundles: every sellable part that is stated. Empty list otherwise.",
                       "items": {"type": "object", "additionalProperties": False,
                                 "properties": {
                                     "type": {"type": "string", "enum": PART_TYPES},
                                     "key": {"type": "string", "description":
                                             "same canonical lowercase format as model_key, e.g. "
                                             "'intel core i7-9700kf', 'nvidia rtx 3070 8gb', 'gigabyte z390 aorus pro wifi', "
                                             "'ddr4 32gb 3200', 'nvme 1tb', 'aio 240mm'. 'unknown' if type stated without model"}},
                                 "required": ["type", "key"]}},
    },
    "required": ["item_type", "model_key", "search_query", "new_alternative_query", "release_year", "cpu", "cpu_generation",
                 "ram_type", "gpu", "ram_gb",
                 "storage_gb", "condition", "defects", "seller_is_business", "urgent",
                 "urgency_note", "delivers_to_riga", "ram_module_count", "ram_module_gb", "ram_ecc",
                 "ram_sodimm", "price_per_module", "components"],
}

MATCH_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"same_product_indexes": {"type": "array", "items": {"type": "integer"}}},
    "required": ["same_product_indexes"],
}

ESTIMATE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "resale_price_eur": {"type": ["number", "null"], "description":
                             "realistic price a private seller gets for this exact item in Riga within ~2 weeks"},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
        "verdict_lv": {"type": "string", "description": "1-2 short sentences in Latvian: why it is or isn't a good flip"},
    },
    "required": ["resale_price_eur", "confidence", "verdict_lv"],
}


INTENT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "intent": {"type": "string", "enum": ["listing_question", "market_question", "evaluate_listing",
                                              "set_target", "weekly_report", "correction", "record_purchase", "record_sale",
                                              "help", "other"]},
        "query": {"type": "string"},
        "price": {"type": ["number", "null"]},
        "date": {"type": ["string", "null"], "description": "record_purchase/record_sale: date YYYY-MM-DD if he names "
                 "one ('24.10', 'vakar'), else null"},
        "reply_lv": {"type": "string"},
    },
    "required": ["intent", "query", "price", "date", "reply_lv"],
}


PARTS_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "parts": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "properties": {"key": {"type": "string"},
                           "used_price_eur": {"type": "number", "description":
                                              "realistic price when sold separately on ss.com Riga within ~3 weeks; "
                                              "0 for parts nobody buys"}},
            "required": ["key", "used_price_eur"]}},
        "verdict_lv": {"type": "string", "description": "1-2 short sentences in Latvian about parting this PC out"},
    },
    "required": ["parts", "verdict_lv"],
}


# AI pieejamība (kopīga visiem AI objektiem). 2026-12-09: beidzās kredīti — 2 dienas bez paziņojumiem,
# neviens nepamanīja. Tagad: brīdinājums Telegramā + backfill pēc atkopšanās (watcher.backfill_ai).
OUTAGE: Dict[str, Any] = {"since": None, "msg": None, "alerted": 0.0}
OUTAGE_ALERT_EVERY = 6 * 3600


def outage() -> bool:
    return OUTAGE["since"] is not None


def _outage(msg: str) -> None:
    import time
    from . import telegram
    if OUTAGE["since"] is None:
        OUTAGE["since"] = time.time()
    OUTAGE["msg"] = msg
    if time.time() - OUTAGE["alerted"] > OUTAGE_ALERT_EVERY:
        OUTAGE["alerted"] = time.time()
        telegram.send_text("🚨 <b>AI nestrādā</b> — jaunos sludinājumus nevaru novērtēt, darījumu paziņojumu nebūs.\n"
                           f"OpenAI: <i>{msg[:160].replace('<', '&lt;')}</i>\n"
                           "Ja tie ir kredīti — papildini platform.openai.com → Billing. Kad AI atkal strādās, "
                           "pēdējo 3 dienu aktīvos sludinājumus izvērtēšu automātiski.")


def _recovered() -> None:
    import time
    from . import telegram
    if OUTAGE["since"] is not None:
        hours = (time.time() - OUTAGE["since"]) / 3600
        OUTAGE.update(since=None, msg=None, alerted=0.0)
        log.info("OpenAI atkal strādā (pēc %.1f h)", hours)
        telegram.send_text(f"✅ AI atkal strādā (nestrādāja ~{hours:.0f} h). Izvērtēju nokavētos sludinājumus.")


class AI:
    def __init__(self, store: db.Store, api_key: Optional[str] = None):
        self.store = store
        self.api_key = (api_key or os.getenv("OPENAI_API_KEY", "")).strip()
        self.http = httpx.Client(timeout=60)

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def _call(self, model: str, purpose: str, system: str, user: Any,
              schema: Optional[Dict[str, Any]]) -> Optional[Any]:
        """schema=None -> brīvs teksts. user var būt teksts vai saturs ar attēlu (vision)."""
        if not self.enabled:
            return None
        try:
            r = self.http.post(API_URL, headers={"Authorization": f"Bearer {self.api_key}"}, json={
                "model": model,
                "reasoning_effort": "low",
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                **({"response_format": {"type": "json_schema",
                                        "json_schema": {"name": purpose, "strict": True, "schema": schema}}}
                   if schema else {}),
            })
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            log.warning("OpenAI %s neizdevās: %s", purpose, e)
            return None
        if "error" in data:
            msg = data["error"].get("message", "")
            log.warning("OpenAI %s kļūda: %s", purpose, msg[:200])
            if re.search(r"credit|quota|billing|insufficient|api key|unauthori", msg, re.I):
                _outage(msg)
            return None
        _recovered()
        usage = data.get("usage", {})
        with self.store.engine.begin() as c:
            c.execute(ai_usage.insert().values(
                ts=db.now(), model=model, purpose=purpose,
                prompt_tokens=usage.get("prompt_tokens", 0),
                completion_tokens=usage.get("completion_tokens", 0)))
        try:
            content = data["choices"][0]["message"]["content"]
            return json.loads(content) if schema else content
        except (KeyError, IndexError, ValueError) as e:
            log.warning("OpenAI %s: nesaprotama atbilde: %s", purpose, e)
            return None

    # ---------------------------------------------------------------- 1. analīze

    def extract(self, category: str, subcategory: Optional[str], title: str, description: str,
                params: Dict[str, str], price: Optional[float], city: Optional[str]) -> Optional[Dict[str, Any]]:
        text = (
            f"ss.com category: {category}{'/' + subcategory if subcategory else ''}\n"
            f"Price: {price} EUR\nLocation: {city or '?'}\n"
            f"Parameters: {json.dumps(params, ensure_ascii=False)}\n"
            f"Text:\n{(description or title)[:2500]}"
        )
        return self._call(MODEL_FAST, "extract",
                          "You analyse Latvian/Russian computer-hardware classified ads for a reseller. "
                          "Extract the facts precisely; do not guess specs that are not stated, EXCEPT release_year, "
                          "cpu_generation and ram_type: fill those from your own knowledge of the model/CPU.",
                          text, EXTRACT_SCHEMA)

    def extract_from_photos(self, category: str, subcategory: Optional[str], title: str, description: str,
                            params: Dict[str, str], price: Optional[float], city: Optional[str],
                            images: List[Tuple[bytes, str]]) -> Optional[Dict[str, Any]]:
        """Sludinājums ar tukšu aprakstu ("viss strādā", "gribu tikt vaļā") — fakti no bildēm:
        uzlīmes, modeļa nosaukumi, sērijas numuri, redzamās detaļas (GPU, CPU dzesētājs, monitors)."""
        import base64
        schema = json.loads(json.dumps(EXTRACT_SCHEMA))
        schema["properties"]["photo_findings"] = {
            "type": "string", "description": "Latvian, 1 short line: what the photos show that matters for value "
            "(model, stickers, visible parts, extras like monitor), e.g. 'HP Pro 3xxx MT (2011, AMD) + Samsung 19\" monitors'"}
        schema["required"].append("photo_findings")
        text = (f"ss.com category: {category}{'/' + subcategory if subcategory else ''}\n"
                f"Price: {price} EUR\nLocation: {city or '?'}\n"
                f"Parameters: {json.dumps(params, ensure_ascii=False)}\nText:\n{(description or title)[:1500]}")
        content: List[Dict[str, Any]] = [{"type": "text", "text": text}]
        for data, mime in images:
            content.append({"type": "image_url", "image_url": {
                "url": f"data:{mime};base64,{base64.b64encode(data).decode()}", "detail": "high"}})
        return self._call(MODEL_SMART, "photos",
                          "You analyse a Latvian/Russian computer-hardware classified ad for a reseller. The seller's "
                          "text says almost nothing (ss.com parameters are often filled with junk like '1' — ignore "
                          "those), so the PHOTOS are the main source. Read every sticker, label, logo, serial/product "
                          "number and screen text; identify brand, model line and visible components (GPU in a slot, "
                          "CPU cooler, RAM, monitor size, extras). Serial numbers often encode the year (HP 'CZC1115' = "
                          "2011). Identify the model from its look only when you are fairly sure; otherwise use a "
                          "generic model_key such as 'hp pro desktop 2011 amd'. Never invent exact specs you cannot "
                          "see; fill release_year, cpu_generation and ram_type from your knowledge of the model.",
                          content, schema)

    # ---------------------------------------------------------------- 2. cenueksperts pārbaude

    def match_products(self, query: str, names: List[str]) -> Optional[List[int]]:
        listing = "\n".join(f"{i}: {n[:160]}" for i, n in enumerate(names))
        out = self._call(MODEL_FAST, "match",
                         "Return indexes of shop listings that ARE the product itself (the same model as the query; "
                         "memory size/colour variants are fine). Exclude spare parts, accessories, batteries, "
                         "screens, keyboards, fans, different models.",
                         f"Query: {query}\nListings:\n{listing}", MATCH_SCHEMA)
        return None if out is None else [i for i in out["same_product_indexes"] if 0 <= i < len(names)]

    # ---------------------------------------------------------------- 3. tālākpārdošanas cena

    def estimate_resale(self, facts: Dict[str, Any], price: float, new_price: Optional[Tuple[float, float]],
                        comps: List[float], comps_note: Optional[str] = None) -> Optional[Dict[str, Any]]:
        ctx = {
            "item": {k: facts.get(k) for k in ("item_type", "model_key", "release_year", "cpu", "gpu",
                                                "ram_gb", "storage_gb", "condition", "defects")},
            "asking_price_eur": price,
            "new_price_latvia_eur": {"min": new_price[0], "median": new_price[1]} if new_price else None,
            "similar_private_ads_on_ss_com_eur": comps,
        }
        if comps_note:
            ctx["similar_ads_note"] = comps_note + " — asking prices; use as a range, adjust for this item's specifics"
        laptop_hint = (" For laptops: a dead battery (~25 EUR) or missing/HDD-only storage (SSD ~22 EUR) are cheap "
                       "fixes for the buyer — value the laptop as working minus that cost, do not halve it."
                       if facts.get("item_type") == "laptop" else "")
        return self._call(MODEL_SMART, "estimate",
                          "You are a used computer hardware reseller in Riga, Latvia (2026). Estimate the realistic "
                          "price a private seller gets on ss.com for this item. Used items sell well below new price; "
                          "old generations lose value fast. " + ("Be realistic, not pessimistic." + laptop_hint
                                                                  if laptop_hint else "Be conservative."),
                          json.dumps(ctx, ensure_ascii=False), ESTIMATE_SCHEMA)

    # ---------------------------------------------------------------- 4. izjaukšanas vērtība

    def estimate_parts(self, components: List[Dict[str, Any]], asking_price: float) -> Optional[Dict[str, Any]]:
        """components: [{"type","key","comps":[cenas ss.com]}]"""
        return self._call(MODEL_SMART, "parts",
                          "You are a used PC parts reseller in Riga, Latvia (2026). For each part estimate the realistic "
                          "price when sold SEPARATELY as used on ss.com. ss.com comparable prices are the best evidence. "
                          "new_price_latvia_min_eur: for parts still in production a used one sells for ~55-75% of it; "
                          "for discontinued parts that price is leftover stock and overstates value. RAM and SSD prices "
                          "are high in 2026, do not undervalue them. Unknown/no-name PSUs and cases are worth little. "
                          "Be realistic, not pessimistic.",
                          json.dumps({"asking_price_for_whole_pc_eur": asking_price, "parts": components},
                                     ensure_ascii=False), PARTS_SCHEMA)

    # ---------------------------------------------------------------- 5. saruna un ekrānuzņēmumi

    def classify_intent(self, text: str, last_alert: Optional[str]) -> Optional[Dict[str, Any]]:
        """Ko Edgars grib no brīvas ziņas Telegramā (ne atbilde uz ziņu, ne saite)."""
        return self._call(MODEL_FAST, "intent",
                          "You route Telegram messages from Edgars (Latvian/Russian, informal, typos) to his ss.com "
                          "used-computer-deals bot. Intents:\n"
                          "- listing_question: a question about a specific listing the bot sent (e.g. 'par cik "
                          "kaulēties?', 'vai vērts?', 'kāds tur ekrāns?') — refers to the LAST alert if not specified\n"
                          "- market_question: prices/demand of a product or category ('cik maksā rtx 3060?', 'kā iet "
                          "thinkpad t480?', 'kas notiek ar ssd tirgu?', 'pa cik pārdot manu gf75?')\n"
                          "- evaluate_listing: he pasted a whole listing text (title, specs, price) to be evaluated\n"
                          "- set_target: wants alerts below a price ('paziņo ja rtx 3060 zem 150', 'mērķis nvme 1tb 50')\n"
                          "- weekly_report: wants the summary/report/statistics\n"
                          "- correction: he says the listing's data is wrong or gives the real specs/condition "
                          "('patiesībā 256 ssd', 'ekrāns mazāks', 'nav 512 bet 256', 'baterija beigta', "
                          "'tas ir dash f15') — only when replying to a listing\n"
                          "- record_purchase: he says he BOUGHT something and gives what he paid ('nopirku toshiba "
                          "xg5 512gb nvme par 42,50', 'paņēmu rtx 3060 par 180', 'ieraksti pirkumu: ...') — query = the "
                          "item as bought, with brand/model/capacity (e.g. 'Toshiba XG5 NVMe 512GB'), price = total paid\n"
                          "- record_sale: he says he SOLD something ('pārdevu toshiba nvme par 60', 'atdevu macbook "
                          "pa 350') — query = the item, price = sale price, date if named\n"
                          "- help: asks what the bot can do\n"
                          "- other: greeting, unclear, unrelated\n"
                          "query: short product/category search phrase in English-ish tokens as on ss.com "
                          "('rtx 3060', 'thinkpad t480', 'nvme 1tb', 'ddr4 16gb'), empty if none. price: number if given. "
                          "reply_lv: for help/other — ONE short friendly Latvian sentence saying what you understood "
                          "(a list of real features is appended automatically — do not invent or suggest features); "
                          "otherwise empty.",
                          json.dumps({"message": text, "last_alert_title": last_alert,
                                      "today": __import__("datetime").date.today().isoformat()}, ensure_ascii=False),
                          INTENT_SCHEMA)

    def chat(self, system: str, user: str) -> Optional[str]:
        return self._call(MODEL_SMART, "chat", system, user, None)

    def read_screenshot(self, image: bytes, mime: str = "image/jpeg") -> Optional[Dict[str, Any]]:
        """Sludinājuma ekrānuzņēmums (FB Marketplace u.c.) -> virsraksts, cena, vieta, teksts."""
        import base64
        url = f"data:{mime};base64,{base64.b64encode(image).decode()}"
        schema = {"type": "object", "additionalProperties": False,
                  "properties": {"is_listing": {"type": "boolean"}, "title": {"type": "string"},
                                 "price_eur": {"type": ["number", "null"]}, "location": {"type": ["string", "null"]},
                                 "text": {"type": "string", "description": "all visible listing text: specs, description, "
                                          "condition label, brand, and any readable text on product labels/stickers"},
                                 "platform": {"type": "string", "enum": ["vinted", "facebook", "ss", "other"]},
                                 "price_with_fee_eur": {"type": ["number", "null"], "description":
                                                        "Vinted: the price incl. buyer protection ('ar Vinted nodevu')"}},
                  "required": ["is_listing", "title", "price_eur", "location", "text", "platform", "price_with_fee_eur"]}
        return self._call(MODEL_SMART, "screenshot",
                          "Read this screenshot of a second-hand marketplace listing (computer hardware). "
                          "Transcribe title, the item price in EUR, location and all visible description/spec text, "
                          "including model numbers printed on the product labels in the photo. "
                          "Vinted shows two prices: the item price and a larger one 'ar Vinted nodevu' (with buyer fee) — "
                          "price_eur = the item price, price_with_fee_eur = the larger one.",
                          [{"type": "text", "text": "Listing screenshot:"},
                           {"type": "image_url", "image_url": {"url": url}}], schema)

