---
title: Elhoss Downloader
emoji: ⬇️
colorFrom: indigo
colorTo: purple
sdk: docker
app_port: 7860
pinned: false
---

# Elhoss Downloader — نسخة مجانية من غير بطاقة

محمّل وسائط عربي (RTL) بعامل yt-dlp + ffmpeg، في خدمة واحدة تعمل على
الاستضافة المجانية (Railway حالياً). للمحتوى الذي تملكه أو لديك
ترخيص بتحميله فقط؛ المحتوى الخاص أو المحمي بـDRM مرفوض.

## المميزات

- **فيديو متوافق دائماً:** تفضيل H.264 + AAC داخل MP4، وإعادة ترميز
  بـffmpeg عند غياب مصدر متوافق (ضمن ميزانية الاستضافة المجانية).
- **صوت بثلاث صيغ:** MP3 (128/192/320 kbps) أو M4A أو WAV.
- **قص قبل التحميل:** حدّد بداية ونهاية بالثواني للفيديو أو الصوت،
  ويُقصّ المقطع بـffmpeg مع إعادة ترميز H.264/AAC للفيديو.
- **ترجمات:** قائمة لغات الترجمة (اليدوية والتلقائية) وتحميل أي لغة
  بصيغة SRT أو VTT.
- **الصورة المصغرة:** تحميل أعلى صورة مصغرة جودة كملف صورة.
- **معلومات غنية:** المشاهدات والإعجاب وتاريخ النشر والوصف ورابط
  الصفحة الأصلي مع كل رابط. (داخل كل مجموعة ترجمات تُقدَّم العربية
  والإنجليزية حتى لا يقصّ حدّ الـ60 لغةً شائعة.)
- **قالب اسم ملف:** `{title}` و`{quality}` و`{platform}` و`{date}`
  مع تعقيم كامل وحدّ لطول الاسم.
- **عملاء مشغّل بديلون ليوتيوب** عند حجب الفيديو أو صيغه، وتصنيف
  محافظ للمحتوى المحمي بـDRM (لا يُرفض فيديو عام بسبب تجربة DRM على
  عميل واحد)، ورسائل خطأ عربية واضحة، وحماية من روابط الشبكات
  الداخلية (SSRF).

## النشر

الخدمة تعمل حالياً على **Railway** من هذا المستودع (Docker). البدائل
المجرّبة أدناه تعمل من المجلد نفسه من دون تغيير الكود.

### بديل: Hugging Face Spaces (من غير بطاقة)

