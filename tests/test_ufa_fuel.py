"""Offline Ufa card tests. No credentials or Telegram calls."""
import unittest

from telethon.helpers import add_surrogate
from telethon.tl.types import MessageEntityTextUrl

from app.services.ufa_fuel import clean_card

FIRST = "⛽️ В наличии\n\n🟢 92 — Башнефть\n📍 ул Вологодская, 60/1 · 🕒 28 мин назад\n🗺 Проложить маршрут"
SECOND = "\n\n🟢 92, 95 — Башнефть\n📍 Зубово, ул Электрозаводская, 14 · 🕒 8 мин назад\n💬 очередь до 15 мин, лимит 50 л\n🗺 Проложить маршрут"
FOOTER = "\n\n📌 Актуальный список — в закреплённом посте.\n📩 Заметил, где появился бензин? Напиши нам\n__________\nУвидел — сохранил: отправь ссылку из Instagram в @SaveAs_Instagram_bot"


def route(text, url):
    label = "Проложить маршрут"
    return MessageEntityTextUrl(len(add_surrogate(text)) - len(label), len(label), url)


class TestCard(unittest.TestCase):
    def test_multiple(self):
        text = FIRST + SECOND
        links = [route(FIRST, "https://yandex.ru/maps/?pt=56,54"),
                 route(text, "https://yandex.ru/maps/?pt=55,54")]
        direct = MessageEntityTextUrl(len(add_surrogate(text))+2, 4, "https://t.me/gdebenz_ufa?direct")
        for suffix in (FOOTER, "\nДругая реклама", "\n__________\nПродажа подписки", ""):
            self.assertEqual(clean_card(text + suffix, links + [direct]), (text, links))

    def test_unsafe_links(self):
        for url in ("https://yandex.ru.invalid/maps/", "https://t.me/bot", "https://yandex.ru@evil.org/maps/"):
            self.assertEqual(clean_card(FIRST, [route(FIRST, url)]), (FIRST, []))

    def test_unrelated(self):
        for text in (FOOTER, "Купи бензин 95", "Реклама\n" + FIRST,
                     "⛽️ В наличии\n🟢 95 — @bot\n📍 Уфа\n🗺 Проложить маршрут"):
            self.assertIsNone(clean_card(text, []))

    def test_withdrawal(self):
        text = FIRST + SECOND.replace('🟢', '🟠')
        links = [route(FIRST, "https://yandex.ru/maps/?pt=56,54"),
                 route(text, "https://yandex.ru/maps/?pt=55,54")]
        self.assertEqual(clean_card(text, links), (text, links))
        warning = "⚠️ Отбой — бензин уже разобрали."
        post = text + "\n\n" + warning + " Актуальное — в закрепе." + FOOTER
        self.assertIsNone(clean_card(post, links))
        edited, kept = clean_card(post, links, editing=True)
        self.assertEqual(edited, text.replace("⛽️ В наличии", warning))
        self.assertEqual(len(kept), 2)
        for e in kept:
            self.assertEqual(add_surrogate(edited)[e.offset:e.offset+e.length], "Проложить маршрут")
        self.assertEqual(links[0].offset, route(FIRST, "").offset)
