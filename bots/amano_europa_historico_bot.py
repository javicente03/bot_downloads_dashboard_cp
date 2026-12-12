import csv
from datetime import datetime
from pathlib import Path
import polars as pl
from rich.console import Console
from rich.table import Table

from bots.amano_europa_bot import (
    COLUMN_MAX_LENGTHS,
    DATETIME_COLS,
    DECIMAL_COLS,
    REPORTS_CONFIG,
    TABLE_COLUMNS,
    _slugify_header,
)
from core.base_bot import BaseBot
from core.database import SQLServerManager

console = Console()

VALID_SEDES = {"pichimapu", "indisa", "recoleta", "uandes"}
VALID_REPORTES = {"tickets", "ventas", "descuentos"}


class AmanoEuropaHistoricoBot(BaseBot):
    name = "amano_europa_historico"
    description = "Carga CSV históricos locales de Amano Europa / XOffice (Tickets, Ventas, Descuentos) hacia SQL Server"

    def __init__(self, params: dict | None = None):
        super().__init__(params)
        self._discovered_files: list[Path] = []
        self._summary_stats: list[dict[str, object]] = []

    def _resolve_sede(self) -> str:
        sede = self.params.get("sede", "recoleta").lower().strip()
        if sede not in VALID_SEDES:
            valid = ", ".join(sorted(VALID_SEDES))
            raise ValueError(f"Sede '{sede}' no válida. Opciones: {valid}")
        return sede

    def _resolve_reporte_filter(self) -> str:
        rep = self.params.get("reporte", "todos").lower().strip()
        if rep != "todos" and rep not in VALID_REPORTES:
            valid = ", ".join(["todos", *sorted(VALID_REPORTES)])
            raise ValueError(f"Reporte '{rep}' no válido. Opciones: {valid}")
        return rep

    # -------------------------------------------------------------------------
    # Fase 1: Descubrimiento de CSV en la carpeta local
    # -------------------------------------------------------------------------
    async def extract(self) -> list[Path]:
        self._discovered_files.clear()
        self._summary_stats.clear()

        root_param = self.params.get("dir", "").strip()
        if not root_param:
            raise ValueError('Debes indicar la carpeta raíz con -p dir="old_data\\amano_europa"')

        root_dir = Path(root_param)
        if not root_dir.exists() or not root_dir.is_dir():
            raise FileNotFoundError(f"La carpeta especificada no existe: {root_dir}")

        self._resolve_sede()
        self._resolve_reporte_filter()

        csv_files = sorted(root_dir.rglob("*.csv"))
        self.log.info(f"Archivos CSV encontrados en '{root_dir}': {len(csv_files)}")
        self._discovered_files = csv_files
        return csv_files

    # -------------------------------------------------------------------------
    # Lectura, detección automática de variante y sanitización Polars
    # -------------------------------------------------------------------------
    @staticmethod
    def _read_clean_csv(file_path: Path) -> tuple[pl.DataFrame, list[str]]:
        raw_bytes = file_path.read_bytes()
        content: str | None = None
        for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
            try:
                content = raw_bytes.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        if content is None:
            content = raw_bytes.decode("latin-1", errors="replace")

        lines = [line for line in content.splitlines() if line.strip()]
        if len(lines) <= 1:
            return pl.DataFrame(), []

        first_line = lines[0]
        delimiter = ";" if first_line.count(";") >= first_line.count(",") else ","
        reader = csv.reader(lines, delimiter=delimiter, quotechar='"')
        raw_headers = next(reader, [])

        while raw_headers and raw_headers[-1].strip() == "":
            raw_headers.pop()

        seen: dict[str, int] = {}
        headers: list[str] = []
        for h in raw_headers:
            slug = _slugify_header(h) or "col"
            count = seen.get(slug, 0) + 1
            seen[slug] = count
            headers.append(slug if count == 1 else f"{slug}_{count}")

        num_cols = len(headers)
        rows: list[list[str | None]] = []
        for row in reader:
            if not any(cell.strip() for cell in row):
                continue
            normalized_row = [
                (cell.strip() if cell.strip() != "" else None)
                for cell in row[:num_cols]
            ]
            while len(normalized_row) < num_cols:
                normalized_row.append(None)
            rows.append(normalized_row)

        if not rows:
            return pl.DataFrame(), headers

        return pl.DataFrame(rows, schema={h: pl.Utf8 for h in headers}, orient="row"), headers

    @staticmethod
    def _detect_report_variant(file_path: Path, slug_headers: list[str]) -> tuple[str, str]:
        """
        Identifica el reporte destino y la variante de esquema según las cabeceras
        (con respaldo del nombre del archivo).
        Retorna: (report_key, variant_key)
        """
        header_set = set(slug_headers)
        fname = file_path.name.lower()

        if {"importe_total_a_pagar", "pagado_dinero_de_cambio"} & header_set:
            return "ventas", "ventas"

        if {"importe_a_pagar", "cajero_automatico"} & header_set:
            return "tickets", "tickets"

        if "tipo_de_valor" in header_set and "hora_de_pago" in header_set:
            return "descuentos", "descuentos_nuevo"

        if {"fecha", "descuento", "tarifa", "entrada"} <= header_set and "tipo_de_valor" not in header_set:
            return "descuentos", "descuento_legado"

        if "transaccion_de_pago" in fname or "transacción_de_pago" in fname:
            return "ventas", "ventas"
        if "ticket" in fname:
            return "tickets", "tickets"
        if "descuentos__" in fname:
            return "descuentos", "descuentos_nuevo"
        if "descuento__" in fname:
            return "descuentos", "descuento_legado"

        raise ValueError(f"Estructura de cabeceras no reconocida en '{file_path.name}': {slug_headers[:8]}")

    @staticmethod
    def _parse_dates(df: pl.DataFrame, cols: list[str]) -> pl.DataFrame:
        exprs = []
        for col in cols:
            if col in df.columns:
                cleaned = pl.col(col).str.strip_chars()
                exprs.append(
                    pl.coalesce([
                        cleaned.str.strptime(pl.Datetime("us"), format="%d-%m-%Y %H:%M:%S", strict=False),
                        cleaned.str.strptime(pl.Datetime("us"), format="%d-%m-%Y %H:%M", strict=False),
                        cleaned.str.strptime(pl.Datetime("us"), format="%d/%m/%Y %H:%M:%S", strict=False),
                        cleaned.str.strptime(pl.Datetime("us"), format="%d/%m/%Y %H:%M", strict=False),
                        cleaned.str.strptime(pl.Datetime("us"), format="%Y-%m-%d %H:%M:%S", strict=False),
                        cleaned.str.strptime(pl.Datetime("us"), format="%Y-%m-%d %H:%M", strict=False),
                    ]).alias(col)
                )
        return df.with_columns(exprs) if exprs else df

    @staticmethod
    def _parse_decimals(df: pl.DataFrame, cols: list[str]) -> pl.DataFrame:
        exprs = []
        for col in cols:
            if col in df.columns:
                s = pl.col(col).str.strip_chars()
                both = s.str.contains(",") & s.str.contains(r"\.")
                comma_last = s.str.find(",") > s.str.find(r"\.")
                cleaned = (
                    pl.when(s.is_null() | (s == ""))
                    .then(None)
                    .when(both & comma_last)
                    .then(s.str.replace_all(r"\.", "").str.replace(",", "."))
                    .when(both & ~comma_last)
                    .then(s.str.replace_all(",", ""))
                    .when(s.str.contains(","))
                    .then(
                        pl.when(s.str.contains(r"^-?[1-9]\d*(,\d{3})+$"))
                        .then(s.str.replace_all(",", ""))
                        .otherwise(s.str.replace(",", "."))
                    )
                    .when(s.str.contains(r"\."))
                    .then(
                        pl.when(s.str.contains(r"^-?[1-9]\d*(\.\d{3})+$"))
                        .then(s.str.replace_all(r"\.", ""))
                        .otherwise(s)
                    )
                    .otherwise(s)
                )
                exprs.append(cleaned.cast(pl.Float64, strict=False).round(2).alias(col))
        return df.with_columns(exprs) if exprs else df

    def _align_to_table(self, df: pl.DataFrame, table_name: str, sede_key: str) -> pl.DataFrame:
        df = df.with_columns([
            pl.lit(sede_key).cast(pl.Utf8).alias("sede"),
            pl.col("fecha_reporte").cast(pl.Date),
        ])
        target_cols = TABLE_COLUMNS[table_name]
        missing_exprs = []
        for col in target_cols:
            if col not in df.columns:
                if col in DATETIME_COLS:
                    dtype = pl.Datetime("us")
                elif col in DECIMAL_COLS:
                    dtype = pl.Float64
                else:
                    dtype = pl.Utf8
                missing_exprs.append(pl.lit(None).cast(dtype).alias(col))

        if missing_exprs:
            df = df.with_columns(missing_exprs)

        cast_nulls = [
            pl.col(c).cast(pl.Utf8)
            for c in target_cols
            if df[c].dtype == pl.Null
        ]
        if cast_nulls:
            df = df.with_columns(cast_nulls)

        truncate_exprs = [
            pl.col(c).str.slice(0, COLUMN_MAX_LENGTHS[c]).alias(c)
            for c in target_cols
            if c in COLUMN_MAX_LENGTHS and df[c].dtype == pl.Utf8
        ]
        if truncate_exprs:
            df = df.with_columns(truncate_exprs)

        return df.select(target_cols)

    def _normalize_tickets(self, df: pl.DataFrame, sede_key: str) -> pl.DataFrame:
        rename_map = {
            "perfil_de_acceso": "perfil_acceso",
            "tipo_de_tarjeta": "tipo_tarjeta",
            "hora_de_entrada": "hora_entrada",
            "no_de_matricula": "matricula",
            "hora_de_salida": "hora_salida",
            "hora_de_pago": "hora_pago",
            "importe_a_pagar": "importe_pagar",
            "no_de_tarjeta": "numero_tarjeta",
        }
        df = df.rename({k: v for k, v in rename_map.items() if k in df.columns})
        df = self._parse_dates(df, ["hora_entrada", "hora_salida", "hora_pago"])
        df = self._parse_decimals(df, ["importe_pagar"])
        df = df.with_columns(
            pl.coalesce(["hora_entrada", "hora_pago", "hora_salida"]).dt.date().alias("fecha_reporte")
        )
        return self._align_to_table(df, "amano_europa_tickets", sede_key)

    def _normalize_ventas(self, df: pl.DataFrame, sede_key: str) -> pl.DataFrame:
        rename_map = {
            "fecha": "fecha_pago",
            "sello_de_tiempo": "fecha_pago",
            "tipo_de_venta": "tipo_venta",
            "hora_de_entrada": "hora_entrada",
            "hora_de_salida": "hora_salida",
            "descuento": "descuento_monto",
            "descuento_2": "descuento_nombre",
            "importe_total_a_pagar": "importe_total",
            "dinero_de_cambio": "vuelto",
            "pagado_dinero_de_cambio": "pagado_neto_cambio",
            "valor_i_v_a": "valor_iva",
            "tipo_de_pago": "tipo_pago",
            "subtipo_de_pago": "subtipo_pago",
            "eventos": "observaciones",
            "no_de_tarjeta": "numero_tarjeta",
            "codigo_de_mantenimiento": "codigo_mantenimiento",
            "no_de_recibo": "numero_recibo",
            "recibo": "numero_recibo",
            "no_de_ticket": "ticket",
            "nombre_del_conductor": "nombre_conductor",
            "no_de_matricula": "matricula",
            "tipo_de_tarjeta": "tipo_tarjeta",
            "perfil_de_acceso": "perfil_acceso",
            "descuento_no": "descuento_numero",
        }
        df = df.rename({k: v for k, v in rename_map.items() if k in df.columns})
        df = self._parse_dates(df, ["fecha_pago", "hora_entrada", "hora_salida"])
        df = self._parse_decimals(
            df,
            [
                "tarifa",
                "descuento_monto",
                "importe_total",
                "pagado",
                "vuelto",
                "pagado_neto_cambio",
                "valor_iva",
                "neto",
            ],
        )
        df = df.with_columns(
            pl.coalesce(["fecha_pago", "hora_salida", "hora_entrada"]).dt.date().alias("fecha_reporte")
        )
        return self._align_to_table(df, "amano_europa_ventas", sede_key)

    def _normalize_descuentos(self, df: pl.DataFrame, sede_key: str, variant: str) -> pl.DataFrame:
        if variant == "descuento_legado":
            # Formato histórico 11 columnas: Fecha, Dispositivo, Cliente, Contrato, Descuento,
            # Tarifa, Ticket, Entrada (timestamp), Nº. de Matrícula, Recibo, Usuario
            rename_map = {
                "fecha": "hora_pago",
                "tarifa": "importe",
                "entrada": "hora_entrada",
                "no_de_matricula": "matricula",
                "recibo": "numero_recibo",
            }
        else:
            # Formato estándar 18 columnas
            rename_map = {
                "hora_de_pago": "hora_pago",
                "tipo_de_valor": "tipo_valor",
                "codigo_de_descuento": "codigo_descuento",
                "descuento_no": "descuento_numero",
                "no_de_recibo": "numero_recibo",
                "hora_de_entrada": "hora_entrada",
                "no_de_matricula": "matricula",
                "perfil_de_acceso": "perfil_acceso",
                "tipo_de_tarjeta": "tipo_tarjeta",
            }

        df = df.rename({k: v for k, v in rename_map.items() if k in df.columns})
        df = self._parse_dates(df, ["hora_pago", "hora_entrada"])
        df = self._parse_decimals(df, ["importe"])
        df = df.with_columns(
            pl.coalesce(["hora_pago", "hora_entrada"]).dt.date().alias("fecha_reporte")
        )
        return self._align_to_table(df, "amano_europa_descuentos", sede_key)

    # -------------------------------------------------------------------------
    # Fase 2: Consolidación, deduplicación y particionado por fecha_reporte
    # -------------------------------------------------------------------------
    def transform(self, files: list[Path]) -> list[tuple[str, str, str, pl.DataFrame]]:
        sede_key = self._resolve_sede()
        reporte_filter = self._resolve_reporte_filter()

        desde_str = self.params.get("desde", "").strip()
        hasta_str = self.params.get("hasta", "").strip()
        desde_dt = datetime.strptime(desde_str, "%Y-%m-%d").date() if desde_str else None
        hasta_dt = datetime.strptime(hasta_str, "%Y-%m-%d").date() if hasta_str else None

        target_files = self._discovered_files or sorted(files)
        grouped_dfs: dict[str, list[pl.DataFrame]] = {}
        empty_files = 0

        for file_path in target_files:
            try:
                raw_df, slug_headers = self._read_clean_csv(file_path)
                if raw_df.is_empty():
                    empty_files += 1
                    continue

                report_key, variant = self._detect_report_variant(file_path, slug_headers)
                if reporte_filter != "todos" and report_key != reporte_filter:
                    continue

                if report_key == "tickets":
                    clean_df = self._normalize_tickets(raw_df, sede_key)
                elif report_key == "ventas":
                    clean_df = self._normalize_ventas(raw_df, sede_key)
                elif report_key == "descuentos":
                    clean_df = self._normalize_descuentos(raw_df, sede_key, variant)
                else:
                    continue

                null_dates = clean_df.filter(pl.col("fecha_reporte").is_null()).height
                if null_dates:
                    self.log.warning(
                        f"[{sede_key.upper()} - {report_key.upper()}] {file_path.name}: "
                        f"{null_dates} fila(s) omitida(s) sin fecha válida."
                    )
                    clean_df = clean_df.filter(pl.col("fecha_reporte").is_not_null())

                if desde_dt is not None:
                    clean_df = clean_df.filter(pl.col("fecha_reporte") >= desde_dt)
                if hasta_dt is not None:
                    clean_df = clean_df.filter(pl.col("fecha_reporte") <= hasta_dt)

                if not clean_df.is_empty():
                    grouped_dfs.setdefault(report_key, []).append(clean_df)
            except Exception as exc:
                self.log.error(f"[{sede_key.upper()}] Error procesando {file_path.name}: {exc}")
                self.record_error(sede_key, "desconocido", "N/A", f"{file_path.name}: {exc}")

        if empty_files:
            self.log.info(f"[{sede_key.upper()}] Archivos CSV vacíos omitidos: {empty_files}")

        batches: list[tuple[str, str, str, pl.DataFrame]] = []

        for report_key, df_list in sorted(grouped_dfs.items()):
            combined = pl.concat(df_list, how="vertical")
            before_dedup = combined.height

            table_name = REPORTS_CONFIG[report_key]["table"]
            business_cols = TABLE_COLUMNS[table_name]
            combined = combined.unique(subset=business_cols, keep="first", maintain_order=True)
            duplicates_removed = before_dedup - combined.height

            unique_dates = (
                combined.select(pl.col("fecha_reporte").unique().sort())
                .to_series()
                .to_list()
            )

            self.log.info(
                f"[{sede_key.upper()} - {report_key.upper()}] Consolidado: {combined.height:,} filas únicas "
                f"({duplicates_removed:,} duplicadas eliminadas) en {len(unique_dates)} día(s)."
            )

            for day_obj in unique_dates:
                day_iso = day_obj.isoformat()
                day_df = combined.filter(pl.col("fecha_reporte") == day_obj)
                batches.append((sede_key, report_key, day_iso, day_df))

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
        dry_run_insert_days = 0
        dry_run_insert_rows = 0

        for sede_key, reporte_key, day_iso, day_df in batches:
            table_name = REPORTS_CONFIG[reporte_key]["table"]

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
                dry_run_insert_days += 1
                dry_run_insert_rows += day_df.height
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

        self._print_summary_table(
            dry_run,
            inserted_days,
            skipped_days,
            total_inserted,
            dry_run_insert_days,
            dry_run_insert_rows,
        )
        return total_inserted

    def _print_summary_table(
        self,
        dry_run: bool,
        inserted_days: int,
        skipped_days: int,
        total_inserted: int,
        dry_run_insert_days: int = 0,
        dry_run_insert_rows: int = 0,
    ) -> None:
        title = "Resumen Simulación Histórica (DRY-RUN)" if dry_run else "Resumen Carga Histórica Amano Europa"
        table = Table(title=title)
        table.add_column("Sede", style="cyan")
        table.add_column("Reporte", style="white")
        table.add_column("Fecha", style="yellow")
        table.add_column("Filas", justify="right")
        table.add_column("Acción", style="green")

        for row in self._summary_stats[:45]:
            table.add_row(
                str(row["sede"]),
                str(row["reporte"]),
                str(row["fecha"]),
                f"{int(row['filas']):,}",
                str(row["accion"]),
            )
        if len(self._summary_stats) > 45:
            table.add_row("...", "...", f"(+{len(self._summary_stats) - 45} lotes más)", "...", "...")

        console.print(table)
        if dry_run:
            console.print(
                f"[bold]Simulación:[/bold] Lotes a insertar={dry_run_insert_days} ({dry_run_insert_rows:,} filas) | "
                f"Lotes omitidos por ya existir={skipped_days}"
            )
        else:
            console.print(
                f"[bold]Totales:[/bold] Días cargados={inserted_days} | "
                f"Días omitidos por ya existir={skipped_days} | Filas insertadas={total_inserted:,}"
            )

    def cleanup(self, files: list[Path]) -> None:
        self.log.info("Los archivos históricos originales se conservan intactos en disco.")