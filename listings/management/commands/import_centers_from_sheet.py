"""
Import / update RehabCenter rows from a Google Sheet.

Usage:
    python manage.py import_centers_from_sheet "<sheet url>"
    python manage.py import_centers_from_sheet            # uses env GOOGLE_SHEET_URL
    python manage.py import_centers_from_sheet "<url>" --dry-run
    python manage.py import_centers_from_sheet "<url>" --no-photos
    python manage.py import_centers_from_sheet --csv-file centers.csv

The sheet must be shared as "Anyone with the link can view". The first row is a header
row. Rows are matched on `slug` (generated from `name` when blank), so re-running updates
existing centres instead of duplicating them. Required columns: name, state, address.
All other columns are listed in listings/sheet_io.py (COLUMNS).
"""
import os

from django.core.management.base import BaseCommand, CommandError

from listings.sheet_io import SheetError, fetch_sheet_csv, import_csv_text


class Command(BaseCommand):
    help = 'Import/update RehabCenter records from a Google Sheet (or a CSV file).'

    def add_arguments(self, parser):
        parser.add_argument('url', nargs='?', help='Google Sheet URL (or env GOOGLE_SHEET_URL)')
        parser.add_argument('--csv-file', help='Import from a local CSV file instead of a sheet')
        parser.add_argument('--dry-run', action='store_true', help='Parse and report, write nothing')
        parser.add_argument('--no-photos', action='store_true', help='Skip downloading photos')

    def handle(self, *args, **opts):
        if opts['csv_file']:
            with open(opts['csv_file'], encoding='utf-8-sig') as f:
                text = f.read()
        else:
            url = opts['url'] or os.environ.get('GOOGLE_SHEET_URL')
            if not url:
                raise CommandError('Pass a sheet URL, --csv-file, or set GOOGLE_SHEET_URL.')
            try:
                text = fetch_sheet_csv(url)
            except SheetError as e:
                raise CommandError(str(e))

        c = import_csv_text(text, dry_run=opts['dry_run'], with_photos=not opts['no_photos'],
                            log=self.stderr.write)
        prefix = '[dry-run] ' if opts['dry_run'] else ''
        self.stdout.write(self.style.SUCCESS(
            f"{prefix}created={c['created']} updated={c['updated']} "
            f"skipped={c['skipped']} errors={c['errors']}"))
