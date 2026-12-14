"""The simulated account: virtual USDC, outcome tokens, fees, and a journal.

This is the paper venue's side of the books. The engine keeps its own view of
what it holds (per-market inventory and cash); the ledger is what the
"exchange and chain" hold for the account. They are updated by different code
on purpose, the way a live wallet and the engine are, so the same
reconciliation that would catch a drift in live trading runs in simulation.

Every movement is exact Decimal arithmetic. A split that the balance cannot
pay for, a merge of pairs that are not there, or a sale of tokens the account
does not hold raises `LedgerError` and changes nothing: the simulated venue
rejects it, as the real one would.

Nothing here can reach an exchange. There is no network code in this module.
"""

from __future__ import annotations

import json
import os

from maker_bot.config import replace_file
from collections import deque
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

ZERO = Decimal("0")
OUTCOMES = ("Up", "Down")
# Journal lines kept in memory and in the state file. The full history of
# trades is in the decision log and orders.jsonl.
JOURNAL_KEEP = 500


class LedgerError(RuntimeError):
    """The account cannot do this. The ledger is unchanged."""


@dataclass(frozen=True)
class JournalEntry:
    ts: float
    kind: str  # SPLIT | MERGE | REDEEM | FILL | FEE | UNDO_* | ADJUST
    slug: str
    usdc: Decimal  # signed change in collateral
    detail: str = ""

    def to_json(self) -> dict:
        return {"ts": self.ts, "kind": self.kind, "slug": self.slug, "usdc": str(self.usdc), "detail": self.detail}


