<div align="center">

# 🤖 Telegram muse bridge

**Connect a Telegram bot to your personal AI agent — with a shared folder, not an API key.**
**بات تلگرام را به ایجنت شخصی‌ات وصل کن — با یک پوشه مشترک، نه کلید API.**

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen)
![License](https://img.shields.io/badge/license-MIT-blue)
![Idle cost](https://img.shields.io/badge/idle%20token%20cost-0-success)

[فارسی](#-فارسی) · [English](#-english) · [Install](#install) · [Commands](#commands) · [Security](#security)

</div>

---

<div dir="rtl" lang="fa">

## 🇮🇷 فارسی

### این پروژه چیست؟

یک بریج سبک و فایل‌محور بین بات تلگرام و ایجنت شخصی تو (مثل Muse). هیچ API هوش مصنوعی صدا زده نمی‌شود؛ فقط یک پوشه مشترک روی دیسک ردوبدل می‌شود.

> 💡 **وقتی پیامی نیست، هیچ توکنی مصرف نمی‌شود.** دیمن فقط تلگرام را poll می‌کند و درخواست‌ها را به‌صورت فایل در صف می‌گذارد؛ هوک هر 5 ثانیه صف را چک می‌کند و فقط وقتی پیام تازه‌ای هست، یک ورکر ایجنت را بیدار می‌کند.

### فهرست

- [معماری](#معماری)
- [امکانات](#امکانات)
- [نصب](#نصب)
- [پیکربندی](#پیکربندی)
- [کامندها](#کامندها)
- [قالب پاسخ](#قالب-پاسخ)
- [قالب‌بندی ریچ تلگرام](#قالببندی-ریچ-تلگرام)
- [امنیت](#امنیت-1)

### معماری

</div>

```mermaid
flowchart LR
    U[👤 Telegram user] -->|message| D[🤖 Bot daemon]
    D -->|request file| Q[(📁 queue/requests)]
    H[⏰ Hook · every 5s] -->|checks| Q
    H -->|new message only| W[🧠 Agent worker]
    W -->|reply file| R[(📁 queue/replies)]
    R --> D
    D -->|delivers| U
```

<div dir="rtl" lang="fa">

### امکانات

| امکان | توضیح |
|---|---|
| 📁 صف فایل‌محور | `requests/ replies/ claims/ outbound/ failed/ media/` |
| ⚡ 5 ورکر موازی | هر درخواست یک claim اتمیک؛ claim قدیمی‌تر از 180 ثانیه خودکار دوباره تلاش می‌شود |
| 🛑 توقف فوری | `/cancel` درخواست‌های در صف را حذف و پاسخ‌های در حال پردازش را سرکوب می‌کند |
| 💭 نشانگر فکر کردن | پیام `thinking...` بعد از تحویل پاسخ حذف می‌شود |
| 🔒 Allowlist | فقط شناسه‌های کاربری پیکربندی‌شده سرویس می‌گیرند |
| 🖼️ مدیا دوطرفه | متن، عکس، ویدیو، ویس، صدا، سند و انیمیشن (دانلود 20 MB، آپلود 50 MB، عکس 10 MB) |
| ✨ پیام ریچ | جدول مارک‌داون، تیتر، بلاک کد، details و پانویس، با fallback خودکار به متن ساده |
| 🔘 دکمه‌ها | دکمه اینلاین و دکمه ریچ داخل متن؛ هر کلیک یک درخواست تازه می‌شود |
| 🛡️ تحویل مطمئن | جلوگیری از تحویل تکراری، retry با backoff آگاه از 429، پاسخ خراب در `failed/` |
| 💾 بدون گم شدن پیام | آفست تلگرام فقط بعد از نوشته شدن فایل درخواست تأیید می‌شود |
| 🕘 تاریخچه | 8 پیام اخیر به ورکر داده می‌شود |

### نصب

1. با [@BotFather](https://t.me/BotFather) یک بات بساز و توکنش را بگیر.
2. این پوشه را کپی کن و کانفیگ را بساز:

</div>

```bash
cp config.example.json config.json
```

<div dir="rtl" lang="fa">

3. در `config.json` مقدار `allowed_user_ids` را روی شناسه کاربری تلگرام خودت بگذار. توکن را بیرون از گیت نگه دار: یا در `config.json` (که gitignore شده) یا با متغیر محیطی `TELEGRAM_BOT_TOKEN`.
4. دیمن را اجرا کن (پایتون 3.10+، بدون هیچ وابستگی):

</div>

```bash
python3 daemon.py
```

<div dir="rtl" lang="fa">

5. هوک بیدارباش را به زمان‌بند ایجنتت وصل کن: `hooks/queue-wake.sh` را هر 5 ثانیه با `BRIDGE_DIR` روی این پوشه اجرا کن و از `hooks/hook-definition.example.json` به‌عنوان قالب پرامپت ورکر استفاده کن. توابع `wake()` و `silent()` را با رانتایم خودت تطبیق بده.
6. به باتت پیام بده. درخواست در `queue/requests/` ظاهر می‌شود؛ یک JSON پاسخ در `queue/replies/<id>.json` بنویس و تحویلش را ببین.

> 📨 **پیام پیش‌دستانه:** یک فایل JSON با `chat_id` و `text` در `queue/outbound/` بینداز تا بدون درخواست ارسال شود.

### پیکربندی

| کلید | پیش‌فرض | توضیح |
|---|---|---|
| `allowed_user_ids` | — | شناسه‌های کاربری مجاز تلگرام |
| `allowed_chat_ids` | `[]` | شناسه چت‌های مجاز (اختیاری) |
| `bot_token` | — | توکن بات، یا متغیر محیطی `TELEGRAM_BOT_TOKEN` |
| `queue_dir` | `./queue` | مسیر پوشه صف |
| `history_limit` | `8` | تعداد پیام‌های تاریخچه برای ورکر |
| `history_char_cap` | `1000` | سقف کاراکتر هر پیام تاریخچه |
| `max_download_mb` | `20` | سقف دانلود فایل |
| `max_upload_mb` | `50` | سقف آپلود فایل |
| `thinking_text` | `thinking...` | متن نشانگر فکر کردن |

### کامندها

| کامند | کار |
|---|---|
| `/start` | پیام شروع |
| `/help` | راهنمای کامندها |
| `/status` | وضعیت بریج و صف |
| `/cancel` | توقف فوری همه پردازش‌ها |

### قالب پاسخ

</div>

```json
{
  "chat_id": 123456789,
  "reply_to_message_id": 42,
  "text": "hello",
  "rich": false,
  "buttons": [[{"text": "OK", "callback_data": "ok"}]],
  "attachments": [{"type": "photo", "path": "/abs/path/img.jpg"}]
}
```

<div dir="rtl" lang="fa">

### قالب‌بندی ریچ تلگرام

این بریج پیام ریچ را با متد `sendRichMessage` از Bot API تلگرام می‌فرستد. برای قالب‌بندی پیشرفته‌تر (قالب‌های آماده، اعتبارسنجی payload و اسکیل‌های ایجنت) می‌توانی از پروژه [telegram-rich-messages](https://github.com/reza10men/telegram-rich-messages) هم استفاده کنی؛ ابزاری برای پیام‌های ریچ تلگرام، Canvas UI و بات‌های سرورلس (Bot API 10.1 به بعد). مرجع رسمی هم مستندات [Telegram Bot API](https://core.telegram.org/bots/api) است.

### امنیت

- 🔒 Allowlist تنها کنترل دسترسی است؛ آن را فقط برای خودت نگه دار.
- 🚫 هرگز رمز عبور، توکن یا کلید API را از طریق بات نفرست.
- 🙈 فایل‌های `config.json`، صف، state و تاریخچه gitignore شده‌اند؛ هرگز آن‌ها را کامیت نکن.

</div>

---

## 🇬🇧 English

### What is this?

A lightweight, file-based bridge between a Telegram bot and your personal agent (such as Muse). No AI API is called: just a shared folder on disk.

> 💡 **Idle costs zero agent tokens.** The daemon only polls Telegram and queues requests as files; a hook checks the queue every 5 seconds and wakes an agent worker only when a new message exists.

### Contents

- [Architecture](#architecture)
- [Features](#features)
- [Install](#install)
- [Configuration](#configuration)
- [Commands](#commands)
- [Reply format](#reply-format)
- [Telegram rich formatting](#telegram-rich-formatting)
- [Security](#security)

### Architecture

```mermaid
flowchart LR
    U[👤 Telegram user] -->|message| D[🤖 Bot daemon]
    D -->|request file| Q[(📁 queue/requests)]
    H[⏰ Hook · every 5s] -->|checks| Q
    H -->|new message only| W[🧠 Agent worker]
    W -->|reply file| R[(📁 queue/replies)]
    R --> D
    D -->|delivers| U
```

### Features

| Feature | Description |
|---|---|
| 📁 File queue | `requests/ replies/ claims/ outbound/ failed/ media/` |
| ⚡ 5 parallel workers | One atomic claim per request; a claim older than 180s is retried automatically |
| 🛑 Hard stop | `/cancel` drops queued requests and suppresses in-flight replies |
| 💭 Thinking indicator | `thinking...` is deleted after the reply is delivered |
| 🔒 Allowlist | Only configured user ids are served |
| 🖼️ Media both ways | Text, photos, video, voice, audio, documents, animations (20 MB download, 50 MB upload, 10 MB photo) |
| ✨ Rich messages | Markdown tables, headings, code fences, details, footnotes, with plain-text fallback |
| 🔘 Buttons | Inline and rich in-text buttons; a tap becomes a new request |
| 🛡️ Reliable delivery | Dedupe, 429-aware retry with backoff, corrupt replies parked in `failed/` |
| 💾 No lost messages | Telegram offset is acknowledged only after the request file is on disk |
| 🕘 History | Last 8 messages are passed to the worker |

### Install

1. Create a bot with [@BotFather](https://t.me/BotFather) and get its token.
2. Copy this folder and create your config:

```bash
cp config.example.json config.json
```

3. Set `allowed_user_ids` in `config.json` to your Telegram user id. Keep the token out of git: put it in `config.json` (gitignored) or export `TELEGRAM_BOT_TOKEN`.
4. Run the daemon (Python 3.10+, no dependencies):

```bash
python3 daemon.py
```

5. Wire the wake hook into your agent scheduler: run `hooks/queue-wake.sh` every 5 seconds with `BRIDGE_DIR` pointing at this folder, and use `hooks/hook-definition.example.json` as the worker prompt template. Adapt `wake()`/`silent()` to your runtime.
6. Message your bot. The request appears in `queue/requests/`; write a reply JSON to `queue/replies/<id>.json` and watch it deliver.

> 📨 **Proactive messages:** drop a JSON file with `chat_id` and `text` into `queue/outbound/` to send without a request.

### Configuration

| Key | Default | Description |
|---|---|---|
| `allowed_user_ids` | — | Allowed Telegram user ids |
| `allowed_chat_ids` | `[]` | Allowed chat ids (optional) |
| `bot_token` | — | Bot token, or the `TELEGRAM_BOT_TOKEN` env var |
| `queue_dir` | `./queue` | Queue folder path |
| `history_limit` | `8` | History messages passed to the worker |
| `history_char_cap` | `1000` | Per-message history character cap |
| `max_download_mb` | `20` | Download size cap |
| `max_upload_mb` | `50` | Upload size cap |
| `thinking_text` | `thinking...` | Thinking indicator text |

### Commands

| Command | Action |
|---|---|
| `/start` | Start message |
| `/help` | Command help |
| `/status` | Bridge and queue status |
| `/cancel` | Immediately stop all processing |

### Reply format

```json
{
  "chat_id": 123456789,
  "reply_to_message_id": 42,
  "text": "hello",
  "rich": false,
  "buttons": [[{"text": "OK", "callback_data": "ok"}]],
  "attachments": [{"type": "photo", "path": "/abs/path/img.jpg"}]
}
```

### Telegram rich formatting

This bridge sends rich messages through Telegram's Bot API `sendRichMessage` method. For richer formatting (ready templates, payload validation, and agent skills for rich messages) you can also use the [telegram-rich-messages](https://github.com/reza10men/telegram-rich-messages) project: a toolkit and skills for Telegram Rich Messages, Canvas UI, and serverless bots (Bot API 10.1+). The official formatting reference is the [Telegram Bot API](https://core.telegram.org/bots/api) documentation.

### Security

- 🔒 The allowlist is the only access control: keep it to yourself.
- 🚫 Never send passwords, tokens or API keys through the bot.
- 🙈 `config.json`, queue, state and history are gitignored; never commit them.

---

## License

[MIT](LICENSE)
