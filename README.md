---
title: ElhossDL
emoji: ⬇️
colorFrom: indigo
colorTo: purple
sdk: docker
app_port: 7860
pinned: false
---

# ElhossDL — نسخة مجانية من غير بطاقة

محمّل وسائط عربي (RTL) بعامل yt-dlp + ffmpeg، في خدمة واحدة تعمل على
**Hugging Face Spaces المجانية من غير بطاقة**. للمحتوى الذي تملكه أو لديك
ترخيص بتحميله فقط؛ المحتوى الخاص أو المحمي بـDRM مرفوض.

## النشر على Hugging Face Spaces (الطريق الأساسي)

1. في [huggingface.co](https://huggingface.co) اعمل حساباً مجانياً، ثم
   **New Space** واختر اسماً مثل `elhossdl` وSDK = **Docker** والخطة
   المجانية (CPU basic).
2. ارفع ملفات هذا المجلد إلى مستودع الـSpace (من واجهة الويب:
   **Files → Add file → Upload files**، أو بـgit). ترويسة YAML في أول
   هذا الملف تضبط الـSpace على Docker والمنفذ 7860 تلقائياً.
3. انتظر أول بناء (عدة دقائق)، ثم افتح رابط
   `https://<username>-elhossdl.hf.space`.

كل دفع جديد إلى مستودع الـSpace يعيد البناء تلقائياً، فيتحدّث yt-dlp مع
كل نشر.

## بديل: النشر على Render

المجلد نفسه يعمل على Render عبر `render.yaml` (**New → Blueprint** من
مستودع GitHub)، لكن لاحظ أن Render قد يطلب بطاقة تحقق حتى على الخطة
المجانية لبعض الحسابات الجديدة، ولهذا Spaces هو الطريق الأساسي هنا.

## التشغيل محلياً

```bash
pip install -r requirements.txt   # يحتاج ffmpeg على الجهاز
uvicorn app.main:app --port 7860
# أو: docker build -t elhossdl . && docker run -p 7860:7860 elhossdl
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

- **النوم بعد الخمول:** الـSpace المجاني ينام بعد فترة بلا زيارات، وأول
  طلب بعدها قد يستغرق وقتاً حتى يستيقظ ويعيد البناء/التشغيل.
- **موارد محدودة:** لذلك الحد ٦٠ دقيقة / ٤٠٠ ميجا، وعامل واحد فقط.
  الفيديوهات الطويلة بجودة عالية قد تفشل؛ اختر جودة أقل.
- **حظر المنصات لعناوين مراكز البيانات:** YouTube خصوصاً قد يطلب «إثبات أنك
  لست روبوتاً» من عنوان الخادم أحياناً، فيفشل بعض الروابط رغم سلامة
  الكود. لا حل مجانياً مضموناً لذلك؛ التطبيق يوضح السبب برسالة عربية.
- **لا تخزين دائم:** الملف يُبثّ إليك مباشرة ثم يُحذف من الخادم. لا حسابات
  ولا مكتبة في هذه النسخة — بساطة مقصودة لتبقى مجانية بالكامل.

## API

- `GET /health` — حالة الخدمة وإصدار yt-dlp.
- `POST /api/resolve` `{ "url": "..." }` — العنوان والمدة والصورة والجودات.
- `POST /api/download` `{ "url": "...", "quality": 720, "audio_only": false, "rights_accepted": true }`
  — يبثّ الملف كتنزيل. `quality` أقصى ارتفاع؛ `audio_only` يعيد MP3.

## الحقوق والإزالة

استخدمه فقط مع محتواك أو محتوى مرخّص لك. للإبلاغ عن محتوى: تواصل مع مالك
الموقع مع رابط المحتوى وإثبات الحقوق، وسيُحظر الرابط/المصدر عند التحقق.

---

**English summary:** Single Docker service (FastAPI + yt-dlp + ffmpeg) for
Hugging Face Spaces' free tier — no card required (Render kept as an
alternative via `render.yaml`, though it may demand a verification card).
Arabic RTL UI, quality/audio picker, streaming downloads, no permanent
storage. Free-tier limits: sleeps when idle, capped downloads
(60 min / 400 MB), and platforms such as YouTube may occasionally
bot-block datacenter IPs.
