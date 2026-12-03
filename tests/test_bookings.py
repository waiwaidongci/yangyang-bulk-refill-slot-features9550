from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import bookings, workflow
from service.errors import ServiceError


class BookingFixture(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "bookings.sqlite3"
        self.app = Application(self.db_path, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)

    def tank(self, tank, slot, total, product=1, time=100):
        return self.app.dispatch("register-tank", {
            "tank": tank, "slot": slot, "total_ml": total,
            "product": product, "time": time,
        })[0]

    def order(self, order, quantity, preferences, product=1, time=200):
        return self.app.dispatch("place-waiting-order", {
            "order": order, "product": product, "quantity_ml": quantity,
            "preferences": preferences, "time": time,
        })[0]

    def plan(self, product=1):
        return self.app.dispatch("plan-tank-bookings", {"product": product})[0]


class SolverRanking(unittest.TestCase):
    def state(self, capacities, product=1):
        return {slot: bookings.TankState(f"tank-{slot}", slot, product, total, 0)
                for slot, total in capacities.items()}

    def queue(self, specs, product=1):
        return [{"order": name, "product": product, "quantity_ml": quantity,
                 "preferences": prefs, "position": i}
                for i, (name, quantity, prefs) in enumerate(specs)]

    def test_prefers_plan_that_seats_more_orders_over_better_individual_rank(self):
        # Greedily granting o1 its first slot leaves only one order seated;
        # shifting o1 to its second slot seats both orders.
        tanks = self.state({"a": 100, "b": 100})
        queue = self.queue([
            ("o1", 100, ["a", "b"]),
            ("o2", 100, ["a"]),
        ])
        plan = bookings.solve(queue, tanks)
        self.assertEqual(plan.seated, 2)
        self.assertEqual(plan.chosen["o1"]["slot"], "b")
        self.assertEqual(plan.chosen["o2"]["slot"], "a")

    def test_equal_counts_break_toward_earlier_waiting_order_rank(self):
        # Both plans seat one order. o1 is earlier in the queue, so it keeps
        # its preferred slot and o2 stays unseated.
        tanks = self.state({"a": 100})
        queue = self.queue([
            ("o1", 100, ["a"]),
            ("o2", 100, ["a"]),
        ])
        plan = bookings.solve(queue, tanks)
        self.assertEqual(plan.seated, 1)
        self.assertEqual(plan.signature, (0, bookings.UNPLACED))
        self.assertIn("o1", plan.chosen)
        self.assertNotIn("o2", plan.chosen)

    def test_whole_orders_only_partial_capacity_cannot_help(self):
        tanks = self.state({"a": 150})
        queue = self.queue([("o1", 100, ["a"])])
        plan = bookings.solve(queue, tanks)
        self.assertEqual(plan.seated, 1)
        # A 90 ml remainder cannot seat another 100 ml order.
        queue = self.queue([("o1", 100, ["a"]), ("o2", 100, ["a"])])
        plan = bookings.solve(queue, tanks)
        self.assertEqual(plan.seated, 1)
        self.assertEqual(plan.signature, (0, bookings.UNPLACED))

    def test_stopped_tank_is_excluded_from_planning(self):
        tanks = self.state({"a": 100})
        tanks["a"] = bookings.TankState("tank-a", "a", 1, 50, 80)  # reserved > total
        queue = self.queue([("o1", 50, ["a"])])
        plan = bookings.solve(queue, tanks)
        self.assertEqual(plan.seated, 0)
        self.assertEqual(plan.chosen, {})

    def test_orders_never_seat_tanks_serving_another_product(self):
        tanks = self.state({"a": 100}, product=2)  # tank serves product 2
        queue = self.queue([("o1", 50, ["a"])], product=1)  # order wants product 1
        plan = bookings.solve(queue, tanks)
        self.assertEqual(plan.seated, 0)
        self.assertEqual(plan.signature, (bookings.UNPLACED,))


class PlanningThroughApplication(BookingFixture):
    def test_reserved_capacity_is_deducted_before_scheduling_waiting_orders(self):
        self.tank("tank-a", "slot-a", 100)
        self.order("o1", 60, ["slot-a"])
        self.order("o2", 60, ["slot-a"])
        # Confirming o1 consumes 60 ml; only 40 ml remains, so o2 cannot seat.
        first, replayed = self.app.dispatch("confirm-booking", {
            "order": "o1", "slot": "slot-a", "quantity_ml": 60, "time": 300})
        self.assertFalse(replayed)
        self.assertTrue(first["inserted"])
        self.assertEqual(first["reserved_ml"], 60)
        result = self.plan()
        self.assertEqual((result["waiting"], result["seated"], result["unseated"]), (1, 0, 1))
        assignment = result["assignments"][0]
        self.assertEqual((assignment["order"], assignment["seated"]), ("o2", False))

    def test_plan_reports_original_recommendation_rank(self):
        self.tank("tank-a", "slot-a", 100)
        self.tank("tank-b", "slot-b", 100)
        self.order("o1", 100, ["slot-b", "slot-a"])
        result = self.plan()
        picked = result["assignments"][0]
        self.assertEqual((picked["slot"], picked["rank"], picked["tank"]),
                         ("slot-b", 0, "tank-b"))

    def test_unknown_preference_slot_is_rejected(self):
        self.tank("tank-a", "slot-a", 100)
        with self.assertRaises(ServiceError) as error:
            self.order("o1", 50, ["slot-zzz"])
        self.assertEqual(error.exception.code, "slot_unknown")

    def test_planning_and_confirmation_respect_product_boundary(self):
        self.tank("tank-a", "slot-a", 100, product=1)
        self.tank("tank-b", "slot-b", 100, product=2)
        # A product-1 order may list a product-2 slot among its preferences,
        # but planning must skip it and the order stays unseated.
        self.order("o1", 50, ["slot-b", "slot-a"], product=1)
        result = self.plan(product=1)
        self.assertEqual(result["seated"], 1)
        self.assertEqual(result["assignments"][0]["slot"], "slot-a")
        # Confirming directly against the wrong-product slot is rejected.
        with self.assertRaises(ServiceError) as error:
            self.app.dispatch("confirm-booking", {
                "order": "o1", "slot": "slot-b", "quantity_ml": 50, "time": 300})
        self.assertEqual(error.exception.code, "product_mismatch")

    def test_duplicate_tank_and_slot_bindings_conflict(self):
        self.tank("tank-a", "slot-a", 100)
        with self.assertRaises(ServiceError):
            self.tank("tank-a", "slot-b", 100)
        with self.assertRaises(ServiceError):
            self.tank("tank-b", "slot-a", 100)

    def test_empty_queue_plan_is_a_valid_noop(self):
        self.tank("tank-a", "slot-a", 100)
        result = self.plan()
        self.assertEqual((result["waiting"], result["seated"], result["unseated"]), (0, 0, 0))
        self.assertEqual(result["assignments"], [])
        self.assertEqual(result["stopped_slots"], [])

    def test_zeroed_tank_rejects_until_restocked(self):
        self.tank("tank-a", "slot-a", 100)
        zeroed, _ = self.app.dispatch("stocktake-tank", {
            "event": "zero", "tank": "tank-a", "total_ml": 0, "time": 200})
        # Nothing reserved yet, so total 0 is not a shortage and the tank is not stopped.
        self.assertFalse(zeroed["stopped"])
        self.assertEqual(zeroed["shortage_ml"], 0)
        self.order("o1", 10, ["slot-a"])
        self.assertEqual(self.plan()["seated"], 0)
        self.app.dispatch("stocktake-tank", {
            "event": "refill", "tank": "tank-a", "total_ml": 100, "time": 250})
        self.assertEqual(self.plan()["seated"], 1)


class ConfirmationAndStocktake(BookingFixture):
    def test_confirmation_retry_does_not_deduct_twice(self):
        self.tank("tank-a", "slot-a", 100)
        self.order("o1", 60, ["slot-a"])
        payload = {"order": "o1", "slot": "slot-a", "quantity_ml": 60, "time": 300}
        first, first_replay = self.app.dispatch("confirm-booking", payload, "confirm-1")
        second, second_replay = self.app.dispatch("confirm-booking", payload, "confirm-1")
        self.assertFalse(first_replay)
        self.assertTrue(second_replay)
        self.assertTrue(first["inserted"])
        # The replay returns the originally stored response body unchanged.
        self.assertTrue(second["inserted"])
        self.assertEqual(second["reserved_ml"], 60)
        with self.app.storage.connection() as db:
            rows = db.execute("SELECT count(*) AS n FROM tank_reservation").fetchone()["n"]
        self.assertEqual(rows, 1)

    def test_retry_without_idempotency_key_still_deducts_once(self):
        self.tank("tank-a", "slot-a", 100)
        self.order("o1", 60, ["slot-a"])
        payload = {"order": "o1", "slot": "slot-a", "quantity_ml": 60, "time": 300}
        first, _ = self.app.dispatch("confirm-booking", payload)
        second, _ = self.app.dispatch("confirm-booking", payload)
        self.assertTrue(first["inserted"])
        self.assertFalse(second["inserted"])
        self.assertEqual(second["reserved_ml"], 60)

    def test_late_stocktake_below_reserved_keeps_bookings_and_stops_tank(self):
        self.tank("tank-a", "slot-a", 100)
        self.order("o1", 80, ["slot-a"])
        self.app.dispatch("confirm-booking", {
            "order": "o1", "slot": "slot-a", "quantity_ml": 80, "time": 300})
        result, _ = self.app.dispatch("stocktake-tank", {
            "event": "count-1", "tank": "tank-a", "total_ml": 50, "time": 400})
        self.assertTrue(result["inserted"])
        self.assertTrue(result["stopped"])
        self.assertEqual(result["shortage_ml"], 30)
        inspect = self.app.dispatch("inspect-tank", {"tank": "tank-a"})[0]
        self.assertEqual((inspect["total_ml"], inspect["reserved_ml"],
                          inspect["available_ml"], inspect["shortage_ml"], inspect["stopped"]),
                         (50, 80, -30, 30, True))
        listing = self.app.dispatch("list-tank-bookings", {"tank": "tank-a"})[0]
        self.assertEqual([item["order"] for item in listing["bookings"]], ["o1"])
        # A stopped tank cannot take new bookings and disappears from plans.
        self.order("o2", 10, ["slot-a"])
        self.assertEqual(self.plan()["stopped_slots"], ["slot-a"])
        with self.assertRaises(ServiceError) as error:
            self.app.dispatch("confirm-booking", {
                "order": "o2", "slot": "slot-a", "quantity_ml": 10, "time": 500})
        self.assertEqual(error.exception.code, "tank_stopped")

    def test_stocktake_replenishment_reopens_tank(self):
        self.tank("tank-a", "slot-a", 100)
        self.order("o1", 80, ["slot-a"])
        self.app.dispatch("confirm-booking", {
            "order": "o1", "slot": "slot-a", "quantity_ml": 80, "time": 300})
        self.app.dispatch("stocktake-tank", {
            "event": "low", "tank": "tank-a", "total_ml": 50, "time": 400})
        restored, _ = self.app.dispatch("stocktake-tank", {
            "event": "refill", "tank": "tank-a", "total_ml": 200, "time": 450})
        self.assertFalse(restored["stopped"])
        self.assertEqual(restored["shortage_ml"], 0)
        self.assertEqual(restored["available_ml"], 120)

    def test_stocktake_event_is_idempotent_and_conflict_checked(self):
        self.tank("tank-a", "slot-a", 100)
        payload = {"event": "count-1", "tank": "tank-a", "total_ml": 90, "time": 400}
        first, _ = self.app.dispatch("stocktake-tank", payload)
        replay, _ = self.app.dispatch("stocktake-tank", payload)
        self.assertTrue(first["inserted"])
        self.assertFalse(replay["inserted"])
        with self.assertRaises(ServiceError) as error:
            self.app.dispatch("stocktake-tank", payload | {"total_ml": 80})
        self.assertEqual(error.exception.code, "event_changed")

    def test_confirmation_rejects_overbooking_unpreferred_and_changed_quantity(self):
        self.tank("tank-a", "slot-a", 100)
        self.tank("tank-b", "slot-b", 100)
        self.order("o1", 60, ["slot-a"])
        with self.assertRaises(ServiceError) as error:
            self.app.dispatch("confirm-booking", {
                "order": "o1", "slot": "slot-b", "quantity_ml": 60, "time": 300})
        self.assertEqual(error.exception.code, "slot_not_preferred")
        with self.assertRaises(ServiceError) as error:
            self.app.dispatch("confirm-booking", {
                "order": "o1", "slot": "slot-a", "quantity_ml": 61, "time": 300})
        self.assertEqual(error.exception.code, "quantity_changed")
        self.app.dispatch("confirm-booking", {
            "order": "o1", "slot": "slot-a", "quantity_ml": 60, "time": 300})
        self.order("o2", 50, ["slot-a"])
        with self.assertRaises(ServiceError) as error:
            self.app.dispatch("confirm-booking", {
                "order": "o2", "slot": "slot-a", "quantity_ml": 50, "time": 310})
        self.assertEqual(error.exception.code, "capacity_exhausted")

    def test_confirmation_for_unknown_order_is_not_found(self):
        self.tank("tank-a", "slot-a", 100)
        with self.assertRaises(ServiceError) as error:
            self.app.dispatch("confirm-booking", {
                "order": "ghost", "slot": "slot-a", "quantity_ml": 10, "time": 300})
        self.assertEqual(error.exception.status, 404)


class ConcurrencyContracts(BookingFixture):
    def test_parallel_confirmations_serialize_and_never_oversell(self):
        self.tank("tank-a", "slot-a", 100)
        for i in range(4):
            self.order(f"o{i}", 40, ["slot-a"], time=200 + i)
        payloads = [{"order": f"o{i}", "slot": "slot-a", "quantity_ml": 40,
                     "time": 300 + i} for i in range(4)]

        def send(item):
            index, payload = item
            try:
                result, _ = self.app.dispatch("confirm-booking", payload, f"confirm-{index}")
                return ("ok", result["inserted"])
            except ServiceError as exc:
                return (exc.code, False)

        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(send, enumerate(payloads)))
        accepted = [code for code, _ in outcomes if code == "ok"]
        rejected = [code for code, _ in outcomes if code != "ok"]
        self.assertEqual(len(accepted), 2)  # 2 x 40 ml fit in 100 ml
        self.assertTrue(rejected)
        self.assertTrue(all(code == "capacity_exhausted" for code in rejected))
        inspect = self.app.dispatch("inspect-tank", {"tank": "tank-a"})[0]
        self.assertEqual(inspect["reserved_ml"], 80)
        self.assertFalse(inspect["stopped"])

    def test_confirmation_and_stocktake_serialize_without_overselling(self):
        from threading import Barrier
        self.tank("tank-a", "slot-a", 100)
        self.order("o1", 80, ["slot-a"])
        start = Barrier(2)

        def stocktake():
            start.wait()
            result, _ = self.app.dispatch("stocktake-tank", {
                "event": "early-low", "tank": "tank-a", "total_ml": 50, "time": 290})
            return result

        def confirm():
            start.wait()
            try:
                self.app.dispatch("confirm-booking", {
                    "order": "o1", "slot": "slot-a", "quantity_ml": 80, "time": 300})
                return "confirmed"
            except ServiceError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(stocktake), pool.submit(confirm)]
            stock, confirmation = [job.result() for job in jobs]

        inspect = self.app.dispatch("inspect-tank", {"tank": "tank-a"})[0]
        self.assertEqual(inspect["total_ml"], 50)
        if confirmation == "confirmed":
            # Confirmation booked first: the late stocktake then stops the tank
            # but the original reservation is retained and shortage is readable.
            self.assertEqual(inspect["reserved_ml"], 80)
            self.assertEqual((inspect["stopped"], inspect["shortage_ml"]), (True, 30))
            self.assertTrue(stock["stopped"])
        else:
            # Stocktake booked first: only 50 ml remains, so the 80 ml booking
            # is refused and nothing is reserved.
            self.assertEqual(confirmation, "capacity_exhausted")
            self.assertEqual(inspect["reserved_ml"], 0)
            self.assertFalse(inspect["stopped"])

    def test_reservation_then_late_stocktake_deterministically_stops_tank(self):
        self.tank("tank-a", "slot-a", 100)
        self.order("o1", 80, ["slot-a"])
        # The reservation is committed before the stocktake is even requested.
        confirmed, _ = self.app.dispatch("confirm-booking", {
            "order": "o1", "slot": "slot-a", "quantity_ml": 80, "time": 300})
        self.assertEqual(confirmed["reserved_ml"], 80)
        stock, _ = self.app.dispatch("stocktake-tank", {
            "event": "late-low", "tank": "tank-a", "total_ml": 50, "time": 400})
        self.assertTrue(stock["stopped"])
        self.assertEqual(stock["shortage_ml"], 30)
        # The original reservation survives; only new bookings are blocked.
        listing = self.app.dispatch("list-tank-bookings", {"tank": "tank-a"})[0]
        self.assertEqual([b["order"] for b in listing["bookings"]], ["o1"])


if __name__ == "__main__":
    unittest.main()
