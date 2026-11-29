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
    normalized = text.replace("\\n", " ").replace("\\r", " ")
    compact = re.sub(r"[^0-9]", "", normalized)
    series = None
    number = None
    match = re.search(r"(?<!\\d)(\\d{2})[\\s\\-]? (\\d{2})\\D{0,12}(\\d{6})(?!\\d)", normalized)
    if not match:
        match = re.search(r"(?<!\\d)(\\d{2})\\s*(\\d{2})\\s*(\\d{6})(?!\\d)", normalized)
    if match:
        series = match.group(1) + " " + match.group(2)
        number = match.group(3)
    else:
        # Some scans place the four series digits and six number digits on separate lines.
        match = re.search(r"(?<!\\d)(\\d{4})\\D{1,20}(\\d{6})(?!\\d)", normalized)
        if match:
            series = match.group(1)[:2] + " " + match.group(1)[2:]
            number = match.group(2)
    dates = []
    for value in re.findall(r"(?<!\\d)(\\d{2})[. /-](\\d{2})[. /-](\\d{4})(?!\\d)", normalized):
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
                found = re.search(r"(\\d{2})[. /-](\\d{2})[. /-](\\d{4})", tail)
                if found:
                    try:
                        expiry = datetime.strptime(found.group(0).replace("/", ".").replace("-", "."), "%d.%m.%Y").date().isoformat()
                        break
                    except ValueError:
                        pass
        if expiry is None:
            expiry = max(dates)
    return {"license_series": series, "license_number": number, "license_expires_at": expiry}


def recognize_license(content: bytes, suffix: str):
    pages = _images_from_upload(content, suffix)
    texts = []
    for image in pages:
        text = pytesseract.image_to_string(image, lang="rus+eng", config="--psm 6")
        texts.append(text)
    combined = "\\n".join(texts)
    result = _parse_license(combined)
    result["recognized_text"] = combined[:12000]
    result["pages_processed"] = len(pages)
    return result
