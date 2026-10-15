"""
SmartHydro Alert Monitor
========================
רץ כל 5 דקות ב-GitHub Actions cron.
1. עובר על כל הבקרים ב-Firebase RTDB.
2. מסנן רק PRO / PRO+ (Free לא מקבל push).
3. בודק 6 תנאי התראה לכל בקר.
4. אם תנאי מתקיים ועברה תקופת cooldown – שולח FCM ל-tokens של המשתמש.
5. שומר last_sent timestamp ל-anti-spam.
6. כיבוד שעות שקט (22:00–07:00 IST) להתראות לא-קריטיות.
"""

import os
import json
import time
import smtplib
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

import firebase_admin
from firebase_admin import credentials, db, messaging

# ----------- הגדרות -----------
COOLDOWN_SECONDS = 3600           # התראה זהה לא תישלח שוב במשך שעה
COOLDOWN_EMAIL_WARNING = 7200     # מייל Warning לא יישלח שוב תוך שעתיים
COOLDOWN_EMAIL_CRITICAL = 1800    # מייל Critical לא יישלח שוב תוך 30 דקות
MAX_ALERT_EMAILS_PER_DAY = 3      # v25.88: תקרה יומית — מצב שנמשך לא שולח מייל ללא הגבלה
# 2026-07-09: כיבוי גלובלי של מיילי התראה (סכנה/נעילה). החלטת Shimon —
# ההתראות הקופצות בטלפון (FCM push) מספיקות, אין צורך לשגר מיילי התראה.
# רק זה מבוטל: send_actionable_alert_email (סעיף 9 ב-evaluate_controller).
# נשארים פעילים: Push לטלפון, תזכורת מנוי, תזכורת כיול, והדוח השבועי (ai_manager.py).
# להפעלה חזרה — הפוך ל-True.
ALERT_EMAILS_ENABLED = False
OFFLINE_THRESHOLD_SEC = 30 * 60   # 30 דקות בלי lastUpdate = offline
SUSTAINED_OUT_OF_RANGE_SEC = 3600 # שעה רצופה של חריגה לפני התראה (לא נבדק כאן – מוערך לפי לוג ה-RTDB realtime; MVP: מיידי)
WATER_LOW_PCT = 15                # התראה כשהמפלס נופל מתחת לאחוז זה
QUIET_HOUR_START = 22
QUIET_HOUR_END = 7
ISRAEL_TZ = ZoneInfo("Asia/Jerusalem")  # שעון ישראל אמיתי — קיץ/חורף מתחלפים לבד

CRITICAL_ALERTS = {"pump_lock", "controller_offline"}  # תמיד נשלחות גם בשעות שקט
TIER_ALLOWED = ("pro", "pro_plus")

# v2026-06-21: שתי שכבות ניטור חדשות — ריבוטים תכופים + WiFi חלש
REBOOT_RATE_WINDOW_SEC = 3600       # שעה
REBOOT_RATE_THRESHOLD  = 3          # 3+ ריבוטים בשעה = בעיה
WEAK_WIFI_THRESHOLD_DBM = -80       # מתחת לזה = חלש
WEAK_WIFI_DURATION_SEC  = 3600      # שעה ברצף מתחת לסף לפני התראה
WEAK_WIFI_COOLDOWN_SEC  = 6 * 3600  # cooldown ייעודי — מצב slow-burn, לא רוצים spam

# הגדרות שליחת משוב
FEEDBACK_TO_EMAIL = "smarthydro.il@gmail.com"
SENDER_EMAIL = os.getenv("GMAIL_USER")
SENDER_PASSWORD = os.getenv("GMAIL_PASS")
FEEDBACK_TYPE_LABELS = {
    "bug": "🐛 באג / תקלה",
    "feature": "💡 רעיון לשיפור",
    "question": "❓ שאלה",
    "other": "📌 אחר"
}

# ----------- אתחול Firebase Admin -----------
DATABASE_URL = os.getenv("FIREBASE_DATABASE_URL")
service_account_info = json.loads(os.getenv("FIREBASE_SERVICE_ACCOUNT"))

print(f"[{datetime.now(timezone.utc).isoformat()}] Alert monitor starting...")
cred = credentials.Certificate(service_account_info)
if not firebase_admin._apps:
    firebase_admin.initialize_app(cred, {'databaseURL': DATABASE_URL})


def now_ts() -> int:
    return int(time.time())


def is_quiet_hours(now=None) -> bool:
    """22:00–07:00 שעון ישראל (קיץ או חורף). מחזיר True בתוך שעות שקט.
    now: datetime עם אזור זמן, לבדיקות בלבד (ברירת מחדל: עכשיו)."""
    if now is None:
        now = datetime.now(timezone.utc)
    ist_hour = now.astimezone(ISRAEL_TZ).hour
    if QUIET_HOUR_START < QUIET_HOUR_END:
        return QUIET_HOUR_START <= ist_hour < QUIET_HOUR_END
    return ist_hour >= QUIET_HOUR_START or ist_hour < QUIET_HOUR_END


def get_user_for_controller(mac: str, users_cache=None):
    """מחזיר (uid, prefs, tokens) או None אם הבקר לא משויך.
    users_cache: אם ניתן (dict של כל עץ users) — משתמשים בו במקום לקרוא את כל עץ
    users שוב לכל בקר. 2026-07-22: קודם נקרא כל עץ users פעם לכל בקר כל 5 דק' =
    חריגת רוחב-פס; עכשיו נקרא פעם אחת ב-main() ומועבר פנימה (כמו ai_manager)."""
    devices_root = users_cache if users_cache is not None else (db.reference("users").get(shallow=False) or {})
    for uid, udata in devices_root.items():
        devices = (udata or {}).get("devices", {})
        if mac in devices:
            prefs = udata.get("notification_prefs", {}) or {}
            tokens_node = udata.get("fcm_tokens", {}) or {}
            tokens = [v.get("token") for v in tokens_node.values() if isinstance(v, dict) and v.get("token")]
            return uid, prefs, tokens
    return None, None, []


def can_send(uid: str, mac: str, alert_type: str) -> bool:
    """בדיקת cooldown: לא לשלוח שוב את אותה התראה תוך שעה."""
    path = f"users/{uid}/alert_state/{mac}/{alert_type}/last_sent"
    last = db.reference(path).get()
    if not last:
        return True
    return (now_ts() - int(last)) >= COOLDOWN_SECONDS


def mark_sent(uid: str, mac: str, alert_type: str):
    path = f"users/{uid}/alert_state/{mac}/{alert_type}"
    db.reference(path).update({"last_sent": now_ts()})


