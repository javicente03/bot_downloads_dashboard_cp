from collections import defaultdict
from pathlib import Path
from bots.amano_europa_historico_bot import AmanoEuropaHistoricoBot

root = Path(r"old_data\amano_europa\uandes")
all_files = sorted(p for p in root.rglob("*") if p.is_file())

exts = defaultdict(int)
for f in all_files:
    exts[f.suffix.lower() or "(sin ext)"] += 1
print("Total archivos:", len(all_files), "| Por extensión:", dict(exts))

groups = defaultdict(list)
for f in sorted(root.rglob("*.csv")):
    df, headers = AmanoEuropaHistoricoBot._read_clean_csv(f)
    if df.is_empty():
        groups[("VACIO", ())].append((f.name, df))
        continue
    try:
        variant = AmanoEuropaHistoricoBot._detect_report_variant(f, headers)
    except Exception as exc:
        variant = ("NO_RECONOCIDO", str(exc))
    groups[(variant, tuple(headers))].append((f.name, df))

for (variant, headers), items in groups.items():
    print("\n" + "=" * 90)
    print(f"Variante: {variant} | Archivos: {len(items)} | Ejemplos: {[x[0] for x in items[:3]]}")
    print(f"Cabeceras ({len(headers)}): {list(headers)}")
    sample_df = items[0][1]
    if not sample_df.is_empty():
        print("Primeras 2 filas:")
        print(sample_df.head(2))