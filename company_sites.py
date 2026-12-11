"""Discover a company site, verify it by tax identifiers and read public contact pages."""
import json
import re
import time
from html.parser import HTMLParser
from urllib.parse import quote, unquote, urljoin, urlsplit

from polite_http import Unavailable, domain, fetch, https_url

PAGES = 4
SITES = 2
SEARCH = 'https://freeserp.ai/api.php?index=web&size=8&q='
PROFILE = 'https://peepl.ru/org/'
NOT_COMPANY = (
    'checko.ru',
    'companium.ru', 'peepl.ru', 'xn--80aalsylcdbk.xn--p1ai', 'rusprofile.ru', 'spark-interfax.ru',
    'ruinn.ru', 'biziq.ru', 'nalog.ru', 'zakupki.gov.ru', 'wikipedia.org', 'rbc.ru', 'list-org.com',
    'audit-it.ru', 'synapsenet.ru', 'saby.ru', 'sbis.ru', 'kontur.ru', 'seldon.ru', 'myseldon.com',
    'vbankcenter.ru', 'tbank.ru', 'yandex.ru', 'yandex.com', 'google.com', 'vk.com', 't.me',
    '2gis.ru', 'hh.ru', 'zachestnyibiznes.ru', 'focus.kontur.ru', 'zachestnyibiznes.com',
    'mail.ru', 'inbox.ru', 'bk.ru', 'list.ru', 'rambler.ru', 'gmail.com', 'yandex.com', 'ya.ru',
    'inmessage.ru', 'outlook.com', 'icloud.com', 'yahoo.com', 'hotmail.com', 'proton.me',
)
EMAIL = re.compile(r'(?<![\w.+-])[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,180}\.[A-Za-z]{2,20}\b')
PHONE = re.compile(r'(?<!\d)(?:\+7|8)(?:[\s().-]*\d){10}(?!\d)')
LABEL = re.compile(r'(?:контакт|contact|kontakt|rekvizit|requisit|реквизит|об организации|'
                   r'о компании|о нас\b|about|o-kompanii|o-nas|сведения об|раскрытие|эмитент|emitent)', re.I)
CORPORATE = re.compile(
    r'/(?:ru/)?(?:(?:about|o-kompanii|company|info|information|disclosure|svedeniya)/)?'
    r'(?:contacts?|kontakty?|kontakti|контакты|requisites?|rekvizity?|реквизиты|'
    r'emitent|issuer|about|about-us|o-kompanii|o-nas|о-нас|о-компании|about_company|raskrytie-informacii)'
    r'(?:\.(?:html?|php))?/?$', re.I)


def corporate_page(url):
    parts = urlsplit(url)
    path = unquote(parts.path)
    return not parts.query and (path in ('/', '/ru/', '/ru', '/index.php', '/index.html') or
                                bool(CORPORATE.fullmatch(path)))


def suitable(url):
    host = domain(url)
    return bool(host) and not any(host == d or host.endswith('.' + d) for d in NOT_COMPANY)


def numbers(body):
    result = {}
    for key, size in (('ИНН', '10|12'), ('ОГРН', '13|15')):
        pattern = r'(?<!\w)' + key + (r'(?:ИП)?' if key == 'ОГРН' else r'(?:\s*/\s*КПП)?')
        pattern += r'[\s:№.,–—-]{0,20}(\d{10,15})(?!\d)'
        result[key] = {n for n in re.findall(pattern, body, re.I) if str(len(n)) in size.split('|')}
    return result


def same_company(identifiers, inn, ogrn):
    match = False
    for label, expected in (('ИНН', inn), ('ОГРН', ogrn)):
        observed = identifiers[label]
        if len(observed) > 1 or (observed and expected and expected not in observed):
            return False
        if expected and expected in observed:
            match = True
    return match


class Page(HTMLParser):
    def __init__(self, content):
        super().__init__(convert_charrefs=True)
        self.parts, self.links, self.skip = [], [], []
        self.anchor = None
        self.feed(content)
        self.close()
        self.body = ' '.join(' '.join(self.parts).split())
        self.ids = numbers(self.body)

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag in ('script', 'style', 'svg', 'noscript', 'template', 'iframe'):
            self.skip.append(tag)
        if self.skip:
            return
        if tag == 'a' and attributes.get('href'):
            self.anchor = (attributes['href'].strip(), len(self.parts))

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if self.skip:
            if self.skip[-1] == tag:
                self.skip.pop()
        elif tag == 'a' and self.anchor:
            href, start = self.anchor
            before = ' '.join(self.parts[max(0, start-3):start])[-64:]
            if not (href.lower().startswith('tel:') and re.search(r'(?:факс|fax)\s*[:.]?\s*$', before, re.I)):
                self.links.append((href, ' '.join(' '.join(self.parts[start:]).split())))
            self.anchor = None

    def contacts(self, normalize):
        phones, emails = [], []
        for href, label in self.links:
            if href.lower().startswith('tel:'):
                number = normalize(unquote(href[4:]).split(';')[0])
                if number and not re.search(r'факс|fax|[xXхХ*░]{2}', label, re.I):
                    shown = normalize(label)
                    if not re.search(r'\d', label) or shown == number:
                        phones.append(number)
            if href.lower().startswith('mailto:'):
                address = unquote(href[7:]).split('?')[0]
                if EMAIL.fullmatch(address):
                    emails.append(address)
        for match in PHONE.finditer(self.body):
            before = self.body[max(0, match.start()-48):match.start()].lower()
            if re.search(r'(?:телефон|тел\.?|тел/факс|звоните|при[её]мная|офис|phone|контакты)\s*[:.№–—-]?\s*$', before):
                number = normalize(match[0])
                if number:
                    phones.append(number)
        emails.extend(EMAIL.findall(self.body))
        email = next((e for e in emails if not re.search('noreply|no-reply|example[.]', e, re.I)), '')
        return (phones[0] if phones else ''), email

    def further(self, url):
        for href, label in self.links:
            if href.startswith(('#', '?')) or '?' in href or len(href) > 512:
                continue
            try:
                link = https_url(urljoin(url, href))
            except ValueError:
                continue
            if not link or domain(link) != domain(url):
                continue
            context = unquote(urlsplit(link).path) + ' ' + label
            if LABEL.search(context) and corporate_page(link):
                yield link