def push_to_user(tokens, title: str, body: str, alert_type: str, severity: str, mac: str, uid: str = None):
    """שולח FCM לכל הטוקנים של המשתמש. מסיר טוקנים לא תקפים (UnregisteredError) מ-RTDB.

    לפני התיקון: התיעוד טען "מסיר טוקנים לא תקפים" אבל זה מעולם לא בוצע בפועל —
    טוקנים מתים (התקן הוסר / הרשאה בוטלה) הצטברו לנצח, ולפעמים היוו רוב הטוקנים
    הרשומים (נמצא 2026-07-02: 5 מתוך 6 טוקנים נכשלו על SN-001 באירוע pump_lock אמיתי).
    """
    if not tokens:
        print(f"  [warn] no tokens for alert {alert_type}")
        return
    msg = messaging.MulticastMessage(
        tokens=tokens,
        notification=messaging.Notification(title=title, body=body),
        data={"alert_type": alert_type, "severity": severity, "mac": mac},
        webpush=messaging.WebpushConfig(
            notification=messaging.WebpushNotification(
                title=title, body=body,
                icon="/icon-192.png", badge="/icon-192.png",
                require_interaction=(severity == "critical"),
                tag=alert_type,
                renotify=True
            )
        )
    )
    try:
        resp = messaging.send_each_for_multicast(msg)
        print(f"  [send] {alert_type}: success={resp.success_count} fail={resp.failure_count}")
        if resp.failure_count and uid:
            for token, single in zip(tokens, resp.responses):
                if single.success:
                    continue
                # UnregisteredError = הטוקן לא תקף יותר לצמיתות (אפליקציה הוסרה /
                # הרשאה בוטלה). שגיאות אחרות (רשת, quota) הן זמניות — לא מוחקים בגללן.
                if isinstance(single.exception, messaging.UnregisteredError):
                    try:
                        db.reference(f"users/{uid}/fcm_tokens/{token}").delete()
                        print(f"  [token-pruned] removed dead token for uid={uid}")
                    except Exception as e:
                        print(f"  [token-prune-err] {e}")
    except Exception as e:
        print(f"  [send-error] {alert_type}: {e}")


def alert_label(alert_type: str) -> str:
    return {
        "pump_lock":          "🔴 משאבה ננעלה",
        "controller_offline": "🔴 בקר Offline",
        "sensor_offline":     "🟠 חיישן לא מגיב",
        "ph_ec_out":          "⚠️ דרוש טיפול",
        "temp_out":           "⚠️ טמפרטורה מסוכנת",
        "water_low":          "🟠 מפלס מים נמוך",
        "reboot_rate":        "🔁 ריבוטים תכופים",
        "weak_wifi":          "📶 WiFi חלש"
    }.get(alert_type, alert_type)


def can_send_weak_wifi(uid: str, mac: str) -> bool:
    """Cooldown ייעודי ל-weak_wifi — 6h במקום שעה רגילה (slow-burn)."""
    path = f"users/{uid}/alert_state/{mac}/weak_wifi/last_sent"
    last = db.reference(path).get()
    if not last:
        return True
    return (now_ts() - int(last)) >= WEAK_WIFI_COOLDOWN_SEC


def can_send_alert_email(mac: str, level: int) -> bool:
    """cooldown + תקרה יומית למיילי התראה (נפרד מ-FCM). v25.88."""
    st = db.reference(f"controllers/{mac}/alert_email_state").get() or {}
    day = now_ts() // 86400
    # תקרה יומית — "כבר הודענו": מצב שנמשך לא ממשיך לשלוח כל 30 דק' עד אינסוף
    if st.get("day") == day and int(st.get("count", 0)) >= MAX_ALERT_EMAILS_PER_DAY:
        return False
    last = st.get("last_sent")
    if not last:
        return True
    cooldown = COOLDOWN_EMAIL_CRITICAL if level >= 3 else COOLDOWN_EMAIL_WARNING
    return (now_ts() - int(last)) >= cooldown


def mark_alert_email_sent(mac: str, level: int):
    st = db.reference(f"controllers/{mac}/alert_email_state").get() or {}
    day = now_ts() // 86400
    count = (int(st.get("count", 0)) + 1) if st.get("day") == day else 1
    db.reference(f"controllers/{mac}/alert_email_state").update({
        "last_sent": now_ts(),
        "last_level": level,
        "day": day,
        "count": count
    })


def send_actionable_alert_email(to_email: str, mac: str, device_name: str,
                                danger_lines: list, locked: bool, status: dict):
    """v25.88: מייל התראה רגוע ומעשי. נשלח רק כשיש סכנה אמיתית (קריאה בתחום הנזק)
    או נעילה קשה שהמערכת לא יכולה לתקן לבד. בלי סירנה, בלי "רמה 3", בלי "הצמחים בסכנה"."""
    if not SENDER_EMAIL or not SENDER_PASSWORD or not to_email:
        return False

    status = status or {}
    lines = list(danger_lines or [])
    lock_note = ""
    if locked:
        which = []
        if status.get("ph_pump_locked"):
            which.append("חומצה (pH)")
        if status.get("ec_pump_locked"):
            which.append("דשן (EC)")
        if status.get("dilution_lock"):
            which.append("דילול")
        which_he = " ו-".join(which) if which else "אחת המשאבות"
        lock_note = f"משאבת {which_he} נעצרה אוטומטית כאמצעי בטיחות ומחכה לבדיקה."
        if not lines:
            lines.append(lock_note)

    issues_html = "".join(
        f'<li style="margin:6px 0;font-size:15px;color:#334155;">{i}</li>' for i in lines)
    lock_html = (f'<p style="margin:16px 0 0;color:#334155;">{lock_note}</p>'
                 if (locked and danger_lines) else "")

    html = f"""<!DOCTYPE html>
<html lang="he" dir="rtl"><head><meta charset="UTF-8"></head>
<body style="font-family:sans-serif;direction:rtl;padding:20px;background:#f3f4f6;">
  <div style="max-width:600px;margin:0 auto;background:white;border-radius:16px;overflow:hidden;box-shadow:0 4px 12px rgba(0,0,0,0.05);">
    <div style="background:#0f766e;color:white;padding:24px 30px;">
      <h1 style="margin:0;font-size:20px;">דרוש טיפול — {device_name}</h1>
    </div>
    <div style="padding:30px;line-height:1.8;color:#334155;">
      <p>שלום,</p>
      <p>יש משהו שכדאי שתבדוק בבקר <b>{device_name}</b>:</p>
      <ul style="background:#f8fafc;border-right:4px solid #0f766e;padding:15px 35px;border-radius:8px;list-style:none;margin:16px 0;">
        {issues_html}
      </ul>
      {lock_html}
      <div style="background:#f0fdfa;border-right:4px solid #059669;padding:15px;border-radius:8px;margin:20px 0;">
        <h3 style="margin:0 0 10px 0;color:#065f46;font-size:15px;">מה כדאי לעשות</h3>
        <ol style="margin:0;padding-right:20px;color:#064e3b;">
          <li>פתח את אפליקציית SmartHydro ובדוק את הקריאות בזמן אמת</li>
          <li>ודא שמאגרי הדשן והחומצה מלאים</li>
          <li>אם משאבה נעולה — שחרר דרך האפליקציה לאחר הבדיקה</li>
        </ol>
      </div>
      <p style="color:#64748b;font-size:13px;">המערכת ממשיכה לפעול. אם הערכים יחזרו לתחום בעצמם — אין צורך בפעולה.</p>
      <p style="color:#6b7280;font-size:13px;margin-top:24px;">בקר: {device_name} ({mac})<br>
      שאלות? השב למייל זה או צור קשר ב-WhatsApp: 052-211-4095</p>
    </div>
    <div style="background:#f9fafb;padding:12px;text-align:center;font-size:11px;color:#9ca3af;">
      התראה אוטומטית • SmartHydro Systems
    </div>
  </div>
</body></html>"""

    subject = f"דרוש טיפול — {device_name}"
    msg = MIMEMultipart('alternative')
    msg['From'] = SENDER_EMAIL
    msg['To'] = to_email
    msg['Subject'] = subject
    msg.attach(MIMEText(html, 'html', 'utf-8'))
    try:
        server = smtplib.SMTP('smtp.gmail.com', 587)
        server.starttls()
        server.login(SENDER_EMAIL, SENDER_PASSWORD)
        server.send_message(msg)
        server.quit()
        print(f"  [alert-email-ok] {mac} → {to_email}")
        return True
    except Exception as e:
        print(f"  [alert-email-err] {mac}: {e}")
        return False


