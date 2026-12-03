import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "tools"))
import verify_outbound_message as vom


class TestVerifyOutboundMessagePhone(unittest.TestCase):
    def test_phone_channel_has_length_limit(self):
        res = vom.check_message_length("Hi Jane — following up on your recent post.", "phone")
        self.assertTrue(res["passed"])
        self.assertIsNotNone(res["limit"])

    def test_phone_channel_rejects_over_limit(self):
        res = vom.check_message_length("x" * 1600, "phone")
        self.assertFalse(res["passed"])


if __name__ == "__main__":
    unittest.main()
