from flask import Flask, request, jsonify
from flask_cors import CORS
import sqlite3, os, uuid, math
from datetime import datetime, date

app = Flask(__name__)
CORS(app)

DB = os.path.join(os.path.dirname(__file__), "ev_charging.db")

# ---------------------------------------------------------------------------
# DB setup
# ---------------------------------------------------------------------------
def get_db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with get_db() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id          TEXT PRIMARY KEY,
            name        TEXT NOT NULL,
            email       TEXT UNIQUE NOT NULL,
            phone       TEXT,
            vehicle     TEXT,
            created_at  TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS stations (
            id          TEXT PRIMARY KEY,
            name        TEXT NOT NULL,
            address     TEXT,
            lat         REAL,
            lng         REAL,
            total_slots INTEGER DEFAULT 4,
            charger_type TEXT,
            power_kw    INTEGER,
            rate_per_unit REAL,
            operator    TEXT
        );

        CREATE TABLE IF NOT EXISTS slots (
            id          TEXT PRIMARY KEY,
            station_id  TEXT REFERENCES stations(id),
            slot_number INTEGER,
            time_label  TEXT,
            status      TEXT DEFAULT 'free',
            booked_by   TEXT REFERENCES users(id),
            booked_at   TEXT
        );

        CREATE TABLE IF NOT EXISTS bookings (
            id          TEXT PRIMARY KEY,
            user_id     TEXT REFERENCES users(id),
            station_id  TEXT REFERENCES stations(id),
            slot_id     TEXT REFERENCES slots(id),
            time_slot   TEXT,
            status      TEXT DEFAULT 'confirmed',
            created_at  TEXT DEFAULT (datetime('now')),
            est_cost    REAL
        );
        """)
        seed_stations(db)

def seed_stations(db):
    existing = db.execute("SELECT COUNT(*) FROM stations").fetchone()[0]
    if existing > 0:
        return

    stations = [
        ("st-001","Tata Power — MIDC Chandrapur","Industrial Estate, MIDC Rd, Chandrapur",20.4498,79.2902,6,"DC",50,18.0,"Tata Power"),
        ("st-002","EESL Station — Bus Stand Sq.","Near Chandrapur Bus Stand, Chandrapur",20.4621,79.2975,4,"AC",22,14.0,"EESL"),
        ("st-003","MahaVitaran — Mul Road","Mul Road Junction, Chandrapur",20.4553,79.3102,4,"DC",25,16.0,"MahaVitaran"),
        ("st-004","Adani EV Hub — Gandhi Chowk","Gandhi Chowk Main Rd, Chandrapur",20.4690,79.3038,8,"DC",150,22.0,"Adani"),
        ("st-005","ChargeZone — Civil Lines","Civil Lines, Chandrapur",20.4582,79.2850,6,"AC",7,12.0,"ChargeZone"),
    ]
    db.executemany(
        "INSERT INTO stations VALUES (?,?,?,?,?,?,?,?,?,?)", stations
    )

    times = ["Now","3:30","4:00","4:30","5:00","5:30","6:00","6:30"]
    # slot availability patterns per station (free/busy/full)
    patterns = {
        "st-001": ["free","free","free","free","busy","busy","full","full"],
        "st-002": ["busy","free","free","busy","full","busy","free","free"],
        "st-003": ["free","free","busy","free","busy","full","free","free"],
        "st-004": ["full","full","full","busy","free","free","free","free"],
        "st-005": ["free","free","free","busy","busy","full","full","full"],
    }
    for sid, patt in patterns.items():
        for i,(t,s) in enumerate(zip(times,patt)):
            db.execute(
                "INSERT INTO slots VALUES (?,?,?,?,?,NULL,NULL)",
                (str(uuid.uuid4()), sid, i+1, t, s)
            )
    db.commit()

init_db()

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def haversine(lat1, lon1, lat2, lon2):
    R = 6371
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1))*math.cos(math.radians(lat2))*math.sin(dlon/2)**2
    return R * 2 * math.asin(math.sqrt(a))

def score_station(station, dist_km, free_slots):
    dist_score = max(0, 100 - dist_km * 20)
    slot_score = (free_slots / max(station["total_slots"], 1)) * 100
    wait_penalty = 0 if free_slots > 0 else -30
    return round(dist_score * 0.4 + slot_score * 0.5 + wait_penalty + 10, 1)

# ---------------------------------------------------------------------------
# Routes — Users
# ---------------------------------------------------------------------------
@app.route("/api/users", methods=["POST"])
def register_user():
    d = request.json
    if not d.get("email") or not d.get("name"):
        return jsonify({"error": "name and email required"}), 400
    uid = str(uuid.uuid4())
    try:
        with get_db() as db:
            db.execute(
                "INSERT INTO users (id,name,email,phone,vehicle) VALUES (?,?,?,?,?)",
                (uid, d["name"], d["email"], d.get("phone",""), d.get("vehicle",""))
            )
        return jsonify({"id": uid, "name": d["name"], "email": d["email"]}), 201
    except sqlite3.IntegrityError:
        with get_db() as db:
            row = db.execute("SELECT * FROM users WHERE email=?", (d["email"],)).fetchone()
            return jsonify(dict(row)), 200

@app.route("/api/users/<uid>", methods=["GET"])
def get_user(uid):
    with get_db() as db:
        row = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if not row:
            return jsonify({"error": "not found"}), 404
        user = dict(row)
        bookings = db.execute("""
            SELECT b.*, s.name as station_name, s.address, sl.time_label
            FROM bookings b
            JOIN stations s ON b.station_id=s.id
            JOIN slots sl ON b.slot_id=sl.id
            WHERE b.user_id=? ORDER BY b.created_at DESC
        """, (uid,)).fetchall()
        user["bookings"] = [dict(b) for b in bookings]
        return jsonify(user)

@app.route("/api/users/<uid>", methods=["PUT"])
def update_user(uid):
    d = request.json
    with get_db() as db:
        db.execute(
            "UPDATE users SET name=COALESCE(?,name), phone=COALESCE(?,phone), vehicle=COALESCE(?,vehicle) WHERE id=?",
            (d.get("name"), d.get("phone"), d.get("vehicle"), uid)
        )
        row = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        return jsonify(dict(row))

# ---------------------------------------------------------------------------
# Routes — Stations
# ---------------------------------------------------------------------------
@app.route("/api/stations", methods=["GET"])
def list_stations():
    lat = request.args.get("lat", type=float)
    lng = request.args.get("lng", type=float)

    with get_db() as db:
        stations = db.execute("SELECT * FROM stations").fetchall()
        result = []
        for s in stations:
            sd = dict(s)
            slots = db.execute(
                "SELECT * FROM slots WHERE station_id=? ORDER BY slot_number", (sd["id"],)
            ).fetchall()
            slot_list = [dict(sl) for sl in slots]
            free = sum(1 for sl in slot_list if sl["status"] == "free")
            busy = sum(1 for sl in slot_list if sl["status"] == "busy")

            if lat and lng:
                dist = round(haversine(lat, lng, sd["lat"], sd["lng"]), 2)
            else:
                dist = round(haversine(20.4647, 79.2961, sd["lat"], sd["lng"]), 2)

            sd["distance_km"] = dist
            sd["free_slots"] = free
            sd["busy_slots"] = busy
            sd["wait_min"] = 0 if free > 0 else busy * 12
            sd["score"] = score_station(sd, dist, free)
            sd["slots"] = slot_list
            result.append(sd)

        result.sort(key=lambda x: -x["score"])
        return jsonify(result)

@app.route("/api/stations/<sid>", methods=["GET"])
def get_station(sid):
    with get_db() as db:
        s = db.execute("SELECT * FROM stations WHERE id=?", (sid,)).fetchone()
        if not s:
            return jsonify({"error": "not found"}), 404
        sd = dict(s)
        slots = db.execute("SELECT * FROM slots WHERE station_id=? ORDER BY slot_number", (sid,)).fetchall()
        sd["slots"] = [dict(sl) for sl in slots]
        return jsonify(sd)

# ---------------------------------------------------------------------------
# Routes — Bookings
# ---------------------------------------------------------------------------
@app.route("/api/bookings", methods=["POST"])
def create_booking():
    d = request.json
    required = ["user_id", "station_id", "slot_id"]
    if not all(d.get(k) for k in required):
        return jsonify({"error": "user_id, station_id, slot_id required"}), 400

    with get_db() as db:
        slot = db.execute("SELECT * FROM slots WHERE id=?", (d["slot_id"],)).fetchone()
        if not slot:
            return jsonify({"error": "slot not found"}), 404
        if slot["status"] == "full":
            return jsonify({"error": "slot is full"}), 409

        station = db.execute("SELECT * FROM stations WHERE id=?", (d["station_id"],)).fetchone()
        est_cost = round(station["rate_per_unit"] * 5, 2)  # ~5 units per 30min session

        bid = "CHN-" + str(uuid.uuid4())[:8].upper()
        now = datetime.now().isoformat()

        db.execute(
            "UPDATE slots SET status='full', booked_by=?, booked_at=? WHERE id=?",
            (d["user_id"], now, d["slot_id"])
        )
        db.execute(
            "INSERT INTO bookings (id,user_id,station_id,slot_id,time_slot,status,created_at,est_cost) VALUES (?,?,?,?,?,?,?,?)",
            (bid, d["user_id"], d["station_id"], d["slot_id"], slot["time_label"], "confirmed", now, est_cost)
        )
        return jsonify({
            "booking_id": bid,
            "status": "confirmed",
            "station": dict(station),
            "time_slot": slot["time_label"],
            "est_cost": est_cost,
            "created_at": now
        }), 201

@app.route("/api/bookings/<bid>", methods=["GET"])
def get_booking(bid):
    with get_db() as db:
        b = db.execute("""
            SELECT b.*, s.name as station_name, s.address, s.lat, s.lng, u.name as user_name, u.email
            FROM bookings b
            JOIN stations s ON b.station_id=s.id
            JOIN users u ON b.user_id=u.id
            WHERE b.id=?
        """, (bid,)).fetchone()
        if not b:
            return jsonify({"error": "not found"}), 404
        return jsonify(dict(b))

@app.route("/api/bookings/<bid>/cancel", methods=["POST"])
def cancel_booking(bid):
    with get_db() as db:
        b = db.execute("SELECT * FROM bookings WHERE id=?", (bid,)).fetchone()
        if not b:
            return jsonify({"error": "not found"}), 404
        db.execute("UPDATE bookings SET status='cancelled' WHERE id=?", (bid,))
        db.execute("UPDATE slots SET status='free', booked_by=NULL, booked_at=NULL WHERE id=?", (b["slot_id"],))
        return jsonify({"message": "cancelled", "booking_id": bid})

@app.route("/api/stats", methods=["GET"])
def stats():
    with get_db() as db:
        total_bookings = db.execute("SELECT COUNT(*) FROM bookings WHERE status='confirmed'").fetchone()[0]
        total_users = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        active_slots = db.execute("SELECT COUNT(*) FROM slots WHERE status='full'").fetchone()[0]
        revenue = db.execute("SELECT COALESCE(SUM(est_cost),0) FROM bookings WHERE status='confirmed'").fetchone()[0]
        return jsonify({
            "total_bookings": total_bookings,
            "total_users": total_users,
            "active_slots": active_slots,
            "total_revenue": round(revenue, 2)
        })

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5050, debug=True)
