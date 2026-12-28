import sqlite3, unittest, radar

def offer(**k):
    return {**dict(supplier_name="Ving", hotel_name="A", country_name="Grekland", country_code="GR", destination_name="Kos",
        departure_date="2027-05-10T08:00:00Z", number_of_nights=7, origin_airport_code="MMX", total_price=10000, currency="SEK",
        rating=4, guest_rating=9.0, features=[], room_type="Dubbelrum, Frukost", temp_air_day=25, distance_beach=100,
        url="https://x/hotel/1/2/hotel?offer_id=abc"), **k}

class T(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:"); self.db.executescript(radar.SCHEMA)
        self.db.execute("INSERT INTO runs(id,started,status) VALUES(1,'2027-01-01T00:00','ok')")
    def test_windows_cover_may_once(self):
        w = list(radar.windows("2027-05-01", "2027-05-31"))
        self.assertEqual(sum((b - a).days + 1 for a, b in w), 31)
    def test_excluded_and_out_of_range(self):
        self.assertTrue(radar.valid(offer()))
        for k in (dict(country_code="TR"), dict(country_code="EG"), dict(number_of_nights=15), dict(departure_date="2027-06-01T00:00:00Z"), dict(origin_airport_code="ARN")):
            self.assertFalse(radar.valid(offer(**k)))
    def test_board(self):
        self.assertEqual([radar.board(s) for s in ("Rum, All Inclusive", "Rum, Inga måltider", "Værelse, Morgenmad", "Rum", "Studio, Uden forplejning", "Rum, Allt inkluderat")],
                         ["all inclusive", "ingen mat", "frukost", "okänt", "ingen mat", "all inclusive"])
    def test_same_week_is_same_trip(self):
        a = offer(departure_date="2027-05-08T08:00:00Z"); b = offer(departure_date="2027-05-14T08:00:00Z", number_of_nights=8, supplier_name="TUI")
        self.assertEqual(radar.trip_key("SE", a), radar.trip_key("SE", b))
        self.assertNotEqual(radar.trip_key("SE", a), radar.trip_key("SE", offer(departure_date="2027-05-15T08:00:00Z")))
        self.assertNotEqual(radar.trip_key("SE", a), radar.trip_key("SE", offer(departure_date="2027-05-08T08:00:00Z", number_of_nights=14)))
    def test_only_price_changes_are_stored(self):
        for run, p in ((1, 10000), (2, 10000), (3, 9000), (4, 10000)):
            if run > 1: self.db.execute("INSERT INTO runs(id,started,status) VALUES(?,?,'ok')", (run, f"2027-01-0{run}T00:00"))
            radar.save(self.db, run, "SE", [offer(total_price=p + 500), offer(total_price=p)])
        self.assertEqual(self.db.execute("SELECT run_id,price FROM prices").fetchall(), [(1, 10000), (3, 9000), (4, 10000)])
        self.assertEqual(self.db.execute("SELECT price,first_run,last_run FROM trips").fetchall(), [(10000, 1, 4)])
    def test_trips_missing_from_latest_run_are_hidden(self):
        radar.save(self.db, 1, "SE", [offer(url=f"https://x/hotel/{i}/2/h") for i in range(15)])
        self.db.execute("INSERT INTO runs(id,started,status) VALUES(2,'2027-01-02T00:00','ok')")
        self.assertEqual(radar.rank(self.db)[1], [])
    def test_rank_skips_hotels_far_from_beach(self):
        radar.save(self.db, 1, "SE", [offer(hotel_name=f"H{i}", url=f"https://x/hotel/{i}/2/h", distance_beach=9000) for i in range(15)])
        self.assertEqual(radar.rank(self.db)[1], [])
    def test_expensive_flights_from_other_airport_do_not_create_deals(self):
        rows = [offer(hotel_name=f"M{i}", url=f"https://x/hotel/{i}/2/h", total_price=40000) for i in range(40)]
        rows += [offer(hotel_name=f"C{i}", url=f"https://x/hotel/{i+50}/2/h", origin_airport_code="CPH") for i in range(15)]
        radar.save(self.db, 1, "SE", rows)
        self.assertTrue(all(abs(r["discount"]) < .01 for r in radar.rank(self.db)[1]))
    def test_shared_bathroom_is_skipped(self):
        radar.save(self.db, 1, "SE", [offer(hotel_name=f"H{i}", url=f"https://x/hotel/{i}/2/h", room_type="Rum med delat badrum, Frukost") for i in range(15)])
        self.assertEqual(radar.rank(self.db)[1], [])
    def test_only_emirates_start_in_april(self):
        april = dict(departure_date="2027-04-10T08:00:00Z")
        self.assertTrue(radar.valid(offer(country_code="AE", **april)))
        self.assertFalse(radar.valid(offer(**april)))
        self.assertFalse(radar.valid(offer(country_code="AE", departure_date="2027-03-31T08:00:00Z")))
        w = radar.country_windows("AE")
        self.assertEqual(sum((b - a).days + 1 for a, b in w), 61)
        self.assertEqual(w[-5:], radar.country_windows("GR"))
        self.assertEqual(radar.cell(offer(country_code="AE", **april))[0], "2027-04-08")
    def test_emirates_may_be_hot_but_others_may_not(self):
        for cc, n in (("AE", 6), ("GR", 0)):
            db = sqlite3.connect(":memory:"); db.executescript(radar.SCHEMA)
            db.execute("INSERT INTO runs(id,started,status) VALUES(1,'2027-01-01T00:00','ok')")
            count = 6 if cc == "AE" else 15
            radar.save(db, 1, "DK", [offer(country_code=cc, temp_air_day=37, hotel_name=f"H{i}", url=f"https://x/hotel/{i}/2/h") for i in range(count)])
            self.assertEqual(len(radar.rank(db)[1]), n)
    def test_rank_finds_cheap_hotel(self):
        rows = [offer(hotel_name=f"H{i}", url=f"https://x/hotel/{i}/2/h", total_price=10000) for i in range(15)]
        rows.append(offer(hotel_name="Fynd", url="https://x/hotel/99/2/h", total_price=6000))
        radar.save(self.db, 1, "SE", rows)
        _, top = radar.rank(self.db)
        self.assertEqual(top[0]["hotel"], "Fynd"); self.assertAlmostEqual(top[0]["discount"], .4)
if __name__ == "__main__":
    unittest.main()
