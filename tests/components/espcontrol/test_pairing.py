"""Test revocation, scope and expiry of pairing grants."""

from __future__ import annotations

import time
import unittest
from unittest.mock import patch

from custom_components.espcontrol.pairing import PairingStore


class PairingTests(unittest.TestCase):
    def test_pairing_grant_is_scoped_and_revocable(self) -> None:
        store = PairingStore()
        grant = store.issue("panel-1", ttl=30)
        self.assertTrue(store.validate("panel-1", grant.token))
        self.assertFalse(store.validate("panel-2", grant.token))
        store.revoke("panel-1")
        self.assertFalse(store.validate("panel-1", grant.token))

    def test_pairing_grant_expiry_is_enforced(self) -> None:
        now = int(time.time())
        with patch("custom_components.espcontrol.pairing.time.time", return_value=now):
            store = PairingStore()
            grant = store.issue("panel-1", ttl=30)
        with patch(
            "custom_components.espcontrol.pairing.time.time", return_value=now + 31
        ):
            self.assertFalse(store.validate("panel-1", grant.token))
