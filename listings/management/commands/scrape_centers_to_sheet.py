"""
Scrape recovery.com centre pages and write them to a Google Sheet (or a CSV).

Usage:
    python manage.py scrape_centers_to_sheet https://recovery.com/sanctum-wellness/ --csv out.csv
    python manage.py scrape_centers_to_sheet URL [URL ...] --sheet-url "<sheet url>" --creds key.json
    python manage.py scrape_centers_to_sheet --urls-file urls.txt --sheet-url ... --creds key.json

Sheet writing needs:  pip install gspread   (and a Google service-account JSON key;
share the sheet with the key's client_email as Editor). The column names written
match what `import_centers_from_sheet` reads. Rows are matched on `slug`, so
re-scraping a centre updates its row instead of adding a second one.
"""
import csv
import json
import re
import time
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup
from django.core.management.base import BaseCommand, CommandError

from listings.sheet_io import COLUMNS  # noqa: E402  (shared with import/export)

# page heading -> our model field; values are {normalised scraped label: our choice key}
def _n(s):
    return re.sub(r'[^a-z0-9+]+', ' ', s.lower()).strip()

MAPS = {
    'treatments': {
        'alcohol': 'alcohol-addiction', 'drug addiction': 'drug-addiction', 'cocaine': 'drug-addiction',
        'heroin': 'drug-addiction', 'fentanyl': 'drug-addiction', 'marijuana': 'drug-addiction',
        'benzodiazepines': 'prescription-drug', 'prescription drugs': 'prescription-drug',
        'nicotine': 'smoking-tobacco', 'tobacco': 'smoking-tobacco',
        'depression': 'depression', 'anxiety': 'anxiety-disorders', 'bipolar': 'bipolar-disorder',
        'trauma': 'ptsd', 'post traumatic stress disorder': 'ptsd', 'ptsd': 'ptsd', 'post traumatic stress disorder ptsd': 'ptsd',
        'schizophrenia': 'schizophrenia', 'burnout': 'severe-stress', 'stress': 'severe-stress',
        'obsessive compulsive disorder ocd': 'ocd', 'ocd': 'ocd', 'sex addiction': 'sex-addiction',
        'pornography': 'pornography-addiction', 'adhd': 'adhd', 'autism': 'autism',
        'gaming': 'internet-gaming', 'internet addiction': 'internet-gaming',
        'eating disorders': 'eating-disorders', 'dementia': 'dementia', 'self harm': 'suicidality',
        'suicidal ideation': 'suicidality', 'suicidality': 'suicidality', 'opioids': 'drug-addiction', 'methamphetamine': 'drug-addiction',
        'ecstasy': 'drug-addiction', 'synthetic drugs': 'drug-addiction', 'psychedelics': 'drug-addiction',
        'smoking cessation': 'smoking-tobacco',
    },
    'patient_profiles': {
        'men': 'men', 'women': 'women', 'men and women': ['men', 'women'], 'couples': 'couples',
        'adolescents': 'teens', 'teens': 'teens', 'children': 'children', 'seniors': 'old-age', 'older adults': 'old-age',
        'families': 'families', 'professionals': 'professionals', 'executives': 'executives',
        'lgbtq+': 'lgbtq', 'pregnant women': 'pregnant',
    },
    'languages': {k: k for k in [
        'english', 'hindi', 'tamil', 'malayalam', 'gujarati', 'bengali', 'marathi', 'telugu',
        'kannada', 'odia', 'punjabi']},
    'main_facilities': {
        'pool': 'swimming-pool', 'swimming pool': 'swimming-pool', 'fitness center': 'fitness-center',
        'outdoor lounge': 'outdoor-lounge', 'spa': 'wellness', 'wellness center': 'wellness', 'pets allowed': 'pet-friendly',
        'clients can bring their own pet s': 'pet-friendly', 'private rooms': 'private-rooms',
        'shared rooms': 'shared-rooms', 'garden': 'lawn-garden',
    },
    'in_room_facilities': {
        'air conditioned rooms': 'ac', 'coffee maker and tea': 'coffee-tea', 'desk': 'writing-desk',
        'refrigerator': 'refrigerator', 'tv': 'smart-tv', 'television': 'smart-tv',
        'en suite bathroom': 'shower', 'toiletries': 'toiletries', 'bathroom essentials towels soap shampoo': 'toiletries', 'bathrobes': 'bathrobes',
    },
    'center_facilities': {
        'internet': 'wifi', 'internet access': 'wifi', 'housekeeping': 'housekeeping',
        'laundry service': 'laundry', 'room service': 'room-service', 'parking': 'parking',
        'wheelchair accessible': 'wheelchair', 'yoga': 'yoga-meditation', 'meditation': 'yoga-meditation',
        'massage': 'spa-massage', 'detox': '24-7-medical',
    },
    'activities': {
        'swimming': 'swimming', 'physical fitness': 'gym', 'games': 'board-games', 'gym': 'gym', 'fitness center': 'gym', 'badminton': 'badminton',
        'table tennis': 'table-tennis', 'music therapy': 'music-therapy', 'art therapy': 'art-therapy',
        'dance': 'dance', 'gardening': 'gardening', 'movie nights': 'movie-nights',
        'board games': 'board-games', 'billiards': 'billiards', 'walking': 'walking-track',
    },
}
# which page <h3> headings feed which field
SOURCES = {
    'treatments': ['Conditions We Treat', 'Substances We Treat'],
    'patient_profiles': ['Who We Treat'],
    'languages': ['Languages'],
    'main_facilities': ['Amenities', 'Special Considerations'],
    'in_room_facilities': ['Personal Amenities'],
    'center_facilities': ['Amenities', 'Personal Amenities', 'Activities', 'Treatment Services'],
    'activities': ['Activities', 'Amenities'],
}
HEADERS = {'User-Agent': 'Mozilla/5.0 (compatible; retreat-importer)'}


