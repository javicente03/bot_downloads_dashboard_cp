import csv
from datetime import date, datetime
from pathlib import Path
import re
import polars as pl
from rich.console import Console
from rich.table import Table

from bots.amano_japon_bot import (
    AMANO_JP_MAX_LENGTHS,
    PARKING_LOT_TO_SEDE,
    TRACKING_HEADER_MAP,
    TRACKING_POLARS_SCHEMA,
    TRANSACTIONS_HEADER_MAP,
    TRANSACTIONS_POLARS_SCHEMA,
    AmanoJaponBot,
)
from core.base_bot import BaseBot
from core.database import SQLServerManager

console = Console()

SEDE_FOLDER_ALIASES: dict[str, str] = {
    "pld": "pld",
    "puente la dehesa": "pld",
    "puente_la_dehesa": "pld",
    "quillota": "quillota",
    "mall paseo shopping quillota": "quillota",
    "homecenter": "homecenter",
    "homecenter las condes": "homecenter",
    "homecenter_las_condes": "homecenter",
    "hclc": "homecenter",
    "plazuela": "plazuela",
    "strip center pte alto": "plazuela",
    "conquistadores": "conquistadores",
    "los conquistadores": "conquistadores",
    "los_conquistadores": "conquistadores",
    "indisa": "conquistadores",
    "cl. indisa los conquistadores": "conquistadores",
}

REPORTE_FOLDER_ALIASES: dict[str, str] = {
    "transacciones": "transacciones",
    "transaccion": "transacciones",
    "transactions": "transacciones",
    "transaction": "transacciones",
    "tracking": "tracking",
    "seguimiento": "tracking",
}


