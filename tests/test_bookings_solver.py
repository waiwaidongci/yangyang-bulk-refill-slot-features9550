import itertools
import unittest

from service.domain import bookings


def brute_force(queue, tanks):
    """Exhaustive optimum, used only as an oracle for small instances."""
    slots = [slot for slot, state in tanks.items() if not state.stopped]
    best = None
    for choices in itertools.product(range(-1, len(slots)), repeat=len(queue)):
        remaining = {slot: tanks[slot].available for slot in slots}
        ranks = []
        valid = True
        for order, choice in zip(queue, choices):
            if choice == -1:
                ranks.append(bookings.UNPLACED)
                continue
            slot = slots[choice]
            if slot not in order["preferences"] or remaining[slot] < order["quantity_ml"]:
                valid = False
                break
            rank = order["preferences"].index(slot)
            remaining[slot] -= order["quantity_ml"]
            ranks.append(rank)
        if not valid:
            continue
        unseated = sum(1 for rank in ranks if rank == bookings.UNPLACED)
        objective = (unseated, tuple(ranks))
        if best is None or objective < best:
            best = objective
    unseated, signature = best
    chosen = {}
    for order, rank in zip(queue, signature):
        if rank != bookings.UNPLACED:
            chosen[order["order"]] = {"slot": order["preferences"][rank], "rank": rank}
    return bookings.Plan(chosen, len(queue) - unseated, signature)


def make_instance(rng, n_orders, n_slots):
    slot_names = [f"s{j}" for j in range(n_slots)]
    tanks = {}
    for j, slot in enumerate(slot_names):
        total = rng(1, 4) * 50  # 50..200 ml
        tanks[slot] = bookings.TankState(f"t{j}", slot, 1, total, 0)
    queue = []
    for i in range(n_orders):
        width = rng(1, n_slots)
        prefs = []
        candidates = list(slot_names)
        for _ in range(width):
            pick = candidates.pop(rng(0, len(candidates) - 1))
            prefs.append(pick)
        queue.append({"order": f"o{i}", "product": 1, "quantity_ml": rng(1, 3) * 50,
                      "preferences": prefs, "position": i})
    return queue, tanks


class DeterministicRng:
    """Tiny deterministic generator so the check is reproducible without random."""

    def __init__(self, seed):
        self.state = seed & 0xFFFFFFFF

    def __call__(self, low, high):
        # xorshift32
        x = self.state
        x ^= (x << 13) & 0xFFFFFFFF
        x ^= x >> 17
        x ^= (x << 5) & 0xFFFFFFFF
        self.state = x & 0xFFFFFFFF
        return low + self.state % (high - low + 1)


class SolverMatchesBruteForce(unittest.TestCase):
    def test_exhaustive_small_instances(self):
        rng = DeterministicRng(0x5EED)
        for case in range(400):
            n_slots = rng(1, 4)
            n_orders = rng(1, 6)
            queue, tanks = make_instance(rng, n_orders, n_slots)
            expected = brute_force(queue, tanks)
            actual = bookings.solve(queue, tanks)
            self.assertEqual(
                actual.seated, expected.seated,
                f"case {case}: seated mismatch queue={queue} tanks={tanks}",
            )
            self.assertEqual(
                actual.signature, expected.signature,
                f"case {case}: tie-break rank mismatch queue={queue}",
            )
            self.assertEqual(actual.chosen, expected.chosen, f"case {case}: assignment mismatch")

    def test_stopped_tanks_ignored_against_oracle(self):
        rng = DeterministicRng(0x1234)
        for case in range(100):
            n_slots = rng(2, 4)
            n_orders = rng(1, 5)
            queue, tanks = make_instance(rng, n_orders, n_slots)
            # Force one tank into a stopped (over-reserved) state.
            victim = f"s{rng(0, n_slots - 1)}"
            base = tanks[victim]
            tanks[victim] = bookings.TankState(
                base.tank, base.slot, base.product, base.total, base.total + 50)
            expected = brute_force(queue, tanks)
            actual = bookings.solve(queue, tanks)
            self.assertEqual(actual.signature, expected.signature, f"case {case}")


if __name__ == "__main__":
    unittest.main()
