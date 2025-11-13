from flask import Flask, render_template, jsonify, request
import requests, time, hmac, hashlib, json, sqlite3, os, threading
from datetime import datetime, timedelta

app = Flask(__name__)
start_time = time.time()

# ------------- Tuya config -------------
ACCESS_ID     = 'w3nx989guhntvfyeqm9t'
ACCESS_SECRET = 'bd6e516ea10f4a73a002060626003f97'
DEVICE_ID     = 'd70da46fd096b7afeabgvb'
BASE_URL      = 'https://openapi.tuyain.com'

# ------------- DB Path -------------
is_on_render = 'RENDER' in os.environ
DB_PATH = '/var/data/power.db' if is_on_render else 'power.db'


# ------------- DB init -------------
def init_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute('''CREATE TABLE IF NOT EXISTS readings
                    (ts INTEGER PRIMARY KEY, voltage REAL, current REAL, power REAL)''')
    conn.commit()
    conn.close()


init_db()


# ------------- Tuya Helpers -------------
def sign(method, path, body='', token=''):
    t = str(int(time.time() * 1000))
    msg = ACCESS_ID + (token or '') + t + f"{method}\n{hashlib.sha256(body.encode()).hexdigest()}\n\n{path}"
    return t, hmac.new(ACCESS_SECRET.encode(), msg.encode(), hashlib.sha256).hexdigest().upper()


def get_token():
    t, sig = sign('GET', '/v1.0/token?grant_type=1')
    r = requests.get(
        BASE_URL + '/v1.0/token?grant_type=1',
        headers={'client_id': ACCESS_ID, 'sign': sig, 't': t, 'sign_method': 'HMAC-SHA256'}
    )
    r.raise_for_status()
    return r.json()['result']['access_token']


def get_device_data():
    token = get_token()
    t, sig = sign('GET', f'/v1.0/devices/{DEVICE_ID}/status', '', token)
    headers = {
        'client_id': ACCESS_ID,
        'access_token': token,
        'sign': sig,
        't': t,
        'sign_method': 'HMAC-SHA256'
    }
    r = requests.get(BASE_URL + f'/v1.0/devices/{DEVICE_ID}/status', headers=headers)
    r.raise_for_status()
    data = r.json()['result']
    switch = next((d['value'] for d in data if d['code'] == 'switch_1'), False)
    voltage = next((d['value'] / 10 for d in data if d['code'] == 'cur_voltage'), 0)
    current = next((d['value'] / 1000 for d in data if d['code'] == 'cur_current'), 0)
    power = next((d['value'] / 10 for d in data if d['code'] == 'cur_power'), 0)
    return voltage, current, power, switch


# ------------- Background Data Collector -------------
def collect_data_periodically():
    print("Starting background data collection thread...")
    while True:
        try:
            voltage, current, power, switch = get_device_data()
            if switch:
                ts = int(time.time())
                conn = sqlite3.connect(DB_PATH, check_same_thread=False)
                conn.execute(
                    'INSERT OR IGNORE INTO readings VALUES (?,?,?,?)',
                    (ts, voltage, current, power)
                )
                conn.commit()
                conn.close()
                print(f"[BG] Saved reading: {power}W")
            else:
                print("[BG] Device OFF, not logging.")
        except Exception as e:
            print("Error in background collector:", e)
        time.sleep(15)


# ------------- Bangladesh Billing Helper -------------
def calc_bill_bd(kwh: float) -> float:
    """Bangladesh slab billing on kWh."""
    if kwh <= 50:
        return kwh * 3.75
    elif kwh <= 75:
        return (50 * 3.75) + (kwh - 50) * 4.19
    elif kwh <= 200:
        return (50 * 3.75) + (25 * 4.19) + (kwh - 75) * 5.72
    elif kwh <= 300:
        return (50 * 3.75) + (25 * 4.19) + (125 * 5.72) + (kwh - 200) * 6.00
    elif kwh <= 400:
        return (50 * 3.75) + (25 * 4.19) + (125 * 5.72) + (100 * 6.00) + (kwh - 300) * 6.34
    else:
        return (50 * 3.75) + (25 * 4.19) + (125 * 5.72) + (100 * 6.00) + (100 * 6.34) + (kwh - 400) * 9.94


# ------------- APIs -------------


