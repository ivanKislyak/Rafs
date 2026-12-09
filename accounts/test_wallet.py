"""Frames wallet: FramesEntry and Wallet in plain Python.

Run:
    python manage.py test accounts.test_wallet
"""
import dataclasses
import unittest
from datetime import datetime, timezone

from accounts.wallet import FramesEntry, Wallet


def fresh(*amounts):
    wallet = Wallet()
    for amount in amounts:
        wallet.award(amount, "review")
    return wallet


class FramesEntryTests(unittest.TestCase):
    longMessage = False

    def test_01_entry_frozen(self):
        """FramesEntry: fields cannot be changed after creation"""
        entry = FramesEntry(100, "first review")
        with self.assertRaises(dataclasses.FrozenInstanceError,
                               msg="entry.amount = 5 succeeded. A ledger entry must be immutable: @dataclass has a parameter for that."):
            entry.amount = 5

    def test_02_entry_created_at_and_checks(self):
        """FramesEntry: created_at is set automatically (aware); amount = 0 and a blank reason raise ValueError"""
        before = datetime.now(timezone.utc)
        entry = FramesEntry(-30, "review deleted")
        self.assertTrue(hasattr(entry, "created_at"), "The entry has no created_at field.")
        self.assertIsInstance(entry.created_at, datetime, "created_at must be a datetime.")
        self.assertIsNotNone(entry.created_at.tzinfo,
                             "created_at has no time zone (naive). It must carry tzinfo, e.g. UTC.")
        self.assertGreaterEqual(entry.created_at, before, "created_at is earlier than the moment of creation – was the default computed only once?")
        later = FramesEntry(1, "one more")
        self.assertGreaterEqual(later.created_at, entry.created_at,
                                "The second entry is older than the first. The default must be computed on every creation.")
        with self.assertRaises(ValueError, msg="FramesEntry(0, ...) was created. An entry for 0 frames makes no sense."):
            FramesEntry(0, "nothing")
        with self.assertRaises(ValueError, msg="FramesEntry(10, '  ') was created. A reason is required."):
            FramesEntry(10, "  ")


