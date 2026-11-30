import io
import re
from datetime import datetime
import fitz
import pytesseract
from PIL import Image, ImageOps
from pillow_heif import register_heif_opener

register_heif_opener()


def _images_from_upload(content: bytes, suffix: str):
    if suffix == ".pdf":
        document = fitz.open(stream=content, filetype="pdf")
        if document.is_encrypted:
            raise ValueError("PDF защищён паролем")
        if len(document) > 10:
            raise ValueError("В PDF больше 10 страниц. Разделите документ или загрузите нужные страницы")
        images = []
        for page in document:
            pix = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
            images.append(Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB"))
        return images
    image = Image.open(io.BytesIO(content))
    image = ImageOps.exif_transpose(image).convert("RGB")
    if image.width > 6000 or image.height > 6000:
        image.thumbnail((6000, 6000))
    return [image]


def _parse_license(text: str):
    normalized = text.replace("\n", " ").replace("\r", " ")
    series = None
    number = None
    match = re.search(r"(?<!\d)(\d{2})\s*(\d{2})\D{0,12}(\d{6})(?!\d)", normalized)
    if match:
        series = match.group(1) + " " + match.group(2)
        number = match.group(3)
    else:
        # OCR may separate the four series digits from the six-digit number with line breaks.
        match = re.search(r"(?<!\d)(\d{4})\D{1,30}(\d{6})(?!\d)", normalized)
        if match:
            series = match.group(1)[:2] + " " + match.group(1)[2:]
            number = match.group(2)
    dates = []
    for value in re.findall(r"(?<!\d)(\d{2})[. /-](\d{2})[. /-](\d{4})(?!\d)", normalized):
        try:
            dates.append(datetime.strptime(".".join(value), "%d.%m.%Y").date().isoformat())
        except ValueError:
            pass
    expiry = None
    if dates:
        lower = normalized.lower()
        # Prefer a date following common validity labels; otherwise return the latest date as a suggestion.
        for marker in ("действительно до", "действует до", "valid until", "до"):
            pos = lower.find(marker)
            if pos >= 0:
                tail = normalized[pos:pos + 100]
                found = re.search(r"(\d{2})[. /-](\d{2})[. /-](\d{4})", tail)
                if found:
                    try:
                        expiry = datetime.strptime(found.group(0).replace("/", ".").replace("-", "."), "%d.%m.%Y").date().isoformat()
                        break
                    except ValueError:
                        pass
        if expiry is None:
            expiry = max(dates)
    return {"license_series": series, "license_number": number, "license_expires_at": expiry}


def recognize_license(content: bytes, suffix: str, progress_callback=None):
    if progress_callback:
        progress_callback({"stage": "Подготовка файла", "progress": 5, "pages_total": 0, "pages_processed": 0})
    pages = _images_from_upload(content, suffix)
    texts = []
    total = len(pages)
    if progress_callback:
        progress_callback({"stage": "Распознавание текста", "progress": 10, "pages_total": total, "pages_processed": 0})
    for index, image in enumerate(pages, start=1):
        text = pytesseract.image_to_string(image, lang="rus+eng", config="--psm 6")
        texts.append(text)
        if progress_callback:
            progress_callback({
                "stage": f"Обработана страница {index} из {total}",
                "progress": 10 + int(index / total * 80),
                "pages_total": total,
                "pages_processed": index,
            })
    combined = "\n".join(texts)
    result = _parse_license(combined)
    result["recognized_text"] = combined[:12000]
    result["pages_processed"] = total
    if progress_callback:
        progress_callback({"stage": "Анализ распознанного текста", "progress": 95, "pages_total": total, "pages_processed": total})
    return result



def _parse_sts(text: str):
    normalized = text.replace("\r", "\n")
    compact = re.sub(r"\s+", " ", normalized).upper()
    series = number = None
    # В СТС серия обычно состоит из двух цифр и двух букв, номер — из шести цифр.
    match = re.search(r"(?<![А-ЯA-Z0-9])(\d{2})[ \-/]*([А-ЯA-Z]{2})[ \-/]*(\d{6})(?!\d)", compact)
    if match:
        latin_to_cyrillic = str.maketrans({
            "A": "А", "B": "В", "C": "С", "E": "Е", "H": "Н",
            "K": "К", "M": "М", "O": "О", "P": "Р", "T": "Т", "X": "Х"
        })
        series = match.group(1) + " " + match.group(2).translate(latin_to_cyrillic)
        number = match.group(3)
    else:
        match = re.search(r"(?:СЕРИЯ|СЕР\.?)[^0-9]{0,8}(\d{2})[ \-/]*([А-ЯA-Z]{2}).{0,30}?(?:НОМЕР|№|N)[^0-9]{0,8}(\d{6})", compact)
        if match:
            series = match.group(1) + " " + match.group(2)
            number = match.group(3)

    lines = [re.sub(r"\s+", " ", line).strip(" :;,-") for line in normalized.splitlines()]
    owner = None
    for index, line in enumerate(lines):
        if re.search(r"(СОБСТВЕННИК|ВЛАДЕЛЕЦ|НАИМЕНОВАНИЕ\s+СОБСТВЕННИКА)", line, re.IGNORECASE):
            value = re.split(r"[:：]", line, maxsplit=1)
            candidate = value[1].strip() if len(value) > 1 else ""
            collected = [candidate] if candidate else []
            for following in lines[index + 1:index + 4]:
                if not following or re.search(r"(АДРЕС|МЕСТО\s+ЖИТЕЛЬСТВА|ОСОБЫЕ\s+ОТМЕТКИ|ГОСУДАРСТВЕННЫЙ\s+РЕГИСТРАЦИОННЫЙ|МАРКА|МОДЕЛЬ|VIN)", following, re.IGNORECASE):
                    break
                collected.append(following)
            owner = " ".join(collected).strip(" .,:;-") or None
            break
    legal_entity = None
    if owner and re.search(r"\b(ООО|АО|ПАО|ОАО|ЗАО|МУП|ГУП|ФГУП|ИП|НКО)\b|ИНДИВИДУАЛЬНЫЙ\s+ПРЕДПРИНИМАТЕЛЬ", owner, re.IGNORECASE):
        legal_entity = owner[:255]
    return {
        "sts_series": series,
        "sts_number": number,
        "organization_name": legal_entity,
        "recognized_owner": owner,
    }


def recognize_sts(content: bytes, suffix: str):
    pages = _images_from_upload(content, suffix)
    texts = [pytesseract.image_to_string(image, lang="rus+eng", config="--psm 6") for image in pages]
    combined = "\n".join(texts)
    result = _parse_sts(combined)
    result["recognized_text"] = combined[:12000]
    result["pages_processed"] = len(pages)
    return result
