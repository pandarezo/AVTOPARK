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


    def test_extracts_numeric_sts_series_from_registration_number_line(self):
        result = _parse_sts(
            "СВИДЕТЕЛЬСТВО О РЕГИСТРАЦИИ ТС\\n"
            "99 02 № 013689\\n"
            "СОБСТВЕННИК (владелец)\\nССПК АГРОМОЛ\\n"
            "Адрес: Чувашская Республика"
        )
        self.assertEqual(result["sts_series"], "99 02")
        self.assertEqual(result["sts_number"], "013689")
        self.assertEqual(result["organization_name"], "ССПК АГРОМОЛ")
        self.assertEqual(result["recognized_owner"], "ССПК АГРОМОЛ")

    def test_extracts_letter_sts_series_and_cooperative_owner(self):
        result = _parse_sts(
            "77 АА 123456\\nСобственник: СПК ПОЛЕ"
        )
        self.assertEqual(result["sts_series"], "77 АА")
        self.assertEqual(result["sts_number"], "123456")
        self.assertEqual(result["organization_name"], "СПК ПОЛЕ")

    def test_crops_two_cards_from_a_white_scanned_page(self):
        from PIL import Image, ImageDraw
        from app.ocr import _crop_sts_regions
        page = Image.new("RGB", (1000, 1200), "white")
        draw = ImageDraw.Draw(page)
        draw.rectangle((80, 60, 420, 560), fill=(220, 180, 195), outline="black", width=5)
        draw.rectangle((560, 60, 900, 560), fill=(235, 190, 205), outline="black", width=5)
        regions = _crop_sts_regions(page)
        self.assertEqual(len(regions), 2)
        self.assertTrue(all(region.width > 250 and region.height > 350 for region in regions))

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
