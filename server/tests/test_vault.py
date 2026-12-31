import json
import os
import stat
import tempfile
import unittest
from unittest import mock

import support  # noqa: F401  (puts app/ on sys.path)
from seewo_bridge import vault

# Test vectors from RFC 5869 Appendix A (HKDF with SHA-256), copied verbatim from the RFC.
RFC5869 = [
    dict(  # A.1: basic test case
        ikm=b"\x0b" * 22,
        salt=bytes.fromhex("000102030405060708090a0b0c"),
        info=bytes.fromhex("f0f1f2f3f4f5f6f7f8f9"),
        length=42,
        okm=bytes.fromhex(
            "3cb25f25faacd57a90434f64d0362f2a"
            "2d2d0a90cf1a5a4c5db02d56ecc4c5bf"
            "34007208d5b887185865"
        ),
    ),
    dict(  # A.2: longer inputs and outputs
        ikm=bytes(range(0x00, 0x50)),
        salt=bytes(range(0x60, 0xB0)),
        info=bytes(range(0xB0, 0x100)),
        length=82,
        okm=bytes.fromhex(
            "b11e398dc80327a1c8e7f78c596a4934"
            "4f012eda2d4efad8a050cc4c19afa97c"
            "59045a99cac7827271cb41c65e590e09"
            "da3275600c2f09b8367793a9aca3db71"
            "cc30c58179ec3e87c14c01d5c1f3434f"
            "1d87"
        ),
    ),
    dict(  # A.3: zero-length salt and info
        ikm=b"\x0b" * 22,
        salt=b"",
        info=b"",
        length=42,
        okm=bytes.fromhex(
            "8da4e775a563c18f715f802a063c5a31"
            "b8a11f5c5ee1879ec3454e5f3c738d2d"
            "9d201395faa4b61a96c8"
        ),
    ),
]


class SealTests(unittest.TestCase):
    def setUp(self):
        self.key = vault.generate_key()

    def test_roundtrip(self):
        blob = vault.seal(self.key, b"token=secret-value")
        self.assertEqual(vault.unseal(self.key, blob), b"token=secret-value")
        self.assertTrue(blob.startswith(vault.MAGIC))
        self.assertEqual(len(blob), len(vault.MAGIC) + vault.NONCE_BYTES + 18 + vault.TAG_BYTES)

    def test_roundtrip_empty_and_large(self):
        for size in (0, 1, 32, 33, 50_000):
            data = os.urandom(size)
            self.assertEqual(vault.unseal(self.key, vault.seal(self.key, data)), data)

    def test_fresh_nonce_every_write(self):
        first, second = vault.seal(self.key, b"same"), vault.seal(self.key, b"same")
        self.assertNotEqual(first, second)

    def test_wrong_key_rejected(self):
        blob = vault.seal(self.key, b"secret")
        with self.assertRaises(vault.SealError):
            vault.unseal(vault.generate_key(), blob)

    def test_tampering_rejected(self):
        blob = vault.seal(self.key, b"secret")
        head = len(vault.MAGIC)
        for position in (head + 1, head + vault.NONCE_BYTES + 2, len(blob) - 1):
            broken = bytearray(blob)
            broken[position] ^= 0x01
            with self.assertRaises(vault.SealError, msg=f"byte {position}"):
                vault.unseal(self.key, bytes(broken))
        with self.assertRaises(vault.SealError):
            vault.unseal(self.key, blob[:-1])
        with self.assertRaises(vault.SealError):
            vault.unseal(self.key, b"XXXXXXX" + blob[7:])
        with self.assertRaises(vault.SealError):
            vault.unseal(self.key, blob[:20])

    def test_plaintext_is_not_visible_in_blob(self):
        blob = vault.seal(self.key, b"top-secret-token-value")
        self.assertNotIn(b"top-secret", blob)

    def test_json_helpers(self):
        payload = {"token": "abc", "note": "中文", "cookies": [{"name": "x", "value": "y", "expiresAtMs": None}]}
        self.assertEqual(vault.unseal_json(self.key, vault.seal_json(self.key, payload)), payload)

    def test_hkdf_matches_rfc5869(self):
        for case in RFC5869:
            self.assertEqual(len(case["okm"]), case["length"])
            self.assertEqual(vault.hkdf_sha256(case["ikm"], case["salt"], case["info"], case["length"]), case["okm"])

    def test_derived_keys_are_independent_and_stable(self):
        stream_a, mac_a = vault.derive_keys(self.key)
        stream_b, mac_b = vault.derive_keys(self.key)
        self.assertEqual((stream_a, mac_a), (stream_b, mac_b))
        self.assertEqual((len(stream_a), len(mac_a)), (32, 32))
        self.assertNotEqual(stream_a, mac_a)


class FileTests(unittest.TestCase):
    def test_write_private_is_atomic_and_private(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "sealed", "session.seal")
            vault.write_private(path, b"first")
            self.assertEqual(vault.read_bytes(path), b"first")
            vault.write_private(path, b"second")
            self.assertEqual(vault.read_bytes(path), b"second")
            self.assertEqual(sorted(os.listdir(os.path.dirname(path))), ["session.seal"])
            if os.name != "nt":  # POSIX permissions are what matter in the container
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_read_bytes_missing_is_none(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(vault.read_bytes(os.path.join(directory, "absent")))

    def test_failed_replace_keeps_old_file_and_no_temp_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "session.seal")
            vault.write_private(path, b"old")
            with mock.patch("os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    vault.write_private(path, b"new")
            self.assertEqual(vault.read_bytes(path), b"old")
            self.assertEqual(os.listdir(directory), ["session.seal"])


if __name__ == "__main__":
    unittest.main()