def price_bucket(price_text):
    # first rupee amount, written either "₹3,00,000 - ..." or "3,00,000 - ... INR"
    m = re.search(r'₹\s*([\d,]+)', price_text or '') or re.search(r'([\d,]{4,})[^A-Za-z]*INR', price_text or '')
    if not m:
        return ''
    low = int(m.group(1).replace(',', ''))
    for limit, key in [(200000, 'lt2'), (300000, '2to3'), (400000, '3to4'), (500000, '4to5')]:
        if low < limit:
            return key
    return 'gt5'


def embedded_lists(html):
    """The page ships complete string lists (e.g. all 50 therapies) in its JSON payload,
    while the visible HTML only shows the first few. Returns {key: [items]}."""
    text = html.replace('\\"', '"')
    out = {}
    for m in re.finditer(r'"([a-z_]+)":\[("[^"\[\]]{2,80}"(?:,"[^"\[\]]{2,80}")+)\]', text):
        items = re.findall(r'"([^"]+)"', m.group(2))
        if len(items) > len(out.get(m.group(1), [])):
            out[m.group(1)] = items
    return out


# model field -> keys of the embedded lists that feed it
EMBED = {
    'treatments': ['what_we_treat', 'specializations'],
    'patient_profiles': ['who_we_treat'],
    'main_facilities': ['onsite_amenities', 'special_considerations'],
    'in_room_facilities': ['personal_amenities'],
    'center_facilities': ['onsite_amenities', 'personal_amenities', 'onsite_activities',
                          'treatment_services'],
    'activities': ['onsite_activities', 'onsite_amenities'],
}


def section_labels(soup, heading):
    """All short text fragments inside the block whose <h3> is `heading`."""
    h = next((x for x in soup.find_all('h3') if x.get_text(strip=True) == heading), None)
    if not h:
        return []
    return [t.strip() for t in h.parent.stripped_strings if len(t.strip()) < 60]


def map_labels(field, labels):
    table, out = MAPS[field], []
    for lab in labels:
        val = table.get(_n(lab))
        for v in (val if isinstance(val, list) else [val]):
            if v and v not in out:
                out.append(v)
    return out