class WalletTests(unittest.TestCase):
    longMessage = False

    def test_03_award(self):
        """award: returns the entry, the balance grows"""
        wallet = Wallet()
        entry = wallet.award(100, "first review")
        self.assertIsInstance(entry, FramesEntry, f"award returned {type(entry).__name__}, expected FramesEntry.")
        self.assertEqual((entry.amount, entry.reason), (100, "first review"))
        wallet.award(20, "playlist")
        self.assertEqual(wallet.balance, 120, f"Balance after +100 and +20 is {wallet.balance}.")

    def test_04_award_validation(self):
        """award: 0, negative, float, True and str raise ValueError, the balance stays the same"""
        wallet = fresh(50)
        for bad in (0, -5, 2.5, True, "10"):
            with self.assertRaises(ValueError, msg=f"award({bad!r}) did not raise ValueError."):
                wallet.award(bad, "mistake")
        self.assertEqual(wallet.balance, 50, f"Balance after failed awards is {wallet.balance}, it was 50.")
        self.assertEqual(len(wallet), 1, "A failed award still added an entry.")

    def test_05_revoke(self):
        """revoke: deducts frames, returns an entry with a minus sign"""
        wallet = fresh(100, 20)
        entry = wallet.revoke(30, "review deleted")
        self.assertIsNotNone(entry, "revoke returned None although there were enough frames.")
        self.assertEqual(entry.amount, -30, f"The revoke entry has amount={entry.amount}. Deductions are stored with a minus sign.")
        self.assertEqual(wallet.balance, 90)
        with self.assertRaises(ValueError, msg="revoke(-10) did not raise ValueError. The revoke amount is positive too; the wallet sets the sign."):
            wallet.revoke(-10, "mistake")

    def test_06_revoke_not_below_zero(self):
        """revoke: takes what is there instead of refusing; nothing to take – None and no entry"""
        wallet = fresh(40)
        entry = wallet.revoke(100, "review deleted")
        self.assertIsNotNone(entry,
                             "revoke(100) with a balance of 40 returned None. It must not refuse: it takes the 40 that are there.")
        self.assertEqual(wallet.balance, 0, f"Balance became {wallet.balance}. Never deduct more than the balance.")
        self.assertEqual(entry.amount, -40, f"The entry says {entry.amount}, but 40 were actually deducted. The ledger must match reality.")
        count = len(wallet)
        self.assertIsNone(wallet.revoke(10, "again"), "With a zero balance revoke must return None.")
        self.assertEqual(len(wallet), count, "With a zero balance revoke still added an entry.")

    def test_07_read_only(self):
        """balance, level and entries cannot be assigned: they are derived from the stored entries"""
        wallet = fresh(100)
        with self.assertRaises(AttributeError, msg="wallet.balance = 999 succeeded. The balance must be computed from entries, not stored separately."):
            wallet.balance = 999
        with self.assertRaises(AttributeError, msg="wallet.level = 50 succeeded. The level is a computed property without a setter."):
            wallet.level = 50
        with self.assertRaises(AttributeError, msg="wallet.entries = (...) succeeded. Anyone could replace the history and forge the balance."):
            wallet.entries = (FramesEntry(1_000_000, "forged"),)
        self.assertEqual(wallet.balance, 100)

    def test_08_level_formula(self):
        """level: same formula as User.save() – int(0.1 * sqrt(frames)), at least 1"""
        cases = {0: 1, 99: 1, 400: 2, 9999: 9, 10000: 10, 250000: 50}
        for frames, level in cases.items():
            wallet = fresh(frames) if frames else Wallet()
            self.assertEqual(wallet.level, level, f"With {frames} frames the level is {wallet.level}, User.save() gives {level}.")

    def test_09_wallets_independent(self):
        """Two wallets never share entries"""
        ivan, erkhan = Wallet(), Wallet()
        ivan.award(100, "review")
        self.assertEqual(len(erkhan), 0,
                         "Ivan's entry ended up in Erkhan's wallet: the entries are shared between wallets. "
                         "That happens when the list is declared at class level – create it in __init__.")
        self.assertEqual(erkhan.balance, 0, f"Erkhan's balance is {erkhan.balance}, but he got nothing.")

    def test_10_entries_protected(self):
        """Wallet(entries=...) copies the list; entries is a tuple, the wallet cannot be changed from outside"""
        source = [FramesEntry(100, "review"), FramesEntry(-20, "deleted")]
        wallet = Wallet(entries=source)
        self.assertEqual(wallet.balance, 80, f"Wallet from entries +100 and -20: balance {wallet.balance}.")
        source.append(FramesEntry(1000, "forged"))
        self.assertEqual(wallet.balance, 80, "An entry appended to the source list showed up in the wallet. Copy entries in __init__.")
        self.assertIsInstance(wallet.entries, tuple, f"entries returned {type(wallet.entries).__name__}. Return a tuple so nobody can append from outside.")
        self.assertEqual(Wallet().balance, 0, "A new wallet is not empty – some list is shared.")

    def test_11_dunders(self):
        """len, for and repr behave like a collection"""
        wallet = fresh(100, 20)
        wallet.revoke(5, "small")
        self.assertEqual(len(wallet), 3, f"len(wallet) = {len(wallet)}, but there are 3 entries.")
        self.assertEqual([e.amount for e in wallet], [100, 20, -5], "Iterating a wallet must go through entries in the order they were added.")
        self.assertEqual(repr(wallet), "Wallet(balance=115, level=1, entries=3)", f"repr: {wallet!r}")
        self.assertFalse(Wallet(), "An empty wallet must be falsy in an if – __len__ gives that for free.")

    def test_12_bad_input_rejected(self):
        """Garbage never gets in: a float/str amount or a None reason in FramesEntry, a non-entry in Wallet(), a reason for revoke"""
        for amount in (2.5, "10", True):
            with self.assertRaises(ValueError, msg=f"FramesEntry({amount!r}, ...) was created. amount must be a real int."):
                FramesEntry(amount, "review")
        with self.assertRaises(ValueError, msg="FramesEntry(10, None) did not raise ValueError."):
            FramesEntry(10, None)
        with self.assertRaises(ValueError, msg="FramesEntry with a naive created_at was created."):
            FramesEntry(10, "review", datetime(2026, 12, 9, 12, 0))
        with self.assertRaises(TypeError, msg="Wallet(entries=[100]) was created. Only FramesEntry objects belong in a wallet."):
            Wallet(entries=[100])
        with self.assertRaises(ValueError, msg="revoke(10, '') on an empty wallet returned quietly. A bad reason is an error even when there is nothing to revoke."):
            Wallet().revoke(10, "")


if __name__ == "__main__":
    unittest.main()