1. في [huggingface.co](https://huggingface.co) اعمل حساباً مجانياً، ثم
   **New Space** واختر اسماً مثل `elhoss-downloader` وSDK = **Docker**
   والخطة المجانية (CPU basic).
2. ارفع ملفات هذا المجلد إلى مستودع الـSpace (من واجهة الويب:
   **Files → Add file → Upload files**، أو بـgit). ترويسة YAML في أول
   هذا الملف تضبط الـSpace على Docker والمنفذ 7860 تلقائياً.
3. انتظر أول بناء (عدة دقائق)، ثم افتح رابط
   `https://<username>-elhoss-downloader.hf.space`.

كل دفع جديد يعيد البناء تلقائياً، فيتحدّث yt-dlp مع كل نشر.

## حظر YouTube الآلي وPO Token

YouTube يحظر عناوين خوادم مراكز البيانات أحياناً برسالة «Sign in to
confirm you're not a bot». لذلك تعمل داخل نفس الحاوية خدمة
[bgutil-ytdlp-pot-provider](https://github.com/Brainicism/bgutil-ytdlp-pot-provider)
(خادم Deno على `127.0.0.1:4416` لا يُعرَض خارجياً + إضافة yt-dlp) لتوليد
Proof-of-Origin tokens تجعل الطلبات تبدو شرعية، من غير كوكيز حساب.
يبدأ تلقائياً عبر `start.sh`، وحالته تظهر في `/health` بحقل
`pot_provider`، وسجلات الخادم تُظهر سطر «Generating a ... PO Token»
عند توليد توكن فعلياً. التوكن لا يضمن تجاوز كل حظر IP، لكنه الحل
الموثق الأول لهذه الرسالة.

## بديل: النشر على Render

المجلد نفسه يعمل على Render عبر `render.yaml` (**New → Blueprint** من
مستودع GitHub)، لكن لاحظ أن Render قد يطلب بطاقة تحقق حتى على الخطة
المجانية لبعض الحسابات الجديدة.

## التشغيل محلياً

```bash
pip install -r requirements.txt   # يحتاج ffmpeg على الجهاز
uvicorn app.main:app --port 7860
# أو: docker build -t elhoss-downloader . && docker run -p 7860:7860 elhoss-downloader
```

## المتغيرات (اختيارية)

| المتغير | الافتراضي | المعنى |
|---|---|---|
| `PORT` | `7860` | منفذ الخدمة (Spaces يستخدم 7860؛ Render يضبطه تلقائياً) |
| `MAX_DURATION_SEC` | `3600` | أقصى مدة فيديو بالثواني |
| `MAX_FILESIZE_MB` | `400` | أقصى حجم ملف بالميجا |
| `SOCKET_TIMEOUT` | `30` | مهلة الاتصال بالمنصة |
| `TRANSCODE_MAX_PIXEL_SECONDS` | `552960000` | ميزانية إعادة الترميز للتوافق (نحو ١٠ دقائق 720p) |
| `TRANSCODE_TIMEOUT_SEC` | `600` | مهلة إعادة الترميز للتوافق |

**توافق التشغيل:** التحميل يفضّل دائماً H.264 + AAC داخل MP4 (حتى لو
وجدت جودة أعلى بـAV1/VP9 لا تشغّلها مشغلات كثيرة). إن لم يوجد مصدر
H.264 أصلاً، يُعاد ترميز الملف بـffmpeg إلى H.264/AAC ضمن ميزانية
الاستضافة المجانية أعلاه؛ وما تجاوزها يُسلَّم كما هو كملاذ أخير.

## حدود الخطة المجانية — بصراحة

- **النوم/حدود الخطة المجانية:** حسب المضيف، قد تنام الخدمة بعد فترة
  بلا زيارات أو ينتهي رصيد التجربة، وأول طلب بعدها قد يستغرق وقتاً.
- **موارد محدودة:** لذلك الحد ٦٠ دقيقة / ٤٠٠ ميجا، وعامل واحد فقط.
  الفيديوهات الطويلة بجودة عالية قد تفشل؛ اختر جودة أقل.
- **حظر المنصات لعناوين مراكز البيانات:** YouTube خصوصاً قد يطلب «إثبات أنك
  لست روبوتاً» من عنوان الخادم أحياناً، فيفشل بعض الروابط رغم سلامة
  الكود. لا حل مجانياً مضموناً لذلك؛ التطبيق يوضح السبب برسالة عربية.
- **لا تخزين دائم:** الملف يُبثّ إليك مباشرة ثم يُحذف من الخادم. لا حسابات
  ولا مكتبة في هذه النسخة — بساطة مقصودة لتبقى مجانية بالكامل.

## API

كل أخطاء الـAPI ترجع `{ "error": "رسالة عربية" }` مع كود HTTP مناسب.
نقاط التحميل كلها تتطلب `"rights_accepted": true` (تأكيد حق التحميل)،
وترفض المحتوى الخاص أو المحمي بـDRM وروابط الشبكات الداخلية.

- `GET /health` — `{ "ok": true, "service": "Elhoss Downloader", "yt_dlp": "..." }`.
- `POST /api/resolve` `{ "url": "..." }` — معلومات الفيديو:
  `title, duration, thumbnail, uploader, platform,
  qualities[{height, filesize, ext}], has_audio, max_filesize_mb,
  max_duration_min`، إضافة إلى `view_count, like_count,
  upload_date` (`YYYYMMDD` أو `null`)، `description` (مقصوصة عند
  2000 حرف)، `webpage_url`، و`subtitles[{lang, name, auto}]`
  (اليدوية أولاً ثم التلقائية، بلا تكرار، حتى 60 لغة).
- `POST /api/download` — يبثّ الملف كتنزيل:
  ```json
  { "url": "...", "quality": 720, "audio_only": false,
    "rights_accepted": true,
    "audio_format": "mp3", "audio_bitrate": 192,
    "start_sec": 2, "end_sec": 5,
    "filename_template": "{title} [{quality}] {platform} {date}" }
  ```
  الحقول الأربعة الأخيرة اختيارية: `audio_format` ‏(`mp3`/`m4a`/`wav`،
  مع `audio_only`)، `audio_bitrate` ‏(128/192/320، لـMP3)،
  `start_sec`/`end_sec` لقصّ مقطع بالثواني (للفيديو والصوت؛ يُقصّ
  بـffmpeg بعد التحميل مع إعادة ترميز H.264/AAC للفيديو)، و
  `filename_template` لقالب اسم الملف (`{quality}` مثل `720p` أو
  `mp3-192`، و`{date}` تاريخ اليوم `YYYY-MM-DD`) مع تعقيم كامل وحدّ
  طول. `quality` أقصى ارتفاع للفيديو.
- `POST /api/subtitle`
  `{ "url": "...", "lang": "ar", "format": "srt", "rights_accepted": true }`
  — ملف الترجمة (`srt` أو `vtt`)؛ 404 برسالة عربية إن لم توجد ترجمة
  بهذه اللغة.
- `POST /api/thumbnail` `{ "url": "...", "rights_accepted": true }`
  — أعلى صورة مصغرة جودة كملف صورة (يُجلب خادمياً بفحص مضيف عام
  ومهلة وحدّ 10 ميجا ونوع محتوى صورة فقط).

## الأداء

الواجهة خفيفة عمدًا: حلقة `requestAnimationFrame` واحدة مشتركة لكل المؤثرات
(تتوقف عند سكون المؤشر أو إخفاء التبويب)، نجوم أقل وبدقة مخفضة، بلا
`blur` ضخم أو `backdrop-filter` على البطاقات، ومكتبة QR تُحمَّل عند أول
استخدام فقط. وضع مخفف تلقائي على الموبايل والأجهزة الضعيفة. الخادم يضغط
النصوص بـGZip (لا ملفات التحميل) ويضع كاشًا طويلًا للأيقونات و`no-cache`
للصفحة والـservice worker حتى تصل التحديثات فورًا.

## الهوية

اللوجو حرف **H** على هيئة شريط متدفق بتدرّج بنفسجي→فيروزي، وزرّ تشغيل
في عارضته ينتهي بسهم تحميل. يظهر في الهيدر والهيرو والفافيكون وأيقونات
PWA وصورة المشاركة (OG ‏1200×630). داخل الصفحة يتلوّن اللوجو مع سمة
الألوان المختارة (فضائي/بنفسجي/زمردي/غروب) عبر `filter: hue-rotate`
بانتقال سلس، بينما تبقى الفافيكون وأيقونات PWA بالألوان الأصلية. الأصول
الثنائية مضمّنة base64 في `app/assets_data.py` وتُولَّد عند بدء الخادم،
ومراجعها مرقّمة (`?v=3`) حتى لا يبقى لوجو قديم في كاش المتصفح.

## الحقوق والإزالة

استخدمه فقط مع محتواك أو محتوى مرخّص لك. للإبلاغ عن محتوى: تواصل مع مالك
الموقع مع رابط المحتوى وإثبات الحقوق، وسيُحظر الرابط/المصدر عند التحقق.

---

**English summary:** Elhoss Downloader — a single Docker service
(FastAPI + yt-dlp + ffmpeg) on free hosting (Railway currently;
Hugging Face Spaces and Render via `render.yaml` kept as alternatives).
Arabic RTL UI, H.264/AAC-first video downloads, MP3/M4A/WAV audio,
clip trimming, SRT/VTT subtitles, thumbnail download, filename
templates, streaming downloads, no permanent storage. Free-tier
limits: capped downloads (60 min / 400 MB), and platforms such as
YouTube may occasionally bot-block datacenter IPs.
