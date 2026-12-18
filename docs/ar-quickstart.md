# دليل سريع (بالعربي)

الهدف: تشغيل Discord MCP Server على جهازك، حمايته بتوكن، وربطه بـ Claude عبر
رابط HTTPS.

## 1. تجهيز بوت ديسكورد

1. افتح <https://discord.com/developers/applications> ثم **New Application**.
2. من **Bot** اضغط **Add Bot** وانسخ التوكن مرة واحدة (توكن بوت فقط، مش توكن
   حسابك الشخصي).
3. في نفس الصفحة فعّل **Message Content Intent** و**Server Members Intent**.
4. من **OAuth2** ثم **URL Generator** اختر scope اسمه `bot`، وعلّم الصلاحيات
   اللي محتاجها فقط. متعلّمش Administrator.
5. افتح الرابط المولّد وضيف البوت للسيرفر اللي بتديره.
6. فعّل **Developer Mode** في ديسكورد عشان تقدر تنسخ IDs.

## 2. الإعداد

```bash
git clone <رابط المستودع> pydiscord-mcp-server
cd pydiscord-mcp-server
cp .env.example .env
```

عدّل `.env` وضع فيه:

```dotenv
DISCORD_TOKEN=توكن البوت
DISCORD_ALLOWED_GUILD_IDS='["ايدي السيرفر"]'
DISCORD_INTENT_MESSAGE_CONTENT=true
DISCORD_INTENT_MEMBERS=true
```

ثم ولّد توكن المصادقة:

```bash
uv run pydiscord-mcp-token --env-file .env --show
```

الأمر ده بيكتب `MCP_AUTH_TOKEN` جوه `.env` ويطبعه مرة واحدة عشان تحطه في Claude.
لو مفيش Python على الجهاز:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```

وحط الناتج في `.env` كـ `MCP_AUTH_TOKEN=`.

## 3. التشغيل

```bash
docker compose up -d --build
docker compose ps
curl -s http://127.0.0.1:8085/health/ready
```

لازم يرجع `{"status":"ready"}`. لو رجع `503` يبقى البوت لسه متصلش بديسكورد.

## 4. التحقق قبل أي حاجة

```bash
export MCP_AUTH_TOKEN=التوكن_بتاعك
python3 scripts/verify_remote.py --url http://127.0.0.1:8085/mcp
```

لازم كل السطور تطلع `PASS`. السكربت بيجرب الرفض بدون توكن، والتوكن الغلط،
والاتصال الصح، وقائمة الـ 88 أداة، والـ health. مش بينفذ أي عملية بتغيّر حاجة
في ديسكورد.

## 5. رابط HTTPS عام

**الأسهل والمجاني (بدون حساب وبدون دومين):**

```bash
cloudflared tunnel --no-autoupdate --url http://127.0.0.1:8085
```

هيطلع لك رابط زي `https://random-words-1234.trycloudflare.com`. حاجتين مهمين:

1. ضيف الاسم ده في `MCP_ALLOWED_HOSTS` جوه `.env` وأعد التشغيل، أو شغّل
   cloudflared بـ `--http-host-header 127.0.0.1:8085`.
2. رابط الـ MCP اللي تحطه في Claude هو الرابط + `/mcp`.

الرابط ده بيتغيّر كل مرة تعيد تشغيل cloudflared. لو عايز رابط ثابت، شوف
`DEPLOYMENT.md` المسار C (نفق باسم ودومين على Cloudflare) أو المسار D (سيرفر
VPS مع Caddy).

## 6. الربط بـ Claude

1. Settings ثم Connectors ثم **Add custom connector** (لو مش موجود، الحساب أو
   الخطة مش مفعّل فيها الخاصية).
2. الاسم: `Discord MCP`.
3. الرابط: `https://<اسم-المضيف>/mcp`.
4. نوع المصادقة: Bearer أو API Key، وحط قيمة `MCP_AUTH_TOKEN`.
5. جرّب أداة قراءة الأول زي `list_guilds` أو `get_channel_info`.

متضعش توكن البوت في Claude أبدًا. Claude محتاج توكن MCP بس.

## 7. قواعد أمان مهمة

* `.env` فيه التوكنات، متعملهوش commit ولا تشاركه.
* `DISCORD_ENABLE_DMS` سايبه `false` إلا لو قررت غير كده بنفسك.
* البوت مايقدرش يعدي Role Hierarchy، ولا يشتغل في سيرفر مش موجود في
  `DISCORD_ALLOWED_GUILD_IDS`.
* أي تغيير في `.env` محتاج `docker compose up -d --force-recreate`.
* لو شاكك إن التوكن اتسرّب: ولّد واحد جديد، أعد التشغيل، وحدّث Claude.

مشاكل شائعة: `TROUBLESHOOTING.md`. التفاصيل الكاملة: `DEPLOYMENT.md` و`SECURITY.md`.
