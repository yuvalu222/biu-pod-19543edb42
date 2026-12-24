"""שולח התראת push לטלפון על שיעור שבוטל: מיום לפני השיעור (מ-08:00) ועד שעת השיעור, כל שעה, עד שיובל לוחץ "אישרתי".
רץ ב-GitHub Actions (alerts.yml). ההתראות עצמן: alerts.json (נבנה במחשב ע"י tools/build_alerts.py).
מינויים ואישורים מגיעים מהאפליקציה דרך נושא ntfy, ונשמרים בענף alerts-state (לא ב-main, כדי לא להתנגש בדחיפות מהמחשב)."""
import base64
import datetime as dt
import json
import os
import sys
import urllib.request
from zoneinfo import ZoneInfo

from pywebpush import WebPushException, webpush

TZ = ZoneInfo("Asia/Jerusalem")
REPO = os.environ["GITHUB_REPOSITORY"]
TOKEN = os.environ["GITHUB_TOKEN"]
TOPIC = os.environ["ALERTS_TOPIC"]
BRANCH = "alerts-state"
FORCE = os.environ.get("FORCE_TEST") == "1"


def gh(method, path, body=None):
    req = urllib.request.Request(f"https://api.github.com/repos/{REPO}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def load_state():
    f = gh("GET", f"/contents/state.json?ref={BRANCH}")
    if not f:
        return {"subs": [], "acks": [], "sent": {}}, None
    return json.loads(base64.b64decode(f["content"])), f["sha"]


def save_state(st, sha):
    if not gh("GET", f"/branches/{BRANCH}"):
        main = gh("GET", "/git/ref/heads/main")
        gh("POST", "/git/refs", {"ref": f"refs/heads/{BRANCH}", "sha": main["object"]["sha"]})
    body = {"message": "alerts state", "branch": BRANCH,
            "content": base64.b64encode(json.dumps(st, ensure_ascii=False, indent=1).encode()).decode()}
    if sha:
        body["sha"] = sha
    gh("PUT", "/contents/state.json", body)


def poll_ntfy(st):
    """מינויים ואישורים מהאפליקציה (ntfy שומר 12 שעות; הריצה כל שעה)."""
    with urllib.request.urlopen(f"https://ntfy.sh/{TOPIC}/json?poll=1&since=all", timeout=30) as r:
        lines = r.read().decode().splitlines()
    ends = {s["endpoint"] for s in st["subs"]}
    for ln in lines:
        try:
            m = json.loads(json.loads(ln).get("message") or "{}")
        except ValueError:
            continue
        if m.get("t") == "sub" and m.get("sub", {}).get("endpoint") and m["sub"]["endpoint"] not in ends:
            st["subs"].append(m["sub"])
            st.setdefault("welcome", []).append(m["sub"]["endpoint"])
            ends.add(m["sub"]["endpoint"])
            print("new subscription")
        elif m.get("t") == "ack" and m.get("id") and m["id"] not in st["acks"]:
            st["acks"].append(m["id"])
            print("ack", m["id"])


def due(a, now):
    """פעיל מיום לפני השיעור ב-08:00 ועד תחילת השיעור; בלי התראות בין 23:00 ל-07:00."""
    day = dt.date.fromisoformat(a["date"])
    h, mi = map(int, a.get("start", "08:00").split(":"))
    start = dt.datetime.combine(day, dt.time(h, mi), TZ)
    begin = dt.datetime.combine(day - dt.timedelta(days=1), dt.time(8, 0), TZ)
    return begin <= now < start and 7 <= now.hour < 23


def due_news(a, st, now):
    """חדשות מסונה: פעם אחת בלבד, בין 07:00 ל-23:00."""
    return not st["sent"].get(a["id"]) and now.date().isoformat() <= a["date"] and 7 <= now.hour < 23


DELIVERED = set()


def send(sub, payload, priv):
    try:
        webpush(sub, json.dumps(payload, ensure_ascii=False), vapid_private_key=priv,
                vapid_claims={"sub": "mailto:biu-pod-alerts@users.noreply.github.com"},
                ttl=43200 if payload.get("kind") == "news" else 3600, headers={"Urgency": "high"})
        DELIVERED.add(payload["id"])
        return True
    except WebPushException as e:
        code = e.response.status_code if e.response is not None else None
        print("push failed", code, str(e)[:200])
        return code not in (404, 410)  # מינוי שפג – מוחקים
    except Exception as e:  # תקלה אחרת לא מוחקת מינוי ולא מפילה את שמירת המצב
        print("push error", type(e).__name__, str(e)[:200])
        return True


def main():
    priv = "vapid.pem"
    open(priv, "w").write(os.environ["VAPID_PRIVATE_PEM"])
    st, sha = load_state()
    before = json.dumps(st, sort_keys=True)
    poll_ntfy(st)
    alerts = json.load(open("alerts.json", encoding="utf-8")).get("alerts", [])
    now = dt.datetime.now(TZ)
    todo = [a for a in alerts if a["id"] not in st["acks"] and (due_news(a, st, now) if a.get("kind") == "news" else due(a, now))]
    # רץ פעמיים בשעה (גיבוי לריצות שגיטהאב מפיל); לא שולחים שוב אם נשלח לפני פחות מ-50 דקות
    last = st.setdefault("last", {})
    todo = [a for a in todo if now.timestamp() - last.get(a["id"], 0) >= 50 * 60]
    if FORCE:
        todo = [{"id": "test", "title": "בדיקה: ככה תיראה התראה על שיעור שבוטל", "body": "אפשר ללחוץ ולאשר", "date": now.date().isoformat()}]
    for s in [x for x in st["subs"] if x["endpoint"] in st.get("welcome", [])]:
        send(s, {"id": "welcome", "title": "ההתראות על ביטולי שיעורים פעילות",
                 "body": "מעכשיו: התראה כל שעה מיום לפני שיעור שבוטל, עד שתאשר שראית", "url": "./"}, priv)
    st["welcome"] = []
    print(f"{now:%d.%m %H:%M} subs={len(st['subs'])} alerts={len(alerts)} due={len(todo)}")
    for a in todo:
        tomorrow = a["date"] != now.date().isoformat()
        payload = {"id": a["id"], "title": ("מחר: " if tomorrow else "היום: ") + a["title"],
                   "body": a.get("body", "") + "\nלחץ כדי לאשר שראית", "url": f"./?ack={a['id']}"}
        if a.get("kind") == "news":
            payload = {"id": a["id"], "kind": "news", "title": a["title"], "body": a.get("body", ""), "url": f"./?ack={a['id']}"}
        st["subs"] = [s for s in st["subs"] if send(s, payload, priv)]
        if a.get("kind") == "news" and a["id"] not in DELIVERED:
            continue  # לא הגיע לאף טלפון: לנסות שוב בריצה הבאה
        st["sent"][a["id"]] = st["sent"].get(a["id"], 0) + 1
        last[a["id"]] = now.timestamp()
    if json.dumps(st, sort_keys=True) != before:
        save_state(st, sha)
        print("state saved")
    if todo and not st["subs"]:
        print("::warning::יש התראה, אבל אין טלפון רשום להתראות")
        sys.exit(0)


if __name__ == "__main__":
    main()
