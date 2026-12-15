"""Fill a database with synthetic readings for trying the page.

    python3 tests/demo_data.py /tmp/hl-demo.db

Writes ~400 days ending now for location "bucket": a desiccant cycle that
slowly rises and resets, battery drain and recharge, a 2-day outage (to show
the line break) and a few readings with a dropped value. Never point this at
the real database.
"""

import math
import os
import random
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import db  # noqa: E402
from readings import Reading  # noqa: E402


def generate(now, days=400, seed=7):
    rng = random.Random(seed)
    start = now - days * 86400
    outage = (now - 18 * 86400, now - 16 * 86400)
    t = start
    humidity, battery = 9.0, 100.0
    while t <= now:
        if not outage[0] <= t < outage[1]:
            humidity += rng.uniform(-0.05, 0.12)
            if humidity > 19.5 or rng.random() < 0.0008:
                humidity = 8.5 + rng.uniform(0, 1)  # desiccant replaced
            battery -= rng.uniform(0.0, 0.08)
            if battery < 25:
                battery = 100.0  # recharged
            temperature = 21 + 2 * math.sin(t / 86400 * 2 * math.pi) + rng.uniform(-0.3, 0.3)
            voltage = 3.3 + 0.9 * battery / 100
            r = Reading("bucket", int(t), round(temperature, 2), round(humidity, 2),
                        round(battery, 1), round(voltage, 2))
            if rng.random() < 0.003:
                r = r._replace(humidity=None)  # a dropped value, as after a nan
            yield r
        interval = 1800 if humidity >= 15 else 3600 * rng.choice([1, 3, 6])
        t += interval


def main():
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    path = sys.argv[1]
    db.init_db(path)
    conn = db.connect(path)
    n = 0
    try:
        for r in generate(int(time.time())):
            n += db.insert_reading(conn, r)
    finally:
        conn.close()
    print(f"Inserted {n} demo readings into {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