def evaluate_controller(mac: str, cdata: dict, users_cache=None):
    """בודק 6 תנאים לבקר אחד ושולח התראות מתאימות."""
    sub = (cdata.get("subscription") or {})
    tier = sub.get("tier", "free")
    if tier not in TIER_ALLOWED:
        return  # Free או tier לא ידוע – מדלגים

    uid, prefs, tokens = get_user_for_controller(mac, users_cache)
    if not uid or not tokens:
        return

    rt = cdata.get("realtime") or {}
    settings = cdata.get("settings") or {}
    last_update = rt.get("lastUpdate") or 0
    device_name = settings.get("deviceName") or mac
    in_quiet = is_quiet_hours()

    def try_send(alert_type: str, body: str, severity: str = "warning"):
        # מעבר על quiet hours להתראות לא-קריטיות
        if in_quiet and alert_type not in CRITICAL_ALERTS:
            return
        # ההעדפה של המשתמש (קריטיות תמיד דלוקות)
        pref_key = "notif_" + {
            "pump_lock": "pump_lock",
            "controller_offline": "offline",
            "sensor_offline": "sensor",
            "ph_ec_out": "ph_ec",
            "temp_out": "temp",
            "water_low": "water_low",
            "reboot_rate": "reboot_rate",
            "weak_wifi": "weak_wifi"
        }[alert_type]
        if alert_type not in CRITICAL_ALERTS and prefs.get(pref_key) is False:
            return
        if not can_send(uid, mac, alert_type):
            return
        title = f"{alert_label(alert_type)} – {device_name}"
        push_to_user(tokens, title, body, alert_type, severity, mac, uid)
        mark_sent(uid, mac, alert_type)

    # 1. Pump lock (קריטי)
    status = rt.get("status") or {}
    if status.get("ph_pump_locked"):
        try_send("pump_lock", "משאבת pH נעולה אחרי 5 הזרקות רצופות. בדוק מאגר חומצה ואפס נעילות.", "critical")
    if status.get("ec_pump_locked"):
        try_send("pump_lock", "משאבת EC נעולה אחרי 5 הזרקות רצופות. בדוק מאגר דשן ואפס נעילות.", "critical")

    # 2. Controller offline (קריטי)
    if last_update and (now_ts() - int(last_update)) > OFFLINE_THRESHOLD_SEC:
        mins = (now_ts() - int(last_update)) // 60
        try_send("controller_offline", f"הבקר לא דיווח {mins} דקות. בדוק חשמל וחיבור WiFi.", "critical")

    # 3. Sensor offline
    faults = rt.get("faults") or {}
    if faults.get("ph") or faults.get("ec") or faults.get("temp"):
        try_send("sensor_offline", "חיישן Modbus לא מגיב. הנתונים החיים לא אמינים.")

    # 4. pH/EC — v25.88: push רק על תחום נזק אמיתי (pH<5/>8.5, EC>3000), לא על חריגה
    # מהיעד הרך שהמערכת מתקנת לבד. עקבי עם המייל וה-PWA (FW-ALERT-SEVERITY-DANGER-BANDS).
    tele = rt.get("telemetry") or {}
    ph = tele.get("pH")
    ec = tele.get("EC")
    ph_min = settings.get("ph_min")
    ph_max = settings.get("ph_max")
    ec_min = settings.get("ec_min")
    ec_max = settings.get("ec_max")
    if not faults.get("ph") and isinstance(ph, (int, float)) and 1.0 <= ph <= 13.0 and (ph < 5.0 or ph > 8.5):
        try_send("ph_ec_out", f"ה-pH ({ph:.2f}) בתחום מסוכן. בדוק את המערכת.")
    if not faults.get("ec") and isinstance(ec, (int, float)) and ec > 3000:
        try_send("ph_ec_out", f"ה-EC ({int(ec)} µS) גבוה מהסף הבטוח. בדוק את הדשן.")

    # 5. Temperature — v25.88: push רק על תחום מסוכן (<5°C / >38°C).
    temp = tele.get("temperature")
    t_min = settings.get("temp_min")
    t_max = settings.get("temp_max")
    if not faults.get("temp") and isinstance(temp, (int, float)) and -20 <= temp <= 80 and (temp < 5.0 or temp > 38.0):
        try_send("temp_out", f"הטמפרטורה ({temp:.1f}°C) בתחום מסוכן. בדוק את המערכת.")

    # 6. Water level low (לפי אולטרסוני)
    dist = tele.get("water_distance_cm")
    tank_empty = settings.get("tank_empty_cm")
    tank_full = settings.get("tank_full_cm")
    if dist and tank_empty and tank_full and tank_empty > tank_full:
        pct = max(0, min(100, ((tank_empty - dist) / (tank_empty - tank_full)) * 100))
        if pct < WATER_LOW_PCT:
            try_send("water_low", f"מפלס מים נמוך מאוד ({pct:.0f}%). מלא את המאגר.")

    # v2026-06-20: גארד טריות משותף — אם הבקר offline, מדלגים על reboot_rate / weak_wifi / tiered.
    # controller_offline (סעיף 2) כבר כיסה את המקרה — אל תכפיל התראה.
    controller_stale = (
        not last_update or
        (now_ts() - int(last_update)) > OFFLINE_THRESHOLD_SEC
    )

    # 7. v2026-06-21: Reboot-rate — מספר ריבוטים בשעה האחרונה ≥ סף
    if controller_stale:
        print(f"  [reboot-rate-skip] {mac}: controller stale, skipping reboot_rate")
    else:
        reboot_log = cdata.get("reboot_log") or {}
        if isinstance(reboot_log, dict) and reboot_log:
            cutoff = now_ts() - REBOOT_RATE_WINDOW_SEC
            recent_reboots = []
            for epoch_key, entry in reboot_log.items():
                try:
                    epoch_val = int(epoch_key)
                except (ValueError, TypeError):
                    continue
                if epoch_val >= cutoff and isinstance(entry, dict):
                    recent_reboots.append(entry)
            if len(recent_reboots) >= REBOOT_RATE_THRESHOLD:
                # סיבות אחרונות (dedup, שמירה על סדר)
                reasons = []
                for r in recent_reboots:
                    reason = r.get("reason") or r.get("cause") or "unknown"
                    if reason not in reasons:
                        reasons.append(str(reason))
                reasons_he = ", ".join(reasons) if reasons else "לא ידוע"
                body = (
                    f"הבקר אותחל {len(recent_reboots)} פעמים בשעה האחרונה.\n"
                    f"סיבות אחרונות: {reasons_he}.\n"
                    f"כשהריבוטים תכופים — סנסורים לא נקראים, אוטומציה לא רצה, "
                    f"וכל אירוע מאבד ~60 שניות.\n"
                    f"בדוק WiFi (במיוחד RSSI) או צור קשר עם התמיכה."
                )
                try_send("reboot_rate", body, "warning")

    # 8. v2026-06-21: Weak-WiFi — RSSI מתחת לסף שעה ברצף
    if controller_stale:
        print(f"  [weak-wifi-skip] {mac}: controller stale, skipping weak_wifi")
    else:
        wifi_rssi = rt.get("wifi_rssi")
        # weak_wifi_since מנוהל ב-alert_email_state כדי להישאר עקבי עם ה-state האחר של הבקר
        state_ref = db.reference(f"controllers/{mac}/alert_email_state")
        weak_since = None
        try:
            weak_since = state_ref.child("weak_wifi_since").get()
        except Exception as e:
            print(f"  [weak-wifi-state-err] {mac}: {e}")
        if isinstance(wifi_rssi, (int, float)):
            if wifi_rssi < WEAK_WIFI_THRESHOLD_DBM:
                # תחת הסף — אם זו תחילת הירידה, רשום ts; אחרת בדוק משך
                if not weak_since:
                    try:
                        state_ref.update({"weak_wifi_since": now_ts()})
                        print(f"  [weak-wifi-start] {mac}: rssi={wifi_rssi} dBm, marking start")
                    except Exception as e:
                        print(f"  [weak-wifi-mark-err] {mac}: {e}")
                else:
                    duration = now_ts() - int(weak_since)
                    if duration >= WEAK_WIFI_DURATION_SEC:
                        # cooldown ייעודי — לא דרך can_send אלא can_send_weak_wifi
                        if (uid and tokens
                                and (not in_quiet or "weak_wifi" in CRITICAL_ALERTS)
                                and prefs.get("notif_weak_wifi") is not False
                                and can_send_weak_wifi(uid, mac)):
                            body = (
                                f"WiFi חלש מעל שעה: {int(wifi_rssi)} dBm (סף תקין: -65 ומעלה).\n"
                                f"בקרים עם WiFi חלש נוטים לחווה ריבוטים תכופים "
                                f"ולאבד תקשורת עם הענן.\n"
                                f"המלצה: העבר את הראוטר קרוב יותר, או הוסף Mesh / Extender."
                            )
                            title = f"{alert_label('weak_wifi')} – {device_name}"
                            push_to_user(tokens, title, body, "weak_wifi", "warning", mac, uid)
                            mark_sent(uid, mac, "weak_wifi")
                        else:
                            print(f"  [weak-wifi-skip] {mac}: gated (quiet/pref/cooldown), duration={duration}s")
            else:
                # RSSI התאושש — נקה את ה-since
                if weak_since:
                    try:
                        state_ref.child("weak_wifi_since").delete()
                        print(f"  [weak-wifi-clear] {mac}: rssi={wifi_rssi} dBm recovered")
                    except Exception as e:
                        print(f"  [weak-wifi-clear-err] {mac}: {e}")

    # 9. v25.88: ACTIONABLE alert email — נשלח רק על סכנה אמיתית (קריאה בתחום הנזק,
    # אותם ספים כמו ב-PWA + קושחת FW-ALERT-SEVERITY-DANGER-BANDS) או נעילה קשה. חריגה קלה
    # ש-alert_level מנפח בקושחה ישנה כבר לא שולחת מייל — המערכת מתקנת, המגמות בדוח היומי/שבועי.
    if not ALERT_EMAILS_ENABLED:
        pass  # מיילי התראה כבויים גלובלית (2026-07-09) — Push לטלפון עדיין פעיל
    elif controller_stale:
        age = (now_ts() - int(last_update)) if last_update else -1
        print(f"  [alert-email-skip] {mac}: controller stale (last_update {age}s ago) — no email")
    else:
        PH_DANGER_LOW, PH_DANGER_HIGH = 5.0, 8.5
        EC_DANGER_HIGH = 3000
        TEMP_DANGER_LOW, TEMP_DANGER_HIGH = 5.0, 38.0
        danger_lines = []
        # רק קריאות סבירות (מסננים ערכי-תקלה), אחרת חיישן מת ייראה כמו "סכנה"
        if not faults.get("ph") and isinstance(ph, (int, float)) and 1.0 <= ph <= 13.0 \
                and (ph < PH_DANGER_LOW or ph > PH_DANGER_HIGH):
            danger_lines.append(f"ה-pH ({ph:.2f}) חורג מהתחום הבטוח ({PH_DANGER_LOW:g}–{PH_DANGER_HIGH:g})")
        if not faults.get("ec") and isinstance(ec, (int, float)) and ec > EC_DANGER_HIGH:
            danger_lines.append(f"ה-EC ({int(ec)} µS) גבוה מהסף הבטוח ({EC_DANGER_HIGH} µS)")
        if not faults.get("temp") and isinstance(temp, (int, float)) and -20 <= temp <= 80 \
                and (temp < TEMP_DANGER_LOW or temp > TEMP_DANGER_HIGH):
            danger_lines.append(f"הטמפרטורה ({temp:.1f}°C) בתחום מסוכן ({TEMP_DANGER_LOW:g}–{TEMP_DANGER_HIGH:g}°C)")
        locked = bool(status.get("ph_pump_locked")) or bool(status.get("ec_pump_locked")) \
            or bool(status.get("dilution_lock"))
        if danger_lines or locked:
            owner_email = cdata.get("owner_email") or ""
            # סכנה עוקפת שעות שקט; נעילה בלבד מכבדת
            allow_quiet = bool(danger_lines) or not in_quiet
            if owner_email and allow_quiet and can_send_alert_email(mac, 3):
                sent = send_actionable_alert_email(
                    to_email=owner_email, mac=mac, device_name=device_name,
                    danger_lines=danger_lines, locked=locked, status=status)
                if sent:
                    mark_alert_email_sent(mac, 3)


