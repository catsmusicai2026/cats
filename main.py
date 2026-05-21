from datetime import datetime
import uuid
import os
import json
from fastapi import Form, FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from db import get_cursor
from config import COIN_THRESHOLD

app = FastAPI(title="CatsMusicAI Backend")
print(">>> RUNNING MAIN FROM:", __file__)

START_TIME = datetime.utcnow()

# =========================================================
# MODELE PAYLOAD
# =========================================================

class GiftEndEventPayload(BaseModel):
    tiktok_user_id: str
    numeric_id: str | None
    nickname: str | None
    gift_name: str
    total: int

class GiftEventPayload(BaseModel):
    tiktok_user_id: str
    numeric_id: str | None
    nickname: str | None
    gift_name: str
    count: int

class CommentEventPayload(BaseModel):
    tiktok_user_id: str
    numeric_id: str | None
    nickname: str | None
    comment: str

class LikeEventPayload(BaseModel):
    tiktok_user_id: str
    likes: int

class JoinEventPayload(BaseModel):
    tiktok_user_id: str

class MelodyRequestPayload(BaseModel):
    token: str
    ocazia: str
    gen: str
    poveste: str

class ModePayload(BaseModel):
    mode: str

# =========================================================
# HELPERS
# =========================================================

def get_or_create_user(tiktok_user_id: str, numeric_id: str | None, nickname: str | None) -> int:
    with get_cursor() as cur:
        cur.execute("SELECT id FROM users WHERE tiktok_user_id=%s", (tiktok_user_id,))
        row = cur.fetchone()

        if row:
            cur.execute("UPDATE users SET nickname=%s WHERE id=%s", (nickname, row["id"]))
            return row["id"]

        cur.execute("""
            INSERT INTO users (tiktok_user_id, numeric_id, nickname)
            VALUES (%s, %s, %s)
            RETURNING id
        """, (tiktok_user_id, numeric_id, nickname))

        return cur.fetchone()["id"]


def gift_to_coins(gift_name: str, count: int) -> int:
    with get_cursor() as cur:
        cur.execute("SELECT coins FROM gift_values WHERE name=%s", (gift_name,))
        row = cur.fetchone()

    if not row:
        return 0

    return row["coins"] * count


def get_global_state() -> dict:
    with get_cursor() as cur:
        cur.execute("""
            SELECT id, total_coins, odometru_total_coins, trip_coins, paused, mode
            FROM global_state
            WHERE id = 1
        """)
        return cur.fetchone()


def log_audit(action: str, details: str | None = None):
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO audit_log (action, details)
            VALUES (%s, %s)
        """, (action, details))


def create_winner(user_id: int) -> int:
    token = uuid.uuid4().hex
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO winners (user_id, token, status)
            VALUES (%s, %s, 'pending_form')
            RETURNING id
        """, (user_id, token))
        return cur.fetchone()["id"]


def enqueue_generate_text_job(winner_id: int):
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO jobs (type, winner_id, status)
            VALUES ('generate_text', %s, 'pending')
        """, (winner_id,))

# =========================================================
# EVENT: GIFT END
# =========================================================

def get_last_total(user_id: str, gift_name: str) -> int:
    with get_cursor() as cur:
        cur.execute("""
            SELECT SUM(count) AS total
            FROM tiktok_events
            WHERE tiktok_user_id=%s AND gift_name=%s
        """, (user_id, gift_name))
        row = cur.fetchone()
        return row["total"] or 0


@app.post("/event/gift_end")
def receive_gift_end(event: GiftEndEventPayload):

    last_total = get_last_total(event.tiktok_user_id, event.gift_name)
    delta = event.total - last_total

    if delta <= 0:
        return {"status": "ignored_preview_or_duplicate", "delta": delta}

    coins = gift_to_coins(event.gift_name, delta)

    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO tiktok_events (tiktok_user_id, gift_name, count, coins)
            VALUES (%s, %s, %s, %s)
        """, (event.tiktok_user_id, event.gift_name, delta, coins))

    with get_cursor() as cur:
        cur.execute("""
            UPDATE global_state
            SET 
                odometru_total_coins = odometru_total_coins + %s,
                trip_coins = trip_coins + %s,
                updated_at = NOW()
            WHERE id = 1
        """, (coins, coins))

    state = get_global_state()

    if state["paused"]:
        return {"status": "paused", "winner_created": False}

    if state["mode"] == "roses_only" and "rose" not in event.gift_name.lower():
        return {"status": "ignored_for_trigger", "winner_created": False}

    user_id = get_or_create_user(event.tiktok_user_id, event.numeric_id, event.nickname)

    trip = state["trip_coins"]
    new_trip = trip + coins

    winner_created = False
    winner_id = None

    if new_trip >= COIN_THRESHOLD:
        winner_id = create_winner(user_id)
        enqueue_generate_text_job(winner_id)
        winner_created = True

        with get_cursor() as cur:
            cur.execute("""
                UPDATE global_state
                SET trip_coins = 0, updated_at = NOW()
                WHERE id = 1
            """)

        log_audit("winner_created", f"user_id={user_id}, coins={coins}")

    return {
        "status": "ok",
        "delta": delta,
        "coins": coins,
        "winner_created": winner_created,
        "winner_id": winner_id,
    }

