import unittest

from app.ocr import _parse_license


class DriverLicenseOcrParsingTests(unittest.TestCase):
    def test_extracts_russian_series_number_and_expiry(self):
        result = _parse_license(
            "РОССИЙСКАЯ ФЕДЕРАЦИЯ 99 17 963170 "
            "Дата выдачи 01.02.2020 Действительно до 01.02.2030"
        )
        self.assertEqual(result["license_series"], "99 17")
        self.assertEqual(result["license_number"], "963170")
        self.assertEqual(result["license_expires_at"], "2030-02-01")

    def test_missing_values_are_left_empty(self):
        result = _parse_license("ВОДИТЕЛЬСКОЕ УДОСТОВЕРЕНИЕ")
        self.assertIsNone(result["license_series"])
        self.assertIsNone(result["license_number"])
        self.assertIsNone(result["license_expires_at"])


if __name__ == "__main__":
    unittest.main()
