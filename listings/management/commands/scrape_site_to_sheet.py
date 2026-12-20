"""
Scrape ONE centre's own static website (e.g. https://www.parivartanfoundation.com/)
into a row of the Google Sheet (or a CSV). Same columns as scrape_centers_to_sheet, so
`import_centers_from_sheet` loads it unchanged.

Usage:
    python manage.py scrape_site_to_sheet https://www.parivartanfoundation.com/ \
        --name "Parivartan Foundation" --csv out.csv
    python manage.py scrape_site_to_sheet https://www.parivartanfoundation.com/ \
        --name "Parivartan Foundation" --sheet-url "<sheet url>" --creds key.json

Pages are found from the home page's menu by keyword (about, team, contact, gallery,
video, facilities, treatment pages, programs), so the parser expects a small
brochure-style site. Fields the site doesn't state (price, centre type, ...) are left
blank for you to fill in the sheet.
"""
import datetime
import json
import re
import time
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from django.core.management.base import BaseCommand, CommandError
from django.utils.text import slugify

from .scrape_centers_to_sheet import HEADERS, write_output

PROGRAM_HINTS = ('counsel', 'yoga', '12step', 'tcprogram', 'therapy', 'detox', 'dual-diagnosis',
                 'program', 'modalit', 'aftercare')
JUNK_LABELS = {'treatment modalities', 'our unique approach to recovery', 'read more...', 'under construction', 'home', 'about us', 'contact us', 'career'}
INDIAN_STATES = [
    'Andhra Pradesh', 'Arunachal Pradesh', 'Assam', 'Bihar', 'Chhattisgarh', 'Goa', 'Gujarat',
    'Haryana', 'Himachal Pradesh', 'Jharkhand', 'Karnataka', 'Kerala', 'Madhya Pradesh',
    'Maharashtra', 'Manipur', 'Meghalaya', 'Mizoram', 'Nagaland', 'Odisha', 'Punjab', 'Rajasthan',
    'Sikkim', 'Tamil Nadu', 'Telangana', 'Tripura', 'Uttar Pradesh', 'Uttarakhand', 'West Bengal',
    'Delhi', 'Chandigarh', 'Jammu and Kashmir', 'Ladakh', 'Puducherry']
FACILITY_MAP = {  # keyword in a facilities bullet -> (model field, choice key)
    'air-conditioned': ('in_room_facilities', 'ac'),
    'air conditioned': ('in_room_facilities', 'ac'),
    'hot & cold water': ('in_room_facilities', 'geyser'),
    '24/7 medical': ('center_facilities', '24-7-medical'),
    'psychiatric': ('center_facilities', 'psychiatrists'),
    'yoga': ('center_facilities', 'yoga-meditation'),
    'cctv': ('center_facilities', 'cctv'),
    'wifi': ('center_facilities', 'wifi'),
    'swimming': ('main_facilities', 'swimming-pool'),
    'gym': ('activities', 'gym'),
    'meditation': ('center_facilities', 'yoga-meditation'),
    'nature walk': ('main_facilities', 'nature-access'),
    'badminton': ('activities', 'badminton'),
    'table tennis': ('activities', 'table-tennis'),
}
TREATMENT_KEYWORDS = {  # keyword in a treatment page name -> treatments choice key
    'alcohol': 'alcohol-addiction',
    'drug': 'drug-addiction', 'heroin': 'drug-addiction', 'cocaine': 'drug-addiction',
    'charas': 'drug-addiction', 'ganja': 'drug-addiction', 'opioid': 'drug-addiction',
    'tobacco': 'smoking-tobacco', 'smoking': 'smoking-tobacco',
    'depression': 'depression', 'anxiety': 'anxiety-disorders',
    'behavioral': 'behavioral-issues', 'behavioural': 'behavioral-issues',
    'gaming': 'internet-gaming',
}


