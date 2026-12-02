"""Kopsavilkums par periodu: ko bots redzēja, ko sūtīja, cik maksāja AI, kas pārdodas.
Lieto: python -m sscom report [dienas]  un iknedēļas Telegram ziņa (scheduler)."""
from __future__ import annotations

import html
import statistics
from collections import Counter, defaultdict
from datetime import timedelta
from typing import List

from sqlalchemy import func, select

from . import db
from .ai import ai_usage

# Aptuvenas cenas USD par 1M tokeniem (ievade, izvade) — tikai orientējošai izmaksu aplēsei
PRICE_PER_M = {"gpt-5.4-nano": (0.20, 1.25), "gpt-5.4-mini": (0.75, 4.50)}

GPU_DAYS = 30


def gpu_section(rows) -> List[str]:
    """🎮 Videokartes: tirgus cena, ātrums un par cik pirkt, lai uzliktu 25% / 30%."""
    groups = defaultdict(list)
    for key, price, status, first, end in rows:
        groups[key].append((price, status == "disappeared", (end - first).total_seconds() / 86400))
    out = []
    for key, v in groups.items():
        if len(v) < 3:
            continue
        all_med = statistics.median(p for p, _, _ in v)
        v = [x for x in v if all_med * 0.4 <= x[0] <= all_med * 2.5]  # izmetam kļūdas (bojātas, komplekti)
        sold = [(p, d) for p, g, d in v if g]
        # tirgus cena = par cik reāli aizgāja (pārdoto mediāna); prasītās cenas mēdz būt pārspīlētas
        med = statistics.median(p for p, _ in sold) if len(sold) >= 2 else statistics.median(p for p, _, _ in v)
        known = [x for x in v if x[1] or x[2] >= 7]  # svaigi aktīvie — iznākums vēl nav zināms
        fast7 = sum(1 for p, g, d in known if g and d <= 7) / len(known) if known else 0
        out.append((fast7, key, len(v), med, statistics.median(d for _, d in sold) if sold else None,
                    len(sold)))
    if not out:
        return []
    out.sort(key=lambda x: (-(x[0] if x[5] >= 2 else 0), x[4] if x[4] is not None else 99))
    lines = [f"\n🎮 <b>Videokartes ({GPU_DAYS} d) · pārdod par → pirkt līdz (+25% / +30%):</b>"]
    for fast7, key, n, med, dmed, nsold in out[:12]:
        speed = f"med. {dmed:.1f} d" if dmed is not None else "nav pārdotu"
        lines.append(f"  {'⚡' if fast7 >= 0.5 and nsold >= 2 else '·'} {html.escape(key)} — {med:.0f} € → "
                     f"<b>{med / 1.25:.0f}</b> / {med / 1.30:.0f} € · pārdoti {nsold} no {n}, {speed}")
    return lines


CAT_LV = {"pc": "Datori", "noutbooks": "Portatīvie", "completing-pc": "Detaļas"}


