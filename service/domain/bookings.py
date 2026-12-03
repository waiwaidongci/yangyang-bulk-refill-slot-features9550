"""Tank material bookings across dispensing slots.

A single material tank serves one dispensing slot and can be reserved by many
bookings.  Waiting orders each carry an ordered list of slot preferences (the
original recommendation ranking).  A planning run assigns as many waiting
orders as possible; when several plans seat the same number of orders, the tie
is broken in waiting order by each order's original recommendation rank.

Late stocktakes may lower a tank below its already reserved amount.  Existing
reservations are always honoured: the tank is then flagged as stopped for new
recommendations and its shortage stays readable.  Confirmation and stocktake
writes serialize through one immediate transaction, so they are ordered by the
moment they were booked, and a confirmation retry never deducts twice.
"""
from dataclasses import dataclass

from ..codec import payload_hash
from ..errors import ServiceError
from .revisions import identifier, number

# Unplaced orders carry a rank worse than every real preference position.
UNPLACED = 1 << 30
MAX_SLOTS = 20
MAX_ORDERS = 60
MAX_NOTE = 200


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS material_tank (
            tank TEXT PRIMARY KEY,
            slot TEXT NOT NULL UNIQUE,
            total_ml INTEGER NOT NULL,
            product INTEGER NOT NULL,
            note TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS tank_stocktake (
            event TEXT PRIMARY KEY,
            tank TEXT NOT NULL,
            at INTEGER NOT NULL,
            total_ml INTEGER NOT NULL,
            seq INTEGER NOT NULL UNIQUE,
            fingerprint TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS waiting_order (
            "order" TEXT PRIMARY KEY,
            product INTEGER NOT NULL,
            quantity_ml INTEGER NOT NULL,
            preferences TEXT NOT NULL,
            note TEXT NOT NULL,
            queued_at INTEGER NOT NULL,
            position INTEGER NOT NULL UNIQUE
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS tank_reservation (
            "order" TEXT PRIMARY KEY,
            tank TEXT NOT NULL,
            slot TEXT NOT NULL,
            quantity_ml INTEGER NOT NULL,
            confirmed_at INTEGER NOT NULL,
            FOREIGN KEY("order") REFERENCES waiting_order("order")
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS reservation_tank ON tank_reservation(tank, confirmed_at)
    """)


def note_of(data):
    note = data.get("note", "")
    if not isinstance(note, str) or len(note) > MAX_NOTE:
        raise ValueError(f"note must be text of at most {MAX_NOTE} characters")
    return note


def tank_row(db, tank):
    row = db.execute("SELECT * FROM material_tank WHERE tank=?", (identifier(tank),)).fetchone()
    if row is None:
        raise ServiceError(404, "tank_missing", "No material tank is registered with this identifier")
    return row


def slots_known(db):
    return {row["slot"] for row in db.execute("SELECT slot FROM material_tank")}


def reserved_amount(db, tank_id):
    return db.execute(
        "SELECT coalesce(sum(quantity_ml),0) AS amount FROM tank_reservation WHERE tank=?",
        (tank_id,),
    ).fetchone()["amount"]


def stopped(db, tank_id):
    total = db.execute("SELECT total_ml FROM material_tank WHERE tank=?", (tank_id,)).fetchone()[0]
    reserved = reserved_amount(db, tank_id)
    return reserved > total, reserved


def register_tank(db, data):
    tank = identifier(data["tank"])
    slot = identifier(data["slot"])
    total = number(data["total_ml"], 1, 10_000_000)
    product = number(data["product"], 1, 99)
    when = number(data["time"])
    note = note_of(data)
    existing = db.execute("SELECT tank FROM material_tank WHERE tank=?", (tank,)).fetchone()
    if existing:
        raise ServiceError(409, "tank_exists", "A tank with this identifier is already registered")
    if db.execute("SELECT 1 FROM material_tank WHERE slot=?", (slot,)).fetchone():
        raise ServiceError(409, "slot_taken", "The dispensing slot is already bound to another tank")
    db.execute("INSERT INTO material_tank VALUES (?,?,?,?,?,?)",
               (tank, slot, total, product, note, when))
    return {"tank": tank, "slot": slot, "total_ml": total, "product": product,
            "reserved_ml": 0, "available_ml": total, "stopped": False, "inserted": True}


def stocktake_tank(db, data):
    event = identifier(data["event"])
    tank = identifier(data["tank"])
    total = number(data["total_ml"], 0, 10_000_000)
    when = number(data["time"])
    note = note_of(data)
    row = tank_row(db, tank)
    body = {"event": event, "tank": tank, "time": when, "total_ml": total, "note": note}
    digest = payload_hash(body)
    seen = db.execute(
        "SELECT fingerprint FROM tank_stocktake WHERE event=?", (event,),
    ).fetchone()
    if seen:
        if seen["fingerprint"] != digest:
            raise ServiceError(409, "event_changed",
                               "Stocktake event already binds a different payload")
        return stocktake_view(db, tank, inserted=False, event=event)
    seq = db.execute("SELECT coalesce(max(seq),0)+1 FROM tank_stocktake").fetchone()[0]
    db.execute("INSERT INTO tank_stocktake VALUES (?,?,?,?,?,?)",
               (event, tank, when, total, seq, digest))
    db.execute("UPDATE material_tank SET total_ml=? WHERE tank=?", (total, tank))
    return stocktake_view(db, tank, inserted=True, event=event)


def stocktake_view(db, tank, inserted, event):
    row = tank_row(db, tank)
    is_stopped, reserved = stopped(db, tank)
    return {"event": event, "tank": tank, "total_ml": row["total_ml"],
            "reserved_ml": reserved, "available_ml": row["total_ml"] - reserved,
            "shortage_ml": max(0, reserved - row["total_ml"]),
            "stopped": is_stopped, "inserted": inserted}


def parse_preferences(data, known):
    raw = data["preferences"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_SLOTS:
        raise ValueError(f"Provide one to {MAX_SLOTS} ranked slot preferences")
    ranked = []
    for entry in raw:
        slot = identifier(entry)
        if slot in ranked:
            raise ValueError(f"Repeated preference slot {slot}")
        if slot not in known:
            raise ServiceError(422, "slot_unknown", f"Slot {slot} is not bound to a registered tank")
        ranked.append(slot)
    return ranked


def place_order(db, data):
    order = identifier(data["order"])
    product = number(data["product"], 1, 99)
    quantity = number(data["quantity_ml"], 1, 10_000_000)
    when = number(data["time"])
    note = note_of(data)
    preferences = parse_preferences(data, slots_known(db))
    if db.execute("SELECT 1 FROM waiting_order WHERE \"order\"=?", (order,)).fetchone():
        raise ServiceError(409, "order_exists", "A waiting order with this identifier already exists")
    position = db.execute("SELECT coalesce(max(position),0)+1 FROM waiting_order").fetchone()[0]
    db.execute(
        "INSERT INTO waiting_order VALUES (?,?,?,?,?,?,?)",
        (order, product, quantity, encode_preferences(preferences), note, when, position),
    )
    return {"order": order, "product": product, "quantity_ml": quantity,
            "preferences": preferences, "position": position, "inserted": True}


def encode_preferences(preferences):
    from ..codec import encode
    return encode({"slots": preferences})


def decode_preferences(raw):
    from ..codec import decode
    return decode(raw.encode())["slots"]


@dataclass(frozen=True)
class TankState:
    tank: str
    slot: str
    product: int
    total: int
    reserved: int

    @property
    def available(self):
        return self.total - self.reserved

    @property
    def stopped(self):
        return self.reserved > self.total


def load_tanks(db):
    states = {}
    for row in db.execute("SELECT * FROM material_tank"):
        reserved = db.execute(
            "SELECT coalesce(sum(quantity_ml),0) AS amount FROM tank_reservation WHERE tank=?",
            (row["tank"],),
        ).fetchone()["amount"]
        states[row["slot"]] = TankState(row["tank"], row["slot"], row["product"],
                                        row["total_ml"], reserved)
    return states


def waiting_queue(db, product):
    rows = db.execute(
        """SELECT w.* FROM waiting_order w
           LEFT JOIN tank_reservation r ON r."order"=w."order"
           WHERE r."order" IS NULL AND w.product=?
           ORDER BY w.position, w."order" LIMIT ?""",
        (product, MAX_ORDERS),
    )
    return [{"order": row["order"], "product": row["product"],
             "quantity_ml": row["quantity_ml"],
             "preferences": decode_preferences(row["preferences"]), "position": row["position"]}
            for row in rows]


@dataclass
class Plan:
    chosen: dict
    seated: int
    signature: tuple


def _seat_upper_bound(queue, index, remaining, tanks):
    """Valid upper bound on how many orders from ``index`` can still seat.

    Each seated order occupies one slot, so summing the per-slot capacity limit
    (whole smallest eligible order) never overestimates the achievable count.
    """
    pending = queue[index:]
    min_qty = {}
    for order in pending:
        for slot in order["preferences"]:
            if slot in remaining:
                qty = order["quantity_ml"]
                if slot not in min_qty or qty < min_qty[slot]:
                    min_qty[slot] = qty
    capacity_bound = sum(remaining[slot] // qty for slot, qty in min_qty.items())
    return min(len(pending), capacity_bound)


def solve(queue, tanks):
    """Maximum cardinal matching with lexicographic rank tie-breaking.

    The objective is the lexicographically smallest ``(unseated, ranks)``:
    first maximize the number of seated orders, then among plans with the same
    count let orders earlier in the waiting queue keep their best original
    recommendation position.  A greedy pass supplies an initial incumbent; the
    branch-and-bound search then prunes any node whose admissible lower bound
    cannot beat it, so the exact optimum is returned without the exponential
    capacity-vector memoization a naive dynamic program would need.
    """
    remaining = {slot: state.available for slot, state in tanks.items() if not state.stopped}
    n = len(queue)

    def fits(slot, order):
        state = tanks.get(slot)
        return (state is not None and not state.stopped
                and state.product == order["product"]
                and slot in remaining and remaining[slot] >= order["quantity_ml"])

    # Greedy incumbent: walk the queue in order and take the first fitting slot.
    greedy_ranks = []
    for order in queue:
        placed = UNPLACED
        for rank, slot in enumerate(order["preferences"]):
            if fits(slot, order):
                remaining[slot] -= order["quantity_ml"]
                placed = rank
                break
        greedy_ranks.append(placed)
    incumbent_unseated = sum(1 for rank in greedy_ranks if rank == UNPLACED)
    incumbent = (incumbent_unseated, tuple(greedy_ranks))
    # Restore capacity so the exhaustive search starts from the full tank state.
    for order, rank in zip(queue, greedy_ranks):
        if rank != UNPLACED:
            remaining[order["preferences"][rank]] += order["quantity_ml"]

    best_ranks = list(greedy_ranks)
    prefix = []

    def visit(index, cur_unseated):
        nonlocal incumbent, best_ranks
        if index == n:
            candidate = (cur_unseated, tuple(prefix))
            if candidate < incumbent:
                incumbent = candidate
                best_ranks = list(prefix)
            return
        seatable = _seat_upper_bound(queue, index, remaining, tanks)
        min_unseated = cur_unseated + (n - index - seatable)
        optimistic = (min_unseated, tuple(prefix) + (0,) * (n - index))
        if optimistic >= incumbent:
            return  # No completion from here can improve on the incumbent.
        order = queue[index]
        feasible = [(rank, slot) for rank, slot in enumerate(order["preferences"])
                    if fits(slot, order)]
        # Try seating (best rank first), then leaving the order unseated.
        for rank, slot in feasible:
            remaining[slot] -= order["quantity_ml"]
            prefix.append(rank)
            visit(index + 1, cur_unseated)
            prefix.pop()
            remaining[slot] += order["quantity_ml"]
        prefix.append(UNPLACED)
        visit(index + 1, cur_unseated + 1)
        prefix.pop()

    visit(0, 0)
    signature = tuple(best_ranks)
    chosen = {}
    for order, rank in zip(queue, signature):
        if rank != UNPLACED:
            chosen[order["order"]] = {"slot": order["preferences"][rank], "rank": rank}
    return Plan(chosen, n - incumbent[0], signature)


def plan_bookings(db, data):
    product = number(data["product"], 1, 99)
    tanks = load_tanks(db)
    queue = waiting_queue(db, product)
    plan = solve(queue, tanks)
    assignments = []
    for order in queue:
        picked = plan.chosen.get(order["order"])
        entry = {"order": order["order"], "position": order["position"],
                 "quantity_ml": order["quantity_ml"]}
        if picked is None:
            entry.update({"slot": None, "rank": None, "seated": False})
        else:
            state = tanks[picked["slot"]]
            entry.update({"slot": picked["slot"], "tank": state.tank,
                          "rank": picked["rank"], "seated": True})
        assignments.append(entry)
    stopped_slots = sorted(slot for slot, state in tanks.items() if state.stopped)
    return {"product": product, "waiting": len(queue), "seated": plan.seated,
            "unseated": len(queue) - plan.seated,
            "stopped_slots": stopped_slots, "assignments": assignments}


def confirm_booking(db, data):
    order = identifier(data["order"])
    slot = identifier(data["slot"])
    quantity = number(data["quantity_ml"], 1, 10_000_000)
    when = number(data["time"])
    note = note_of(data)
    order_row = db.execute("SELECT * FROM waiting_order WHERE \"order\"=?", (order,)).fetchone()
    if order_row is None:
        raise ServiceError(404, "order_missing", "No waiting order carries this identifier")
    existing = db.execute("SELECT * FROM tank_reservation WHERE \"order\"=?", (order,)).fetchone()
    if existing:
        # Retried confirmation: report the stored reservation without deducting again.
        return reservation_view(db, existing, inserted=False)
    if quantity != order_row["quantity_ml"]:
        raise ServiceError(409, "quantity_changed",
                           "Confirmation quantity must match the waiting order")
    preferences = decode_preferences(order_row["preferences"])
    if slot not in preferences:
        raise ServiceError(409, "slot_not_preferred",
                           "The chosen slot is not among this order's recommendation ranks")
    tank = db.execute("SELECT * FROM material_tank WHERE slot=?", (slot,)).fetchone()
    if tank is None:
        raise ServiceError(404, "tank_missing", "No tank serves the requested slot")
    if tank["product"] != order_row["product"]:
        raise ServiceError(409, "product_mismatch",
                           "The chosen slot does not serve this order's product")
    is_stopped, reserved = stopped(db, tank["tank"])
    if is_stopped:
        raise ServiceError(409, "tank_stopped",
                           "Tank is below its reserved amount and no longer accepts bookings")
    if tank["total_ml"] - reserved < quantity:
        raise ServiceError(409, "capacity_exhausted",
                           "Remaining tank capacity cannot cover this booking")
    db.execute("INSERT INTO tank_reservation VALUES (?,?,?,?,?)",
               (order, tank["tank"], slot, quantity, when))
    row = db.execute("SELECT * FROM tank_reservation WHERE \"order\"=?", (order,)).fetchone()
    return reservation_view(db, row, inserted=True)


def reservation_view(db, row, inserted):
    is_stopped, reserved = stopped(db, row["tank"])
    tank = tank_row(db, row["tank"])
    return {"order": row["order"], "tank": row["tank"], "slot": row["slot"],
            "quantity_ml": row["quantity_ml"], "confirmed_at": row["confirmed_at"],
            "tank_total_ml": tank["total_ml"], "reserved_ml": reserved,
            "available_ml": tank["total_ml"] - reserved, "stopped": is_stopped,
            "inserted": inserted}


def inspect_tank(db, data):
    row = tank_row(db, data["tank"])
    is_stopped, reserved = stopped(db, row["tank"])
    return {"tank": row["tank"], "slot": row["slot"], "product": row["product"],
            "total_ml": row["total_ml"], "reserved_ml": reserved,
            "available_ml": row["total_ml"] - reserved,
            "shortage_ml": max(0, reserved - row["total_ml"]), "stopped": is_stopped}


def tank_bookings(db, data):
    row = tank_row(db, data["tank"])
    rows = db.execute(
        "SELECT * FROM tank_reservation WHERE tank=? ORDER BY confirmed_at, \"order\"",
        (row["tank"],),
    )
    bookings = [{"order": item["order"], "slot": item["slot"],
                 "quantity_ml": item["quantity_ml"], "confirmed_at": item["confirmed_at"]}
                for item in rows]
    is_stopped, reserved = stopped(db, row["tank"])
    return {"tank": row["tank"], "slot": row["slot"], "total_ml": row["total_ml"],
            "reserved_ml": reserved, "shortage_ml": max(0, reserved - row["total_ml"]),
            "stopped": is_stopped, "bookings": bookings}


ACTIONS = {
    "register-tank": register_tank,
    "stocktake-tank": stocktake_tank,
    "place-waiting-order": place_order,
    "plan-tank-bookings": plan_bookings,
    "confirm-booking": confirm_booking,
    "inspect-tank": inspect_tank,
    "list-tank-bookings": tank_bookings,
}

# Natural-key writes are replay-safe; the planning and read actions always
# recompute against current state and must not be cached.
REPLAY_ACTIONS = {"register-tank", "stocktake-tank", "place-waiting-order", "confirm-booking"}