class Ledger:
    """Collateral and token balances for one simulated account."""

    def __init__(self, starting_balance: Decimal = Decimal("5000")) -> None:
        self.starting_balance = Decimal(starting_balance)
        self.usdc = Decimal(starting_balance)
        self.tokens: dict[str, dict[str, Decimal]] = {}
        # Net USDC each market has moved, fees excluded: the same figure the
        # engine keeps as a market's cash. Lets a restart line the two up.
        self.cash: dict[str, Decimal] = {}
        self.fees_paid = ZERO
        self.volume = ZERO  # sold notional, for the rebate estimate
        self.fills = 0
        self.journal: deque[JournalEntry] = deque(maxlen=JOURNAL_KEEP)
        self._saved_text = ""

    # --- reads -------------------------------------------------------------

    def balance(self, slug: str, outcome: str) -> Decimal:
        return self.tokens.get(slug, {}).get(outcome, ZERO)

    def positions(self) -> dict[str, dict[str, Decimal]]:
        """Every market with a non-zero token balance."""
        return {
            slug: dict(legs)
            for slug, legs in self.tokens.items()
            if any(amount != 0 for amount in legs.values())
        }

    def locked(self) -> Decimal:
        """Collateral inside complete sets: each Up+Down pair merges back to 1 USDC."""
        return sum((min(legs.get("Up", ZERO), legs.get("Down", ZERO)) for legs in self.tokens.values()), ZERO)

    def equity(self, marks: dict[str, dict[str, Decimal]] | None = None) -> Decimal:
        """USDC plus pairs at their merge value plus unpaired tokens at `marks`
        (per slug, per outcome). An unpaired token with no mark counts as 0:
        what it is worth is not known until the window resolves."""
        total = self.usdc
        for slug, legs in self.tokens.items():
            up, down = legs.get("Up", ZERO), legs.get("Down", ZERO)
            pairs = min(up, down)
            total += pairs
            mark = (marks or {}).get(slug) or {}
            total += (up - pairs) * Decimal(mark.get("Up", ZERO)) + (down - pairs) * Decimal(mark.get("Down", ZERO))
        return total

    def snapshot(self) -> dict:
        return {
            "starting_balance": str(self.starting_balance),
            "usdc": str(self.usdc),
            "locked": str(self.locked()),
            "fees_paid": str(self.fees_paid),
            "volume": str(self.volume),
            "fills": self.fills,
            "positions": {
                slug: {outcome: str(amount) for outcome, amount in legs.items()}
                for slug, legs in self.positions().items()
            },
        }

    # --- movements ---------------------------------------------------------

    def split(self, slug: str, size: Decimal, ts: float = 0.0) -> None:
        size = Decimal(size)
        if size <= 0:
            raise LedgerError(f"split of {size} is not positive")
        if self.usdc < size:
            raise LedgerError(f"not enough collateral: balance {self.usdc}, split {size}")
        self.usdc -= size
        self._add(slug, "Up", size)
        self._add(slug, "Down", size)
        self._cash(slug, -size)
        self._note(ts, "SPLIT", slug, -size, f"mint {size} Up + {size} Down")

    def merge(self, slug: str, size: Decimal, ts: float = 0.0) -> None:
        size = Decimal(size)
        if size <= 0:
            raise LedgerError(f"merge of {size} is not positive")
        held = min(self.balance(slug, "Up"), self.balance(slug, "Down"))
        if held < size:
            raise LedgerError(f"not enough pairs: holding {held}, merge {size}")
        self._add(slug, "Up", -size)
        self._add(slug, "Down", -size)
        self.usdc += size
        self._cash(slug, size)
        self._note(ts, "MERGE", slug, size, f"merge {size} pairs")

    def redeem(self, slug: str, winner: str, ts: float = 0.0) -> Decimal:
        """Redeem every token of the resolved market, as redeemPositions does:
        the winner pays 1, the loser pays 0, both balances go to zero.
        Returns the USDC paid."""
        if winner not in OUTCOMES:
            raise LedgerError(f"unknown winner {winner!r}")
        paid = self.balance(slug, winner)
        loser = "Down" if winner == "Up" else "Up"
        burned = self.balance(slug, loser)
        self.tokens.pop(slug, None)
        self.usdc += paid
        self._cash(slug, paid)
        self._note(ts, "REDEEM", slug, paid, f"{winner} won: {paid} paid, {burned} {loser} worthless")
        return paid

    def sell(self, slug: str, outcome: str, size: Decimal, price: Decimal, fee: Decimal = ZERO, ts: float = 0.0) -> None:
        """Settle a sell fill: tokens out, proceeds in, fee out."""
        size, price, fee = Decimal(size), Decimal(price), Decimal(fee)
        if size <= 0:
            raise LedgerError(f"fill of {size} is not positive")
        held = self.balance(slug, outcome)
        if held < size:
            raise LedgerError(f"not enough {outcome}: holding {held}, selling {size}")
        self._add(slug, outcome, -size)
        proceeds = size * price
        self.usdc += proceeds - fee
        self.fees_paid += fee
        self.volume += proceeds
        self.fills += 1
        self._cash(slug, proceeds)
        self._note(ts, "FILL", slug, proceeds - fee, f"sold {size} {outcome} @ {price}" + (f" fee {fee}" if fee else ""))

    def set_position(self, slug: str, up: Decimal, down: Decimal, ts: float = 0.0, reason: str = "",
                     cash: Decimal | None = None) -> None:
        """Overwrite one market's balances. Used only when the account file was
        lost or is behind the engine state after a crash; logged as ADJUST.

        `cash` is what the engine says the market has moved in USDC. When the
        ledger knows its own figure for the market (or has never seen the
        market at all), the balance is moved by the difference, so tokens and
        money are corrected together."""
        up, down = Decimal(up), Decimal(down)
        known = slug in self.cash or slug not in self.tokens
        if up == 0 and down == 0:
            self.tokens.pop(slug, None)
        else:
            self.tokens[slug] = {"Up": up, "Down": down}
        delta = ZERO
        if cash is not None and known:
            delta = Decimal(cash) - self.cash.get(slug, ZERO)
            self.usdc += delta
            self.cash[slug] = Decimal(cash)
        self._note(ts, "ADJUST", slug, delta, reason or f"set to {up} Up / {down} Down")

    # --- persistence -------------------------------------------------------

    def to_json(self) -> dict:
        return {**self.snapshot(), "cash": {slug: str(amount) for slug, amount in self.cash.items()},
                "journal": [entry.to_json() for entry in self.journal]}

    def save(self, path: str | Path) -> None:
        text = json.dumps(self.to_json(), indent=2)
        target = Path(path)
        if text == self._saved_text and target.exists():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        scratch = target.with_name(target.name + ".tmp")
        scratch.write_text(text, encoding="utf-8")
        replace_file(scratch, target)
        self._saved_text = text

    @classmethod
    def load(cls, path: str | Path, starting_balance: Decimal) -> "Ledger":
        """The saved account, or a fresh one at `starting_balance` when there
        is no file. An unreadable file is not silently replaced."""
        target = Path(path)
        if not target.exists():
            return cls(starting_balance)
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except ValueError:
            raise LedgerError(f"account file {target} is not valid JSON; move it aside to start a new account") from None
        ledger = cls(Decimal(str(payload.get("starting_balance", starting_balance))))
        ledger.usdc = Decimal(str(payload.get("usdc", ledger.starting_balance)))
        ledger.fees_paid = Decimal(str(payload.get("fees_paid", "0")))
        ledger.volume = Decimal(str(payload.get("volume", "0")))
        ledger.fills = int(payload.get("fills", 0))
        for slug, legs in (payload.get("positions") or {}).items():
            ledger.tokens[slug] = {outcome: Decimal(str(legs.get(outcome, "0"))) for outcome in OUTCOMES}
        ledger.cash = {slug: Decimal(str(amount)) for slug, amount in (payload.get("cash") or {}).items()}
        for row in payload.get("journal") or []:
            ledger.journal.append(JournalEntry(float(row.get("ts") or 0), str(row.get("kind") or ""),
                                               str(row.get("slug") or ""), Decimal(str(row.get("usdc") or "0")),
                                               str(row.get("detail") or "")))
        return ledger

    # --- internals ---------------------------------------------------------

    def _add(self, slug: str, outcome: str, delta: Decimal) -> None:
        legs = self.tokens.setdefault(slug, {"Up": ZERO, "Down": ZERO})
        legs[outcome] = legs.get(outcome, ZERO) + delta
        if legs["Up"] == 0 and legs["Down"] == 0:
            del self.tokens[slug]

    def _cash(self, slug: str, delta: Decimal) -> None:
        self.cash[slug] = self.cash.pop(slug, ZERO) + delta
        while len(self.cash) > 400:
            self.cash.pop(next(iter(self.cash)))

    def _note(self, ts: float, kind: str, slug: str, usdc: Decimal, detail: str) -> None:
        self.journal.append(JournalEntry(ts, kind, slug, usdc, detail))