def build(store: db.Store, days: int = 7) -> str:
    since = db.now() - timedelta(days=days)
    L = db.listings
    with store.engine.connect() as c:
        new = c.execute(select(L.c.category, func.count(), func.sum(L.c.is_dealer))
                        .where(L.c.first_seen >= since, L.c.category.notin_(["manual", "vinted"]))
                        .group_by(L.c.category)).all()
        vinted = c.execute(select(L.c.title, L.c.margin, L.c.feedback)
                           .where(L.c.first_seen >= since, L.c.status == "vinted")).all()
        sent = c.execute(select(L.c.matched_filter, func.count())
                         .where(L.c.notified_at >= since).group_by(L.c.matched_filter)).all()
        deals = c.execute(select(L.c.title, L.c.price, L.c.resale_est, L.c.partout_est, L.c.status,
                                 L.c.first_seen, L.c.disappeared_at, L.c.last_seen, L.c.url)
                          .where(L.c.notified_at >= since, L.c.matched_filter.like("AI%"))
                          .order_by(L.c.notified_at)).all()
        evaluated = c.execute(select(L.c.model_key, L.c.margin, L.c.item_type)
                              .where(L.c.ai_at >= since, L.c.margin.isnot(None))).all()
        gone = c.execute(select(func.coalesce(L.c.guide_key, L.c.model_key), L.c.price, L.c.first_seen,
                                func.coalesce(L.c.disappeared_at, L.c.last_seen))
                         .where(L.c.is_dealer == 0, L.c.model_key.isnot(None), L.c.status == "disappeared",
                                L.c.first_seen >= since - timedelta(days=30))).all()
        gpus = c.execute(select(L.c.guide_key, L.c.price, L.c.status, L.c.first_seen,
                                func.coalesce(L.c.disappeared_at, L.c.last_seen))
                         .where(L.c.is_dealer == 0, L.c.item_type == "gpu", L.c.guide_key.isnot(None),
                                L.c.price.isnot(None), L.c.status.in_(["active", "disappeared"]),
                                L.c.first_seen >= db.now() - timedelta(days=GPU_DAYS))).all()
        usage = c.execute(select(ai_usage.c.model, func.count(), func.sum(ai_usage.c.prompt_tokens),
                                 func.sum(ai_usage.c.completion_tokens))
                          .where(ai_usage.c.ts >= since).group_by(ai_usage.c.model)).all()
        errors = c.execute(select(func.sum(db.scrape_log.c.errors), func.count())
                           .where(db.scrape_log.c.ts >= since)).first()

    lines: List[str] = [f"📊 <b>SS.com atskaite — {days} dienas</b>"]

    total = sum(n for _, n, _ in new)
    dealers = sum(d or 0 for _, _, d in new)
    lines.append(f"\n<b>Jauni sludinājumi:</b> {total} (firmas {dealers}, {100 * dealers // max(total, 1)}%)")
    for cat, n, d in sorted(new):
        lines.append(f"  {CAT_LV.get(cat, cat)}: {n} (privāti {n - (d or 0)})")

    lines.append("\n<b>Telegram ziņas:</b> " + (", ".join(f"{k or '-'}: {n}" for k, n in sent) or "nav"))

    if evaluated:
        margins = [m for _, m, _ in evaluated]
        good = sum(1 for m in margins if m >= 0.2)
        lines.append(f"\n<b>AI novērtēti:</b> {len(evaluated)} · mediānā peļņa {statistics.median(margins) * 100:+.0f}% "
                     f"· ≥20%: {good}")

    if deals:
        lines.append("\n<b>Nosūtītie darījumi:</b>")
        for t, price, resale, partout, status, first, gone_at, last, url in deals[-10:]:
            target = partout or resale or 0
            # pazušanas loģikas vēl nav: "pazudis" = pilnajās pārbaudēs nav redzēts > 2 dienas
            missing = last < db.now() - timedelta(days=2)
            life = ((gone_at or last) - first).total_seconds() / 3600 if missing else None
            state = f"pazuda pēc ~{life:.0f} h" if life is not None else "vēl aktīvs"
            arrow = f"{price:.0f}→{target:.0f} €" if target else f"{price:.0f} € 🎯"
            lines.append(f'  {arrow} · {state} · <a href="{html.escape(url)}">'
                         f"{html.escape((t or '')[:40])}</a>")

    # Kas pazūd ātri (privātie, pēc modeļa) — tikai ja ir pazušanas dati
    life = defaultdict(list)
    for key, price, first, last in gone:
        life[key].append(((last - first).total_seconds() / 86400, price))
    fast = sorted(((statistics.median(d for d, _ in v), k, v) for k, v in life.items() if len(v) >= 2))[:10]
    if fast:
        lines.append("\n<b>Ātrāk pazūd (mediāna dienās · cena):</b>")
        for d, k, v in fast:
            prices = sorted(p for _, p in v if p)
            price = (f"{prices[0]:.0f}–{prices[-1]:.0f} €, vid. {statistics.median(prices):.0f} €"
                     if len(prices) > 1 else f"{prices[0]:.0f} €") if prices else "?"
            lines.append(f"  {d:.1f} d · {html.escape(k[:40])} ({len(v)}×) · {price}")

    lines.extend(gpu_section(gpus))

    if vinted:
        good = [v for v in vinted if (v.margin or -1) >= 0.2]
        bought = [v for v in vinted if v.feedback == "bought"]
        lines.append(f"\n🛍 <b>Vinted (tavi iesūtītie):</b> {len(vinted)} novērtēti · izdevīgi {len(good)} · nopirkti {len(bought)}")
        for v in good[:5]:
            lines.append(f"  +{v.margin * 100:.0f}% · {html.escape((v.title or '')[:50])}")

    if usage:
        cost = 0.0
        parts = []
        for model, n, pin, pout in usage:
            pi, po = PRICE_PER_M.get(model, (0, 0))
            cost += (pin or 0) / 1e6 * pi + (pout or 0) / 1e6 * po
            parts.append(f"{model} {n}×")
        lines.append(f"\n<b>AI:</b> {', '.join(parts)} · aplēse ~${cost:.2f}")

    if errors and errors[1]:
        lines.append(f"<b>Kļūdas:</b> {errors[0] or 0} no {errors[1]} pārbaudēm")
    return "\n".join(lines)
