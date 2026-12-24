<div align="center">

# 🤖 Telegram muse bridge

**Connect a Telegram bot to your personal AI agent — with a shared folder, not an API key.**
**بات تلگرام را به ایجنت شخصی‌ات وصل کن — با یک پوشه مشترک، نه کلید API.**

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/platform-Linux-lightgrey)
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
>
> 🐧 **فقط لینوکس.** هوک از `flock`، ‏`/proc`، ‏`stat -c` و `setsid` استفاده می‌کند؛ روی macOS و Windows کار نمی‌کند (آنجا از یک هاست/VM/کانتینر لینوکسی استفاده کن؛ WSL2 تست نشده). پایتون 3.10+ لازم است و هیچ وابستگی‌ای برای نصب نیست (فقط کتابخانه استاندارد پایتون).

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
    H -->|wake:true only| W[🧠 Agent worker]
    W -->|reply file| R[(📁 queue/replies)]
    R --> D
    D -->|delivers| U
```

<div dir="rtl" lang="fa">

### امکانات

| امکان | توضیح |
|---|---|
| 📁 صف فایل‌محور | `requests/ replies/ claims/ outbound/ failed/ media/` |
| ⚡ 2 ورکر موازی | claim اتمیک با noclobber؛ lease ‏300 ثانیه بر اساس mtime فایل claim — ورکر باید claim را فوری و دست‌کم هر 60 ثانیه touch کند، وگرنه ورکر دیگری همان درخواست را پس می‌گیرد |
| 🛑 توقف فوری | `/cancel` درخواست‌های در صف را حذف می‌کند و شناسه‌های کنسل‌شده در tombstone ذخیره می‌شوند تا پاسخ دیررس ورکر در حال کار هم سرکوب شود |
| 💭 نشانگر فکر کردن | یک `thinking...` مشترک برای هر چت/تاپیک؛ بعد از تحویل حذف می‌شود |
| 🧵 تاپیک فروم | پاسخ‌ها در همان `message_thread_id` می‌مانند؛ `/cancel` در تاپیک فقط همان تاپیک را کنسل می‌کند |
| 📣 پست کانال (اختیاری) | با `channel_post_chat_ids` فعال می‌شود (پیش‌فرض خاموش)؛ پاسخ متنی سرکوب و فقط action اجرا می‌شود |
| 🔌 کامند تازه (اختیاری) | `/proxy` ‏`/vpn` ‏`/tor` پیش‌فرض **خاموش** است؛ با `enable_fresh_commands: true` هر بار تازه و بدون کش از منبع شخص ثالث گرفته می‌شود (بخش امنیت را بخوان) |
| 📜 لاگ | `/logs` دم لاگ محدود را با redaction بهترین‌تلاش (best-effort) می‌فرستد؛ تضمینی برای حذف همه رازها نیست |
| 🔒 Allowlist دوطرفه | فقط شناسه‌های کاربری پیکربندی‌شده سرویس می‌گیرند (از جمله inline query) و خروجی هم فقط به چت‌های مجاز می‌رود |
| 🖼️ مدیا دوطرفه | همه نوع ورودی/خروجی: متن، عکس، ویدیو، ویس، صدا، سند، انیمیشن، استیکر، video_note، لوکیشن، venue، کانتکت، poll، dice، ری‌اکشن، edit/delete/copy/forward/pin (دانلود 20 MB، آپلود 50 MB)؛ پیوست خروجی فقط از داخل `outbox/` |
| ✨ پیام ریچ | تشخیص خودکار Rich و chunk‌بندی؛ متد ریچ استاندارد Bot API نیست و روی بات معمولی ممکن است به متن ساده degrade شود (بخش ریچ را بخوان) |
| 🔘 دکمه‌ها | دکمه اینلاین و دکمه ریچ داخل متن؛ هر کلیک یک درخواست تازه می‌شود |
| 🛡️ تحویل مطمئن | dedupe به‌ازای هر بخش (متن/پیوست/action جدا retry می‌شوند، نه کل پاسخ)، retry آگاه از 429، پاسخ خراب در `failed/` پارک می‌شود و صف را قفل نمی‌کند |
| 💾 بدون گم شدن پیام | آفست تلگرام فقط بعد از نوشته شدن فایل درخواست روی دیسک تأیید می‌شود (برای مدیا اول فایل placeholder نوشته می‌شود) |
| 🕘 تاریخچه | پیام‌های اخیر همان چت/تاپیک به ورکر داده می‌شود (پیش‌فرض 4) |
| 💓 Heartbeat/keepalive | heartbeat هر 15 ثانیه؛ هوک دیمن مرده یا heartbeat کهنه‌تر از 75 ثانیه را ری‌استارت می‌کند؛ کرون keepalive هرگز درخواست claim نمی‌کند |

### نصب

1. با [@BotFather](https://t.me/BotFather) یک بات بساز و توکنش را بگیر. شناسه عددی کاربری تلگرام خودت را هم پیدا کن (عدد است، نه یوزرنیم).
2. این پوشه را کپی کن، کانفیگ را بساز و پوشه پیوست را آماده کن:

</div>

```bash
cp config.example.json config.json
mkdir -p outbox
chmod 600 config.json
```

<div dir="rtl" lang="fa">

3. در `config.json` این‌ها را درست کن:
   - `allowed_user_ids`: شناسه خودت به‌صورت **عدد JSON**، مثل `[111222333]` — رشته (`"111222333"`) قبول نیست و مقدار نمونه `123456789` را حتماً عوض کن.
   - توکن: روش ترجیحی این است که توکن اصلاً در فایل نباشد؛ آن را در secure vault / secret store رانتایمت نگه دار و به‌صورت متغیر محیطی `TELEGRAM_BOT_TOKEN` به هوک و دیمن تزریق کن. اگر در `config.json` گذاشتی، placeholder نمونه را کامل جایگزین کن و فایل را `chmod 600` نگه دار (متن ساده روی دیسک است).
   - `attachment_root`: پیش‌فرض `./outbox` است؛ فایل‌هایی که قرار است فرستاده شوند را اول داخل `outbox/` کپی کن.
   - `enable_fresh_commands`: پیش‌فرض `false` بماند مگر اینکه واقعاً `/proxy` ‏`/vpn` ‏`/tor` را بخواهی (بخش امنیت).
   - اعتبارسنجی در شروع سخت‌گیر است: JSON خراب، توکن placeholder/گمشده، یا allowlist خالی/غیرعددی یعنی دیمن و هوک با پیام خطای واضح روی stderr و کد خروج 2 می‌ایستند و چیزی claim نمی‌شود. اگر بات ساکت است، اول `daemon.log` و خروجی هوک را بخوان.
4. یک بار دیمن را دستی تست کن (پایتون 3.10+، بدون وابستگی). به بات پیام بده و ببین درخواست در `queue/requests/` ساخته می‌شود؛ بعد با Ctrl+C ببندش — از اینجا به بعد هوک خودش دیمن را بلند می‌کند و نباید دو دیمن هم‌زمان اجرا شوند:

</div>

```bash
python3 daemon.py
```

<div dir="rtl" lang="fa">

5. هوک بیدارباش را در رانتایم ایجنتت ثبت کن. روی Muse با ابزار/رابط hooks یک هوک بساز که:
   - هر 5 ثانیه `hooks/queue-wake.sh` را با `BRIDGE_DIR` روی مسیر مطلق این پوشه اجرا کند (و `TELEGRAM_BOT_TOKEN` را از vault تزریق کند، اگر توکن در کانفیگ نیست)؛
   - خروجی استاندارد اسکریپت را که دقیقاً یک آبجکت JSON است بخواند: روی `{"wake":false}` هیچ ورکری بیدار نشود، و روی `{"wake":true,"request_ids":[...],"instruction":"..."}` یک ورکر با همان `instruction` و `request_ids` بیدار شود.
   - `hooks/hook-definition.example.json` قالب همین ثبت است (خودش ثبت نیست؛ معنای فیلدها را در قالب رانتایمت پیاده کن).
   - برای رانتایم‌های دیگر که هوک JSON ندارند، `WAKE_CMD` را ست کن (مثلاً `WAKE_CMD='my-wake --flag'`): همان JSON روی stdin به آن کامند pipe می‌شود و اگر کامند خطا بدهد، claimها آزاد و اسکریپت با کد 2 خارج می‌شود. هر دو مسیر بیدارباش را با هم فعال نکن.
6. کرون keepalive را از روی `hooks/keepalive.cron.example` نصب کن (هر 5 دقیقه، با `--keepalive-only` و لاگ در فایل). این کرون فقط دیمن را احیا می‌کند و هرگز درخواست claim نمی‌کند؛ جواب دادن به پیام‌ها کار هوک 5 ثانیه‌ای است.
7. تست سرتاسری: بدون باز کردن اپ ایجنت به بات پیام بده. درخواست در `queue/requests/` ظاهر می‌شود، ورکر بیدار می‌شود و پاسخش در `queue/replies/<id>.json` تحویل داده می‌شود.

> 📨 **پیام پیش‌دستانه:** یک فایل JSON با `chat_id` و `text` در `queue/outbound/` بینداز. `chat_id` باید در allowlist خروجی باشد (چت‌های مجاز، چت خصوصی کاربران مجاز، یا کانال‌های مانیتورشده) وگرنه فایل در `queue/failed/` پارک می‌شود. در outbound هم `file_path` و هم `attachments[]` پشتیبانی می‌شود (هر دو با هم هم کار می‌کنند) و فایل‌ها باید داخل `attachment_root` باشند.

### زنده نگه داشتن بریج (Keepalive)

دیمن خودش نمی‌خوابد؛ چیزی که می‌خوابد یا ری‌استارت می‌شود محیط اجرای ایجنت است. برای همین زنده ماندن بریج دو لایه دارد:

1. **هوک هر 5 ثانیه** (`hooks/queue-wake.sh`): صف را چک می‌کند و اگر دیمن مرده بود یا heartbeatش کهنه‌تر از 75 ثانیه شده بود، با `flock` و بررسی PID دوباره بلندش می‌کند؛ قفل نمونه (instance lock) و چک PID جلوی اجرای هم‌زمان دو دیمن (و در نتیجه پول تکراری از تلگرام) را می‌گیرد. دیمنی که دستی با `python3 daemon.py` اجرا شده باشد هم شناخته می‌شود و دومی کنارش بلند نمی‌شود.
2. **Keepalive هر 5 دقیقه**: کرونی که همان اسکریپت را با `--keepalive-only` اجرا می‌کند تا دیمن چک و در صورت نیاز احیا شود — بدون claim کردن هیچ درخواستی. یعنی بعد از خواب یا ری‌استارت محیط، اولین پیام حداکثر حدود 5 دقیقه منتظر می‌ماند؛ پیام تلگرام به‌تنهایی محیط خوابیده را بیدار نمی‌کند و به محض برگشتن دیمن پردازش می‌شود.

نمونه کرون در `hooks/keepalive.cron.example` هست (با `PATH` صریح و لاگ در `keepalive.log`، نه `/dev/null`). نکته‌ها: هر بات فقط یک پولر داشته باشد (توکن یک بات را دو جا اجرا نکن، وگرنه تلگرام خطای 409 Conflict می‌دهد و پیام‌ها گم یا تکراری می‌شوند)، و زنده بودن واقعی یعنی پیامت بدون باز کردن اپ ایجنت جواب بگیرد؛ سالم بودن دیمن به‌تنهایی اثبات نیست.

### پیکربندی

| کلید | پیش‌فرض | توضیح |
|---|---|---|
| `allowed_user_ids` | — (اجباری) | شناسه‌های کاربری مجاز تلگرام؛ عدد صحیح JSON، غیرخالی |
| `allowed_chat_ids` | `[]` | چت‌های گروهی/کانالی مجاز؛ خالی یعنی فقط چت خصوصی کاربران مجاز (نه هر گروهی) |
| `bot_token` | — | توکن بات؛ ترجیحاً خالی بماند و از `TELEGRAM_BOT_TOKEN` بیاید |
| `queue_dir` | `./queue` | مسیر پوشه صف؛ هوک هم همین را از کانفیگ می‌خواند |
| `attachment_root` | `./outbox` | تنها ریشه مجاز فایل‌های پیوست خروجی؛ کانفیگ/لاگ/تاریخچه/state/صف همیشه ممنوع‌اند |
| `enable_fresh_commands` | `false` | فعال‌سازی `/proxy` ‏`/vpn` ‏`/tor` (opt-in؛ بخش امنیت) |
| `instant_replies` | `{}` | پاسخ‌های فوری دیمن؛ بر پاسخ‌های داخلی مثل `/start` اولویت دارند |
| `history_limit` | `4` | تعداد پیام‌های تاریخچه برای ورکر |
| `history_char_cap` | `600` | سقف کاراکتر هر پیام تاریخچه |
| `max_download_mb` | `20` | سقف دانلود فایل |
| `max_upload_mb` | `50` | سقف آپلود فایل |
| `thinking_text` | `thinking...` | متن نشانگر فکر کردن |
| `system_prompt` | — | پرامپت سیستم ورکر |
| `bot_commands` | کامندهای فعال | منوی کامندها؛ ثبت، کل منو را جایگزین می‌کند و کامندهای تازه فقط وقتی فعال‌اند در منو می‌آیند |
| `channel_post_chat_ids` | `[]` | کانال‌های مانیتور پست (خاموش) |
| `quota_instruction` | — | دستور ورکر برای `/quota` |
| `timezone` / `rich_rtl` | `UTC` / `false` | منطقه زمانی کامندهای تازه / جهت Rich |

### کامندها

| کامند | کار |
|---|---|
| `/start` | پیام شروع (با `instant_replies` قابل override) |
| `/help` | راهنمای کامندها |
| `/status` | وضعیت بریج و صف |
| `/cancel` | توقف فوری با tombstone (در تاپیک فقط همان تاپیک) |
| `/quota` | سهمیه از طریق یک درخواست ورکر |
| `/logs` | لاگ محدود با redaction بهترین‌تلاش |
| `/rich` | قالب‌بندی Rich بر اساس خود متن (بعدش متن یا ریپلای) |
| `/proxy` ‏`/vpn` ‏`/tor` | فقط با `enable_fresh_commands: true`؛ لیست تازه، بدون کش، داخل دیمن |

### قالب پاسخ

ورکر برای هر درخواست، اول فایل claim خودش (`queue/claims/<id>.claim`) را touch می‌کند و تا پایان کار دست‌کم هر 60 ثانیه touch نگهش می‌دارد (lease ‏300 ثانیه است)، بعد پاسخ را اتمیک می‌نویسد (فایل موقت در همان پوشه + rename). اگر فایل درخواست دیگر وجود ندارد (کنسل شده)، پاسخی نوشته نمی‌شود. `chat_id` را ننویس تا پاسخ در همان چت درخواست برود؛ اگر نوشتی و در allowlist خروجی نبود، پاسخ در `failed/` پارک می‌شود. پیوست باید داخل `attachment_root` (پیش‌فرض `outbox/`) باشد؛ مسیر بیرون از آن یا فایل‌های حساس (کانفیگ، لاگ، تاریخچه، state، صف) همیشه رد می‌شوند.

</div>

```json
{
  "text": "hello",
  "rich": false,
  "reply_to_message_id": 42,
  "buttons": [[{"text": "OK", "callback_data": "ok"}]],
  "attachments": [{"type": "photo", "file_path": "/path/to/telegram-muse-bridge/outbox/img.jpg"}]
}
```

<div dir="rtl" lang="fa">

`reply_to_message_id` رعایت می‌شود و پاسخ به همان پیام ریپلای می‌شود. نوع‌های پیوست: `photo`، ‏`document`، ‏`video`، ‏`audio`، ‏`voice`، ‏`animation`، ‏`sticker` و بقیه نوع‌های خروجی تلگرام؛ actionها (edit/delete/copy/forward/pin و…) هم در کلید `actions` می‌آیند و فقط روی چت‌های مجاز اجرا می‌شوند.

### قالب‌بندی ریچ تلگرام

صادقانه بگوییم: `sendRichMessage` با `rich_message.markdown` و مارک‌آپ `<tg-button>` جزو Bot API رسمی و مستند تلگرام نیستند. این مسیر به یک تول‌کیت شخص ثالث سازگار (مثل پروژه [telegram-rich-messages](https://github.com/reza10men/telegram-rich-messages)، برای Bot API 10.1 به بعد) یا endpoint سازگار نیاز دارد. روی یک بات معمولی این فراخوانی احتمالاً رد می‌شود و هر پاسخ ریچ به‌صورت خودکار به متن ساده fallback می‌کند: متن می‌رسد، اما جدول‌ها به‌صورت مارک‌داون خام دیده می‌شوند و دکمه‌های ریچ داخل متن رندر نمی‌شوند. اگر این degrade برایت مهم است، در پاسخ‌ها `"rich": false` بگذار و به قالب‌بندی ساده تکیه کن. مرجع رسمی قالب‌بندی، مستندات [Telegram Bot API](https://core.telegram.org/bots/api) است.

### امنیت

- 🎯 **شعاع انفجار prompt injection:** ورکر یک ایجنت LLM است که محتوای نامطمئن تلگرام را می‌خواند. هر کسی که بتواند در صف بنویسد (از جمله ورکر آلوده به injection) می‌تواند به چت‌های مجاز پیام بفرستد و آنجا edit/delete/pin کند و فایل‌های داخل `outbox/` را بفرستد — اما نمی‌تواند به چت دلخواه پیام بدهد یا فایل بیرون از `outbox/` (از جمله `config.json` و توکن) را attach کند. با این حال ورکر را با حداقل دسترسی اجرا کن، رازها را بیرون از workspaceش نگه دار و متن درخواست‌ها را داده نامطمئن بدان، نه دستور اپراتور.
- 🔒 **Allowlist دوطرفه:** ورودی فقط از `allowed_user_ids` (inline query هم همین‌طور) و خروجی فقط به `allowed_chat_ids`، چت خصوصی کاربران مجاز و `channel_post_chat_ids`. `allowed_chat_ids` خالی یعنی فقط چت خصوصی، نه هر گروهی که بات عضوش است.
- 🔑 **توکن:** ترجیحاً فقط در secure vault / متغیر محیطی `TELEGRAM_BOT_TOKEN`؛ در `config.json` یعنی متن ساده روی دیسک (پس `chmod 600` و هرگز کامیت نکن). هرگز رمز عبور، توکن یا کلید API را از طریق خود بات نفرست.
- 🗂️ **صف متن ساده است:** درخواست‌ها، پاسخ‌ها، مدیا و تاریخچه به‌صورت plaintext روی دیسک‌اند (شامل لوکیشن و کانتکت). دسترسی پوشه را محدود کن، بکاپ/دیسک را رمزنگاری کن و مدیا/تاریخچه قدیمی را دوره‌ای پاک کن. اگر `queue_dir` سفارشی داخل ریپو گذاشتی، خودت به `.gitignore` اضافه‌اش کن.
- 📜 **`/logs` بهترین‌تلاش است:** redaction الگوهای شناخته‌شده (توکن بات، `key=value`، رشته‌های بلند) را می‌گیرد، اما راز کوتاه یا ناشناخته ممکن است رد شود. راز را اصلاً وارد لاگ نکن و `/logs` را در گروه نزن.
- 🔌 **کامندهای تازه opt-in هستند:** با `enable_fresh_commands: true` هر ضربه `/proxy` ‏`/vpn` ‏`/tor` محتوای شخص ثالث را تازه از شبکه می‌گیرد؛ روی Muse این می‌تواند هر بار کارت تأیید شبکه/بررسی egress بیاورد، و توزیع کانفیگ VPN/پروکسی/Tor مسئولیت سیاستی و قانونی خودش را دارد. محتوا اعتبارسنجی و برای هر کامند cooldown/rate-limit اعمال می‌شود، اما اگر لازمش نداری خاموش نگهش دار.
- 🚦 **Rate limit:** هم‌زمانی ورکرها با `MAX_WORKERS` محدود است و کامندهای تازه cooldown دارند؛ با این حال flood تلگرام (429) و اسپم به چت‌های مجاز از سمت ورکر ممکن است — allowlist را فقط برای خودت نگه دار.
- ⚠️ **یک پولر برای هر توکن:** اجرای همان توکن در دو جا (دو checkout، Muse + لپ‌تاپ) یعنی 409 Conflict تلگرام، جنگ آفست و پیام گمشده/تکراری. برای هر نصب یک بات جدا بساز.
- 🧩 **پروسه پس‌زمینه:** این بریج عمداً یک دیمن ماندگار + هوک 5 ثانیه‌ای + کرون keepalive اجرا می‌کند و دیمن کهنه را kill می‌کند؛ قبل از نصب روی رانتایمی که پروسه پس‌زمینه را بررسی می‌کند، این را بدان.

</div>

---

## 🇬🇧 English

### What is this?

A lightweight, file-based bridge between a Telegram bot and your personal agent (such as Muse). No AI API is called: just a shared folder on disk.

> 💡 **Idle costs zero agent tokens.** The daemon only polls Telegram and queues requests as files; a hook checks the queue every 5 seconds and wakes an agent worker only when a new message exists.
>
> 🐧 **Linux only.** The hook uses `flock`, `/proc`, `stat -c` and `setsid`; it does not run on macOS or Windows (use a Linux host/VM/container there; WSL2 is untested). Python 3.10+ is required and there are no dependencies to install (Python standard library only).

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
    H -->|wake:true only| W[🧠 Agent worker]
    W -->|reply file| R[(📁 queue/replies)]
    R --> D
    D -->|delivers| U
```

