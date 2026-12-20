"""
Export RehabCenter data to a CSV file or to a worksheet of a Google Sheet.

Usage:
    python manage.py export_centers_to_sheet --csv centers.csv
    python manage.py export_centers_to_sheet --sheet-url "<sheet url>" --creds key.json
    python manage.py export_centers_to_sheet --sheet-url ... --creds ... --worksheet Export \
        --base-url https://your-site.up.railway.app

The sheet export writes to a separate worksheet (tab, default "Export") and never touches
the first tab that the scrapers/importer use. The exported columns are the same ones the
importer reads, so an export can be imported into another environment unchanged.
`--base-url` makes photo links absolute so the other environment can download the photos.
Needs `pip install gspread` and a service-account key (the sheet shared with its email as Editor).
"""
from django.core.management.base import BaseCommand, CommandError

from listings.models import RehabCenter
from listings.sheet_io import COLUMNS, centers_to_rows, rows_to_csv


class Command(BaseCommand):
    help = 'Export RehabCenter records to CSV or a Google Sheet worksheet.'

    def add_arguments(self, parser):
        parser.add_argument('--csv', help='Write to this CSV file')
        parser.add_argument('--sheet-url')
        parser.add_argument('--creds', help='Service-account JSON key path')
        parser.add_argument('--worksheet', default='Export', help='Tab name (created if missing)')
        parser.add_argument('--base-url', default='', help='Site URL used to make photo links absolute')

    def handle(self, *args, **o):
        if not (o['csv'] or (o['sheet_url'] and o['creds'])):
            raise CommandError('Use --csv FILE, or --sheet-url with --creds.')
        rows = centers_to_rows(RehabCenter.objects.all(), base_url=o['base_url'])

        if o['csv']:
            with open(o['csv'], 'w', newline='', encoding='utf-8-sig') as f:
                f.write(rows_to_csv(rows))
            self.stdout.write(self.style.SUCCESS(f'Exported {len(rows)} centre(s) to {o["csv"]}'))
            return

        try:
            import gspread
        except ImportError:
            raise CommandError('pip install gspread  (needed for --sheet-url)')
        book = gspread.service_account(filename=o['creds']).open_by_url(o['sheet_url'])
        try:
            ws = book.worksheet(o['worksheet'])
            ws.clear()
        except gspread.WorksheetNotFound:
            ws = book.add_worksheet(o['worksheet'], rows=max(len(rows) + 1, 100), cols=len(COLUMNS))
        ws.update([COLUMNS] + [[str(r[c]) for c in COLUMNS] for r in rows], 'A1')
        self.stdout.write(self.style.SUCCESS(
            f'Exported {len(rows)} centre(s) to worksheet "{o["worksheet"]}"'))