@app.route('/api/live')
def api_live():
    try:
        voltage, current, power, switch = get_device_data()
        return jsonify({
            'switch': switch,
            'power': power,
            'voltage': voltage,
            'current': current
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/summary')
def api_summary():
    """Daily summary (today)."""
    today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    start_ts = int(today_start.timestamp())
    conn = sqlite3.connect(DB_PATH)

    # power is in W, taken every 15s -> energy (Ws) = sum(power)*15
    energy_ws = conn.execute(
        "SELECT SUM(power) * 15 FROM readings WHERE ts >= ?",
        (start_ts,)
    ).fetchone()[0] or 0
    energy_kwh = energy_ws / 3600 / 1000

    runtime_seconds = conn.execute(
        "SELECT COUNT(*) * 15 FROM readings WHERE ts >= ? AND power > 10",
        (start_ts,)
    ).fetchone()[0] or 0
    conn.close()

    return jsonify({
        'today_energy_kwh': round(energy_kwh, 2),
        'daily_runtime_seconds': runtime_seconds
    })


@app.route('/api/history')
def api_history():
    """Single day history (kept for compatibility)."""
    date_str = request.args.get('date')
    try:
        query_date = datetime.strptime(date_str, '%Y-%m-%d')
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid date format. Use YYYY-MM-DD."}), 400

    start_ts = int(query_date.timestamp())
    end_ts = int((query_date + timedelta(days=1)).timestamp())

    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute('''
        SELECT 
            (ts / 600) * 600 as interval_ts,
            AVG(power) as avg_power
        FROM readings
        WHERE ts >= ? AND ts < ?
        GROUP BY interval_ts
        ORDER BY interval_ts
    ''', (start_ts, end_ts)).fetchall()
    conn.close()

    return jsonify([{'x': r[0] * 1000, 'y': r[1]} for r in rows])


@app.route('/api/history_range_hourly')
def api_history_range_hourly():
    """
    Hourly average power for each day in [start, end].
    Returns: { "YYYY-MM-DD": [ {"hour": 0, "avg_power": ...}, ... ], ... }
    """
    start_date_str = request.args.get('start')
    end_date_str = request.args.get('end')

    try:
        start_dt = datetime.strptime(start_date_str, '%Y-%m-%d')
        end_dt = datetime.strptime(end_date_str, '%Y-%m-%d') + timedelta(days=1)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid date format. Use YYYY-MM-DD."}), 400

    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute('''
        SELECT 
            date(datetime(ts, 'unixepoch')) AS day,
            strftime('%H', datetime(ts, 'unixepoch')) AS hour,
            AVG(power) AS avg_power
        FROM readings
        WHERE ts >= ? AND ts < ?
        GROUP BY day, hour
        ORDER BY day, hour
    ''', (int(start_dt.timestamp()), int(end_dt.timestamp()))).fetchall()
    conn.close()

    grouped = {}
    for day, hour_str, avg_power in rows:
        if day not in grouped:
            grouped[day] = []
        grouped[day].append({
            'hour': int(hour_str),
            'avg_power': avg_power
        })

    return jsonify(grouped)


@app.route('/api/history_range_daily')
def api_history_range_daily():
    """
    Total kWh per day in [start, end].
    Returns: [ {"date": "YYYY-MM-DD", "kwh": value}, ... ]
    """
    start_date_str = request.args.get('start')
    end_date_str = request.args.get('end')

    try:
        start_dt = datetime.strptime(start_date_str, '%Y-%m-%d')
        end_dt = datetime.strptime(end_date_str, '%Y-%m-%d') + timedelta(days=1)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid date format. Use YYYY-MM-DD."}), 400

    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute('''
        SELECT 
            date(datetime(ts, 'unixepoch')) AS day,
            SUM(power) * 15.0 / 3600.0 / 1000.0 AS kwh
        FROM readings
        WHERE ts >= ? AND ts < ?
        GROUP BY day
        ORDER BY day
    ''', (int(start_dt.timestamp()), int(end_dt.timestamp()))).fetchall()
    conn.close()

    result = [{'date': day, 'kwh': kwh or 0.0} for day, kwh in rows]
    return jsonify(result)


@app.route('/api/monthly_bill')
def api_monthly_bill():
    """
    Monthly total kWh and bill.
    Query param: month=YYYY-MM (optional, defaults to current month)
    """
    month_str = request.args.get('month')

    if month_str:
        try:
            year, month = map(int, month_str.split('-'))
            month_start = datetime(year, month, 1)
        except Exception:
            return jsonify({"error": "Invalid month format. Use YYYY-MM."}), 400
    else:
        now = datetime.now()
        month_start = datetime(now.year, now.month, 1)

    # compute first day of next month
    if month_start.month == 12:
        next_month = datetime(month_start.year + 1, 1, 1)
    else:
        next_month = datetime(month_start.year, month_start.month + 1, 1)

    conn = sqlite3.connect(DB_PATH)
    energy_ws = conn.execute(
        "SELECT SUM(power) * 15 FROM readings WHERE ts >= ? AND ts < ?",
        (int(month_start.timestamp()), int(next_month.timestamp()))
    ).fetchone()[0] or 0
    conn.close()

    total_kwh = energy_ws / 3600 / 1000
    total_bill = calc_bill_bd(total_kwh)

    return jsonify({
        'month': month_start.strftime('%Y-%m'),
        'total_kwh': round(total_kwh, 2),
        'total_bill': round(total_bill, 2)
    })


@app.route('/api/bill')
def api_bill():
    """Manual bill calc from kWh (still available if you need it)."""
    try:
        kwh = float(request.args.get('kwh', 0))
    except ValueError:
        return jsonify({"error": "Invalid kWh"}), 400

    return jsonify({
        'kwh': kwh,
        'bill_taka': round(calc_bill_bd(kwh), 2)
    })


@app.route('/api/system')
def api_system():
    uptime_seconds = time.time() - start_time
    return jsonify({'uptime_seconds': uptime_seconds})


@app.route('/switch', methods=['POST'])
def switch_power():
    on = request.json.get('on', False)
    try:
        token = get_token()
        body = json.dumps({"commands": [{"code": "switch_1", "value": on}]})
        t, sig = sign('POST', f'/v1.0/devices/{DEVICE_ID}/commands', body, token)
        headers = {
            'client_id': ACCESS_ID,
            'access_token': token,
            'sign': sig,
            't': t,
            'sign_method': 'HMAC-SHA256',
            'Content-Type': 'application/json'
        }
        r = requests.post(BASE_URL + f'/v1.0/devices/{DEVICE_ID}/commands', headers=headers, data=body)
        r.raise_for_status()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/')
def index():
    return render_template('dashboard.html', device_id=DEVICE_ID)


if __name__ == '__main__':
    threading.Thread(target=collect_data_periodically, daemon=True).start()
    app.run(debug=False, host='0.0.0.0', port=5000)
