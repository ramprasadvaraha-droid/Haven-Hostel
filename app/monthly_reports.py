from collections import defaultdict
from datetime import date
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.security import decrypt_text


REPORT_MIME_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
MONEY_FORMAT = '"₹"#,##0.00;[Red]-"₹"#,##0.00'
HEADER_FILL = PatternFill("solid", fgColor="285C43")
HEADER_FONT = Font(color="FFFFFF", bold=True)
TITLE_FONT = Font(size=16, bold=True, color="285C43")


def _month_end(year: int, month: int) -> date:
    if month == 12:
        return date(year + 1, 1, 1)
    return date(year, month + 1, 1)


def _money(paise: int) -> float:
    return paise / 100


def _read_entries(connection, hostel_id: str, year: int, through_month: int):
    cutoff = _month_end(year, through_month).isoformat()
    rows = connection.execute(
        "SELECT resident_ref, resident_name_ciphertext, resident_mobile_ciphertext, "
        "floor_number, room_number, bed_number, payment_due_date, entry_type, amount_paise, "
        "balance_delta_paise, effective_date, billing_period "
        "FROM resident_account_entries WHERE hostel_id = ? AND effective_date < ? "
        "ORDER BY effective_date, created_at, id",
        (hostel_id, cutoff),
    ).fetchall()
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["resident_ref"]].append(row)
    return grouped


def build_annual_workbook(
    connection,
    hostel_id: str,
    year: int,
    through_month: int = 12,
) -> bytes:
    hostel = connection.execute(
        "SELECT name FROM hostels WHERE id = ?", (hostel_id,)
    ).fetchone()
    if not hostel:
        raise ValueError("Hostel not found.")

    grouped = _read_entries(connection, hostel_id, year, through_month)
    workbook = Workbook()
    summary = workbook.active
    summary.title = "Annual Summary"
    summary.append([f"{hostel['name']} Hostel Report - {year}"])
    summary["A1"].font = TITLE_FONT
    summary.append(["Period", f"January–{MONTHS[max(0, min(through_month, 12) - 1)]} {year}"])
    summary.append(["Details", "Resident mobile numbers are included. Aadhaar and emergency-contact details are excluded."])
    summary.append([])
    summary_headers = [
        "Month",
        "Rent charged",
        "Payments received",
        "Other adjustments",
        "Closing balance",
        "Residents in report",
    ]
    summary.append(summary_headers)
    month_sheets: list[tuple[str, list[int]]] = []

    for month_index, month_name in enumerate(MONTHS[:through_month], start=1):
        worksheet = workbook.create_sheet(month_name[:3])
        worksheet.append([f"{hostel['name']} Hostel - {month_name} {year}"])
        worksheet["A1"].font = TITLE_FONT
        worksheet.append(["Period", f"{month_name} {year}"])
        worksheet.append(["Hostel", hostel["name"]])
        worksheet.append([])
        worksheet.append([])
        worksheet.append(["Data tracking start", "Legacy months may have incomplete charge history."])
        headers = [
            "Resident name",
            "WhatsApp/mobile",
            "Floor",
            "Room",
            "Bed",
            "Payment due date",
            "Opening balance",
            "Rent charged",
            "Amount collected",
            "Other adjustments",
            "Closing balance",
            "Status",
        ]
        header_row = 7
        for column, header in enumerate(headers, start=1):
            cell = worksheet.cell(row=header_row, column=column, value=header)
            cell.fill = HEADER_FILL
            cell.font = HEADER_FONT
            cell.alignment = Alignment(wrap_text=True)

        month_start = date(year, month_index, 1)
        next_month = _month_end(year, month_index)
        month_end = date.fromordinal(next_month.toordinal() - 1)
        totals = {"rent": 0, "payments": 0, "adjustments": 0, "closing": 0}
        resident_count = 0
        for entries in grouped.values():
            earlier = [
                entry for entry in entries
                if date.fromisoformat(entry["effective_date"]) < month_start
            ]
            in_month = [
                entry for entry in entries
                if month_start <= date.fromisoformat(entry["effective_date"]) < next_month
            ]
            opening = sum(entry["balance_delta_paise"] for entry in earlier)
            change = sum(entry["balance_delta_paise"] for entry in in_month)
            closing = opening + change
            if not in_month and opening == 0 and closing == 0:
                continue

            latest = (in_month or earlier)[-1]
            name = decrypt_text(latest["resident_name_ciphertext"])
            mobile = decrypt_text(latest["resident_mobile_ciphertext"])
            rent = sum(
                entry["amount_paise"] for entry in in_month if entry["entry_type"] == "charge"
            )
            payments = sum(
                entry["amount_paise"] for entry in in_month if entry["entry_type"] == "payment"
            ) - sum(
                entry["amount_paise"] for entry in in_month if entry["entry_type"] == "refund"
            )
            adjustments = sum(
                entry["balance_delta_paise"]
                for entry in in_month
                if entry["entry_type"] in {"adjustment", "opening_balance"}
            )
            due_date = latest["payment_due_date"] or ""
            if closing > 0 and due_date and due_date < month_end.isoformat():
                status = "Overdue"
            elif closing > 0:
                status = "Unpaid"
            elif rent or payments:
                status = "Paid"
            else:
                status = "No activity"

            row_values = [
                name,
                mobile,
                latest["floor_number"],
                latest["room_number"],
                latest["bed_number"],
                due_date,
                _money(opening),
                _money(rent),
                _money(payments),
                _money(adjustments),
                _money(closing),
                status,
            ]
            worksheet.append(row_values)
            for column in (7, 8, 9, 10, 11):
                worksheet.cell(worksheet.max_row, column).number_format = MONEY_FORMAT
            for key, value in (
                ("rent", rent),
                ("payments", payments),
                ("adjustments", adjustments),
            ):
                totals[key] += value
            totals["closing"] += closing
            resident_count += 1

        for column, label, value in (
            (1, "Rent charged", totals["rent"]),
            (4, "Payments received", totals["payments"]),
            (7, "Closing balance", totals["closing"]),
        ):
            worksheet.cell(row=4, column=column, value=label).font = Font(bold=True)
            worksheet.cell(row=4, column=column + 1, value=_money(value)).number_format = MONEY_FORMAT
        worksheet.auto_filter.ref = f"A{header_row}:L{max(header_row, worksheet.max_row)}"
        worksheet.freeze_panes = f"A{header_row + 1}"
        worksheet.sheet_view.showGridLines = False
        widths = (24, 19, 12, 12, 9, 17, 18, 18, 18, 18, 18, 14)
        for column, width in enumerate(widths, start=1):
            worksheet.column_dimensions[get_column_letter(column)].width = width
        month_sheets.append((month_name, [
            totals["rent"],
            totals["payments"],
            totals["adjustments"],
            totals["closing"],
            resident_count,
        ]))

    for month_name, totals in month_sheets:
        summary.append([
            month_name,
            _money(totals[0]),
            _money(totals[1]),
            _money(totals[2]),
            _money(totals[3]),
            totals[4],
        ])
    for column in range(2, 6):
        for row in range(6, summary.max_row + 1):
            summary.cell(row, column).number_format = MONEY_FORMAT
    summary.auto_filter.ref = f"A5:F{summary.max_row}"
    summary.freeze_panes = "A6"
    summary.sheet_view.showGridLines = False
    for column, width in enumerate((18, 20, 22, 21, 20, 22), start=1):
        summary.column_dimensions[get_column_letter(column)].width = width

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
