import csv
from collections import Counter, defaultdict
from pathlib import Path
import sys
import unicodedata


def slugify_header(text_val: str) -> str:
    clean = unicodedata.normalize("NFKD", text_val).encode("ascii", "ignore").decode("ascii")
    clean = clean.lower().strip()
    out = [ch if ch.isalnum() else "_" for ch in clean]
    return "_".join(part for part in "".join(out).split("_") if part)


def detect_encoding_and_lines(path: Path) -> tuple[str, list[str]]:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            lines = [ln for ln in text.splitlines() if ln.strip()]
            return enc, lines
        except UnicodeDecodeError:
            continue
    return "latin-1", [ln for ln in raw.decode("latin-1", errors="replace").splitlines() if ln.strip()]


def get_prefix(filename: str) -> str:
    return filename.split("__")[0] if "__" in filename else filename


def main() -> None:
    if len(sys.argv) < 2:
        print('Uso: python inspect_recoleta.py "ruta\\a\\la\\carpeta"')
        sys.exit(1)

    root = Path(sys.argv[1])
    if not root.exists():
        print(f"No existe la ruta: {root}")
        sys.exit(1)

    csv_files = sorted(root.rglob("*.csv"))
    print(f"Total CSV encontrados: {len(csv_files)}\n")

    prefix_counts: Counter[str] = Counter()
    encodings: Counter[str] = Counter()
    delimiters: Counter[str] = Counter()
    empty_files = 0

    # prefix -> tuple(headers) -> list[filename]
    header_variants: dict[str, dict[tuple[str, ...], list[str]]] = defaultdict(lambda: defaultdict(list))
    # prefix -> (filename, delimiter, header_row, sample_rows)
    samples: dict[str, tuple[str, str, list[str], list[list[str]]]] = {}

    for path in csv_files:
        prefix = get_prefix(path.name)
        prefix_counts[prefix] += 1

        enc, lines = detect_encoding_and_lines(path)
        encodings[enc] += 1

        if not lines:
            empty_files += 1
            continue

        first_line = lines[0]
        delim = ";" if first_line.count(";") >= first_line.count(",") else ","
        delimiters[delim] += 1

        reader = csv.reader(lines[:6], delimiter=delim, quotechar='"')
        parsed = list(reader)
        if not parsed:
            empty_files += 1
            continue

        headers = tuple(h.strip() for h in parsed[0] if h.strip() != "")
        header_variants[prefix][headers].append(path.name)

        if prefix not in samples and len(parsed) > 1:
            samples[prefix] = (path.name, delim, list(headers), parsed[1:5])

    print("=== 1. RESUMEN POR PREFIJO ===")
    for pref, cnt in sorted(prefix_counts.items()):
        print(f"  - {pref}: {cnt} archivo(s)")
    print(f"\nEncodings detectados: {dict(encodings)}")
    print(f"Delimitadores detectados: {dict(delimiters)}")
    print(f"Archivos completamente vacíos: {empty_files}\n")

    print("=== 2. AUDITORÍA DE CABECERAS (TODAS LAS VARIANTES) ===")
    for pref, variants in sorted(header_variants.items()):
        print(f"\n>>> Prefijo: {pref} ({len(variants)} variante(s) de cabecera)")
        for idx, (hdrs, fnames) in enumerate(variants.items(), start=1):
            slugs = [slugify_header(h) for h in hdrs]
            print(f"  Variante #{idx} ({len(fnames)} archivos, ej: {fnames[0]} .. {fnames[-1]}):")
            print(f"    Original ({len(hdrs)} cols): {list(hdrs)}")
            print(f"    Slugify  ({len(slugs)} cols): {slugs}")

    print("\n=== 3. MUESTRA DE FILAS POR TIPO DE ARCHIVO ===")
    for pref, (fname, delim, hdrs, rows) in sorted(samples.items()):
        print(f"\n>>> Muestra de {pref} (archivo: {fname} | delim: '{delim}')")
        for r_idx, row in enumerate(rows, start=1):
            pairs = {hdrs[i]: row[i] for i in range(min(len(hdrs), len(row))) if row[i].strip()}
            print(f"  Fila {r_idx}: {pairs}")


if __name__ == "__main__":
    main()