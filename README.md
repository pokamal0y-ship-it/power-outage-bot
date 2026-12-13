# Power Outage Monitor Bot (Львівобленерго + ДТЕК / Vision API)

Telegram-бот на Python (`aiogram` 3.x) для моніторингу графіків відключень електроенергії з:
- **закритим доступом (whitelist)** та ручним підтвердженням заявок через адмін-панель;
- **інтерактивним підбором групи за адресою** (`api.loe.lviv.ua`) або ручним вибором (`1.1`–`6.2`);
- **автоматичним fallback** з офіційного сайту `poweron.loe.lviv.ua` на резервні Telegram-канали (`@lvivych_news`, `@lvivoblenergo`);
- **розпізнаванням графіків із зображень** через Vision API (`gemini-2.5-flash` або `gpt-4o-mini`) зі Structured Outputs, SHA-256 кешуванням у SQLite та суворою валідацією проти галюцинацій;
- **Diff Engine**, нагадуваннями за 15/30/60 хв, сповіщеннями про появу світла та «тихими годинами».

---

## Архітектура проєкту

```text
power-outage-bot/
├── main.py                       # Точка входу та збірка залежностей
├── config.py                     # Pydantic Settings (.env)
├── models.py                     # Доменні Pydantic-моделі
├── db/repository.py              # Async SQLite (users, schedule_cache, vision_cache, notification_log)
├── providers/
│   ├── base.py                   # Інтерфейси ScheduleProvider та ChannelReader
│   ├── website.py                # LoeWebsiteProvider (api.loe.lviv.ua) + DtekWebsiteProvider
│   ├── address_lookup.py         # Пошук групи за адресою (місто -> вулиця -> будинок)
│   ├── telegram_channel.py       # PublicWebTelegramReader (t.me/s/...) + опціональний Telethon
│   └── fallback.py               # FallbackScheduleManager з алертами адміну
├── vision/
│   ├── base.py                   # BaseVisionClient + VisionTransportSchema
│   ├── prompts.py                # Промпти під картки ЛОЕ та 24-год таблиці ДТЕК
│   ├── gemini.py                 # GeminiVisionClient (google-genai)
│   ├── openai_client.py          # OpenAIVisionClient (openai)
│   ├── validator.py              # Валідатор інтервалів, дат, груп та confidence
│   └── parser.py                 # Pillow + SHA-256 кеш у SQLite + виклик Vision API
├── services/
│   ├── diff.py                   # ScheduleDiffEngine
│   ├── notifications.py          # Доставка сповіщень, тихі години, дедуплікація
│   └── scheduler.py              # APScheduler (опитування + хвилинні нагадування)
├── bot/
│   ├── texts.py                  # Форматери українських повідомлень
│   ├── middlewares/access_control.py
│   ├── keyboards/{user.py,admin.py}
│   └── handlers/{start.py,schedule.py,settings.py,admin.py}
└── tests/                        # Unit-тести pytest
```

---

## Швидкий старт (локально)

1. Скопіюйте приклад змінних оточення та заповніть токени:
   ```bash
   cp .env.example .env
   ```
   Обов'язкові поля в `.env`:
   - `BOT_TOKEN` — токен від `@BotFather`
   - `ADMIN_IDS=520066708` — Telegram ID адміністратора (через кому, якщо їх кілька)
   - `GEMINI_API_KEY` (або `OPENAI_API_KEY` при `VISION_PROVIDER=openai`)

2. Встановіть залежності:
   ```bash
   # Варіант 1: через uv
   uv sync --extra dev

   # Варіант 2: через pip + venv
   python -m venv .venv
   # Windows: .venv\Scripts\activate | Linux/macOS: source .venv/bin/activate
   pip install -r requirements.txt
   ```

3. Запустіть бота:
   ```bash
   python main.py
   ```

## Запуск у Docker

```bash
cp .env.example .env
# Заповніть BOT_TOKEN і GEMINI_API_KEY у .env
docker compose up -d --build
```

Дані SQLite та кешовані зображення зберігаються у змонтованій директорії `./data`.

---

## Команди бота

### Для схвалених користувачів
- `/start` — вибір групи (`1.1`–`6.2`) або підбір групи за адресою
- `/schedule` — графік на сьогодні та завтра (з кнопкою **«🖼 Показати оригінал графіка»**)
- `/status` — чи є світло зараз за графіком і скільки залишилось до наступної зміни
- `/settings` — зміна групи, попередження (15 / 30 / 60 хв / вимкнено), поява світла, «тихі години»

### Для адміністратора
- `/admin` — панель керування користувачами (`pending` / `approved` / `revoked`), моніторинг джерел, лічильник викликів Vision API за добу, перегляд останнього розпізнаного зображення та JSON
- `/approve <user_id>` — надати доступ користувачу
- `/revoke <user_id>` — відкликати доступ
- `/force_check` — примусова перевірка джерел просто зараз
- `/broadcast <текст>` — розсилка повідомлення всім схваленим користувачам

---

## Тестування

```bash
pytest -v
```
