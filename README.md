# Muse Telegram Bridge

## فارسی

اتصال یک بات تلگرام به یک ایجنت شخصی (مثل Muse)، بدون صدا زدن هیچ API هوش مصنوعی؛ فقط با یک پوشه مشترک روی دیسک. وقتی پیامی نیست، هیچ توکنی مصرف نمی‌شود: دیمن فقط تلگرام را poll می‌کند و درخواست‌ها را به صورت فایل در صف می‌گذارد، هوک هر 5 ثانیه صف را چک می‌کند و فقط وقتی پیام تازه‌ای هست یک ورکر ایجنت را بیدار می‌کند.

```
کاربر تلگرام -> دیمن بات -> queue/requests/<id>.json
هوک (هر 5 ثانیه) -> بیدار کردن یک ورکر ایجنت -> queue/replies/<id>.json
دیمن بات -> تحویل پاسخ -> کاربر تلگرام
```

### امکانات

- صف فایل‌محور: `requests/ replies/ claims/ outbound/ failed/ media/`
- تا 5 ورکر موازی (هر درخواست یک claim اتمیک با flock و noclobber)؛ claim قدیمی‌تر از 180 ثانیه یعنی ورکر مرده و درخواست خودکار دوباره تلاش می‌شود
- `/cancel` توقف فوری: درخواست‌های در صف حذف و پاسخ‌های در حال پردازش سرکوب می‌شوند؛ ورکرها با ناپدید شدن فایل درخواستشان متوقف می‌شوند
- نشانگر `thinking...` که بعد از تحویل پاسخ حذف می‌شود
- Allowlist: فقط شناسه‌های کاربری پیکربندی‌شده (و اختیاری شناسه چت‌ها) سرویس می‌گیرند
- متن، عکس، ویدیو، ویس، صدا، سند و انیمیشن در هر دو جهت (محدودیت‌های Bot API: دانلود 20 MB، آپلود 50 MB، عکس 10 MB)
- پیام‌های ریچ (جدول مارک‌داون، تیتر، بلاک کد، details و پانویس) با fallback خودکار به متن ساده
- دکمه‌های اینلاین و دکمه‌های ریچ داخل متن؛ هر کلیک یک درخواست تازه می‌شود
- کامندهای فوری سمت دیمن: `/start` `/help` `/status` `/cancel`
- جلوگیری از تحویل تکراری، تلاش مجدد با backoff (آگاه از 429)، پاسخ‌های خراب در `failed/` پارک می‌شوند، آپدیت‌های مسموم بعد از 3 تلاش رد می‌شوند
- آفست تلگرام فقط بعد از نوشته شدن فایل درخواست روی دیسک تأیید می‌شود تا کرش پیام را گم نکند؛ heartbeat و هوک، دیمن هنگ‌کرده را ری‌استارت می‌کنند
- تاریخچه اخیر (8 پیام آخر) به ورکر داده می‌شود

### نصب