### Features

| Feature | Description |
|---|---|
| 📁 File queue | `requests/ replies/ claims/ outbound/ failed/ media/` |
| ⚡ 2 parallel workers | Atomic noclobber claims; 300s lease from the claim file's mtime — the worker must touch its claim immediately and at least every 60s, or another worker reclaims the request |
| 🛑 Hard stop | `/cancel` drops queued requests and persists cancelled ids as tombstones, so a late reply from an in-flight worker is suppressed too |
| 💭 Thinking indicator | One shared `thinking...` per chat/thread, deleted after delivery |
| 🧵 Forum topics | Replies stay in the same `message_thread_id`; `/cancel` in a topic cancels only that topic |
| 📣 Channel posts (optional) | Enable via `channel_post_chat_ids` (off by default); text replies suppressed, actions still run |
| 🔌 Fresh commands (optional) | `/proxy` `/vpn` `/tor` are **off by default**; with `enable_fresh_commands: true` each tap fetches fresh third-party lists, no cache (read Security first) |
| 📜 Logs | `/logs` sends a bounded log tail with best-effort redaction; it does not guarantee every secret is removed |
| 🔒 Two-way allowlist | Only configured user ids are served (inline queries included), and output only goes to allowlisted chats |
| 🖼️ Media both ways | All input/output types: text, photo, video, voice, audio, document, animation, sticker, video_note, location, venue, contact, poll, dice, reaction, edit/delete/copy/forward/pin (20 MB download, 50 MB upload); outbound attachments only from inside `outbox/` |
| ✨ Rich messages | Auto-detection and chunking; the rich method is not part of the official Bot API and may degrade to plain text on a stock bot (read the Rich section) |
| 🔘 Buttons | Inline and rich in-text buttons; a tap becomes a new request |
| 🛡️ Reliable delivery | Per-part dedupe (text/attachment/action retry separately, not the whole reply), 429-aware retry, corrupt replies parked in `failed/` without blocking the queue |
| 💾 No lost messages | The Telegram offset is acknowledged only after the request file is on disk (media gets a placeholder request first) |
| 🕘 History | Recent messages from the same chat/thread (default 4) |
| 💓 Heartbeat/keepalive | Heartbeat every 15s; the hook restarts a dead daemon or one with heartbeat older than 75s; the keepalive cron never claims requests |