def profile_site(body, inn, ogrn):
    page = Page(body)
    # Only the heading of the primary profile, not linked organizations further down.
    if not same_company(numbers(page.body[:1600]), inn, ogrn):
        return ''
    for href, label in page.links:
        if label.startswith('Сайт ') and len(label.split()) == 2:
            site = https_url('https://' + label.split()[1])
            target = https_url(href) if not href.startswith('/site/') else https_url('https://' + href[6:])
            if site and domain(site) == domain(target):
                return site
    return ''


def search_results(body, term, name):
    payload = json.loads(body)
    if not isinstance(payload, dict) or not isinstance(payload.get('results'), list):
        raise Unavailable('search_format')
    words = re.findall(r'[а-яёa-z0-9]{4,}', name.lower())
    for item in payload['results'][:8]:
        if not isinstance(item, dict):
            continue
        url = https_url(str(item.get('url', '')))
        if not suitable(url) or not corporate_page(url):
            continue
        title = str(item.get('title', '')).lower()
        snippet = str(item.get('snippet', ''))
        if (term.isdecimal() and term in snippet) or any(w in title for w in words):
            yield url


def priority(url):
    path = unquote(urlsplit(url).path).lower()
    if re.search('contact|kontakt|контакт', path):
        return 0
    if re.search('реквизит|rekvizit|requisit|emitent', path):
        return 1
    return 2


def inspect_site(candidate, pair, normalize, deadline, errors, name='', trusted=False):
    origin = 'https://' + urlsplit(candidate).netloc + '/'
    queue, seen = [candidate, origin], set()
    proof = phone = phone_url = email = email_url = ''
    branded = trusted
    names = [w for w in re.findall(r'[а-яёa-z0-9]{4,}', name.casefold())
             if w not in ('общество', 'ограниченной', 'ответственностью', 'компания', 'акционерное')]
    while queue and len(seen) < PAGES and time.monotonic() < deadline:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        try:
            html, final = fetch(url, deadline)
            if not corporate_page(final):
                continue
            seen.add(final)
            page = Page(html)
            title = re.search(r'<title[^>]*>(.*?)</title>', html, re.I | re.S)
            if title and any(word in title[1].casefold() for word in names):
                branded = True
        except (Unavailable, ValueError) as exc:
            errors.append(str(exc))
            if str(exc) not in ('http_404', 'http_410', 'robots'):
                break
            continue
        if any(page.ids.values()):
            if not same_company(page.ids, *pair):
                return None
            proof = final
        tel, mail = page.contacts(normalize)
        if tel and (not phone or priority(final) == 0):
            phone, phone_url = tel, final
        if mail and (not email or priority(final) == 0):
            email, email_url = mail, final
        if branded and proof and phone:
            break
        queue = sorted(dict.fromkeys([*queue, *page.further(final)]), key=priority)
    if not proof or not branded:
        return None
    result = {'website': origin, 'evidence': proof}
    if phone:
        result.update(phone=phone, source=phone_url)
    if email:
        result.update(email=email, email_source=email_url)
    return result


def find_site(pair, name, city, hints, normalize, deadline):
    inn, ogrn = pair
    errors, tried = [], set()
    partial = {}

    def candidates():
        for hint in hints:
            yield hint, False
        # Search only public identifiers and an organization's name; never a personal name or a street address.
        terms = [inn or ogrn]
        if len(inn) == 10 and name:
            clean = re.sub(r'^(?:ООО|ПАО|АО|ОАО|ЗАО|ФГУП|ГУП|НАО)\s+', '', name, flags=re.I)
            clean = re.sub(r'[^а-яА-ЯёЁa-zA-Z0-9 -]', '', clean).strip()
            if len(clean) >= 4:
                terms.append((clean[:90] + ' ' + city[:45]).strip())
        if inn and ogrn and len(terms) == 1:
            terms.append(ogrn)
        for term in terms:
            try:
                body, _ = fetch(SEARCH + quote(term), deadline, gap=10)
                for url in search_results(body, term, name):
                    yield url, False
            except (Unavailable, ValueError) as exc:
                errors.append(str(exc))
            if term == terms[0] and len(inn) == 10:
                try:
                    profile, _ = fetch(PROFILE + inn, deadline, gap=7)
                    yield profile_site(profile, inn, ogrn), True
                except (Unavailable, ValueError) as exc:
                    if str(exc) != 'http_404':
                        errors.append(str(exc))

    for raw, trusted in candidates():
        candidate = https_url(raw)
        if not suitable(candidate) or not corporate_page(candidate) or domain(candidate) in tried:
            continue
        tried.add(domain(candidate))
        hit = inspect_site(candidate, pair, normalize, deadline, errors, name, trusted)
        if hit and hit.get('phone'):
            return hit
        if hit and (not partial or hit.get('email')):
            partial = hit
        if len(tried) >= SITES or time.monotonic() >= deadline:
            break
    if time.monotonic() >= deadline:
        errors.append('time_budget')
    if errors:
        partial.update(status='unavailable', reason=', '.join(dict.fromkeys(errors))[:180])
    else:
        partial.update(status='missing')
    return partial