# =========================================================
# EVENT: COMMENT
# =========================================================

@app.post("/event/comment")
def receive_comment(event: CommentEventPayload):

    get_or_create_user(event.tiktok_user_id, event.numeric_id, event.nickname)

    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO comments (tiktok_user_id, numeric_id, nickname, comment)
            VALUES (%s, %s, %s, %s)
        """, (event.tiktok_user_id, event.numeric_id, event.nickname, event.comment))

    return {"status": "ok"}

# =========================================================
# EVENT: LIKE
# =========================================================

@app.post("/event/like")
def receive_like(event: LikeEventPayload):
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO likes (tiktok_user_id, like_count)
            VALUES (%s, %s)
        """, (event.tiktok_user_id, event.likes))
    return {"status": "ok"}

# =========================================================
# EVENT: JOIN
# =========================================================

@app.post("/event/join")
def receive_join(event: JoinEventPayload):
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO joins (tiktok_user_id)
            VALUES (%s)
        """, (event.tiktok_user_id,))
    return {"status": "ok"}

# =========================================================
# ADMIN: GIFTS VALUES
# =========================================================

@app.get("/admin/gifts")
def list_gifts():
    with get_cursor() as cur:
        cur.execute("SELECT name, coins FROM gift_values ORDER BY coins DESC")
        rows = cur.fetchall()

    return [{"name": r["name"], "coins": r["coins"]} for r in rows]

# =========================================================
# LIST: COMMENTS
# =========================================================

@app.get("/comments")
def get_comments():
    with get_cursor() as cur:
        cur.execute("""
            SELECT tiktok_user_id AS user, comment, created_at
            FROM comments
            ORDER BY created_at DESC
            LIMIT 50
        """)
        rows = cur.fetchall()

    return [
        {
            "user": r["user"],
            "comment": r["comment"],
            "timestamp": r["created_at"].isoformat(),
        }
        for r in rows
    ]

# =========================================================
# LIST: GIFTS (EVENTS)
# =========================================================

@app.get("/gifts")
def get_gifts():
    with get_cursor() as cur:
        cur.execute("""
            SELECT 
                tiktok_user_id AS user, 
                gift_name AS gift, 
                count,
                coins,
                created_at
            FROM tiktok_events
            ORDER BY created_at DESC
            LIMIT 50
        """)
        rows = cur.fetchall()

    return [
        {
            "user": r["user"],
            "gift": r["gift"],
            "count": r["count"],
            "coins": r["coins"],
            "timestamp": r["created_at"].isoformat(),
        }
        for r in rows
    ]

# =========================================================
# STATUS
# =========================================================

@app.get("/status")
def status():
    now = datetime.utcnow()
    uptime = now - START_TIME

    total_seconds = int(uptime.total_seconds())
    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    uptime_human = f"{hours}h {minutes}m"

    try:
        load1, load5, load15 = os.getloadavg()
        load = [round(load1, 2), round(load5, 2), round(load15, 2)]
    except OSError:
        load = []

    state = get_global_state()

    return {
        "uptime_seconds": total_seconds,
        "uptime_human": uptime_human,
        "load": load,
        "time": now.isoformat(),
        "paused": state["paused"],
        "mode": state["mode"],
        "total_coins": state["total_coins"],
        "trip_coins": state["trip_coins"],
        "odometru_total_coins": state["odometru_total_coins"],
    }

# =========================================================
# TOKEN GENERATOR
# =========================================================

@app.post("/token/generate")
def generate_token():
    user_id = 1
    winner_id = create_winner(user_id)
    return {"winner_id": winner_id, "status": "pending_form"}

# =========================================================
# MELODY REQUEST (FORMULAR)
# =========================================================

@app.post("/melody/request")
def melody_request(payload: MelodyRequestPayload):

    with get_cursor() as cur:
        cur.execute("SELECT id, status FROM winners WHERE token=%s", (payload.token,))
        winner = cur.fetchone()

    if not winner:
        raise HTTPException(status_code=404, detail="Token invalid")

    if winner["status"] != "pending_form":
        return {"status": "used"}

    winner_id = winner["id"]

    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO melody_requests (winner_id, ocazia, gen, poveste)
            VALUES (%s, %s, %s, %s)
        """, (winner_id, payload.ocazia, payload.gen, payload.poveste))

        cur.execute("""
            UPDATE winners SET status='pending_ai' WHERE id=%s
        """, (winner_id,))

        cur.execute("""
            INSERT INTO jobs (type, winner_id, status)
            VALUES ('generate_text', %s, 'pending')
        """, (winner_id,))

    return {"status": "queued"}