def send_feedback_email(entry_id: str, entry: dict):
    """שולח מייל לצוות SmartHydro עם פנייה חדשה."""
    if not SENDER_EMAIL or not SENDER_PASSWORD:
        print(f"  [feedback-skip] {entry_id}: no email credentials")
        return False
    fb_type = entry.get("type", "other")
    type_label = FEEDBACK_TYPE_LABELS.get(fb_type, fb_type)
    user_email = entry.get("user_email", "?")
    controller_id = entry.get("controller_id", "?")
    message = entry.get("message", "")
    ua = entry.get("user_agent", "")[:120]
    created = datetime.fromtimestamp(entry.get("created_at", time.time()))

    subject = f"[SmartHydro] {type_label} מ-{user_email}"
    html = f"""<!DOCTYPE html>
<html lang="he" dir="rtl"><head><meta charset="UTF-8"></head>
<body style="font-family:sans-serif;direction:rtl;padding:20px;">
  <div style="max-width:600px;margin:0 auto;border:1px solid #ddd;border-radius:10px;overflow:hidden;">
    <div style="background:#0891b2;color:white;padding:15px;"><h2 style="margin:0;">{type_label}</h2></div>
    <div style="padding:20px;">
      <p><b>מאת:</b> {user_email}</p>
      <p><b>בקר:</b> {controller_id}</p>
      <p><b>תאריך:</b> {created.strftime('%d/%m/%Y %H:%M')}</p>
      <hr>
      <div style="background:#f9fafb;padding:15px;border-radius:8px;white-space:pre-wrap;">{message}</div>
      <p style="font-size:11px;color:#9ca3af;margin-top:20px;">User-Agent: {ua}</p>
    </div>
  </div>
</body></html>"""
    msg = MIMEMultipart('alternative')
    msg['From'] = SENDER_EMAIL
    msg['To'] = FEEDBACK_TO_EMAIL
    msg['Reply-To'] = user_email
    msg['Subject'] = subject
    msg.attach(MIMEText(html, 'html', 'utf-8'))
    try:
        server = smtplib.SMTP('smtp.gmail.com', 587)
        server.starttls()
        server.login(SENDER_EMAIL, SENDER_PASSWORD)
        server.send_message(msg)
        server.quit()
        print(f"  [feedback-ok] {entry_id} sent to {FEEDBACK_TO_EMAIL}")
        return True
    except Exception as e:
        print(f"  [feedback-err] {entry_id}: {e}")
        return False


