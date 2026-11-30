"""מיון פניות עם human-in-the-loop דרך מייל מדומה.

הזרימה:
1. לקוחות שולחים מיילים לתיבה mailbox/incoming/.
2. check-inbox: כל מייל חדש רץ בגרף (thread_id = מזהה המייל).
   - אם המודל בטוח, הפנייה מועברת במייל לצוות המתאים.
   - אם לא, interrupt() עוצר את הגרף ונשלח מייל לנציגה עם בקשת הכרעה.
3. הנציגה משיבה למייל (כאן מדמים זאת עם הפקודה reply).
4. check-replies: כל תשובה ממשיכה את הגרף שלה עם Command(resume=...).

"שליחת" מייל = כתיבת קובץ JSON לתיקייה mailbox/outbox/.
מצב הגרף נשמר ב-SQLite, ולכן אפשר לעצור את התוכנית ולהמשיך שעות אחר כך.

שימוש:
    python email_flow.py check-inbox
    python email_flow.py reply mail-002 other
    python email_flow.py check-replies
    python email_flow.py reset
"""
import json
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from graph import builder, CATEGORIES, TEAMS

MAILBOX = Path(__file__).parent / "mailbox"
INCOMING = MAILBOX / "incoming"   # מיילים של לקוחות
OUTBOX = MAILBOX / "outbox"       # מיילים שהמערכת "שלחה"
REPLIES = MAILBOX / "replies"     # תשובות של הנציגה
ARCHIVE = MAILBOX / "archive"     # תשובות שכבר טופלו
DB_PATH = MAILBOX / "checkpoints.sqlite"

SYSTEM_ADDRESS = "triage-bot@store.example"
REVIEWER_ADDRESS = "support-lead@store.example"
TEAM_ADDRESSES = {
    "billing": "billing@store.example",
    "shipping": "shipping@store.example",
    "technical": "tech@store.example",
    "other": "support@store.example",
}


def get_app():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    return builder.compile(checkpointer=SqliteSaver(conn))


def config(thread_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id}}


# ---------- "שליחה" וקריאה של מיילים ----------
def send_email(to: str, subject: str, body: str, thread_id: str, kind: str):
    OUTBOX.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    mail = {
        "from": SYSTEM_ADDRESS,
        "to": to,
        "subject": f"[{thread_id}] {subject}",
        "body": body,
        "thread_id": thread_id,
        "sent_at": now.isoformat(timespec="seconds"),
    }
    path = OUTBOX / f"{now:%Y%m%d-%H%M%S-%f}-{thread_id}-{kind}.json"
    path.write_text(json.dumps(mail, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  ✉ נשלח אל {to}: {mail['subject']}")


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def ticket_text(mail: dict) -> str:
    return f"{mail['subject']}\n\n{mail['body']}"


# ---------- תוצאה של ריצת גרף ----------
def after_run(result: dict, thread_id: str, customer: dict):
    if "__interrupt__" in result:
        info = result["__interrupt__"][0].value
        body = (
            f"התקבלה פנייה מ-{customer['from']} והמודל לא בטוח בסיווג.\n\n"
            f"--- הפנייה ---\n{info['ticket']}\n--------------\n\n"
            f"ניחוש המודל: {info['model_guess']} (ביטחון {info['confidence']:.2f})\n\n"
            f"נא להשיב למייל זה עם אחת הקטגוריות: {', '.join(info['options'])}"
        )
        send_email(REVIEWER_ADDRESS, "נדרשת הכרעה על סיווג פנייה", body,
                   thread_id, "review-request")
        return

    category = result["category"]
    decided_by = "נציגה" if result.get("human_decision") else "המודל"
    body = (
        f"פנייה חדשה מ-{customer['from']} סווגה כ-{category} "
        f"(הכריע/ה: {decided_by}).\n{result['response']}\n\n"
        f"--- הפנייה ---\n{ticket_text(customer)}"
    )
    send_email(TEAM_ADDRESSES[category], f"פנייה חדשה: {customer['subject']}",
               body, thread_id, "routed")


# ---------- פקודות ----------
def check_inbox():
    app = get_app()
    mails = sorted(INCOMING.glob("*.json"))
    new = 0
    for path in mails:
        mail = read_json(path)
        thread_id = mail["id"]
        if app.get_state(config(thread_id)).values:
            continue  # כבר טופל או ממתין להכרעה
        new += 1
        print(f"\n📥 {thread_id} מאת {mail['from']}: {mail['subject']}")
        result = app.invoke({"ticket": ticket_text(mail)}, config(thread_id))
        print(f"  סיווג: {result['category']} | ביטחון: {result['confidence']:.2f} "
              f"| ניסיונות: {result['attempts']}")
        after_run(result, thread_id, mail)
    if not new:
        print("אין מיילים חדשים.")


def reply(thread_id: str, text: str):
    """מדמה את הנציגה שמשיבה למייל בקשת ההכרעה."""
    REPLIES.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    mail = {
        "from": REVIEWER_ADDRESS,
        "to": SYSTEM_ADDRESS,
        "subject": f"Re: [{thread_id}] נדרשת הכרעה על סיווג פנייה",
        "body": text,
        "thread_id": thread_id,
        "sent_at": now.isoformat(timespec="seconds"),
    }
    path = REPLIES / f"{now:%Y%m%d-%H%M%S-%f}-{thread_id}.json"
    path.write_text(json.dumps(mail, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"✉ תשובת הנציגה נשמרה: {path.name}")


def parse_category(body: str):
    words = body.lower().replace(",", " ").replace(".", " ").split()
    found = [c for c in CATEGORIES if c in words]
    return found[0] if len(found) == 1 else None


def check_replies():
    app = get_app()
    replies = sorted(REPLIES.glob("*.json")) if REPLIES.exists() else []
    if not replies:
        print("אין תשובות חדשות.")
        return
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    customers = {read_json(p)["id"]: read_json(p) for p in INCOMING.glob("*.json")}

    for path in replies:
        mail = read_json(path)
        thread_id = mail["thread_id"]
        print(f"\n📨 תשובה מ-{mail['from']} על {thread_id}: {mail['body']!r}")
        snapshot = app.get_state(config(thread_id))

        if "human_review" not in snapshot.next:
            print("  הפנייה לא ממתינה להכרעה, מתעלמים.")
        else:
            category = parse_category(mail["body"])
            if category is None:
                send_email(REVIEWER_ADDRESS, "לא הבנתי את התשובה",
                           f"התשובה \"{mail['body']}\" לא תקינה.\n"
                           f"נא להשיב עם קטגוריה אחת בדיוק מתוך: {', '.join(CATEGORIES)}",
                           thread_id, "invalid-reply")
            else:
                result = app.invoke(Command(resume=category), config(thread_id))
                print(f"  הגרף ממשיך: {result['response']}")
                after_run(result, thread_id, customers[thread_id])
        shutil.move(path, ARCHIVE / path.name)


def reset():
    """מוחק את מצב הגרף ואת המיילים שנוצרו. מיילי הלקוחות נשארים."""
    for d in (OUTBOX, REPLIES, ARCHIVE):
        shutil.rmtree(d, ignore_errors=True)
    DB_PATH.unlink(missing_ok=True)
    print("התיבה אופסה (מיילי הלקוחות ב-incoming נשארו).")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "check-inbox":
        check_inbox()
    elif cmd == "reply" and len(sys.argv) >= 4:
        reply(sys.argv[2], " ".join(sys.argv[3:]))
    elif cmd == "check-replies":
        check_replies()
    elif cmd == "reset":
        reset()
    else:
        print(__doc__)