def fetch(url, attempts=4):
    """GET with patient retries: the site sometimes shows a temporary
    'Just a moment' challenge (HTTP 403) when requests come too fast."""
    for n in range(1, attempts + 1):
        r = requests.get(url, headers=HEADERS, timeout=30)
        if r.status_code == 200 and 'Just a moment' not in r.text[:600]:
            return r.text
        if n < attempts:
            time.sleep(20 * n)
    raise CommandError(
        f'{url} kept returning HTTP {r.status_code} (site is rate-limiting). '
        'Wait a few minutes, use a larger --delay, or scrape fewer pages per run.'
    )


def scrape(url):
    html = fetch(url)
    soup = BeautifulSoup(html, 'html.parser')

    ld = {}
    faqs = []
    faq_location = ''
    for tag in soup.find_all('script', type='application/ld+json'):
        try:
            data = json.loads(tag.string or '')
        except ValueError:
            continue
        for item in data if isinstance(data, list) else [data]:
            if item.get('@type') == 'MedicalBusiness':
                ld = item
            if item.get('@type') == 'FAQPage':
                for q in item.get('mainEntity', []):
                    faqs.append({'question': q.get('name', ''),
                                 'answer': q.get('acceptedAnswer', {}).get('text', '')})
                    if 'located' in q.get('name', ''):
                        faq_location = q['acceptedAnswer']['text']
    if not ld:
        raise CommandError(f'No centre data found at {url} (page layout may have changed).')

    # gallery photos (large renditions) and YouTube videos, taken from the raw HTML
    photos = list(dict.fromkeys(re.findall(
        r'https://res\.cloudinary\.com/rehabpath/image/upload/[^"\s\)]*w_1400/[^"\s\)]+', html)))
    videos = [f'https://www.youtube.com/watch?v={v}' for v in dict.fromkeys(
        re.findall(r'youtube\.com/vi/([\w-]{11})/', html))]

    for t in soup(['script', 'style', 'svg', 'noscript']):
        t.decompose()

    team = []
    staff = soup.find('section', id='profile-staff')
    for img in (staff.find_all('img') if staff else []):
        block = img.find_parent('div', class_='block')
        ps = [p.get_text(' ', strip=True) for p in block.find_all('p')] if block else []
        if ps:
            team.append({'name': ps[0], 'role': ps[1] if len(ps) > 1 else '',
                         'qualification': ps[2] if len(ps) > 2 else '', 'photo': img.get('src', '')})

    emb = embedded_lists(html)
    therapies = emb.get('treatment_therapies', [])
    if not therapies:  # fall back to the (truncated) visible list
        th = next((x for x in soup.find_all('h3') if x.get_text(strip=True) == 'Therapies'), None)
        if th:
            therapies = list(dict.fromkeys(
                x.get_text(strip=True) for x in th.parent.find_all('h3') if x is not th))

    addr = ld.get('address', {})
    street = addr.get('streetAddress', '')
    pin = re.search(r'\b(\d{6})\b', street)
    geo = ld.get('geo', {})
    # FAQ answer is usually "New Delhi, India"; on some pages it is the street address instead
    faq_city = faq_location.split(',')[0].strip()
    city = faq_city if faq_city and len(faq_city) <= 40 and not re.search(r'\d', faq_city) \
        else addr.get('addressLocality', '')

    about = ''
    h2 = next((x for x in soup.find_all('h2') if x.get_text(strip=True).startswith('About ')), None)
    if h2:
        sec = h2.find_parent('section') or h2.parent
        about = '\n\n'.join(
            p.get_text(' ', strip=True) for p in sec.find_all('p')
            if len(p.get_text(strip=True)) > 60)
    meta = soup.find('meta', attrs={'name': 'description'})
    duration = re.search(r'(\d+)\+?\s*days', soup.get_text(' '))

    row = {
        'slug': urlparse(url).path.strip('/').split('/')[-1],
        'name': ld.get('name', ''),
        'state': addr.get('addressRegion', ''),
        'district': city,
        'city': city,
        'address': street,
        'pincode': pin.group(1) if pin else '',
        'mobile': ld.get('telephone', ''),
        'lat': geo.get('latitude', ''),
        'lng': geo.get('longitude', ''),
        'price_range': price_bucket(ld.get('priceRange', '')),
        'short_description': (meta['content'][:300] if meta and meta.get('content') else ''),
        'about': about,
        'program_duration_min': duration.group(1) if duration else '',
        'therapies': json.dumps(therapies), 'videos': json.dumps(videos),
        'photos': json.dumps(photos), 'team': json.dumps(team), 'faqs': json.dumps(faqs),
    }
    for field, headings in SOURCES.items():
        labels = [l for h in headings for l in section_labels(soup, h)]
        labels += [l for k in EMBED.get(field, []) for l in emb.get(k, [])]
        row[field] = ', '.join(map_labels(field, labels))
    # condition/substance labels we could not map to a choice key (to extend MAPS)
    cond = [l for k in EMBED['treatments'] for l in emb.get(k, [])]
    row['_unmapped'] = [l for l in dict.fromkeys(cond) if not map_labels('treatments', [l])]
    return row