def process_feedback():
    """עובר על פניות חדשות (emailed=false), שולח מייל, ומסמן emailed=true."""
    try:
        feedback = db.reference("feedback").get() or {}
    except Exception as e:
        print(f"[feedback-fetch] {e}")
        return
    new_count = 0
    for entry_id, entry in feedback.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("emailed"):
            continue
        new_count += 1
        ok = send_feedback_email(entry_id, entry)
        if ok:
            try:
                db.reference(f"feedback/{entry_id}/emailed").set(True)
                db.reference(f"feedback/{entry_id}/emailed_at").set(int(time.time()))
            except Exception as e:
                print(f"  [feedback-mark] {entry_id}: {e}")
    if new_count:
        print(f"Processed {new_count} feedback entries.")


def check_calibration_reminder(mac: str, cdata: dict):
    """תזכורת כיול שנתית – אם עברה שנה מאז הכיול האחרון, שולח מייל ללקוח.
    משתמש ב-controllers/{MAC}/last_calibration/ts (epoch) כתאריך הכיול האחרון.
    אם לא קיים – משתמש ב-installation_date (כעת לא קיים ב-RTDB, אז dilemma).
    ל-MVP: רק אם יש last_calibration. אם אין – לא מטריד.

    Anti-spam: לא שולח שוב במשך 30 ימים מאז התזכורת האחרונה.
    """
    sub = cdata.get("subscription") or {}
    tier = sub.get("tier", "free")
    if tier not in TIER_ALLOWED:
        return False  # רק PRO/PRO+ מקבלים תזכורות

    last_cal = cdata.get("last_calibration") or {}
    last_cal_ts = last_cal.get("ts", 0) if isinstance(last_cal, dict) else 0
    if not last_cal_ts:
        return False

    now = now_ts()
    days_since_cal = (now - last_cal_ts) / 86400
    if days_since_cal < 365:
        return False  # עוד לא עברה שנה

    # בדיקת anti-spam: התזכורת האחרונה הייתה לפני יותר מ-30 יום?
    meta = cdata.get("meta") or {}
    last_reminder = meta.get("cal_reminder_sent_at", 0) if isinstance(meta, dict) else 0
    if last_reminder and (now - last_reminder) < (30 * 86400):
        return False  # נשלח לאחרונה

    owner_email = cdata.get("owner_email") or ""
    if not owner_email:
        return False

    settings = cdata.get("settings") or {}
    device_name = settings.get("deviceName") or mac

    # שליחת המייל
    ok = send_calibration_reminder_email(owner_email, mac, device_name, int(days_since_cal))
    if ok:
        try:
            db.reference(f"controllers/{mac}/meta").update({"cal_reminder_sent_at": now})
            print(f"  [cal-reminder] {mac} ({device_name}): sent to {owner_email} ({int(days_since_cal)} days since last cal)")
        except Exception as e:
            print(f"  [cal-reminder-mark] {mac}: {e}")
    return ok


def send_calibration_reminder_email(to_email: str, mac: str, device_name: str, days_since: int) -> bool:
    if not SENDER_EMAIL or not SENDER_PASSWORD:
        return False
    html = f"""<!DOCTYPE html>
<html lang="he" dir="rtl"><head><meta charset="UTF-8"></head>
<body style="font-family:sans-serif;direction:rtl;padding:20px;background:#f3f4f6;">
  <div style="max-width:600px;margin:0 auto;background:white;border-radius:16px;overflow:hidden;box-shadow:0 4px 12px rgba(0,0,0,0.05);">
    <div style="background:linear-gradient(135deg,#0891b2,#06b6d4);color:white;padding:30px;text-align:center;">
      <div style="font-size:48px;margin-bottom:10px;">🎯</div>
      <h1 style="margin:0;font-size:22px;">הגיע הזמן לכיול שנתי</h1>
    </div>
    <div style="padding:30px;line-height:1.6;">
      <p>שלום,</p>
      <p>הבקר ההידרופוני שלך <b>{device_name}</b> כויל לאחרונה לפני <b>{days_since} ימים</b>.</p>
      <p>אנו ממליצים על כיול שנתי של חיישני ה-pH וה-EC כדי לשמור על דיוק הקריאות והבטיחות של מערכת ההזרקה.</p>
      <div style="background:#ecfeff;border-right:4px solid #06b6d4;padding:15px;border-radius:8px;margin:20px 0;">
        <h3 style="margin:0 0 10px 0;color:#0891b2;">איך לתאם כיול?</h3>
        <p style="margin:0;">השב למייל זה או צור קשר ב-WhatsApp:<br>
        📩 <a href="mailto:smarthydro.il@gmail.com">smarthydro.il@gmail.com</a><br>
        💬 <a href="https://wa.me/972526730423">0526730423</a></p>
      </div>
      <p style="font-size:13px;color:#6b7280;">מומלץ לתאם הגעה לפני שתבחין בקריאות לא יציבות. כיול עצמאי אפשרי דרך אפליקציית SmartHydro תחת "הגדרות → כיול חיישנים".</p>
      <p style="color:#6b7280;font-size:13px;margin-top:30px;">עם הוקרה,<br>שמעון – SmartHydro Systems</p>
    </div>
    <div style="background:#f9fafb;padding:12px;text-align:center;font-size:11px;color:#9ca3af;">
      תזכורת זו נשלחה אחת לשנה. בקר: {device_name}
    </div>
  </div>
</body></html>"""
    msg = MIMEMultipart('alternative')
    msg['From'] = SENDER_EMAIL
    msg['To'] = to_email
    msg['Subject'] = f"🎯 הגיע הזמן לכיול שנתי של {device_name}"
    msg.attach(MIMEText(html, 'html', 'utf-8'))
    try:
        server = smtplib.SMTP('smtp.gmail.com', 587)
        server.starttls()
        server.login(SENDER_EMAIL, SENDER_PASSWORD)
        server.send_message(msg)
        server.quit()
        return True
    except Exception as e:
        print(f"  [cal-email-err] {to_email}: {e}")
        return False