def get_soup(url, tries=3):
    for n in range(1, tries + 1):
        try:
            r = requests.get(url, headers=HEADERS, timeout=30)
            if r.status_code == 200:
                return BeautifulSoup(r.text, 'html.parser'), r.text
        except requests.RequestException:
            pass
        time.sleep(5 * n)
    return None, ''


def clean_text(soup):
    s = BeautifulSoup(str(soup), 'html.parser')
    for t in s(['script', 'style', 'noscript', 'nav', 'footer']):
        t.decompose()
    return re.sub(r'\s+', ' ', s.get_text(' ', strip=True))


def paragraphs(soup, minimum=80):
    s = BeautifulSoup(str(soup), 'html.parser')
    for t in s(['script', 'style', 'noscript', 'nav', 'footer']):
        t.decompose()
    out = []
    for p in s.find_all('p'):
        text = re.sub(r'\s+', ' ', p.get_text(' ', strip=True))
        if len(text) >= minimum and text not in out:
            out.append(text)
    return out


class Command(BaseCommand):
    help = "Scrape a single centre's own website into the sheet (or CSV)."

    def add_arguments(self, parser):
        parser.add_argument('url', help='Home page URL of the centre website')
        parser.add_argument('--name', help='Centre name (default: site <title>)')
        parser.add_argument('--csv')
        parser.add_argument('--sheet-url')
        parser.add_argument('--creds')
        parser.add_argument('--delay', type=float, default=2.0)

    def handle(self, *args, **o):
        if not (o['csv'] or (o['sheet_url'] and o['creds'])):
            raise CommandError('Use --csv FILE, or --sheet-url with --creds.')
        base = o['url']
        home, home_html = get_soup(base)
        if not home:
            raise CommandError(f'Could not load {base}')

        # --- find the key pages from the home page links -------------------------------
        links, pairs = {}, []
        for a in home.find_all('a', href=True):
            href, label = a['href'].strip(), a.get_text(' ', strip=True)
            if not href or href.startswith(('#', 'tel:', 'mailto:', 'javascript')):
                continue
            links.setdefault(urljoin(base, href), label)
            pairs.append((urljoin(base, href), label))  # keeps every menu label, even on a shared URL

        def find(*keys):
            for url, label in links.items():
                if any(k in url.lower() or k in label.lower() for k in keys):
                    return url
            return None

        pages = {
            'about': find('about'), 'team': find('team'), 'contact': find('contact'),
            'gallery': find('img_gallery', 'image-gallery', 'photo'), 'video': find('video'),
            'facilities': find('facilit'),
        }
        treatment_pages = {u: l for u, l in links.items() if 'treatment' in u.lower() and l}
        program_pages = {u: l for u, l in links.items()
                         if any(h in u.lower() for h in PROGRAM_HINTS) and l
                         and u not in treatment_pages}

        soups, htmls = {'home': home}, {'home': home_html}
        for key, url in pages.items():
            if url:
                time.sleep(o['delay'])
                soups[key], htmls[key] = get_soup(url)
                self.stdout.write(f'{"ok  " if soups[key] else "FAIL"} {key}: {url}')

        # --- basics ----------------------------------------------------------------------
        ld = {}
        for tag in home.find_all('script', type='application/ld+json'):
            try:
                data = json.loads(tag.string or '')
            except ValueError:
                continue
            for item in data if isinstance(data, list) else [data]:
                if isinstance(item, dict) and 'address' in item and item.get('name'):
                    ld = item
        ld_addr = ld.get('address', {}) if isinstance(ld.get('address'), dict) else {}
        og = home.find('meta', property='og:site_name')
        name = o['name'] or ld.get('name') or (og['content'] if og and og.get('content') else '')
        if not name:
            raise CommandError('Could not work out the centre name; pass --name.')
        contact_text = clean_text(soups['contact']) if soups.get('contact') else ''
        all_text = ' '.join(clean_text(s) for s in soups.values() if s)

        address = ''
        ld_pin = str(ld_addr.get('postalCode', ''))
        if ld_pin and ld_pin in contact_text:
            # several addresses may be listed; take the one ending with the structured-data pincode
            seg = contact_text[max(0, contact_text.find(ld_pin) - 140):contact_text.find(ld_pin) + len(ld_pin)]
            address = re.split(r'(?i)(?:phone|address|email:?\s*\S+|social media)\s+', seg)[-1].strip(' ,')
        m = None if address else re.search(r'Office:?\s*(.+?)\s*(?=\+?\d[\d\- ,]{8,})', contact_text)
        if m:
            # drop the centre's long name that precedes the street ("... Counselling Center Plot No. ...")
            address = re.sub(r'^.*?\b(?:Centre|Center)\s+(?=Plot|No\b|H\.?\s?No|\d)', '', m.group(1)).strip(' ,')
        raw_phones = re.findall(r'\+91[\s-]?((?:\d[\s-]?){10})(?!\d)', contact_text or all_text)
        raw_phones.append(str(ld.get('telephone', '')))
        phones = []
        for p in raw_phones:
            digits = re.sub(r'\D', '', p)[-10:]
            if len(digits) == 10 and f'+91{digits}' not in phones:
                phones.append(f'+91{digits}')
        email = (re.search(r'[\w.+-]+@[\w-]+\.[\w.]+', contact_text or all_text) or [''])[0]
        pin = re.search(r'\b(\d{6})\b', address)
        state = next((st for st in INDIAN_STATES if st.lower() in address.lower()), '')
        city = ld_addr.get('addressLocality') or state

        lat = lng = ''
        maps = re.search(r'!2d(-?[\d.]+)!3d(-?[\d.]+)', htmls.get('contact', ''))
        if maps:
            lng, lat = maps.group(1), maps.group(2)
        elif isinstance(ld.get('geo'), dict):
            lat, lng = ld['geo'].get('latitude', ''), ld['geo'].get('longitude', '')
        else:  # some site builders embed coordinates in their page data
            gm = re.search(r'"latitude":\s*(-?[\d.]+),\s*"longitude":\s*(-?[\d.]+)', htmls.get('contact', '') + home_html)
            if gm:
                lat, lng = gm.group(1), gm.group(2)

        est = re.search(r'established in (\d{4})', all_text, re.I)
        stated_years = re.search(r'(\d+)\+?\s*years of experience', all_text, re.I)
        beds = re.search(r'(\d+)\s+beds', all_text, re.I)
        profiles = []
        bm = re.search(r'beds? for ([a-z ]+?)(?: housed|[,.])', all_text, re.I)
        if bm:
            profiles = [p for p in ('men', 'women') if p in bm.group(1).lower()]

        # --- about / description -------------------------------------------------------
        about_paras = paragraphs(home)[:6]
        if soups.get('about'):
            about_paras += paragraphs(soups['about'])[:3]
        about_paras = list(dict.fromkeys(about_paras))
        meta = home.find('meta', attrs={'name': 'description'})
        short_desc = meta['content'][:300] if meta and meta.get('content') else \
            (about_paras[0][:300] if about_paras else '')

        # --- team ----------------------------------------------------------------------
        team = []
        ts = soups.get('team')
        if ts:
            h1 = ts.find('h1')
            if h1:
                img = h1.find_previous('img', src=re.compile(r'(?i)director|team'))
                dname = re.sub(r'(?i)^director\s*(mr|dr|ms|mrs)?\.?\s*', '', h1.get_text(strip=True))
                team.append({'name': dname, 'role': 'Director', 'qualification': '',
                             'photo': urljoin(pages['team'], img['src']) if img else ''})
            for n in ts.select('.add-team-name-head-sz'):
                role = n.find_next('p')
                img = n.find_previous('img')
                team.append({
                    'name': n.get_text(strip=True),
                    'role': role.get_text(strip=True).strip('()') if role else '',
                    'qualification': '',
                    'photo': urljoin(pages['team'], img['src']) if img else ''})

        # --- gallery / videos -------------------------------------------------------------
        photos = [urljoin(pages['gallery'], p) for p in dict.fromkeys(
            re.findall(r'images/upload/[\w/]+/[\w.\-]+\.(?:jpe?g|png|webp)', htmls.get('gallery', ''), re.I))
        ] if pages['gallery'] else []
        if not photos:  # no gallery page: take the large images used across the pages (Wix media)
            big = {}
            for html in htmls.values():
                for mid, w in re.findall(r'static\.wixstatic\.com/media/(\w+~mv2\.(?:jpe?g|png|webp))/v1/fill/w_(\d+)', html):
                    if int(w) >= 500:
                        big[mid] = 1
            photos = [f'https://static.wixstatic.com/media/{m}' for m in list(big)[:40]]
        videos = [f'https://www.youtube.com/watch?v={v}' for v in dict.fromkeys(
            re.findall(r'youtube\.com/embed/([\w-]{11})', htmls.get('video', '')))]

        # --- facilities / treatments / therapies ------------------------------------------
        fields = {k: [] for k in ('main_facilities', 'in_room_facilities', 'center_facilities',
                                  'activities', 'treatments', 'patient_profiles')}
        fields['patient_profiles'] = profiles
        if soups.get('facilities'):
            for li in soups['facilities'].find_all('li'):
                bullet = li.get_text(' ', strip=True).lower()
                for kw, (field, key) in FACILITY_MAP.items():
                    if kw in bullet and key not in fields[field]:
                        fields[field].append(key)
        text_bits = [l.get_text(' ', strip=True).lower() for l in home.find_all(['h2', 'h3'])]
        text_bits += [l.lower() for _, l in pairs if l]
        for bit in text_bits:
            for kw, (field, key) in FACILITY_MAP.items():
                if kw in bit and key not in fields[field]:
                    fields[field].append(key)
        for label in dict.fromkeys(l.strip('\u200b ').lower() for _, l in pairs if l):
            for kw, key in TREATMENT_KEYWORDS.items():
                if kw in label and key not in fields['treatments']:
                    fields['treatments'].append(key)
        therapies = list(dict.fromkeys(
            [l.strip('\u200b ') for u, l in pairs
             if l and any(h in u.lower() for h in PROGRAM_HINTS)] +
            [l.strip('\u200b ') for l in treatment_pages.values() if re.search(r'(?i)detox|dual', l)]))
        therapies = [t for t in therapies if t.lower() not in JUNK_LABELS and len(t) < 50]

        certified = 'Government approved' if re.search(r'(?i)government[- ]approved', all_text) else ''
        row = {
            'slug': slugify(name), 'name': name, 'state': state,
            'district': '', 'city': city, 'address': address,
            'pincode': pin.group(1) if pin else '',
            'mobile': phones[0] if phones else '',
            'mobile_alternate': phones[1] if len(phones) > 1 else '',
            'email': email, 'website': base,
            'lat': lat, 'lng': lng,
            'google_maps_url': f'https://www.google.com/maps?q={lat},{lng}' if lat else '',
            'short_description': short_desc,
            'about': '\n\n'.join(about_paras),
            'certified_from': certified,
            'experience_years': (datetime.date.today().year - int(est.group(1))) if est
            else (stated_years.group(1) if stated_years else ''),
            'occupancy': f'{beds.group(1)} Beds' if beds else '',
            'therapies': json.dumps(therapies),
            'videos': json.dumps(videos),
            'photos': json.dumps(photos),
            'team': json.dumps(team),
            'faqs': '[]',
        }
        for k, v in fields.items():
            row[k] = ', '.join(v)

        self.stdout.write(
            f'name={name!r} phones={phones} email={email!r} pin={row["pincode"]} '
            f'lat/lng={lat},{lng}\n'
            f'team={len(team)} photos={len(photos)} videos={len(videos)} therapies={len(therapies)} '
            f'treatments={fields["treatments"]} facilities={fields["center_facilities"]} '
            f'est={est.group(1) if est else "?"} beds={beds.group(1) if beds else "?"}')
        write_output([row], o['csv'], o['sheet_url'], o['creds'], self.stdout, self.style)
