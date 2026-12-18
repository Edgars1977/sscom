"""Vienreizējs uzskaites restarts (2026-12-18): vecie pirkumi -> arhīvā, ieraksta Edgara jauno sarakstu.
Izpildās bota startā; marķieris pirkuma piezīmē neļauj izpildīt divreiz. Pēc tam failu var dzēst."""
import logging
from datetime import date

from sqlalchemy import select

from . import inventory, telegram

log = logging.getLogger(__name__)
MARK = "[restarts-1218]"

DEVICES = [  # (teksts, nosaukums, cena, datums, detaļas)
    ("nopirku portatīvo Asus N551VW par 80", "Asus N551VW", 80, None,
     ["i7-6700HQ", "GTX 960M 2GB", "8GB DDR4", "Samsung 850 EVO 500GB SSD"]),
    ("nopirku stacionāro datoru i5-4460 par 100 (sen, datums nezināms)", "PC i5-4460 + GTX 1050 Ti", 100, None,
     ["i5-4460", "MSI H81M-P33", "16GB DDR3 1866 (2x8 Patriot)", "Gainward GTX 1050 Ti 4GB",
      "Kingston A400 240GB SSD", "WD 500GB HDD", "Cooler Master RS-600 600W", "Wi-Fi Realtek RTL8822CE"]),
    ("nopirku stacionāro datoru i7-4790 18.12 par 200", "PC i7-4790 + GTX 1080", 200, "2026-12-18",
     ["i7-4790", "Asus H97M-Plus", "16GB DDR3 1600 (4x4 HyperX)", "GTX 1080 Founders Edition 8GB",
      "Plextor M5Pro 128GB SSD", "Corsair RM750x", "TP-Link 300Mbps PCIe Wi-Fi"]),
    ("nopirku MacBook Air 13 2013 18.12 par 50", "MacBook Air 13 2013", 50, "2026-12-18", []),
]
DISKS = ["Seagate BarraCuda 1TB HDD 2.5", "Gigabyte SSD 256GB", "Seagate Momentus 320GB HDD (USB korpusā)",
         "Toshiba MK3265GSX 320GB HDD"]
SOLD = [  # pagātnes darījumi statistikai: (nosaukums, pašizmaksa, pārdots par, piezīme)
    ("MSI portatīvais (maiņa pret Dell)", 92.5, 400,
     "Dell 230 − 200 piemaksa + Toshiba SSD 512GB 42,50 + baterija 20; datums nezināms"),
    ("MacBook Pro 16 2019", 270, 350, "datums nezināms"),
]


def seed(bot) -> None:
    store = bot.store
    P = inventory.purchases
    with store.engine.connect() as c:
        if c.execute(select(P.c.id).where(P.c.note.like(f"%{MARK}%")).limit(1)).first():
            return
    n = inventory.archive_all(store)
    log.info("Uzskaites restarts: arhivēti %s pirkumi", n)
    telegram.send_text(f"🗂 Uzskaite sākta no jauna: {n} vecie pirkumi arhīvā (tikai lasīšanai). "
                       "Tālāk — tavs saraksts, katram sava ziņa (uz tām var atbildēt ar summu).")
    for text, name, price, when, parts in DEVICES:
        bot.record_purchase(name, price, f"{text} {MARK}", None, when=when, parts=parts or None)
    pid = inventory.add_purchase(store, title="Krājumā: atsevišķi diski", total_price=0, kind="kit",
                                 items=[{"name": d, "item_type": inventory.infer_type(d),
                                         "guide_key": inventory.item_key(d, inventory.infer_type(d))}
                                        for d in DISKS],
                                 note=f"palikuši no sen, pašizmaksa 0 {MARK}")
    try:
        inventory.appraise(store, pid, bot.deals.ai)
    except Exception:
        log.exception("Disku novērtēšana neizdevās")
    for name, cost, sold, note in SOLD:
        sp = inventory.add_purchase(store, title=name, total_price=cost, items=[{"name": name}],
                                    note=f"{note} {MARK}")
        with store.engine.connect() as c:
            iid = c.execute(select(inventory.purchase_items.c.id)
                            .where(inventory.purchase_items.c.purchase_id == sp)).scalar()
        inventory.update_item(store, iid, status="sold", sold_price=sold, sold_at=date.today())
    telegram.send_text("💾 Krājumā (bez pašizmaksas): " + ", ".join(DISKS) + ".\n"
                       "✅ Pārdoti (statistikai): MSI 400 € (+307,50), MacBook Pro 16 350 € (+80). "
                       "Kopā peļņa: <b>+387,50 €</b>.")
