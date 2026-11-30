import unittest

from app.ocr import _parse_license, _parse_sts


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



    def test_extracts_sts_series_number_and_company_owner(self):
        result = _parse_sts(
            "СВИДЕТЕЛЬСТВО О РЕГИСТРАЦИИ ТС\n"
            "77 АА 123456\nСобственник: ООО ТРАНС АВТО\n"
            "Адрес: Москва"
        )
        self.assertEqual(result["sts_series"], "77 АА")
        self.assertEqual(result["sts_number"], "123456")
        self.assertEqual(result["organization_name"], "ООО ТРАНС АВТО")

    def test_sts_does_not_invent_organization_for_individual_owner(self):
        result = _parse_sts(
            "Свидетельство о регистрации\n77 АА 123456\n"
            "Собственник: Иванов Иван Иванович\nАдрес: Москва"
        )
        self.assertEqual(result["sts_series"], "77 АА")
        self.assertEqual(result["sts_number"], "123456")
        self.assertIsNone(result["organization_name"])
        self.assertEqual(result["recognized_owner"], "Иванов Иван Иванович")

if __name__ == "__main__":
    unittest.main()
