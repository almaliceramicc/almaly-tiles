#!/usr/bin/env python3
"""Собирает сайт-каталог плитки и QR-коды.

Как добавить фото: положить файлы в photos/<АРТИКУЛ>/ и запустить `python3 build.py`.
Порядок фото — по имени файла (01, 02, ...). Первое фото становится обложкой.

Список карточек (arts.txt) и фото присылает дилерский портал. Ночной запуск
этого скрипта читает arts.txt, но не возвращает в него строки из Google-таблицы.
"""
import csv, hashlib, json, re, shutil, textwrap, unicodedata
from pathlib import Path

import qrcode
from qrcode.constants import ERROR_CORRECT_H
from PIL import Image, ImageDraw, ImageFont, ImageOps

ROOT = Path(__file__).parent
SITE, QR = ROOT / "docs", ROOT / "qr"
PHOTOS = ROOT / "photos"
CFG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
BASE = CFG["base_url"].rstrip("/")

FULL_W, THUMB_W = 1600, 700
EXT = {".jpg", ".jpeg", ".png", ".webp"}
FONT = next(f for f in ("/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
                        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
            if Path(f).exists())

SURFACE = {"ГЛ": "Глянец", "MT": "Матовая", "МТ": "Матовая", "САТИН": "Сатин",
           "КАРВИНГ": "Карвинг", "ПАНЧ КАРВИНГ": "Панч-карвинг"}



def order_rank():
    """Артикул -> место из order.txt; не указанные идут после, по алфавиту."""
    p = Path(__file__).parent / "order.txt"
    lines = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
    arts = [l.split("#")[0].strip().upper() for l in lines]
    return {a: i for i, a in enumerate(a for a in arts if a)}


def tile_key(t, rank=None):
    rank = order_rank() if rank is None else rank
    return (not t["photos"], t["format"], rank.get(t["art"].upper(), len(rank)), t["name"])

def norm(s):
    return " ".join(unicodedata.normalize("NFC", s).upper().replace("Ё", "Е").split())


def num(v):
    """«174,96» / «1 328,4» / пусто -> float."""
    try:
        return float(v.replace("\xa0", "").replace(" ", "").replace(",", "."))
    except (ValueError, AttributeError):
        return 0.0


# Кириллические буквы-двойники в артикулах: «VHF600085С» и «VHF600085C» — одна плитка.
CYR = str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX")

def hkey(s):
    """Заголовок колонки без учёта регистра, лишних пробелов и BOM."""
    return " ".join(str(s or "").replace("\ufeff", "").replace("\xa0", " ").split()).upper()


class Row(dict):
    """Строка таблицы: колонки ищутся по нормализованному заголовку (hkey)."""
    def __getitem__(self, key):
        return super().__getitem__(hkey(key))

    def get(self, key, default=None):
        return super().get(hkey(key), default)

    def __contains__(self, key):
        return super().__contains__(hkey(key))


def ci_rows(reader):
    """Строки csv.DictReader с ключами, нормализованными через hkey."""
    for row in reader:
        yield Row({hkey(k): ("" if v is None else v) for k, v in row.items() if k is not None})



def wanted_arts(path):
    """Список артикулов для каталога из arts.txt (по одному в строке, # — комментарий)."""
    lines = path.read_text(encoding="utf-8").splitlines()
    return {a.strip().upper().translate(CYR) for a in lines if a.strip() and not a.startswith("#")}


def sku_key(s):
    """Артикул без учёта регистра, пробелов и кириллических двойников."""
    return "".join(str(s).split()).upper().translate(CYR)


def fmt_key(s):
    return norm(s).replace("Х", "X").replace("×", "X").replace(" ", "")


def ru_name(s):
    """Русская часть названия: латиница и NEW отбрасываются, повтор слова снимается."""
    text = unicodedata.normalize("NFC", str(s)).upper().replace("Ё", "Е")
    words = []
    for w in re.findall(r"[А-Я0-9]+", text):
        if w != "NEW" and w not in words:
            words.append(w)
    return " ".join(words)


def attach_faces(tiles):
    """Количество лиц из faces.json: сначала sku, иначе название + формат.
    Берём site_faces — в нём уже учтено правило +1 для 2/3/4 лиц."""
    path = ROOT / "faces.json"
    if not path.exists():
        return
    by_sku = {sku_key(t["art"]): t for t in tiles}
    used = set()
    pending = []
    for item in json.loads(path.read_text(encoding="utf-8")):
        tile = by_sku.get(sku_key(item["sku"]))
        if tile:
            tile["faces"] = int(item["site_faces"])
            used.add(sku_key(tile["art"]))
        else:
            pending.append(item)
    for item in pending:
        want_fmt, want_name = fmt_key(item["format"]), ru_name(item["name"])
        cands = [t for t in tiles if sku_key(t["art"]) not in used
                 and fmt_key(t["format"]) == want_fmt and ru_name(t["name"]) == want_name]
        if len(cands) == 1:
            cands[0]["faces"] = int(item["site_faces"])
            used.add(sku_key(cands[0]["art"]))


def catalog():
    """Только артикулы из arts.txt; данные и остатки — из таблицы."""
    want = wanted_arts(ROOT / "arts.txt")
    tiles = []
    for f in sorted((ROOT / "data").glob("*.csv")):
        for row in ci_rows(csv.DictReader(f.open(encoding="utf-8"))):
            art, name = row["Артикулы"].strip(), norm(row["НАЗВАНИЯ"])
            status = row["Статус арт."].strip().lower()
            if not name or art.upper().translate(CYR) not in want:
                continue
            fmt = norm(row["ФОРМАТ"]).replace("Х", "X").replace("X", "×")
            stock = {k: num(row[c]) for k, c in (
                ("msk", "СКЛАД Москва"), ("tver", "СКЛАД Тверь"),
                ("msk_res", "РЕЗЕРВ Москва"), ("tver_res", "РЕЗЕРВ Тверь"))}
            tiles.append({
                "art": art,
                "name": name.title(),
                "format": fmt,
                "surface": SURFACE.get(norm(row["ПОКРЫТИЕ"]), row["ПОКРЫТИЕ"].strip().title()),
                "packing": row["ПАКИНГ"].strip(),
                "pallet": row["ПАЛЛЕТ М2/КГ"].strip(),
                "stock": stock,
                "url": f"{BASE}/tile.html?a={art}",
                "is_new": status == "new",
            })
    # Модели, которых нет в таблице: карточка из extra.json, остатков нет.
    found = {t["art"].upper().translate(CYR) for t in tiles}
    for x in json.loads((ROOT / "extra.json").read_text(encoding="utf-8"))["tiles"]:
        art = x["art"].upper().translate(CYR)
        if art in want and art not in found:
            tiles.append(x | {"url": f"{BASE}/tile.html?a={x['art']}", "is_new": False,
                              "stock": dict.fromkeys(("msk", "tver", "msk_res", "tver_res"), 0.0)})
    tiles.sort(key=lambda t: (t["format"], t["name"]))
    lost = want - {t["art"].upper().translate(CYR) for t in tiles}
    if lost:
        print("Нет в таблице (карточки не будет):", ", ".join(sorted(lost)))
    attach_faces(tiles)
    return tiles


def make_images(tile):
    """Ресайз фото артикула в docs/img/<арт>/. В имени файла — хеш исходника,
    поэтому после замены или перестановки фото меняется адрес и кэш не показывает старое."""
    src_dir = PHOTOS / tile["art"]
    src_dir.mkdir(parents=True, exist_ok=True)          # чтобы было куда класть фото
    out_dir = SITE / "img" / tile["art"]
    names, keep = [], set()
    for i, src in enumerate(sorted(p for p in src_dir.iterdir() if p.suffix.lower() in EXT), 1):
        out_dir.mkdir(parents=True, exist_ok=True)
        base = f"{i:02d}.{hashlib.sha1(src.read_bytes()).hexdigest()[:8]}"
        full, thumb = out_dir / f"{base}.jpg", out_dir / f"{base}_t.jpg"
        keep |= {full.name, thumb.name}
        if not full.exists() or not thumb.exists():
            im = ImageOps.exif_transpose(Image.open(src)).convert("RGB")
            big = im.copy(); big.thumbnail((FULL_W, FULL_W), Image.LANCZOS)
            big.save(full, "JPEG", quality=82, optimize=True, progressive=True)
            small = im.copy(); small.thumbnail((THUMB_W, THUMB_W), Image.LANCZOS)
            small.save(thumb, "JPEG", quality=78, optimize=True, progressive=True)
        names.append(base)
    for stale in (p for p in out_dir.iterdir() if p.name not in keep) if out_dir.is_dir() else ():
        stale.unlink()                                   # картинки удалённых фото
    return names


def make_qr(tile):
    """QR с названием модели в центре — артикул на код не выносим."""
    qr = qrcode.QRCode(version=None, error_correction=ERROR_CORRECT_H, box_size=16, border=2)
    qr.add_data(tile["url"]); qr.make(fit=True)
    img = qr.make_image(fill_color="#111111", back_color="white").convert("RGB")
    w, h = img.size

    box_w, box_h = int(w * 0.34), int(h * 0.20)
    x0, y0 = (w - box_w) // 2, (h - box_h) // 2
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([x0, y0, x0 + box_w, y0 + box_h], radius=box_h // 6,
                        fill="white", outline="#111111", width=max(2, w // 300))

    lines = (textwrap.wrap(tile["name"].upper(), width=14) or [""])[:3]
    size = int(box_h / (len(lines) + 0.8))
    while True:
        font = ImageFont.truetype(FONT, size)
        if max(d.textlength(t, font=font) for t in lines) <= box_w * 0.86 or size <= 8:
            break
        size -= 2
    fonts = [font] * len(lines)
    gap = int(size * 0.28)
    total = sum(f.size for f in fonts) + gap * (len(lines) - 1)
    y = y0 + (box_h - total) // 2
    for text, f in zip(lines, fonts):
        d.text((w // 2, y), text, font=f, fill="#111111", anchor="ma")
        y += f.size + gap

    QR.mkdir(exist_ok=True)
    img.resize((1000, 1000), Image.LANCZOS).save(QR / f"{tile['art']}.png", "PNG")


def main():
    tiles = catalog()
    # Таблицу правят вручную: переименованная колонка артикулов однажды уже оставила
    # сайт с пустым каталогом. Лучше уронить прогон, чем стереть живой сайт.
    was = len(json.loads((SITE / "data.json").read_text(encoding="utf-8"))["tiles"]) if (SITE / "data.json").exists() else 0
    if len(tiles) < max(1, was // 2):
        raise SystemExit(f"Отказ: из таблицы собралось {len(tiles)} карточек вместо {was}. "
                         "data.json не тронут — проверьте колонку «Артикулы» и arts.txt.")
    for t in tiles:
        t["photos"] = make_images(t)
        make_qr(t)
    tiles.sort(key=lambda t, r=order_rank(): tile_key(t, r))   # с фото — первыми
    (SITE / "data.json").write_text(
        json.dumps({"base": BASE, "tiles": tiles}, ensure_ascii=False, indent=1), encoding="utf-8")
    shutil.copytree(QR, SITE / "qr", dirs_exist_ok=True)   # QR доступны и с сайта

    with_photo = sum(1 for t in tiles if t["photos"])
    print(f"Плиток: {len(tiles)} | с фото: {with_photo} | без фото: {len(tiles) - with_photo} "
          f"| в наличии (Москва): {sum(1 for t in tiles if t['stock']['msk'] > 0)}")
    empty = [t["art"] for t in tiles if not t["photos"]]
    if empty:
        print("Ждут фото (папки созданы в photos/):", ", ".join(empty))


if __name__ == "__main__":
    main()