def send_subscription_reminder_email(to_email: str, mac: str, device_name: str, tier: str, days_left: int) -> bool:
    """שולח מייל ידידותי על מנוי שעומד להסתיים. נשלח ב-7/3/1 ימים לפני התפוגה."""
    if not SENDER_EMAIL or not SENDER_PASSWORD:
        return False
    if not to_email:
        return False

    tier_display = "PRO+" if tier == "pro_plus" else ("PRO" if tier == "pro" else tier)
    urgency_color = "#dc2626" if days_left <= 1 else ("#ea580c" if days_left <= 3 else "#0891b2")
    urgency_emoji = "📅"  # v25.88: חיוב, לא סכנה — בלי סירנה 🚨
    if days_left <= 1:
        urgency_label = "מנויך מסתיים מחר"
    elif days_left <= 3:
        urgency_label = f"מנויך מסתיים בעוד {days_left} ימים"
    else:
        urgency_label = f"מנויך מסתיים בעוד {days_left} ימים"

    html = f"""<!DOCTYPE html>
<html lang="he" dir="rtl"><head><meta charset="UTF-8"></head>
<body style="font-family:sans-serif;direction:rtl;padding:20px;background:#f3f4f6;">
  <div style="max-width:600px;margin:0 auto;background:white;border-radius:16px;overflow:hidden;box-shadow:0 4px 12px rgba(0,0,0,0.05);">
    <div style="background:linear-gradient(135deg,{urgency_color},{urgency_color}dd);color:white;padding:30px;text-align:center;">
      <div style="font-size:48px;margin-bottom:10px;">{urgency_emoji}</div>
      <h1 style="margin:0;font-size:22px;">{urgency_label}</h1>
    </div>
    <div style="padding:30px;line-height:1.6;">
      <p>שלום,</p>
      <p>מנוי <b>{tier_display}</b> עבור הבקר <b>{device_name}</b> יסתיים בעוד <b>{days_left} ימים</b>.</p>
      <p>כדי להמשיך ליהנות מ:</p>
      <ul style="background:#f0fdfa;border-right:4px solid {urgency_color};padding:15px 35px;border-radius:8px;list-style:none;">
        <li style="margin:6px 0;">🤖 דוחות AI אגרונומיים יומיים</li>
        <li style="margin:6px 0;">📊 גרפים והיסטוריה מלאה</li>
        <li style="margin:6px 0;">🌱 מחזורי גידול עם השוואות</li>
        <li style="margin:6px 0;">🔔 התראות Push לטלפון</li>
      </ul>
      <p>אנא חדש את המנוי לפני התפוגה. ללא חידוש, החשבון יחזור למסלול חינמי (הבקר ימשיך לפעול אוטונומית, אבל גישה לדשבורד הענני תיחסם).</p>
      <div style="background:#fef3c7;border-right:4px solid #f59e0b;padding:15px;border-radius:8px;margin:20px 0;">
        <h3 style="margin:0 0 10px 0;color:#92400e;">לחידוש המנוי</h3>
        <p style="margin:0;">השב למייל זה או צור קשר:<br>
        📩 <a href="mailto:smarthydro.il@gmail.com">smarthydro.il@gmail.com</a><br>
        💬 <a href="https://wa.me/972526730423">0526730423</a></p>
      </div>
      <p style="color:#6b7280;font-size:13px;margin-top:30px;">תזכורת אוטומטית • SmartHydro Systems</p>
    </div>
    <div style="background:#f9fafb;padding:12px;text-align:center;font-size:11px;color:#9ca3af;">
      בקר: {device_name} · מסלול נוכחי: {tier_display}
    </div>
  </div>
</body></html>"""

    msg = MIMEMultipart('alternative')
    msg['From'] = SENDER_EMAIL
    msg['To'] = to_email
    msg['Cc'] = SENDER_EMAIL  # עותק לי כדי לדעת מי קיבל מה
    msg['Subject'] = f"{urgency_emoji} {urgency_label} - {device_name}"
    msg.attach(MIMEText(html, 'html', 'utf-8'))
    try:
        server = smtplib.SMTP('smtp.gmail.com', 587)
        server.starttls()
        server.login(SENDER_EMAIL, SENDER_PASSWORD)
        server.send_message(msg)
        server.quit()
        return True
    except Exception as e:
        print(f"  [sub-reminder-err] {to_email}: {e}")
        return False


def check_subscription_reminder(mac: str, cdata: dict) -> bool:
    """תזכורת מנוי: שולחת מייל ב-7/3/1 ימים לפני תפוגת המנוי.
    משתמשת ב-RTDB subscription/reminder_sent_days כדי למנוע spam.

    מחזירה True אם נשלחה תזכורת.
    """
    sub = (cdata.get("subscription") or {})
    tier = sub.get("tier", "free")
    if tier == "free":
        return False
    expires_at = sub.get("expiresAt") or sub.get("expires_at") or 0
    if not expires_at:
        return False

    seconds_left = int(expires_at) - now_ts()
    if seconds_left <= 0:
        return False  # כבר פג – יטופל ע"י enforce_subscription_expiry
    days_left = seconds_left // 86400

    # נשלחת תזכורת רק ב-7 / 3 / 1 ימים שנותרו
    reminder_milestones = [7, 3, 1]
    matching = next((m for m in reminder_milestones if days_left == m), None)
    if matching is None:
        return False

    # מניעת spam – אם כבר נשלחה תזכורת לאותה אבן דרך
    reminders_sent = sub.get("reminders_sent") or []
    if isinstance(reminders_sent, list) and matching in reminders_sent:
        return False
    if not isinstance(reminders_sent, list):
        reminders_sent = []

    owner_email = cdata.get("owner_email") or sub.get("owner_email")
    if not owner_email:
        return False
    device_name = (cdata.get("settings") or {}).get("deviceName") or mac

    if send_subscription_reminder_email(owner_email, mac, device_name, tier, days_left):
        reminders_sent.append(matching)
        try:
            db.reference(f"controllers/{mac}/subscription").update({
                "reminders_sent": reminders_sent,
                "last_reminder_at": now_ts()
            })
        except Exception as e:
            print(f"  [sub-reminder-mark-err] {mac}: {e}")
        print(f"  [sub-reminder] {mac}: tier={tier} days_left={days_left} → email sent to {owner_email}")
        return True
    return False


def enforce_subscription_expiry(mac: str, cdata: dict):
    """אם המנוי פג תוקף – מוריד את ה-tier ל-free וגורר expiresAt.
    קריטי לאכיפת מודל החיוב.
    """
    sub = (cdata.get("subscription") or {})
    tier = sub.get("tier", "free")
    if tier == "free":
        return False
    expires_at = sub.get("expiresAt") or sub.get("expires_at") or 0
    if not expires_at:
        return False
    if expires_at >= now_ts():
        return False  # עוד בתוקף
    # פג תוקף – הורד ל-free
    try:
        db.reference(f"controllers/{mac}/subscription").update({
            "tier": "free",
            "expiresAt": None,
            "downgraded_at": now_ts(),
            "previous_tier": tier
        })
        print(f"  [downgrade] {mac}: {tier} → free (expired {datetime.fromtimestamp(expires_at)})")
        return True
    except Exception as e:
        print(f"  [downgrade-err] {mac}: {e}")
        return False


EX_PRO_GRACE_SECONDS = 365 * 86400      # 365 יום grace ללקוח שהיה PRO וירד ל-Free

# V13.33: Slots לפי tier (היברידי – slots ויזואליים + נעילה ידנית)
SLOTS_BY_TIER = {
    "pro": 4,           # 4 עונות / מחזורים
    "pro_plus": 10,     # 2.5 שנות גידול
    "free_grace": 4,    # Free שירד מ-PRO ועדיין ב-365 יום
}