class AmanoJaponHistoricoBot(BaseBot):
    name = "amano_japon_historico"
    description = "Carga CSV históricos locales de Amano Japón organizados por <sede>/<reporte>"

    def __init__(self, params: dict | None = None):
        super().__init__(params)
        self._discovered_files: list[tuple[str, str, Path]] = []
        self._summary_stats: list[dict[str, object]] = []

    # -------------------------------------------------------------------------
    # Lectura segura de encoding y normalización de nombres
    # -------------------------------------------------------------------------
    @staticmethod
    def _read_csv_text(csv_path: Path) -> str:
        """Lee CSV soportando UTF-8 con/sin BOM (pld/quillota) y fallback ANSI/cp1252."""
        raw_bytes = csv_path.read_bytes()
        for encoding in ("utf-8-sig", "cp1252", "latin-1"):
            try:
                return raw_bytes.decode(encoding)
            except UnicodeDecodeError:
                continue
        return raw_bytes.decode("utf-8", errors="replace")

    @staticmethod
    def _normalize_sede(folder_name: str) -> str | None:
        key = " ".join(folder_name.lower().strip().replace("-", " ").split())
        return SEDE_FOLDER_ALIASES.get(key)

    @staticmethod
    def _normalize_reporte(folder_name: str) -> str | None:
        key = " ".join(folder_name.lower().strip().replace("-", " ").split())
        return REPORTE_FOLDER_ALIASES.get(key)

    @staticmethod
    def _extract_date_from_filename(csv_path: Path) -> date | None:
        """
        Extrae fecha ancla desde cualquiera de los formatos de ExACT observados:
        - IndisaLosConquistadoresTrackingReport_20240102_000000.csv -> 2024-01-02
        - HCLCTrackingReport_20250905_000000.csv -> 2025-09-05
        - 20250707_TrackingReport.csv -> 2025-07-07
        - TrackingReport_20240101_000000.csv -> 2024-01-01
        """
        stem = csv_path.stem

        iso_match = re.search(r"(20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])", stem)
        if iso_match:
            try:
                return date(int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3)))
            except ValueError:
                pass

        compact_match = re.search(
            r"(?:^|[^0-9])(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?:[^0-9]|$)",
            stem,
        )
        if compact_match:
            try:
                return date(
                    int(compact_match.group(1)),
                    int(compact_match.group(2)),
                    int(compact_match.group(3)),
                )
            except ValueError:
                pass

        return None

    def _validate_csv_matches_folder(
        self,
        csv_path: Path,
        expected_sede: str,
        expected_reporte: str,
    ) -> None:
        """Verifica que las cabeceras y el Parking Lot coincidan con la carpeta destino."""
        text_content = self._read_csv_text(csv_path)
        reader = csv.reader(text_content.splitlines())
        headers = next(reader, None)
        first_row = next(reader, None)

        if not headers:
            return

        header_set = {h.strip() for h in headers}
        is_tracking_header = bool({"Exit Equipment", "Equipo de salida"} & header_set)
        detected_reporte = "tracking" if is_tracking_header else "transacciones"

        if detected_reporte != expected_reporte:
            raise ValueError(
                f"Inconsistencia de reporte en '{csv_path.name}': está en carpeta '{expected_reporte}', "
                f"pero sus columnas pertenecen a '{detected_reporte}'."
            )

        if first_row and first_row[0].strip():
            detected_sede = PARKING_LOT_TO_SEDE.get(first_row[0].strip().lower())
            if detected_sede and detected_sede != expected_sede:
                raise ValueError(
                    f"Inconsistencia de sede en '{csv_path.name}': está en carpeta '{expected_sede}', "
                    f"pero el contenido pertenece a '{detected_sede}' ('{first_row[0].strip()}')."
                )

    # -------------------------------------------------------------------------
    # Fase 1: Descubrimiento de archivos en <dir>/<sede>/<reporte>/*.csv
    # -------------------------------------------------------------------------
    async def extract(self) -> list[Path]:
        self._discovered_files.clear()
        self._summary_stats.clear()

        root_param = self.params.get("dir", "").strip()
        if not root_param:
            raise ValueError(
                'Debes indicar la carpeta raíz con -p dir="old_data\\amano_japon"'
            )

        root_dir = Path(root_param)
        if not root_dir.exists() or not root_dir.is_dir():
            raise FileNotFoundError(f"La carpeta especificada no existe: {root_dir}")

        sede_filter = self.params.get("sede", "todas").lower().strip()
        reporte_filter = self.params.get("reporte", "todos").lower().strip()

        if sede_filter != "todas":
            norm_sede = self._normalize_sede(sede_filter)
            if not norm_sede:
                raise ValueError(f"Filtro de sede no válido: '{sede_filter}'")
            sede_filter = norm_sede

        if reporte_filter != "todos":
            norm_rep = self._normalize_reporte(reporte_filter)
            if not norm_rep:
                raise ValueError(f"Filtro de reporte no válido: '{reporte_filter}'")
            reporte_filter = norm_rep

        files: list[Path] = []

        for sede_dir in sorted(p for p in root_dir.iterdir() if p.is_dir()):
            sede_key = self._normalize_sede(sede_dir.name)
            if not sede_key:
                self.log.warning(f"Carpeta ignorada (sede desconocida): {sede_dir.name}")
                continue
            if sede_filter != "todas" and sede_key != sede_filter:
                continue

            for rep_dir in sorted(p for p in sede_dir.iterdir() if p.is_dir()):
                reporte_key = self._normalize_reporte(rep_dir.name)
                if not reporte_key:
                    self.log.warning(
                        f"[{sede_key.upper()}] Subcarpeta ignorada: {rep_dir.name}"
                    )
                    continue
                if reporte_filter != "todos" and reporte_key != reporte_filter:
                    continue

                csv_files = sorted(rep_dir.rglob("*.csv"))
                self.log.info(
                    f"[{sede_key.upper()} - {reporte_key.upper()}] {len(csv_files)} CSV encontrado(s)."
                )

                for csv_path in csv_files:
                    try:
                        self._validate_csv_matches_folder(csv_path, sede_key, reporte_key)
                        self._discovered_files.append((sede_key, reporte_key, csv_path))
                        files.append(csv_path)
                    except Exception as exc:
                        self.log.error(f"Error validando {csv_path}: {exc}")
                        self.record_error(sede_key, reporte_key, "N/A", str(exc))

        return files

    # -------------------------------------------------------------------------
    # Fase 2: Detección de formato de fecha (DMY vs MDY), parseo y deduplicación
    # -------------------------------------------------------------------------
    @staticmethod
    def _detect_date_format(
        rows: list[list[str]],
        date_col_indices: list[int],
        file_date: date | None = None,
        folder_default_fmt: str = "DMY",
    ) -> tuple[str, bool]:
        """
        Determina si el CSV usa 'DMY' (DD/MM/YYYY o DD-MM-YYYY) o 'MDY' (MM/DD/YYYY),
        desacoplado completamente del idioma de las cabeceras:
        - conquistadores: cabeceras EN + fechas MDY (1/2/2024, 12/26/2023)
        - homecenter / plazuela: cabeceras EN + fechas DMY (2/1/2024, 21/12/2023)
        - pld / quillota: cabeceras ES + fechas DMY con guiones (01-01-2024, 25-12-2023)
        """
        samples: list[tuple[int, int, int]] = []

        for row in rows[:500]:
            for idx in date_col_indices:
                if idx >= len(row):
                    continue
                raw = row[idx].strip()
                if not raw:
                    continue
                date_part = raw.split(" ")[0].replace("-", "/")
                parts = date_part.split("/")
                if len(parts) == 3 and all(p.isdigit() for p in parts):
                    p1, p2, yr = int(parts[0]), int(parts[1]), int(parts[2])
                    if p1 > 12:
                        return "DMY", True
                    if p2 > 12:
                        return "MDY", True
                    samples.append((p1, p2, yr))

        # Si los días están entre 1 y 12, desambiguamos contra la fecha del nombre del archivo
        if file_date is not None and samples:
            dmy_hits = sum(
                1 for p1, p2, yr in samples
                if yr == file_date.year and p2 == file_date.month and p1 == file_date.day
            )
            mdy_hits = sum(
                1 for p1, p2, yr in samples
                if yr == file_date.year and p1 == file_date.month and p2 == file_date.day
            )
            if dmy_hits > mdy_hits:
                return "DMY", True
            if mdy_hits > dmy_hits:
                return "MDY", True

        return folder_default_fmt, False

    @staticmethod
    def _parse_datetime_by_format(raw: str | None, date_fmt: str) -> datetime | None:
        if not raw:
            return None
        val = raw.strip()
        if not val:
            return None

        formats = (
            (
                "%m/%d/%Y %H:%M",
                "%m/%d/%Y %H:%M:%S",
                "%m-%d-%Y %H:%M",
                "%m-%d-%Y %H:%M:%S",
                "%m/%d/%Y",
                "%m-%d-%Y",
            )
            if date_fmt == "MDY"
            else (
                "%d/%m/%Y %H:%M",
                "%d/%m/%Y %H:%M:%S",
                "%d-%m-%Y %H:%M",
                "%d-%m-%Y %H:%M:%S",
                "%d/%m/%Y",
                "%d-%m-%Y",
            )
        )
        for fmt in formats:
            try:
                return datetime.strptime(val, fmt)
            except ValueError:
                continue
        raise ValueError(f"Formato de fecha inesperado '{val}' (formato={date_fmt})")

    @staticmethod
    def _parse_number_agnostic(raw: str | None, default_zero: bool = True) -> float | None:
        """
        Soporta miles con punto ('1.200' en Quillota/PLD), miles con coma ('3,350' en
        Conquistadores) y decimales estándar ('1500.00' / '1500,50').
        """
        if raw is None:
            return 0.0 if default_zero else None
        val = raw.strip()
        if not val:
            return 0.0 if default_zero else None

        if "," in val and "." in val:
            if val.rfind(",") > val.rfind("."):
                cleaned = val.replace(".", "").replace(",", ".")
            else:
                cleaned = val.replace(",", "")
        elif "," in val:
            if val.count(",") > 1:
                cleaned = val.replace(",", "")
            else:
                left, right = val.split(",")
                cleaned = f"{left}{right}" if (len(right) == 3 and left.lstrip("-") != "0") else f"{left}.{right}"
        elif "." in val:
            if val.count(".") > 1:
                cleaned = val.replace(".", "")
            else:
                left, right = val.split(".")
                cleaned = f"{left}{right}" if (len(right) == 3 and left.lstrip("-") != "0") else val
        else:
            cleaned = val

        return round(float(cleaned), 2)

    @staticmethod
    def _resolve_row_report_date(
        report_key: str,
        entry_dt: datetime | None,
        payment_dt: datetime | None,
        exit_dt: datetime | None,
    ) -> date | None:
        if report_key == "transacciones":
            chosen = payment_dt or exit_dt or entry_dt
        else:
            chosen = exit_dt or payment_dt or entry_dt
        return chosen.date() if chosen else None

    def _parse_single_csv(
        self,
        sede_key: str,
        report_key: str,
        csv_path: Path,
        folder_date_fmt: str,
    ) -> tuple[pl.DataFrame, str, bool]:
        schema = TRACKING_POLARS_SCHEMA if report_key == "tracking" else TRANSACTIONS_POLARS_SCHEMA
        file_date = self._extract_date_from_filename(csv_path)

        raw_text = self._read_csv_text(csv_path)
        all_rows = list(csv.reader(raw_text.splitlines()))

        if len(all_rows) <= 1:
            return pl.DataFrame(schema=schema), folder_date_fmt, False

        raw_headers = [h.strip() for h in all_rows[0]]
        data_rows = [r for r in all_rows[1:] if any(cell.strip() for cell in r)]
        if not data_rows:
            return pl.DataFrame(schema=schema), folder_date_fmt, False

        header_map = TRACKING_HEADER_MAP if report_key == "tracking" else TRANSACTIONS_HEADER_MAP
        canonical_headers = [header_map.get(h, "") for h in raw_headers]

        unmapped = [h for h, c in zip(raw_headers, canonical_headers) if not c]
        if unmapped:
            raise ValueError(f"Columnas desconocidas en {csv_path.name}: {unmapped}")

        date_fields = {"entry_date", "payment_date", "exit_date"}
        date_indices = [i for i, c in enumerate(canonical_headers) if c in date_fields]
        date_fmt, confirmed = self._detect_date_format(
            data_rows,
            date_indices,
            file_date=file_date,
            folder_default_fmt=folder_date_fmt,
        )

        int_fields = {
            "area_id",
            "t_total_number",
            "paid_equipment_number",
            "entry_equipment_number",
            "exit_equipment_number",
        }
        zero_float_fields = {
            "parking_fee",
            "payment",
            "credit",
            "cash_sales",
            "credit_sales",
            "disc_total",
            "misc_sales",
        }
        nullable_float_fields = {
            *(f"discount_{i}" for i in range(1, 10)),
            "fiscal_amount_1",
            "fiscal_amount_2",
            "fiscal_amount_3",
        }

        sanitized_records: list[dict[str, object]] = []
        skipped_no_date = 0

        for raw_row in data_rows:
            padded = raw_row + [""] * (len(canonical_headers) - len(raw_row))
            raw_dict = dict(zip(canonical_headers, padded))

            entry_dt = self._parse_datetime_by_format(raw_dict.get("entry_date"), date_fmt)
            payment_dt = self._parse_datetime_by_format(raw_dict.get("payment_date"), date_fmt)
            exit_dt = self._parse_datetime_by_format(raw_dict.get("exit_date"), date_fmt)

            rep_date = self._resolve_row_report_date(report_key, entry_dt, payment_dt, exit_dt)
            if rep_date is None:
                skipped_no_date += 1
                continue

            clean_row: dict[str, object] = {}
            for col in schema:
                if col == "sede":
                    clean_row[col] = sede_key
                elif col == "fecha_reporte":
                    clean_row[col] = rep_date
                elif col == "archivo_origen":
                    clean_row[col] = csv_path.name
                elif col == "entry_date":
                    clean_row[col] = entry_dt
                elif col == "payment_date":
                    clean_row[col] = payment_dt
                elif col == "exit_date":
                    clean_row[col] = exit_dt
                elif col in int_fields:
                    clean_row[col] = AmanoJaponBot._parse_exact_int(raw_dict.get(col))
                elif col in zero_float_fields:
                    clean_row[col] = self._parse_number_agnostic(raw_dict.get(col), default_zero=True)
                elif col in nullable_float_fields:
                    clean_row[col] = self._parse_number_agnostic(raw_dict.get(col), default_zero=False)
                else:
                    clean_row[col] = AmanoJaponBot._clean_text(raw_dict.get(col))

            sanitized_records.append(clean_row)

        if skipped_no_date:
            self.log.warning(
                f"[{sede_key.upper()} - {report_key.upper()}] {csv_path.name}: "
                f"{skipped_no_date} fila(s) omitida(s) sin ninguna fecha válida."
            )

        if not sanitized_records:
            return pl.DataFrame(schema=schema), date_fmt, confirmed

        df = pl.DataFrame(sanitized_records, schema=schema)

        truncate_exprs = [
            pl.col(col).str.slice(0, max_len).alias(col)
            for col, max_len in AMANO_JP_MAX_LENGTHS.items()
            if col in df.columns
        ]
        if truncate_exprs:
            df = df.with_columns(truncate_exprs)

        return df, date_fmt, confirmed

    def transform(self, files: list[Path]) -> list[tuple[str, str, str, pl.DataFrame]]:
        """
        Consolida los CSV por (sede, reporte), elimina duplicados entre archivos
        y particiona los lotes por fecha_reporte (YYYY-MM-DD).
        """
        desde_str = self.params.get("desde", "").strip()
        hasta_str = self.params.get("hasta", "").strip()
        desde_dt = datetime.strptime(desde_str, "%Y-%m-%d").date() if desde_str else None
        hasta_dt = datetime.strptime(hasta_str, "%Y-%m-%d").date() if hasta_str else None

        grouped_dfs: dict[tuple[str, str], list[pl.DataFrame]] = {}
        confirmed_folder_fmt: dict[tuple[str, str], str] = {}

        for sede_key, reporte_key, csv_path in self._discovered_files:
            folder_fmt = confirmed_folder_fmt.get((sede_key, reporte_key), "DMY")
            try:
                df, used_fmt, was_confirmed = self._parse_single_csv(
                    sede_key, reporte_key, csv_path, folder_fmt
                )
                if was_confirmed:
                    confirmed_folder_fmt[(sede_key, reporte_key)] = used_fmt

                if df.is_empty():
                    continue

                if desde_dt is not None:
                    df = df.filter(pl.col("fecha_reporte") >= desde_dt)
                if hasta_dt is not None:
                    df = df.filter(pl.col("fecha_reporte") <= hasta_dt)

                if not df.is_empty():
                    grouped_dfs.setdefault((sede_key, reporte_key), []).append(df)
            except Exception as exc:
                self.log.error(
                    f"[{sede_key.upper()} - {reporte_key.upper()}] Fallo parseando {csv_path.name}: {exc}"
                )
                self.record_error(sede_key, reporte_key, "N/A", f"{csv_path.name}: {exc}")

        batches: list[tuple[str, str, str, pl.DataFrame]] = []

        for (sede_key, reporte_key), df_list in sorted(grouped_dfs.items()):
            combined = pl.concat(df_list, how="vertical")
            before_dedup = combined.height

            business_cols = [c for c in combined.columns if c not in ("archivo_origen", "fecha_carga")]
            combined = combined.unique(subset=business_cols, keep="first", maintain_order=True)
            duplicates_removed = before_dedup - combined.height

            unique_dates = (
                combined.select(pl.col("fecha_reporte").unique().sort())
                .to_series()
                .to_list()
            )

            fmt_label = confirmed_folder_fmt.get((sede_key, reporte_key), "DMY (default)")
            self.log.info(
                f"[{sede_key.upper()} - {reporte_key.upper()}] Consolidado: {combined.height:,} filas únicas "
                f"({duplicates_removed:,} duplicadas eliminadas) en {len(unique_dates)} día(s) [formato={fmt_label}]."
            )

            for day_obj in unique_dates:
                day_iso = day_obj.isoformat()
                day_df = combined.filter(pl.col("fecha_reporte") == day_obj)
                batches.append((sede_key, reporte_key, day_iso, day_df))

        return batches

    # -------------------------------------------------------------------------
    # Fase 3: Carga en SQL Server sin tocar bot_ejecuciones ni pisar data real
    # -------------------------------------------------------------------------
    def load(self, batches: list[tuple[str, str, str, pl.DataFrame]]) -> int:
        if not batches:
            return 0

        dry_run = self.params.get("dry_run", "false").lower().strip() == "true"
        skip_existing = self.params.get("skip_existing", "true").lower().strip() != "false"

        SQLServerManager.check_connection()

        existing_cache: dict[tuple[str, str], set[str]] = {}
        total_inserted = 0
        inserted_days = 0
        skipped_days = 0

        for sede_key, reporte_key, day_iso, day_df in batches:
            table_name = (
                "amano_japon_tracking"
                if reporte_key == "tracking"
                else "amano_japon_transactions"
            )

            if (sede_key, table_name) not in existing_cache:
                existing_cache[(sede_key, table_name)] = SQLServerManager.get_existing_report_dates(
                    table_name=table_name,
                    sede=sede_key,
                    schema="dbo",
                )

            already_in_db = day_iso in existing_cache[(sede_key, table_name)]

            if skip_existing and already_in_db:
                skipped_days += 1
                self._summary_stats.append({
                    "sede": sede_key,
                    "reporte": reporte_key,
                    "fecha": day_iso,
                    "filas": day_df.height,
                    "accion": "OMITIDO (ya existe en BD)",
                })
                continue

            if dry_run:
                self._summary_stats.append({
                    "sede": sede_key,
                    "reporte": reporte_key,
                    "fecha": day_iso,
                    "filas": day_df.height,
                    "accion": "SIMULACIÓN (se insertaría)" if not already_in_db else "SIMULACIÓN (sobrescribiría)",
                })
                continue

            try:
                inserted = SQLServerManager.replace_by_sede_and_dates(
                    df=day_df,
                    table_name=table_name,
                    sede=sede_key,
                    date_column="fecha_reporte",
                    schema="dbo",
                )
                total_inserted += inserted
                inserted_days += 1
                existing_cache[(sede_key, table_name)].add(day_iso)

                self._summary_stats.append({
                    "sede": sede_key,
                    "reporte": reporte_key,
                    "fecha": day_iso,
                    "filas": inserted,
                    "accion": "INSERTADO",
                })
            except Exception as exc:
                self.log.error(f"[{sede_key.upper()} - {reporte_key.upper()}] Error en {day_iso}: {exc}")
                self.record_error(sede_key, reporte_key, day_iso, str(exc))

        self._print_summary_table(dry_run, inserted_days, skipped_days, total_inserted)
        return total_inserted

    def _print_summary_table(
        self,
        dry_run: bool,
        inserted_days: int,
        skipped_days: int,
        total_inserted: int,
    ) -> None:
        title = "Resumen Simulación Histórica (DRY-RUN)" if dry_run else "Resumen Carga Histórica Amano Japón"
        table = Table(title=title)
        table.add_column("Sede", style="cyan")
        table.add_column("Reporte", style="white")
        table.add_column("Fecha", style="yellow")
        table.add_column("Filas", justify="right")
        table.add_column("Acción", style="green")

        for row in self._summary_stats[:40]:
            table.add_row(
                str(row["sede"]),
                str(row["reporte"]),
                str(row["fecha"]),
                f"{int(row['filas']):,}",
                str(row["accion"]),
            )
        if len(self._summary_stats) > 40:
            table.add_row("...", "...", f"(+{len(self._summary_stats) - 40} lotes más)", "...", "...")

        console.print(table)
        console.print(
            f"[bold]Totales:[/bold] Días cargados={inserted_days} | "
            f"Días omitidos por ya existir={skipped_days} | Filas insertadas={total_inserted:,}"
        )

    def cleanup(self, files: list[Path]) -> None:
        """Protección: nunca borra los CSV históricos de old_data."""
        self.log.info("Los archivos históricos originales se conservan intactos en disco.")