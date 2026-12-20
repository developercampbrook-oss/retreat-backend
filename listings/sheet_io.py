"""
Import/export of RehabCenter data as sheet rows (Google Sheet or CSV).

One shared implementation used by:
  * management commands  import_centers_from_sheet / export_centers_to_sheet
  * the Django admin buttons on the Rehab centers list

Rows are matched on `slug`, so importing the same sheet twice updates, never duplicates.
Each row is saved in its own transaction: one bad row is reported and skipped, and can
never leave a half-written centre behind.
"""
import csv
import io
import json
import os
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

import requests
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils.text import slugify

from .models import (
    RehabCenter, RehabCenterFAQ, RehabCenterPhoto, RehabCenterTeamMember,
    TreatmentType, TREATMENT_CHOICES,
)

# Sheet columns. New columns are only ever APPENDED so rows already in a sheet keep their place.
COLUMNS = [
    'slug', 'name', 'state', 'district', 'city', 'address', 'pincode', 'mobile',
    'lat', 'lng', 'price_range', 'short_description', 'about', 'program_duration_min',
    'languages', 'treatments', 'patient_profiles', 'main_facilities',
    'in_room_facilities', 'center_facilities', 'activities',
    # JSON cells: therapies/videos/photos = list of strings,
    # team = [{name, role, qualification, photo}], faqs = [{question, answer}]
    'therapies', 'videos', 'photos', 'team', 'faqs',
    'mobile_alternate', 'email', 'website', 'google_maps_url', 'certified_from',
    'experience_years', 'occupancy',
    'centre_type', 'whatsapp', 'seo_title', 'seo_description', 'program_duration_max',
    'surroundings',
]

TEXT_FIELDS = [
    'mobile', 'mobile_alternate', 'email', 'district', 'city', 'pincode', 'website',
    'whatsapp', 'google_maps_url', 'centre_type', 'certified_from', 'about',
    'short_description', 'occupancy', 'price_range', 'seo_title', 'seo_description',
]
INT_FIELDS = ['experience_years', 'program_duration_min', 'program_duration_max']
DECIMAL_FIELDS = ['lat', 'lng']
LIST_FIELDS = [
    'languages', 'surroundings', 'treatments', 'patient_profiles', 'main_facilities',
    'in_room_facilities', 'center_facilities', 'activities',
]
JSON_LIST_FIELDS = ['therapies', 'videos']
MAX_LEN = {'short_description': 300, 'seo_description': 300}  # truncated rather than crashing
CHILD_TREATMENTS = {'adhd', 'autism', 'behavioral-issues', 'learning-disabilities', 'teen-substance'}
GERIATRIC_TREATMENTS = {'dementia', 'post-stroke', 'mobility-loss', 'chronic-illnesses'}


class SheetError(Exception):
    """A problem the user can fix (bad URL, sheet not shared, ...)."""


# ───────────────────────────── helpers ─────────────────────────────

def norm_header(h):
    return re.sub(r'[\s\-]+', '_', h.strip().lower())


def parse_json(value):
    try:
        data = json.loads(value) if value else []
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def sheet_csv_url(url):
    """Turn a normal Google Sheets URL into its CSV export URL."""
    if 'output=csv' in url or 'format=csv' in url:
        return url
    m = re.search(r'/spreadsheets/d/([A-Za-z0-9_-]+)', url)
    if not m:
        raise SheetError('That does not look like a Google Sheets URL.')
    gid = re.search(r'[#&?]gid=(\d+)', url)
    return (f'https://docs.google.com/spreadsheets/d/{m.group(1)}/export'
            f'?format=csv&gid={gid.group(1) if gid else 0}')


def fetch_sheet_csv(url):
    try:
        resp = requests.get(sheet_csv_url(url), timeout=30)
    except requests.RequestException as e:
        raise SheetError(f'Could not reach Google Sheets: {e}')
    if resp.status_code != 200 or 'text/csv' not in resp.headers.get('Content-Type', ''):
        raise SheetError(
            f'Could not download the sheet (HTTP {resp.status_code}). '
            'Is it shared as "Anyone with the link can view"?')
    return resp.content.decode('utf-8-sig')


def download_image(url, name_hint):
    """Return a ContentFile for the image at `url`, or None if it can't be fetched."""
    try:
        r = requests.get(url, timeout=30)
        if r.status_code != 200 or not r.headers.get('Content-Type', '').startswith('image/'):
            return None
    except requests.RequestException:
        return None
    filename = os.path.basename(urlparse(url).path) or f'{name_hint}.jpg'
    return ContentFile(r.content, name=f'{slugify(name_hint)[:40]}-{filename}')


# ───────────────────────────── import ─────────────────────────────

def _row_defaults(row, log, line_no):
    defaults = {'name': row['name'], 'state': row['state'], 'address': row['address']}
    for f in TEXT_FIELDS:
        if row.get(f):
            defaults[f] = row[f][:MAX_LEN[f]] if f in MAX_LEN else row[f]
    for f in INT_FIELDS:
        if row.get(f):
            m = re.search(r'\d+', row[f])
            if m:
                defaults[f] = int(m.group())
    for f in DECIMAL_FIELDS:
        if row.get(f):
            try:
                defaults[f] = Decimal(row[f])
            except InvalidOperation:
                log(f'Row {line_no}: bad {f} "{row[f]}" ignored')
    for f in LIST_FIELDS:
        if row.get(f):
            defaults[f] = [slugify(x) for x in row[f].split(',') if x.strip()]
    for f in JSON_LIST_FIELDS:
        items = parse_json(row.get(f))
        if items:
            defaults[f] = items
    return defaults


