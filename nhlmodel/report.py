"""Text formatting and notifications."""
import json
import os
import subprocess
import urllib.parse
import urllib.request

from .model import american

HEADER = (f"{'player':24} {'slot':4} {'PP':4} {'EV toi':>6} {'PP toi':>6} {'xPts':>5} "
          f"{'P(1+)':>6} {'fair':>6} {'base':>6} {'diff':>6} {'P(2+)':>6}")


def row(r, flag_at=0.05):
    L, B = r["lines"], r["base"]
    d = L["p1"] - B["p1"]
    flag = "  <<" if abs(d) >= flag_at else ""
    return (f"{r['name'][:24]:24} {r['slot']:4} {r['pp']:4} {L['ev_toi'] / 60:6.1f} {L['pp_toi'] / 60:6.1f} "
            f"{L['lam']:5.2f} {L['p1']:6.3f} {american(L['p1']):>+6} {B['p1']:6.3f} {d:+6.3f} {L['p2']:6.3f}{flag}")


def table(rows, flag_at=0.05):
    rows = sorted(rows, key=lambda r: -r["lines"]["p1"])
    return "\n".join([HEADER] + [row(r, flag_at) for r in rows])


TOAST_PS = r"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$x = $t.GetElementsByTagName('text')
$x.Item(0).AppendChild($t.CreateTextNode($env:HOKEJ_TITLE)) > $null
$x.Item(1).AppendChild($t.CreateTextNode($env:HOKEJ_BODY)) > $null
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show([Windows.UI.Notifications.ToastNotification]::new($t))
"""


SITE = "https://betken.cz/hockey"


def toast(title, body, log=print):
    try:
        env = dict(os.environ, HOKEJ_TITLE=title[:120], HOKEJ_BODY=body[:400])
        subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-Command", TOAST_PS], env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError as e:
        log(f"  (toast failed: {e})")


def telegram(html_text, log=print):
    """Send an HTML message with the betken.cz bot (same bot and chat as the other sports).
    Returns True when Telegram accepted it. The token never reaches the log."""
    from . import config
    token, chat = config.get("TELEGRAM_BOT_TOKEN"), config.get("TELEGRAM_CHAT_ID")
    if not (token and chat):
        log("  (telegram: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not found - not sent)")
        return False
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": html_text[:4000], "parse_mode": "HTML",
                                       "disable_web_page_preview": "true"}).encode()
        body = json.loads(urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage",
                                                 data, timeout=15).read())
        if not body.get("ok"):
            raise RuntimeError(body.get("description"))
        return True
    except Exception as e:  # never let a notification failure stop the watcher
        msg = str(e).replace(token, "***")
        log(f"  (telegram failed: {msg})")
        return False


def notify(title, body, log=print, html_text=None):
    """Telegram only (Windows toasts switched off on request; toast() is kept for manual use).
    Changes with no mover and no pick have no html_text: those go to the log only."""
    if html_text:
        telegram(html_text, log)


def dump(obj):
    return json.dumps(obj, indent=2, ensure_ascii=False)
