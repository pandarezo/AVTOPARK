import io
import re
from datetime import datetime
import fitz
import pytesseract
from PIL import Image, ImageOps, ImageFilter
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



def _projection_groups(values, threshold, max_gap=8):
    active = [index for index, value in enumerate(values) if value >= threshold]
    if not active:
        return []
    groups = []
    start = previous = active[0]
    for index in active[1:]:
        if index - previous > max_gap:
            groups.append((start, previous + 1))
            start = index
        previous = index
    groups.append((start, previous + 1))
    return groups


def _crop_sts_regions(image: Image.Image):
    """Выделяет карточки СТС на листе со сканами и отсекает белые поля."""
    image = ImageOps.exif_transpose(image).convert("RGB")
    scale = min(1.0, 1000 / max(image.size))
    sample_size = (max(1, int(image.width * scale)), max(1, int(image.height * scale)))
    sample = image.resize(sample_size, Image.Resampling.LANCZOS).convert("L")
    pixels = list(sample.getdata())
    width, height = sample.size
    rows = [0] * height
    columns = [0] * width
    for y in range(height):
        offset = y * width
        count = 0
        for x in range(width):
            if pixels[offset + x] < 232:
                count += 1
                columns[x] += 1
        rows[y] = count

    row_groups = _projection_groups(rows, max(8, int(width * 0.012)), max_gap=max(5, height // 250))
    candidates = []
    for top, bottom in row_groups:
        if bottom - top < height * 0.08:
            continue
        band_columns = columns
        col_groups = _projection_groups(band_columns, max(8, int((bottom - top) * 0.012)),
                                         max_gap=max(5, width // 250))
        for left, right in col_groups:
            if right - left < width * 0.08:
                continue
            area = (right - left) * (bottom - top)
            if area < width * height * 0.025:
                continue
            candidates.append((left, top, right, bottom, area))

    # Убираем вложенные/дублирующиеся области; для типового листа оставляем до двух сторон.
    candidates.sort(key=lambda item: item[4], reverse=True)
    selected = []
    for candidate in candidates:
        left, top, right, bottom, _ = candidate
        if any(left >= x1 and top >= y1 and right <= x2 and bottom <= y2 for x1, y1, x2, y2, _ in selected):
            continue
        selected.append(candidate)
    selected.sort(key=lambda item: (item[1], item[0]))
    if len(selected) > 2:
        selected = sorted(selected, key=lambda item: item[4], reverse=True)[:2]
        selected.sort(key=lambda item: (item[1], item[0]))

    regions = []
    sx, sy = image.width / width, image.height / height
    for left, top, right, bottom, _ in selected:
        margin_x = max(4, int((right - left) * 0.025))
        margin_y = max(4, int((bottom - top) * 0.025))
        box = (
            max(0, int(left * sx) - margin_x),
            max(0, int(top * sy) - margin_y),
            min(image.width, int(right * sx) + margin_x),
            min(image.height, int(bottom * sy) + margin_y),
        )
        if box[2] > box[0] and box[3] > box[1]:
            regions.append(image.crop(box))
    return regions or [image]


def _sts_ocr_text(image: Image.Image):
    gray = ImageOps.autocontrast(ImageOps.grayscale(image))
    scale = max(2, min(3, int(1800 / max(1, gray.width))))
    enlarged = gray.resize((gray.width * scale, gray.height * scale), Image.Resampling.LANCZOS)
    enlarged = ImageOps.autocontrast(enlarged.filter(ImageFilter.UnsharpMask(radius=2, percent=180, threshold=3)))
    binary = enlarged.point(lambda value: 255 if value > 158 else 0)
    outputs = []
    for prepared in (enlarged, binary):
        for psm in (6, 11):
            outputs.append(pytesseract.image_to_string(prepared, lang="rus+eng", config=f"--oem 1 --psm {psm}"))
    return "\n".join(outputs)


def _parse_sts(text: str):
    normalized = text.replace("\r", "\n")
    compact = re.sub(r"\s+", " ", normalized).upper()
    series = number = None
    latin_to_cyrillic = str.maketrans({
        "A": "А", "B": "В", "C": "С", "E": "Е", "H": "Н",
        "K": "К", "M": "М", "O": "О", "P": "Р", "T": "Т", "X": "Х"
    })

    # Встречаются как буквенные серии (77 АА), так и цифровые (99 02).
    patterns = (
        r"(?<![А-ЯA-Z0-9])(\d{2})\s*([А-ЯA-Z]{2})\s*(?:№|N[OО]?|#)?\s*(\d{6})(?!\d)",
        r"(?<!\d)(\d{2})\s*(\d{2})\s*(?:№|N[OО]?|#)\s*(\d{6})(?!\d)",
        r"(?<!\d)(\d{2})\s*(\d{2})\s+(\d{6})(?!\d)",
    )
    for pattern in patterns:
        match = re.search(pattern, compact)
        if match:
            first, second, number = match.groups()
            series = first + " " + second.translate(latin_to_cyrillic)
            break

    lines = [re.sub(r"\s+", " ", line).strip(" :;,-") for line in normalized.splitlines()]
    owner = None
    for index, line in enumerate(lines):
        if re.search(r"(СОБСТВЕННИК|ВЛАДЕЛЕЦ|НАИМЕНОВАНИЕ\s+СОБСТВЕННИКА)", line, re.IGNORECASE):
            value = re.split(r"[:：]", line, maxsplit=1)
            candidate = value[1].strip() if len(value) > 1 else re.sub(
                r"^(?:.*?)(?:СОБСТВЕННИК|ВЛАДЕЛЕЦ|НАИМЕНОВАНИЕ\\s+СОБСТВЕННИКА)\\s*(?:\\([^)]*\\))?\\s*[-–]?\\s*",
                "", line, flags=re.IGNORECASE
            ).strip()
            collected = [candidate] if candidate else []
            for following in lines[index + 1:index + 4]:
                if not following:
                    continue
                if re.search(r"(АДРЕС|МЕСТО\s+ЖИТЕЛЬСТВА|ОСОБЫЕ\s+ОТМЕТКИ|КОД\s+ПОДРАЗДЕЛЕНИЯ|ГОСУДАРСТВЕННЫЙ\s+РЕГИСТРАЦИОННЫЙ|МАРКА|МОДЕЛЬ|VIN)", following, re.IGNORECASE):
                    break
                collected.append(following)
                if len(" ".join(collected)) > 180:
                    break
            owner = " ".join(collected).strip(" .,:;-") or None
            break

    legal_form = r"\b(ООО|АО|ПАО|ОАО|ЗАО|МУП|ГУП|ФГУП|ИП|НКО|СПК|ССПК|КФХ|СХПК|СХПК|ТСЖ|ЖСК|ГСК)\b|ИНДИВИДУАЛЬНЫЙ\s+ПРЕДПРИНИМАТЕЛЬ|ПОТРЕБИТЕЛЬСКИЙ\s+КООПЕРАТИВ"
    legal_entity = owner[:255] if owner and re.search(legal_form, owner, re.IGNORECASE) else None
    return {
        "sts_series": series,
        "sts_number": number,
        "organization_name": legal_entity,
        "recognized_owner": owner,
    }


def recognize_sts(content: bytes, suffix: str):
    pages = _images_from_upload(content, suffix)
    texts = []
    regions_processed = 0
    for page in pages:
        regions = _crop_sts_regions(page)
        for region in regions:
            regions_processed += 1
            texts.append(_sts_ocr_text(region))
    combined = "\n".join(texts)
    result = _parse_sts(combined)
    result["recognized_text"] = combined[:16000]
    result["pages_processed"] = len(pages)
    result["sides_processed"] = regions_processed
    return result
