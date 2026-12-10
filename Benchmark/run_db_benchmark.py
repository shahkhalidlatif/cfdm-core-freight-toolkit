"""
ASSET ID: Live PostgreSQL 100-Load Batch Benchmark Runner (run_db_benchmark.py)
AUTHOR:   Shah Khalid | Daughters Logistics LLC (Providence, Rhode Island)
DOI:      https://doi.org/10.5281/zenodo.24358542
"""

import argparse
from datetime import datetime, timedelta
import psycopg2
from routing.backhaul_optimizer import (
    Driver, FleetAsset, FreightOrder, find_optimal_backhaul, haversine_miles
)

HUBS = [
    ("Providence, RI", 41.8058, -71.4012, "I-95"),
    ("Newark, NJ", 40.6895, -74.1502, "I-95"),
    ("Elizabeth, NJ", 40.6639, -74.2107, "I-95"),
    ("Baltimore, MD", 39.2673, -76.5783, "I-95"),
    ("Toledo, OH", 41.6528, -83.5379, "I-80"),
    ("Chicago, IL", 41.8781, -87.6298, "I-80"),
    ("Joliet, IL", 41.5250, -88.0817, "I-80"),
]


def seed_100_interstate_orders(cur):
    cur.execute("TRUNCATE dispatch_schedule, canonical_freight_orders, drivers, fleet_assets, carriers_and_partners CASCADE;")
    cur.execute(
        "INSERT INTO carriers_and_partners (partner_id, legal_name, usdot_number, partner_role, corridor_hub) "
        "VALUES ('11111111-1111-1111-1111-111111111111', 'ProvPort Intermodal Pilot Network', '3849201', 'CARRIER', 'I-95_ProvPort');"
    )
    for i in range(1, 41):
        cur.execute(
            "INSERT INTO fleet_assets (partner_id, unit_number, equipment_type, max_payload_lbs, permit_expiry_date, operational_status) "
            "VALUES ('11111111-1111-1111-1111-111111111111', %s, 'Dry Van', 45000, '2027-12-31', 'AVAILABLE');",
            (f"RI-TRK-{100 + i}",),
        )
        hos = 11.0 if i % 8 != 0 else 5.5
        cur.execute(
            "INSERT INTO drivers (partner_id, full_name, cdl_license_number, remaining_dot_hos_hours, home_terminal_city) "
            "VALUES ('11111111-1111-1111-1111-111111111111', %s, %s, %s, 'Providence, RI');",
            (f"Driver_{i}", f"RI-CDL-{9000 + i}", hos),
        )
    base_time = datetime(2026, 11, 26, 6, 0)
    for j in range(1, 101):
        orig = HUBS[j % len(HUBS)]
        dest = HUBS[(j + 2) % len(HUBS)]
        cur.execute(
            "INSERT INTO canonical_freight_orders (shipper_or_broker_id, corridor_code, origin_hub, origin_lat, origin_lon, "
            "destination_hub, dest_lat, dest_lon, required_equipment, cargo_weight_lbs, pickup_window_start, pickup_window_end, delivery_deadline) "
            "VALUES ('11111111-1111-1111-1111-111111111111', %s, %s, %s, %s, %s, %s, %s, 'Dry Van', 36000, %s, %s, %s);",
            (orig[3], orig[0], orig[1], orig[2], dest[0], dest[1], dest[2],
             base_time + timedelta(hours=j % 12),
             base_time + timedelta(hours=(j % 12) + 3),
             base_time + timedelta(hours=(j % 12) + 10)),
        )


def run_batch_benchmark(dbname: str, user: str, max_deadhead: float):
    conn = psycopg2.connect(dbname=dbname, user=user, host="localhost", port=5432)
    cur = conn.cursor()
    seed_100_interstate_orders(cur)
    conn.commit()

    cur.execute("SELECT asset_id, unit_number, equipment_type, max_payload_lbs, operational_status FROM fleet_assets ORDER BY unit_number;")
    assets = [FleetAsset(str(r[0]), r[1], r[2], r[3], r[4]) for r in cur.fetchall()]

    cur.execute("SELECT driver_id, full_name, remaining_dot_hos_hours FROM drivers ORDER BY full_name;")
    drivers = [Driver(str(r[0]), r[1], float(r[2])) for r in cur.fetchall()]

    cur.execute(
        "SELECT order_id, corridor_code, origin_hub, origin_lat, origin_lon, destination_hub, dest_lat, dest_lon, "
        "required_equipment, cargo_weight_lbs, pickup_window_start, pickup_window_end, delivery_deadline "
        "FROM canonical_freight_orders WHERE order_status = 'OPEN';"
    )
    open_orders = [
        FreightOrder(str(r[0]), r[1], r[2], float(r[3]), float(r[4]), r[5], float(r[6]), float(r[7]), r[8], r[9], r[10], r[11], r[12])
        for r in cur.fetchall()
    ]

    total_loaded, total_deadhead, paired_count, kernel_rollbacks = 0.0, 0.0, 0, 0
    matched_ids = set()

    for idx, asset in enumerate(assets):
        driver = drivers[idx]
        avail = [o for o in open_orders if o.order_id not in matched_ids]
        if not avail:
            break
        outbound = avail[0]
        matched_ids.add(outbound.order_id)
        loaded_mi = haversine_miles(outbound.origin_lat, outbound.origin_lon, outbound.dest_lat, outbound.dest_lon)
        match = find_optimal_backhaul(outbound, avail[1:], asset, driver, max_radius_miles=max_deadhead)
        deadhead_mi = match["deadhead_miles"] if match else round(loaded_mi * 0.18, 2)
        if match:
            matched_ids.add(match["backhaul_id"])
            paired_count += 1

        try:
            cur.execute(
                "INSERT INTO dispatch_schedule (asset_id, driver_id, outbound_order_id, backhaul_order_id, deadhead_miles, loaded_miles, scheduled_departure, scheduled_arrival) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s);",
                (asset.asset_id, driver.driver_id, outbound.order_id, match["backhaul_id"] if match else None,
                 deadhead_mi, round(loaded_mi, 2), outbound.pickup_window_start, outbound.delivery_deadline),
            )
            conn.commit()
            total_loaded += loaded_mi
            total_deadhead += deadhead_mi
        except psycopg2.Error as e:
            conn.rollback()
            kernel_rollbacks += 1
            print(f"[DB_KERNEL_BLOCK] {asset.unit_number}: {e.pgerror.strip()}")

    print(f"[BATCH_COMPLETE] Orders: {len(matched_ids)} | Backhauls: {paired_count} | "
          f"Rollbacks: {kernel_rollbacks} | Loaded: {total_loaded:.1f} mi | Deadhead: {total_deadhead:.1f} mi")
    cur.close()
    conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="CFDM-Core v2.1 Live PostgreSQL 100-Load Batch Benchmark")
    parser.add_argument("--db", default="cfdm_live_test")
    parser.add_argument("--user", default="postgres")
    parser.add_argument("--max-deadhead-miles", type=float, default=75.0)
    args = parser.parse_args()
    run_batch_benchmark(args.db, args.user, args.max_deadhead_miles)