1. با [@BotFather](https://t.me/BotFather) یک بات بسازید و توکنش را بگیرید.
2. این پوشه را کپی کنید، بعد `cp config.example.json config.json` و `allowed_user_ids` را روی شناسه کاربری تلگرام خودتان بگذارید. توکن را بیرون از گیت نگه دارید: یا در `config.json` (که gitignore شده) یا با متغیر محیطی `TELEGRAM_BOT_TOKEN`.
3. دیمن را اجرا کنید: `python3 daemon.py` (پایتون 3.10+، بدون هیچ وابستگی).
4. هوک بیدارباش را به زمان‌بند ایجنتتان وصل کنید: `hooks/queue-wake.sh` را هر 5 ثانیه با `BRIDGE_DIR` روی این پوشه اجرا کنید و از `hooks/hook-definition.example.json` به عنوان قالب پرامپت ورکر استفاده کنید. توابع `wake()` و `silent()` را با رانتایم خودتان تطبیق دهید.
5. به باتتان پیام بدهید. درخواست در `queue/requests/` ظاهر می‌شود؛ یک JSON پاسخ در `queue/replies/<id>.json` بنویسید و تحویلش را ببینید.

پیام‌های پیش‌دستانه (بدون درخواست): یک فایل JSON با `chat_id` و `text` در `queue/outbound/` بیندازید.

### قالب پاسخ

```json
{"chat_id": 123456789, "reply_to_message_id": 42, "text": "hello",
 "rich": false,
 "buttons": [[{"text": "OK", "callback_data": "ok"}]],
 "attachments": [{"type": "photo", "path": "/abs/path/img.jpg"}]}
```

### قالب‌بندی ریچ تلگرام

این بریج پیام ریچ را با متد `sendRichMessage` از Bot API تلگرام می‌فرستد. برای قالب‌بندی پیشرفته‌تر (قالب‌های آماده، اعتبارسنجی payload و اسکیل‌های ایجنت برای پیام ریچ) می‌توانید از پروژه [telegram-rich-messages](https://github.com/reza10men/telegram-rich-messages) هم استفاده کنید؛ ابزاری برای پیام‌های ریچ تلگرام، Canvas UI و بات‌های سرورلس (Bot API 10.1 به بعد). مرجع رسمی قالب‌بندی هم مستندات [Telegram Bot API](https://core.telegram.org/bots/api) است.

### امنیت

- Allowlist تنها کنترل دسترسی است؛ آن را فقط برای خودتان نگه دارید.
- هرگز رمز عبور، توکن یا کلید API را از طریق بات نفرستید.
- فایل‌های `config.json`، صف، state و تاریخچه gitignore شده‌اند؛ هرگز آن‌ها را کامیت نکنید.

---

## English

Connect a Telegram bot to a personal agent (such as Muse) with no AI API call: just a shared folder on disk. Idle costs zero agent tokens: the daemon only polls Telegram and queues requests as files, a hook checks the queue every 5 seconds, and an agent worker wakes only when a new message exists.

```
Telegram user -> bot daemon -> queue/requests/<id>.json
hook (every 5s) -> wakes one agent worker -> queue/replies/<id>.json
bot daemon -> delivers reply -> Telegram user
```

### Features

- File queue: `requests/ replies/ claims/ outbound/ failed/ media/`
- Up to 5 parallel workers (one atomic claim per request via flock + noclobber); a claim older than 180s means the worker died and the request is retried automatically
- `/cancel` hard stop: queued requests dropped, in-flight replies suppressed, workers stop when their request file disappears
- `thinking...` indicator, deleted after the reply is delivered
- Allowlist: only configured user ids (and optionally chat ids) are served
- Text, photos, video, voice, audio, documents and animations in and out (Bot API limits: 20 MB download, 50 MB upload, 10 MB photo)
- Rich messages (markdown tables, headings, code fences, details, footnotes) with automatic plain-text fallback
- Inline buttons and rich in-text buttons; a tap becomes a new request
- Instant daemon-side commands: `/start` `/help` `/status` `/cancel`
- Delivery dedupe, retry with backoff (429 aware), corrupt replies parked in `failed/` instead of looping, poison updates skipped after 3 tries
- Telegram offset acknowledged only after the request file is on disk, so a crash does not lose messages; heartbeat + hook restart a hung daemon
- Recent history (last 8 messages) passed to the worker

### Install

1. Create a bot with [@BotFather](https://t.me/BotFather) and get its token.
2. Copy this folder, then `cp config.example.json config.json` and set `allowed_user_ids` to your Telegram user id. Keep the token out of git: either put it in `config.json` (gitignored) or export `TELEGRAM_BOT_TOKEN`.
3. Run the daemon: `python3 daemon.py` (Python 3.10+, no dependencies).
4. Wire the wake hook into your agent scheduler: run `hooks/queue-wake.sh` every 5 seconds with `BRIDGE_DIR` pointing at this folder, and use `hooks/hook-definition.example.json` as the worker prompt template. Adapt `wake()`/`silent()` to your runtime.
5. Message your bot. The request appears in `queue/requests/`; write a reply JSON to `queue/replies/<id>.json` and watch it deliver.

Proactive messages (no request): drop a JSON file into `queue/outbound/` with `chat_id` and `text`.

### Reply format

```json
{"chat_id": 123456789, "reply_to_message_id": 42, "text": "hello",
 "rich": false,
 "buttons": [[{"text": "OK", "callback_data": "ok"}]],
 "attachments": [{"type": "photo", "path": "/abs/path/img.jpg"}]}
```

### Telegram rich formatting

This bridge sends rich messages through Telegram's Bot API `sendRichMessage` method. For richer formatting (ready templates, payload validation, and agent skills for rich messages) you can also use the [telegram-rich-messages](https://github.com/reza10men/telegram-rich-messages) project: a toolkit and skills for Telegram Rich Messages, Canvas UI, and serverless bots (Bot API 10.1+). The official formatting reference is the [Telegram Bot API](https://core.telegram.org/bots/api) documentation.

### Security

- The allowlist is the only access control: keep it to yourself.
- Never send passwords, tokens or API keys through the bot.
- `config.json`, queue, state and history are gitignored; never commit them.

## License

MIT