def _sync_related(center, row, treatment_keys):
    """Treatment types, FAQs and team members (database only; no network)."""
    labels = dict(TREATMENT_CHOICES)
    for key in treatment_keys:
        if key not in labels:
            continue
        category = ('child' if key in CHILD_TREATMENTS
                    else 'geriatric' if key in GERIATRIC_TREATMENTS else 'adults')
        tt = (TreatmentType.objects.filter(slug=key).first()
              or TreatmentType.objects.filter(name__iexact=labels[key]).first()
              or TreatmentType.objects.create(slug=key, name=labels[key], category=category))
        center.treatment_types.add(tt)

    faqs = [f for f in parse_json(row.get('faqs')) if isinstance(f, dict) and f.get('question')]
    if faqs:  # the sheet is the source of truth for FAQs
        center.faqs.all().delete()
        RehabCenterFAQ.objects.bulk_create([
            RehabCenterFAQ(center=center, question=f['question'][:500],
                           answer=f.get('answer', ''), order=i)
            for i, f in enumerate(faqs)])

    members = []
    for i, m in enumerate(parse_json(row.get('team'))):
        if isinstance(m, dict) and m.get('name'):
            fields = {'role': (m.get('role') or '')[:255],
                      'qualification': (m.get('qualification') or '')[:255], 'order': i}
            # tolerate existing duplicates by name: update the first, never raise
            member = center.team_members.filter(name=m['name'][:255]).first()
            if member:
                for k, v in fields.items():
                    setattr(member, k, v)
                member.save()
            else:
                member = RehabCenterTeamMember.objects.create(
                    center=center, name=m['name'][:255], **fields)
            members.append((member, m.get('photo')))
    return members


def _download_media(center, row, members):
    """Network part: team photos (if missing) and gallery photos (if the centre has none)."""
    for member, url in members:
        if not member.photo and url:
            img = download_image(url, member.name)
            if img:
                member.photo.save(img.name, img, save=True)
    photos = [u for u in parse_json(row.get('photos')) if isinstance(u, str)]
    if photos and not center.photos.exists():
        for i, url in enumerate(photos):
            img = download_image(url, center.slug)
            if img:
                RehabCenterPhoto(center=center, alt=center.name, order=i).image.save(
                    img.name, img, save=True)


def import_csv_text(text, *, dry_run=False, with_photos=True, log=print):
    """Import sheet rows from CSV text. Returns {'created', 'updated', 'skipped', 'errors'}."""
    counts = {'created': 0, 'updated': 0, 'skipped': 0, 'errors': 0}
    reader = csv.DictReader(io.StringIO(text))
    for line_no, raw in enumerate(reader, start=2):
        row = {norm_header(k): (v or '').strip() for k, v in raw.items() if k}
        if not (row.get('name') and row.get('state') and row.get('address')):
            counts['skipped'] += 1
            log(f'Row {line_no}: skipped (name, state, address are required)')
            continue
        slug = slugify(row.get('slug') or row['name'])
        try:
            defaults = _row_defaults(row, log, line_no)
            if dry_run:
                counts['updated' if RehabCenter.objects.filter(slug=slug).exists() else 'created'] += 1
                continue
            with transaction.atomic():
                center, was_created = RehabCenter.objects.update_or_create(slug=slug, defaults=defaults)
                members = _sync_related(center, row, defaults.get('treatments', []))
            counts['created' if was_created else 'updated'] += 1
            if with_photos:
                _download_media(center, row, members)
        except Exception as e:  # report and carry on with the next row
            counts['errors'] += 1
            log(f'Row {line_no} ({slug}): FAILED - {e}')
    return counts


# ───────────────────────────── export ─────────────────────────────

def centers_to_rows(queryset, base_url=''):
    """Turn centres into sheet rows (same columns the importer reads, so exports round-trip).
    `base_url` (e.g. https://your-site.up.railway.app) makes photo links absolute so another
    environment can download them on import."""
    def media_url(f):
        if not f:
            return ''
        return (base_url.rstrip('/') + f.url) if base_url else f.url

    rows = []
    qs = queryset.prefetch_related('photos', 'team_members', 'faqs').order_by('name')
    for c in qs:
        row = {col: '' for col in COLUMNS}
        for f in TEXT_FIELDS + ['slug', 'name', 'state', 'address']:
            row[f] = getattr(c, f) or ''
        for f in INT_FIELDS:
            v = getattr(c, f)
            row[f] = '' if v is None else v
        for f in DECIMAL_FIELDS:
            v = getattr(c, f)
            row[f] = '' if v is None else str(v)
        for f in LIST_FIELDS:
            row[f] = ', '.join(getattr(c, f) or [])
        row['therapies'] = json.dumps(c.therapies or [])
        row['videos'] = json.dumps(c.videos or [])
        row['photos'] = json.dumps([media_url(p.image) for p in c.photos.all()])
        row['team'] = json.dumps([
            {'name': m.name, 'role': m.role, 'qualification': m.qualification,
             'photo': media_url(m.photo)} for m in c.team_members.all()])
        row['faqs'] = json.dumps([{'question': q.question, 'answer': q.answer} for q in c.faqs.all()])
        rows.append(row)
    return rows


def rows_to_csv(rows):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=COLUMNS)
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue()