def enforce_cycle_retention(mac: str, cdata: dict):
    """V13.33: ניהול slots של מחזורי גידול עם תמיכה בנעילה ידנית ובמחיקת לקוח.
    - PRO=4 slots, PRO+=10 slots, Free-grace=4 slots, Free טהור / grace פג = 0.
    - מחזור נעול (meta.locked=true): לא נמחק אוטומטית, אבל סופר ל-slot.
    - מחזור שהלקוח סימן למחיקה (meta.deleted=true): נמחק מיידית, ללא קשר ל-cap.
    - בעודף slots: מוחק את הישנים שאינם נעולים, מהישן ביותר.
    מחזיר (kept_count, deleted_count).
    """
    sub = (cdata.get("subscription") or {})
    tier = sub.get("tier", "free")
    downgraded_at = sub.get("downgraded_at") or sub.get("downgradedAt") or 0
    cycles_data = cdata.get("cycles") or {}
    if not isinstance(cycles_data, dict) or not cycles_data:
        return (0, 0)

    # קביעת slots לפי tier
    slots = 0
    if tier == "pro":
        slots = SLOTS_BY_TIER["pro"]
    elif tier == "pro_plus":
        slots = SLOTS_BY_TIER["pro_plus"]
    elif tier == "free" and downgraded_at and (now_ts() - int(downgraded_at)) < EX_PRO_GRACE_SECONDS:
        slots = SLOTS_BY_TIER["free_grace"]
    # אחרת slots=0 → מחיקה מלאה

    try:
        # מיון מחזורים: גבוה=חדש; שליפת locked + deleted מתוך meta
        items = []
        for k, v in cycles_data.items():
            if not str(k).isdigit() or not isinstance(v, dict):
                continue
            meta = v.get("meta") or {}
            items.append({
                "n": int(k),
                "locked": bool(meta.get("locked")),
                "deleted": bool(meta.get("deleted")),
            })
        items.sort(key=lambda x: x["n"], reverse=True)

        deleted = 0

        # 1) מחיקות שהלקוח ביקש ידנית (meta.deleted=true) – ללא קשר ל-slots
        for it in list(items):
            if it["deleted"]:
                try:
                    db.reference(f"controllers/{mac}/cycles/{it['n']}").delete()
                    deleted += 1
                    items.remove(it)
                except Exception as e:
                    print(f"  [retention-del-err] {mac} cycle {it['n']}: {e}")

        # 2) אם אין slots – מחיקה גורפת + ניקוי hourly
        if slots <= 0:
            for it in items:
                try:
                    db.reference(f"controllers/{mac}/cycles/{it['n']}").delete()
                    deleted += 1
                except Exception as e:
                    print(f"  [retention-err] {mac} cycle {it['n']}: {e}")
            try:
                db.reference(f"controllers/{mac}/hourly").delete()
            except Exception:
                pass
            if deleted:
                print(f"  [retention] {mac}: tier={tier} no_slots → cleared {deleted}")
            return (0, deleted)

        # 3) Cap לפי slots – מוחק את הישנים שאינם נעולים
        if len(items) > slots:
            # מוחקים מהישן ביותר, רק לא-נעולים, עד שמגיעים ל-slots
            overflow = len(items) - slots
            # מיון מהישן לחדש
            items_oldest_first = sorted(items, key=lambda x: x["n"])
            for it in items_oldest_first:
                if overflow <= 0:
                    break
                if it["locked"]:
                    continue  # מדלגים – נעול
                try:
                    db.reference(f"controllers/{mac}/cycles/{it['n']}").delete()
                    deleted += 1
                    overflow -= 1
                except Exception as e:
                    print(f"  [retention-err] {mac} cycle {it['n']}: {e}")
            if overflow > 0:
                # כל המחזורים העודפים נעולים – לא מוחקים, אזהרה בלוג
                print(f"  [retention-warn] {mac}: tier={tier} overflow={overflow} but all locked – kept all")

        kept = len(items) - deleted if (slots > 0 and len(items) > slots) else len(items)
        if deleted:
            print(f"  [retention] {mac}: tier={tier} slots={slots} kept={kept} deleted={deleted}")
        return (kept, deleted)
    except Exception as e:
        print(f"  [retention-err] {mac}: {e}")
        return (0, 0)


def send_email_pref_confirmation(event_id, evt):
    """V25.1: שולח מייל אישור על שינוי העדפות מייל.
    evt: {uid, email, action, new_prefs, prev_prefs, ...}"""
    to_email = (evt.get('email') or '').strip()
    if not to_email:
        return False
    action = evt.get('action', 'updated')
    np = evt.get('new_prefs', {}) or {}
    enabled = bool(np.get('enabled'))
    freq = np.get('frequency', 'daily')
    style = np.get('style', 'brief')

    freq_he = 'שבועי (כל יום ראשון בבוקר)' if freq == 'weekly' else 'יומי (כל בוקר ב-7:00)'
    style_he = {'brief': 'תקציר קצר', 'detailed': 'דוח מפורט', 'agronomist': 'אגרונום AI מקצועי'}.get(style, 'תקציר')

    if action == 'unsubscribed':
        subject = 'SmartHydro – אישור ביטול דוחות במייל'
        body_html = f"""
        <div dir="rtl" style="font-family:Arial,sans-serif;padding:20px;max-width:600px">
          <h2 style="color:#dc2626">📭 ביטול דוחות במייל</h2>
          <p>שלום,</p>
          <p>אישור: <b>הסרת את עצמך מקבלת דוחות מייל אגרונומיים</b> מ-SmartHydro.</p>
          <p>לא תקבל יותר מיילים ממערכת הדוחות האוטומטית. ההתראות הקריטיות
             (משאבה ננעלה, בקר offline) ימשיכו להגיע ב-Push notifications באפליקציה.</p>
          <p style="color:#6b7280;font-size:13px">אם זה לא היית אתה - כנס לאפליקציה ובדוק את הגדרות המייל.</p>
          <hr>
          <p style="color:#9ca3af;font-size:12px">SmartHydro Dashboard · {SENDER_EMAIL}</p>
        </div>
        """
    else:
        subject = 'SmartHydro – אישור רישום לדוחות במייל'
        body_html = f"""
        <div dir="rtl" style="font-family:Arial,sans-serif;padding:20px;max-width:600px">
          <h2 style="color:#059669">✅ נרשמת לדוחות אגרונומיים במייל</h2>
          <p>שלום,</p>
          <p>ההעדפות שלך עודכנו:</p>
          <ul style="background:#f0fdf4;padding:15px 30px;border-radius:8px;border-right:4px solid #10b981">
            <li><b>תדירות:</b> {freq_he}</li>
            <li><b>סגנון:</b> {style_he}</li>
            <li><b>נשלח אל:</b> {to_email}</li>
          </ul>
          <p>תוכל לשנות או לבטל בכל עת מאפליקציית SmartHydro → הגדרות → דוח אגרונומי במייל.</p>
          <p style="color:#6b7280;font-size:13px">הדוח הראשון יישלח בריצה הבאה של המערכת.</p>
          <hr>
          <p style="color:#9ca3af;font-size:12px">SmartHydro Dashboard · {SENDER_EMAIL}</p>
        </div>
        """

    if not enabled and action != 'unsubscribed':
        # שינוי שאינו אמיתי (העדפות נשמרו כמושבתות) - אל תשלח
        return False

    msg = MIMEMultipart('alternative')
    msg['From'] = SENDER_EMAIL
    msg['To'] = to_email
    msg['Subject'] = subject
    msg.attach(MIMEText(body_html, 'html', 'utf-8'))
    try:
        server = smtplib.SMTP('smtp.gmail.com', 587)
        server.starttls()
        server.login(SENDER_EMAIL, SENDER_PASSWORD)
        server.send_message(msg)
        server.quit()
        print(f"  [email-pref-ok] {event_id} → {to_email} ({action})")
        return True
    except Exception as e:
        print(f"  [email-pref-err] {event_id}: {e}")
        return False


def process_email_pref_confirmations():
    """V25.1: עובר על pending_email_confirmations ושולח מייל אישור לכל אחד."""
    try:
        pending = db.reference('pending_email_confirmations').get() or {}
    except Exception as e:
        print(f"[pref-err] read pending: {e}")
        return 0

    sent = 0
    for event_id, evt in (pending or {}).items():
        if not isinstance(evt, dict) or evt.get('sent'):
            continue
        ok = send_email_pref_confirmation(event_id, evt)
        try:
            if ok:
                db.reference(f'pending_email_confirmations/{event_id}').update({
                    'sent': True,
                    'sent_at': int(time.time())
                })
                sent += 1
            else:
                # סמן כניסיון נכשל - אל תנסה שוב לנצח
                db.reference(f'pending_email_confirmations/{event_id}').update({
                    'sent': True,
                    'sent_at': int(time.time()),
                    'send_error': True
                })
        except Exception as e:
            print(f"[pref-err] update {event_id}: {e}")
    return sent


