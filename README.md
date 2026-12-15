# ElhossDL — نسخة Render المجانية

محمّل وسائط عربي (RTL) بعامل yt-dlp + ffmpeg، في خدمة واحدة تعمل على
**Render Free من غير بطاقة**. للمحتوى الذي تملكه أو لديك ترخيص بتحميله فقط؛
المحتوى الخاص أو المحمي بـDRM مرفوض.

## النشر على Render (من GitHub)

1. ارفع هذا المجلد إلى مستودع GitHub (عام أو خاص).
2. في [render.com](https://render.com) سجّل بحساب GitHub — لا بطاقة مطلوبة للخطة المجانية.
3. **New → Blueprint** واختر المستودع؛ سيقرأ `render.yaml` وينشئ خدمة ويب Docker مجانية باسم `elhossdl`.
   (أو **New → Web Service** يدوياً: Runtime = Docker، Plan = Free.)
4. انتظر أول بناء (عدة دقائق)، ثم افتح رابط `https://elhossdl-xxxx.onrender.com`.

كل دفع جديد إلى GitHub يعيد النشر تلقائياً، فيتحدّث yt-dlp مع كل نشر.

## التشغيل محلياً

```bash
pip install -r requirements.txt   # يحتاج ffmpeg على الجهاز
uvicorn app.main:app --port 10000
# أو: docker build -t elhossdl . && docker run -p 10000:10000 elhossdl
```

## المتغيرات (اختيارية)

| المتغير | الافتراضي | المعنى |
|---|---|---|
| `PORT` | `10000` | منفذ الخدمة (Render يضبطه تلقائياً) |
| `MAX_DURATION_SEC` | `3600` | أقصى مدة فيديو بالثواني |
| `MAX_FILESIZE_MB` | `400` | أقصى حجم ملف بالميجا |
| `SOCKET_TIMEOUT` | `30` | مهلة الاتصال بالمنصة |

## حدود الخطة المجانية — بصراحة

- **النوم بعد الخمول:** الخدمة تنام بعد ~١٥ دقيقة بلا طلبات، وأول طلب بعدها
  قد يستغرق ٣٠–٦٠ ثانية حتى تستيقظ.
- **ذاكرة صغيرة (~٥١٢ ميجا):** لذلك الحد ٦٠ دقيقة / ٤٠٠ ميجا، وعامل واحد فقط.
  الفيديوهات الطويلة بجودة عالية قد تفشل؛ اختر جودة أقل.
- **حظر المنصات لعناوين مراكز البيانات:** YouTube خصوصاً قد يطلب «إثبات أنك
  لست روبوتاً» من عنوان خادم Render أحياناً، فيفشل بعض الروابط رغم سلامة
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
Render's free plan — no card required. Arabic RTL UI, quality/audio picker,
streaming downloads, no permanent storage. Free-tier limits: sleeps when
idle, ~512 MB RAM (60 min / 400 MB caps), and platforms such as YouTube may
occasionally bot-block datacenter IPs.
