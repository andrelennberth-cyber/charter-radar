import datetime as dt, sqlite3, unittest
from unittest import mock
import mejl, radar
from test_radar import offer

START = dt.datetime(2027, 1, 1, 8, tzinfo=dt.timezone.utc)

class T(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:"); self.db.executescript(radar.SCHEMA + mejl.SCHEMA)
    def runs(self, prices, days=1):
        """Hotell X följer prislistan, 15 andra kostar alltid 10 000 kr."""
        for i, p in enumerate(prices, 1):
            self.db.row_factory = None
            self.db.execute("INSERT INTO runs(id,started,status,sek_per_dkk) VALUES(?,?,'ok',1.5)", (i, (START + dt.timedelta(days=days * i)).isoformat()))
            radar.save(self.db, i, "SE", [offer(hotel_name=f"H{n}", url=f"https://x/hotel/{n}/2/h") for n in range(15)]
                       + ([offer(hotel_name="X <b>", url="https://x/hotel/99/2/h", total_price=p)] if p else []))
        run, trips = radar.rank(self.db)
        return run, trips, [t["hotel"] for t in mejl.find_alerts(self.db, run, trips)]
    def test_clear_drop_alerts(self):
        self.assertEqual(self.runs([10000, 10000, 10000, 10000, 8000])[2], ["X <b>"])
    def test_always_cheap_does_not_alert(self):
        self.assertEqual(self.runs([6000] * 6)[2], [])
    def test_small_drop_does_not_alert(self):
        self.assertEqual(self.runs([9000, 9000, 9000, 9000, 8400])[2], [])
    def test_drop_to_normal_price_does_not_alert(self):
        self.assertEqual(self.runs([14000, 14000, 14000, 14000, 10000])[2], [])
    def test_too_little_history_does_not_alert(self):
        self.assertEqual(self.runs([10000, 10000, 8000])[2], [])
    def test_not_lowest_does_not_alert(self):
        self.assertEqual(self.runs([10000, 7000, 10000, 10000, 10000, 8000])[2], [])
    def test_same_price_alerts_once_but_new_low_alerts_again(self):
        run, trips, hits = self.runs([10000, 10000, 10000, 10000, 8000])
        tid = next(t["id"] for t in trips if t["hotel"] == "X <b>")
        self.db.execute("INSERT INTO alerts VALUES(?,?,8000)", (tid, "2027-01-06"))
        self.assertEqual(mejl.find_alerts(self.db, run, trips), [])
        self.db.execute("UPDATE alerts SET price=9000")
        self.assertEqual(len(mejl.find_alerts(self.db, run, trips)), 1)
    def test_mail_is_escaped_and_complete(self):
        run, trips, _ = self.runs([10000, 10000, 10000, 10000, 8000])
        m = mejl.alert_mail(mejl.find_alerts(self.db, run, trips))
        html, text = m.get_body(("html",)).get_content(), m.get_body(("plain",)).get_content()
        self.assertIn("X &lt;b&gt;", html); self.assertNotIn("X <b>", html)
        for s in ("8 000 kr", "20 % under resans vanliga pris (10 000 kr)", "20 % under liknande resor"):
            self.assertIn(s, text)
    def test_weekly_lists_drops(self):
        run, trips, _ = self.runs([10000] * 8 + [8000])
        self.assertEqual([t["hotel"] for t in mejl.movers(self.db, run, trips)], ["X <b>"])
        self.assertIn("Fem bästa", mejl.weekly(self.db, run, trips).get_body(("plain",)).get_content())
    def test_no_weekly_drops_before_a_week_has_passed(self):
        run, trips, _ = self.runs([10000, 10000, 8000])
        self.assertEqual(mejl.movers(self.db, run, trips), [])
    def test_price_is_rechecked(self):
        t = next(t for t in self.runs([10000] * 4 + [8000])[1] if t["hotel"] == "X <b>")
        for price, ok in ((8000, True), (9000, False)):
            body = '{"results":[{"url":"https://x/hotel/99/2/h","total_price":%d}]}' % price
            with mock.patch.object(radar, "get", return_value=body): self.assertEqual(mejl.still_available(t), ok)
        with mock.patch.object(radar, "get", side_effect=OSError): self.assertFalse(mejl.still_available(t))
    def test_test_mail_to_others_skips_sender(self):
        env = dict(MAIL_FROM="a@x.se", MAIL_TO="A@x.se, b@x.se", MAIL_APP_PASSWORD="x")
        for to, ok in ((env["MAIL_TO"], True), ("a@x.se", False)):
            with mock.patch.dict("os.environ", {**env, "MAIL_TO": to}), mock.patch.object(radar, "DB", ":memory:"), \
                 mock.patch.object(radar, "rank", return_value=({"id": 1}, [])), mock.patch.object(mejl, "weekly"), mock.patch.object(mejl, "send") as s:
                if ok:
                    mejl.main("test-ovriga"); self.assertEqual(s.call_args[0][1], ["b@x.se"])
                else:
                    self.assertRaises(SystemExit, mejl.main, "test-ovriga"); s.assert_not_called()
    def test_nothing_is_sent_without_credentials(self):
        with mock.patch.dict("os.environ", {}, clear=True), mock.patch.object(radar, "DB", ":memory:"), \
             mock.patch.object(radar, "rank", return_value=({"id": 1}, [])), mock.patch.object(mejl, "send") as s:
            mejl.main()
            s.assert_not_called()

if __name__ == "__main__":
    unittest.main()