# =========================================================
# MELODY RESULT
# =========================================================

@app.get("/melody/result/{token}")
def melody_result(token: str):
    with get_cursor() as cur:
        cur.execute("SELECT id, status FROM winners WHERE token=%s", (token,))
        winner = cur.fetchone()

    if not winner:
        raise HTTPException(status_code=404, detail="Token not found")

    winner_id = winner["id"]
    status = winner["status"]

    if status in ("pending_form", "pending_ai"):
        return {"ready": False}

    if status == "ready":
        with get_cursor() as cur:
            cur.execute("SELECT text FROM lyrics WHERE winner_id=%s", (winner_id,))
            row = cur.fetchone()

        if not row:
            return {"ready": False}

        return {"ready": True, "melodie_text": row["text"]}

    return {"ready": False}

#++++++++++++++++++++++++++++++++++++++++++++++++++++++++++
#melodies dash
#++++++++++++++++++++++++++++++++++++++++++++++++++++++++++

@app.get("/melodies")
def get_melodies():
    conn = psycopg2.connect(
        dbname="cats",
        user="cats",
        password="cats",
        host="localhost"
    )
    cur = conn.cursor(cursor_factory=RealDictCursor)

    cur.execute("""
        SELECT 
            w.id AS winner_id,
            w.user AS winner_user,
            w.token,
            mr.ocazia,
            mr.gen,
            mr.poveste AS story,
            l.text AS melodie_text,
            l.created_at AS generated_at
        FROM winners w
        LEFT JOIN melody_requests mr ON mr.winner_id = w.id
        LEFT JOIN lyrics l ON l.winner_id = w.id
        WHERE w.status = 'ready'
        ORDER BY l.created_at DESC;
    """)

    rows = cur.fetchall()
    conn.close()

    # transformăm în structura EXACTĂ cerută de dashboard
    melodies = []
    for r in rows:
        melodies.append({
            "token": r["token"],
            "winner_user": r["winner_user"],
            "preferences": f"{r['ocazia']} — {r['gen']}",
            "story": r["story"],
            "melodie_text": r["melodie_text"],
            "generated_at": r["generated_at"].isoformat() if r["generated_at"] else None
        })

    return melodies


# =========================================================
# STATIC FILES
# =========================================================

#STATIC_DIR = "/home/cats/app/web"
#
#if os.path.isdir(STATIC_DIR):
#    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
#else:
#    print("⚠️ Folderul /home/cats/app/web nu există!")

# =========================================================
# RUN
# =========================================================

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