def cleanup_reboot_log(mac: str, cdata: dict):
    """V13.26: ניקוי רשומות reboot_log ישנות מ-30 יום.
    הקושחה דוחפת שורה לכל אתחול ב-/controllers/{MAC}/reboot_log/{epoch}.
    """
    reboot_log = cdata.get("reboot_log")
    if not reboot_log or not isinstance(reboot_log, dict):
        return 0
    cutoff = int(time.time()) - 30 * 86400  # 30 ימים
    deleted = 0
    for ts_key in list(reboot_log.keys()):
        try:
            ts_val = int(ts_key)
        except (ValueError, TypeError):
            continue
        if ts_val < cutoff:
            try:
                db.reference(f"controllers/{mac}/reboot_log/{ts_key}").delete()
                deleted += 1
            except Exception as e:
                print(f"  [reboot-log-cleanup-err] {mac}/{ts_key}: {e}")
    if deleted:
        print(f"  [reboot-log] {mac}: cleaned {deleted} old entries")
    return deleted


# הצמתים ש-alert_monitor באמת צריך לכל בקר. במפורש ללא hourly/daily —
# הם הכבדים ביותר + גדלים לנצח, והסקריפט אף פעם לא קורא אותם (רק מוחק ב-retention).
# קריאת-על של כל עץ controllers/ כל 5 דק' משכה אותם לחינם = עיקר חריגת ה-no-cost.
# ראה SESSION_NOTES 2026-07-22.
# 2026-08-01 (RTDB_EFFICIENCY_PLAN.md 1.3): split by CADENCE, not just by node.
# HOT  = what the ALERT path (evaluate_controller) needs — read EVERY run so alert
#        latency stays <=5 min (customer-experience contract CX4).
# COLD = maintenance-only nodes (cycle retention, calibration reminder). Those jobs are
#        30-day / yearly concerns; reading them every 5 minutes was 3 extra requests per
#        controller per run for nothing. Read them on the hourly maintenance pass instead.
# Request cost is dominated by the per-request protocol floor (~1 KB), so cutting the
# NUMBER of requests is what saves quota — not shrinking payloads.
CONTROLLER_SUBNODES_HOT = ("subscription", "realtime", "settings", "owner_email")
CONTROLLER_SUBNODES_COLD = ("last_calibration", "meta", "cycles")
# kept for backwards-compat / external reference
CONTROLLER_SUBNODES = CONTROLLER_SUBNODES_HOT + CONTROLLER_SUBNODES_COLD + ("reboot_log",)


def load_controller_slim(mac: str, include_cold: bool = True) -> dict:
    """בונה cdata מהצמתים הנחוצים בלבד (לא hourly/daily). חוסך תעבורת RTDB בסדר גודל.

    include_cold=False (ריצה רגילה): קורא רק את מה שנתיב ההתראות צריך, ו-reboot_log
    מוגבל לחלון ה-reboot-rate (שעה) במקום כל הצומת שגדל ללא הגבלה.
    include_cold=True (ריצת תחזוקה שעתית): קורא הכל + reboot_log מלא, כי
    cleanup_reboot_log חייב לראות את הרשומות הישנות כדי למחוק אותן.
    """
    cdata = {}
    base = db.reference(f"controllers/{mac}")
    keys = CONTROLLER_SUBNODES_HOT + (CONTROLLER_SUBNODES_COLD if include_cold else ())
    for key in keys:
        try:
            val = base.child(key).get()
            if val is not None:
                cdata[key] = val
        except Exception as e:
            print(f"  [slim-read-err] {mac}/{key}: {e}")
    # reboot_log: full node only on the maintenance pass (cleanup needs the old entries);
    # otherwise just the last hour, which is all the reboot-rate alert looks at.
    try:
        rl_ref = base.child("reboot_log")
        if include_cold:
            val = rl_ref.get()
        else:
            cutoff = now_ts() - REBOOT_RATE_WINDOW_SEC
            val = rl_ref.order_by_key().start_at(str(int(cutoff))).get()
        if val is not None:
            cdata["reboot_log"] = val
    except Exception as e:
        print(f"  [slim-read-err] {mac}/reboot_log: {e}")
    return cdata


def main():
    # קריאת-מפתחות רדודה (shallow) — רק רשימת ה-MAC, לא כל העץ.
    try:
        mac_index = db.reference("controllers").get(shallow=True) or {}
    except Exception as e:
        print(f"[fatal] could not list controllers (shallow): {e}")
        mac_index = {}
    # 2026-07-22: קוראים את עץ users פעם אחת לכל הריצה (לא פעם לכל בקר) — חיסכון רוחב-פס.
    try:
        users_cache = db.reference("users").get() or {}
    except Exception as e:
        print(f"[warn] could not preload users tree: {e}")
        users_cache = None   # None → get_user_for_controller יחזור לקריאה-לכל-בקר (fallback בטוח)
    # 2026-08-01: MAINTENANCE PASS gate. The cron runs every 5 min because ALERTS must be
    # timely (CX4). The maintenance jobs below — subscription expiry, subscription reminder,
    # cycle retention, 30-day reboot_log cleanup, yearly calibration reminder — are all
    # daily/yearly concerns; running them 288x/day cost 3-4 extra RTDB requests per
    # controller per run for no benefit. They now run on the first cron tick of each hour.
    # A skipped tick (GitHub Actions drift) just defers maintenance one hour — harmless for
    # 30-day/yearly logic. The ALERT path (evaluate_controller) still runs EVERY tick.
    maintenance_due = datetime.now(timezone.utc).minute < 5
    total = 0
    downgraded = 0
    cal_reminders = 0
    sub_reminders = 0
    retention_deleted = 0
    reboot_log_cleaned = 0
    for mac in mac_index.keys():
        cdata = load_controller_slim(mac, include_cold=maintenance_due)
        if not cdata:
            continue
        total += 1
        try:
            if maintenance_due:
                # אכיפת תוקף לפני בדיקת התראות
                if enforce_subscription_expiry(mac, cdata):
                    downgraded += 1
                    cdata = load_controller_slim(mac, include_cold=True)
                # V13.47: תזכורת מנוי לפני תפוגה (7/3/1 ימים)
                if check_subscription_reminder(mac, cdata):
                    sub_reminders += 1
                # V13.31: אכיפת שמירת מחזורים לפי tier (כולל grace period)
                _, d = enforce_cycle_retention(mac, cdata)
                retention_deleted += d
                # V13.26: ניקוי reboot_log ישן מ-30 יום
                reboot_log_cleaned += cleanup_reboot_log(mac, cdata)
                # תזכורת כיול שנתית
                if check_calibration_reminder(mac, cdata):
                    cal_reminders += 1
            # ALERT path — every run, unchanged cadence (CX4: alert within 5 min)
            evaluate_controller(mac, cdata, users_cache)
        except Exception as e:
            print(f"[err] {mac}: {e}")
    pref_sent = process_email_pref_confirmations()
    print(f"Processed {total} controllers. Downgraded: {downgraded}. Sub reminders: {sub_reminders}. Cal reminders: {cal_reminders}. Cycles deleted: {retention_deleted}. Reboot logs cleaned: {reboot_log_cleaned}. Email pref confirms: {pref_sent}. Quiet hours: {is_quiet_hours()}")
    # עיבוד פניות משוב חדשות
    process_feedback()


if __name__ == "__main__":
    main()
