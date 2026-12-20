# Importing and exporting rehab centres

Centres can be loaded from a Google Sheet (or a CSV) and exported back out. Rows are matched on
`slug`, so importing twice **updates** centres and never duplicates them. Each row is saved in
its own transaction: a bad row is reported and skipped and cannot damage the others.

## In the Django admin (no terminal needed)

`/django-admin/` → **Rehab centers** has two buttons at the top right:

* **Import from sheet / CSV**: paste a Google Sheet URL (shared as "Anyone with the link can
  view") or upload a CSV. **Dry run is ticked by default**: it only reports what would happen.
  Untick it to import for real. "Also download photos" is slow, so leave it off for big sheets
  and use the command below for photos.
* **Export all as CSV**: downloads every centre. Photo links in the file are absolute, so the
  same CSV can be imported on another environment.
* Select rows → action **Export selected centres as CSV**.

Only staff with add + change permission can import; view permission can export.

## Commands

```
python manage.py import_centers_from_sheet "<sheet url>" [--dry-run] [--no-photos]
python manage.py import_centers_from_sheet --csv-file centers.csv
python manage.py export_centers_to_sheet --csv centers.csv
python manage.py export_centers_to_sheet --sheet-url "<url>" --creds key.json [--worksheet Export] [--base-url https://site]
```

Scraping into the sheet (run on your computer; needs `pip install gspread` and a Google
service-account key that is **never committed**):

```
python manage.py scrape_centers_to_sheet <recovery.com urls> --sheet-url "<url>" --creds key.json
python manage.py scrape_site_to_sheet <centre website> --name "Centre" --sheet-url "<url>" --creds key.json
```

Columns are defined once, in `listings/sheet_io.py` (`COLUMNS`). Required: `name`, `state`,
`address`. An empty cell leaves the existing value unchanged.

## Railway (live site)

1. **Volume for photos.** Service → Settings → Volumes → add a volume mounted at `/data`.
   Then add the variable `MEDIA_ROOT=/data/media`. Without a volume, uploaded photos are lost
   on every deploy.
2. Optional variable `GOOGLE_SHEET_URL` pre-fills the import page.
3. Deploys already run `migrate`; the only new migration (`0006_rehabcenterfaq`) just adds a
   table.
4. `/media/` is now served by Django itself (the old `static()` helper does nothing when
   `DEBUG` is off).