def write_output(rows, csv_path, sheet_url, creds, stdout, style):
    """Write scraped rows to a CSV file, or upsert them (by slug) into a Google Sheet."""
    if csv_path:
        with open(csv_path, 'w', newline='', encoding='utf-8-sig') as f:
            w = csv.DictWriter(f, fieldnames=COLUMNS)
            w.writeheader()
            w.writerows(rows)
        stdout.write(style.SUCCESS(f'Wrote {len(rows)} row(s) to {csv_path}'))
        return

    try:
        import gspread
    except ImportError:
        raise CommandError('pip install gspread  (needed for --sheet-url)')
    ws = gspread.service_account(filename=creds).open_by_url(sheet_url).sheet1
    existing = ws.get_all_values()
    if not existing or existing[0] != COLUMNS:
        ws.update([COLUMNS], 'A1')
        existing = [COLUMNS] + existing[1:] if existing else [COLUMNS]
    slugs = {r[0]: i + 1 for i, r in enumerate(existing) if i and r}
    for row in rows:
        values = [str(row.get(c, '')) for c in COLUMNS]
        if row['slug'] in slugs:
            ws.update([values], f'A{slugs[row["slug"]]}')
        else:
            ws.append_row(values, value_input_option='RAW')
    stdout.write(style.SUCCESS(f'Wrote {len(rows)} row(s) to the sheet'))


class Command(BaseCommand):
    help = 'Scrape recovery.com centre pages into a Google Sheet (or CSV).'

    def add_arguments(self, parser):
        parser.add_argument('urls', nargs='*')
        parser.add_argument('--urls-file', help='Text file with one URL per line')
        parser.add_argument('--csv', help='Write to this CSV file instead of a sheet')
        parser.add_argument('--sheet-url', help='Google Sheet URL to write to')
        parser.add_argument('--creds', help='Service-account JSON key path')
        parser.add_argument('--delay', type=float, default=5.0, help='Seconds between requests')

    def handle(self, *args, **o):
        urls = list(o['urls'])
        if o['urls_file']:
            with open(o['urls_file']) as f:
                urls += [l.strip() for l in f if l.strip() and not l.startswith('#')]
        if not urls:
            raise CommandError('Give at least one URL.')
        if not (o['csv'] or (o['sheet_url'] and o['creds'])):
            raise CommandError('Use --csv FILE, or --sheet-url with --creds.')

        rows = []
        for i, url in enumerate(urls):
            if i:
                time.sleep(o['delay'])
            try:
                row = scrape(url)
                unmapped = row.pop('_unmapped', [])
                rows.append(row)
                self.stdout.write(
                    f'ok   {url}  (photos={len(json.loads(row["photos"]))} '
                    f'team={len(json.loads(row["team"]))} faqs={len(json.loads(row["faqs"]))} '
                    f'videos={len(json.loads(row["videos"]))} therapies={len(json.loads(row["therapies"]))})')
                if unmapped:
                    self.stdout.write(f'     unmapped treatment labels: {unmapped}')
            except Exception as e:  # keep going; report at the end
                self.stderr.write(f'FAIL {url}: {e}')
        if not rows:
            raise CommandError('Nothing scraped.')

        write_output(rows, o['csv'], o['sheet_url'], o['creds'], self.stdout, self.style)