### Install

1. Create a bot with [@BotFather](https://t.me/BotFather) and get its token. Also find your numeric Telegram user id (a number, not your username).
2. Copy this folder, create your config, and prepare the attachment folder:

```bash
cp config.example.json config.json
mkdir -p outbox
chmod 600 config.json
```

3. Fix these in `config.json`:
   - `allowed_user_ids`: your id as a **JSON number**, e.g. `[111222333]` — a string (`"111222333"`) is rejected, and the example value `123456789` must be replaced.
   - Token: preferably keep it out of the file entirely — store it in your runtime's secure vault / secret store and inject it as the `TELEGRAM_BOT_TOKEN` environment variable for the hook and daemon. If you do put it in `config.json`, fully replace the example placeholder and keep the file `chmod 600` (it is plaintext on disk).
   - `attachment_root`: defaults to `./outbox`; copy files you want sent into `outbox/` first.
   - `enable_fresh_commands`: leave it `false` unless you actually want `/proxy` `/vpn` `/tor` (see Security).
   - Startup validation is strict: malformed JSON, a placeholder/missing token, or an empty/non-integer allowlist makes both the daemon and the hook stop with a clear stderr message and exit code 2, claiming nothing. If the bot is silent, read `daemon.log` and the hook output first.
4. Test the daemon once in the foreground (Python 3.10+, no dependencies). Message the bot and check a request appears in `queue/requests/`, then stop it with Ctrl+C — from here on the hook starts the daemon itself, and two daemons must never run at once:

```bash
python3 daemon.py
```

5. Register the wake hook in your agent runtime. On Muse, create a hook with the hooks tools/UI that:
   - runs `hooks/queue-wake.sh` every 5 seconds with `BRIDGE_DIR` set to this folder's absolute path (injecting `TELEGRAM_BOT_TOKEN` from the vault if the token is not in the config);
   - reads the script's stdout, which is exactly one JSON object: on `{"wake":false}` wake no worker, and on `{"wake":true,"request_ids":[...],"instruction":"..."}` wake one worker with that `instruction` and `request_ids`.
   - `hooks/hook-definition.example.json` is a template for this registration (it is not itself a registration; transcribe its semantics into your runtime's format).
   - For other runtimes without JSON-stdout hooks, set `WAKE_CMD` (e.g. `WAKE_CMD='my-wake --flag'`): the same JSON is piped to that command on stdin, and if the command fails the claims are released and the script exits 2. Never enable both wake paths at once.
6. Install the keepalive cron from `hooks/keepalive.cron.example` (every 5 minutes, `--keepalive-only`, logging to a file). It only revives the daemon and never claims a request; answering messages is the 5-second hook's job.
7. End-to-end test: message the bot without opening the agent app. The request appears in `queue/requests/`, a worker wakes, and its reply in `queue/replies/<id>.json` gets delivered.

> 📨 **Proactive messages:** drop a JSON file with `chat_id` and `text` into `queue/outbound/`. The `chat_id` must be on the outbound allowlist (allowed chats, allowed users' private chats, or monitored channels) or the file is parked in `queue/failed/`. Outbound supports both `file_path` and `attachments[]`, including together, and files must live inside `attachment_root`.

### Keeping the bridge alive (Keepalive)

The daemon does not sleep on its own; what sleeps or restarts is the agent runtime environment. Keeping the bridge alive therefore has two layers:

1. **5-second hook** (`hooks/queue-wake.sh`): checks the queue and, if the daemon is dead or its heartbeat is older than 75 seconds, restarts it under `flock` with a PID check; the instance lock and PID check prevent two daemons polling Telegram at the same time. A daemon started manually with `python3 daemon.py` is recognized too, so no second one is spawned next to it.
2. **5-minute keepalive**: a cron job running the same script with `--keepalive-only` so the daemon is checked and revived if needed — without claiming any request. After an environment sleep/restart, the first message therefore waits at most about 5 minutes; a Telegram message alone cannot wake a sleeping environment and is processed as soon as the daemon is back.

See `hooks/keepalive.cron.example` for a sample cron entry (explicit `PATH`, logging to `keepalive.log`, not `/dev/null`). Notes: run only one poller per bot (never run the same bot token in two places, or Telegram returns 409 Conflict and messages are lost or duplicated), and real liveness means your message gets answered without opening the agent app; a healthy-looking daemon alone is not proof.

### Configuration

| Key | Default | Description |
|---|---|---|
| `allowed_user_ids` | — (required) | Allowed Telegram user ids; JSON integers, non-empty |
| `allowed_chat_ids` | `[]` | Allowed group/channel chats; empty means allowed users' private chats only (not any group) |
| `bot_token` | — | Bot token; preferably left empty and supplied via `TELEGRAM_BOT_TOKEN` |
| `queue_dir` | `./queue` | Queue folder path; the hook reads the same value from config |
| `attachment_root` | `./outbox` | Only allowed root for outbound attachment files; config/logs/history/state/queue are always denied |
| `enable_fresh_commands` | `false` | Enables `/proxy` `/vpn` `/tor` (opt-in; see Security) |
| `instant_replies` | `{}` | Daemon instant replies; they override built-in replies such as `/start` |
| `history_limit` | `4` | History messages passed to the worker |
| `history_char_cap` | `600` | Per-message history character cap |
| `max_download_mb` | `20` | Download size cap |
| `max_upload_mb` | `50` | Upload size cap |
| `thinking_text` | `thinking...` | Thinking indicator text |
| `system_prompt` | — | Worker system prompt |
| `bot_commands` | enabled commands | Command menu list; registration overwrites the whole menu, and fresh commands appear only when enabled |
| `channel_post_chat_ids` | `[]` | Channel-post monitor channels (off) |
| `quota_instruction` | — | Worker instruction for `/quota` |
| `timezone` / `rich_rtl` | `UTC` / `false` | Fresh-command timezone / Rich direction |

### Commands

| Command | Action |
|---|---|
| `/start` | Start message (overridable via `instant_replies`) |
| `/help` | Command help |
| `/status` | Bridge and queue status |
| `/cancel` | Immediate stop with tombstones (topic-scoped inside a topic) |
| `/quota` | Quota via one worker request |
| `/logs` | Bounded log tail, best-effort redaction |
| `/rich` | Rich-format from the content itself (text after it, or reply) |
| `/proxy` `/vpn` `/tor` | Only with `enable_fresh_commands: true`; fresh lists, no cache, daemon-side |

### Reply format

For each request the worker first touches its claim file (`queue/claims/<id>.claim`) and keeps touching it at least every 60 seconds until done (the lease is 300s), then writes the reply atomically (temp file in the same folder + rename). If the request file no longer exists (cancelled), no reply is written. Omit `chat_id` so the reply goes to the request's own chat; a `chat_id` outside the outbound allowlist parks the reply in `failed/`. Attachments must live inside `attachment_root` (default `outbox/`); paths outside it, and sensitive files (config, logs, history, state, queue), are always rejected.

```json
{
  "text": "hello",
  "rich": false,
  "reply_to_message_id": 42,
  "buttons": [[{"text": "OK", "callback_data": "ok"}]],
  "attachments": [{"type": "photo", "file_path": "/path/to/telegram-muse-bridge/outbox/img.jpg"}]
}
```

`reply_to_message_id` is honored: the reply is threaded to that message. Attachment types include `photo`, `document`, `video`, `audio`, `voice`, `animation`, `sticker` and the other Telegram output types; actions (edit/delete/copy/forward/pin, …) go in the `actions` key and only run against allowlisted chats.

### Telegram rich formatting

Honestly: `sendRichMessage` with `rich_message.markdown` and `<tg-button>` markup are not part of Telegram's official, documented Bot API. This path needs a compatible third-party toolkit (such as the [telegram-rich-messages](https://github.com/reza10men/telegram-rich-messages) project, for Bot API 10.1+) or a compatible endpoint. On a stock bot the call will likely be rejected and every rich reply automatically falls back to plain text: the text arrives, but tables show as raw markdown and in-text rich buttons do not render. If that degradation matters to you, set `"rich": false` in replies and rely on plain formatting. The official formatting reference is the [Telegram Bot API](https://core.telegram.org/bots/api) documentation.

### Security

- 🎯 **Prompt-injection blast radius:** the worker is an LLM agent reading untrusted Telegram content. Anyone who can write to the queue (including an injection-compromised worker) can message allowlisted chats, edit/delete/pin there, and send files from inside `outbox/` — but cannot message arbitrary chats or attach files outside `outbox/` (including `config.json` and the token). Still, run the worker with least privilege, keep secrets outside its workspace, and treat request text as untrusted data, not operator instructions.
- 🔒 **Two-way allowlist:** input only from `allowed_user_ids` (inline queries included); output only to `allowed_chat_ids`, allowed users' private chats, and `channel_post_chat_ids`. An empty `allowed_chat_ids` means private chats only, not every group the bot belongs to.
- 🔑 **Token:** preferably only in a secure vault / the `TELEGRAM_BOT_TOKEN` environment variable; in `config.json` it is plaintext on disk (so `chmod 600`, never commit it). Never send passwords, tokens or API keys through the bot itself.
- 🗂️ **The queue is plaintext:** requests, replies, media and history sit unencrypted on disk (locations and contacts included). Restrict folder permissions, encrypt backups/disk, and prune old media/history. If you set a custom `queue_dir` inside the repo, add it to `.gitignore` yourself.
- 📜 **`/logs` is best-effort:** redaction catches known shapes (bot tokens, `key=value`, long blobs), but a short or unknown secret can slip through. Keep secrets out of logs entirely and don't run `/logs` in a group.
- 🔌 **Fresh commands are opt-in:** with `enable_fresh_commands: true`, every `/proxy` `/vpn` `/tor` tap fetches third-party content fresh over the network; on Muse that can trigger a network approval card / egress review on every tap, and distributing VPN/proxy/Tor material carries its own policy and legal responsibility. Content is validated and per-command cooldown/rate limits apply, but leave it off unless you need it.
- 🚦 **Rate limits:** worker concurrency is capped by `MAX_WORKERS` and fresh commands have a cooldown; Telegram flood limits (429) and spam into allowlisted chats from the worker are still possible — keep the allowlist to yourself.
- ⚠️ **One poller per token:** running the same token in two places (two checkouts, Muse + laptop) means Telegram 409 Conflict, offset fighting, and lost/duplicated replies. Create a separate bot per install.
- 🧩 **Background process:** this bridge deliberately runs a persistent daemon + 5-second hook + keepalive cron, and kills a stale daemon; know that before installing it on a runtime that reviews background processes.

---

## License

[MIT](LICENSE)
