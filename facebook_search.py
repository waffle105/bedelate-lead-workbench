"""Fetch Facebook business evidence through documented Apify Actors."""

import json
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen


SEARCH_ACTOR = 'apify~facebook-search-scraper'
PAGES_ACTOR = 'apify~facebook-pages-scraper'
STORAGE = r'(?:water storage tank|stainless(?: steel)? water tank|hot water (?:storage )?tank|pressuri[sz]ed water tank|tanque de almacenamiento de agua|reservat[oó]rio de [aá]gua)'
BUFFER = r'(?:buffer[ /-]+(?:holding )?tank|tanque de inercia|dep[oó]sito de in[ée]rcia)'
SOLAR = r'(?:solar (?:hot )?water heat(?:er|ing)?|solar hot water|solar (?:thermal )?collector|calentador(?:es)? (?:de agua )?solar(?:es)?|aquecedor(?:es)? solar(?:es)?(?: de [aá]gua)?|aquecimento solar|chauffe[- ]eau solaire)'
BUSINESS = [
    (r'\b(?:importer|importadora?|distribut(?:or|ion|ion company)|distribuidora?|distribuci[oó]n|wholesale|atacadista|wholesaler|dealer|authorized dealer|revenda|revendedor|grossiste)\b', '经销／进口渠道候选', 33),
    (r'\b(?:install(?:ation|er|ing|ed)|installer|instala[cç][aã]o|instalaci[oó]n|instalador|contractor|engineering|int[eé]grateur)\b', '安装／工程渠道候选', 29),
    (r'\b(?:supplier|trading|fornecedor|venta|ventas|vendas|retailer|retail|sales|selling|showroom|tienda|loja|distribu[cç][aã]o)\b', '供货／销售渠道候选', 26),
    (r'\b(?:repair|maintenance|servicing|manuten[cç][aã]o|reparaci[oó]n|mantenimiento)\b', '售后服务候选', 22),
]
MAKER = r'\b(?:manufacturer|manufacturers|manufactur(?:ing|es)|fabricante|fabricamos|fabricaci[oó]n|fabricamos|fabrica[cç][aã]o|our factory|own factory)\b'
OUT_OF_SCOPE = r'\b(?:water bottle|aquarium|fish tank|fuel tank|oil tank|used machinery|second.hand|second hand|pressure vessel design|mixing vessel)\b'


class ProviderError(Exception):
    pass


def line(value, limit=800):
    return ' '.join(value.split())[:limit] if isinstance(value, str) else ''


def named_text(value):
    return line(value.get('text') or value.get('name')) if isinstance(value, dict) else line(value)


def texts(value):
    return ' '.join(filter(None, map(named_text, value))) if isinstance(value, list) else named_text(value)


def safe_url(value):
    value = line(value, 1000)
    if not value or any(char.isspace() for char in value):
        return ''
    try:
        parsed = urlsplit(value if '://' in value else f'https://{value}')
        return parsed.geturl() if parsed.scheme in ('https', 'http') and parsed.hostname and '.' in parsed.hostname and not parsed.username else ''
    except ValueError:
        return ''


def page_url(value, from_post=False):
    parsed = urlsplit(safe_url(value))
    if parsed.hostname not in ('facebook.com', 'www.facebook.com', 'm.facebook.com', 'web.facebook.com'):
        return ''
    path = parsed.path.strip('/').split('/')
    query = parse_qs(parsed.query)
    if path[0] in ('profile.php', 'permalink.php') and query.get('id', [''])[0].isdigit():
        return 'https://www.facebook.com/profile.php?id=' + query['id'][0]
    if from_post and (len(path) < 3 or path[1] not in ('posts', 'videos', 'reels')):
        return ''
    if not re.fullmatch(r'[A-Za-z0-9.\-]{2,100}', path[0]) or path[0] in ('search', 'groups', 'marketplace', 'photo.php', 'watch', 'share', 'reel', 'people', 'story.php', 'login'):
        return ''
    return f'https://www.facebook.com/{path[0]}'


def company_site(row):
    values = [row.get('website') or '', *(row.get('websites') or [])] if isinstance(row.get('websites'), list) else [row.get('website')]
    for value in values:
        address = safe_url(value)
        host = urlsplit(address).hostname or ''
        if address and not any(host == suffix or host.endswith('.' + suffix) for suffix in ('facebook.com', 'google.com', 'whatsapp.com', 'm.me', 'instagram.com')):
            return address
    return ''


def profile(row):
    source = next((url for key in ('pageUrl', 'facebookUrl', 'url') if (url := page_url(row.get(key)))), '')
    name = line(row.get('title') or row.get('name') or row.get('pageName'), 160)
    if not source or not name or row.get('error'):
        return None
    description = ' '.join(dict.fromkeys(filter(None, (named_text(row.get('about_me')), named_text(row.get('intro') or row.get('description')), texts(row.get('info'))))))
    market = line(row.get('address'), 240).split(' http')[0] or line(row.get('country'), 100)
    email = line(row.get('email'), 160)
    if not re.fullmatch(r'[^\s@<>]+@[^\s@<>]+\.[A-Za-z]{2,}', email):
        email = ''
    return dict(source=source, name=name, business=line(description, 850), category=line(texts(row.get('categories')), 200), market=market,
                email=email, phone=line(row.get('phone'), 85), website=company_site(row), page_id=line(str(row.get('pageId') or row.get('facebookId') or ''), 30))


def matching_product(evidence, terms):
    families = [
        ('缓冲水箱', BUFFER, lambda term: 'buffer' in term),
        ('储存／热水水箱', STORAGE, lambda term: ' storage ' in f' {term} ' or 'pressure tank' in term),
        ('太阳能热水器及集热器', SOLAR, lambda term: 'buffer' not in term and ' storage ' not in f' {term} ' and 'pressure tank' not in term),
    ]
    for name, pattern, accepts in families:
        if not re.search(pattern, evidence, re.I):
            continue
        if name == '缓冲水箱' and not re.search(r'\b(?:water|hvac|hydronic|heat pump|calefacci[oó]n|aquecimento)\b', evidence, re.I):
            continue
        if any(accepts(term.casefold()) for term in terms):
            term = next((term for term in sorted(terms, key=len, reverse=True) if accepts(term.casefold()) and term.casefold() in evidence.casefold()), '')
            return name, term
    term = next((term for term in sorted(terms, key=len, reverse=True) if term.casefold() in evidence.casefold()), '')
    if not term or term.casefold() in ('water heater', 'solar heating', 'solar heater', 'integrated low pressure system', 'stainless steel buffer tank'):
        return None
    return term, term


def classify(text):
    if re.search(MAKER, text, re.I):
        return '制造商 · 配套合作待确认', 14
    return next(((role, score) for pattern, role, score in BUSINESS if re.search(pattern, text, re.I)), ('客户角色待复核', 12))


def make_draft(name, product, score, language, evidence_source):
    topics = {
        '缓冲水箱': ('buffer tanks', 'tanques de inercia', 'reservatórios de inércia'),
        '储存／热水水箱': ('water storage tanks', 'tanques de almacenamiento de agua', 'reservatórios de água'),
        '太阳能热水器及集热器': ('solar water heaters and collectors', 'calentadores solares y colectores', 'aquecedores solares e coletores'),
    }
    en, es, pt = topics.get(product, (product,) * 3)
    observed = ('public post' if evidence_source == 'post' else 'Facebook business page')
    if language == 'es':
        inquiry = '¿Compran equipos completos a proveedores externos?' if score >= 22 else '¿Buscan alguna pieza o configuración que complemente su línea?'
        return f'Consulta de suministro para {name}', f'Hola, equipo de {name}:\n\nVi en Facebook que trabajan con {es}. Soy Wendy, de Sunpower. {inquiry}\n\nSi me indican una capacidad o una especificación habitual, puedo revisar si tenemos una opción compatible.\n\nSaludos,\nWendy | Sunpower'
    if language == 'pt':
        inquiry = 'Vocês compram equipamentos completos de fornecedores externos?' if score >= 22 else 'Vocês procuram algum componente ou modelo complementar?'
        return f'Consulta de fornecimento para {name}', f'Olá, equipe da {name},\n\nVi no Facebook que vocês trabalham com {pt}. Sou Wendy, da Sunpower. {inquiry}\n\nSe puderem indicar uma capacidade ou especificação que costumam usar, posso verificar se temos uma opção compatível.\n\nAtenciosamente,\nWendy | Sunpower'
    inquiry = 'Do you source complete units from outside suppliers?' if score >= 22 else 'Do you source any components or specifications to complement your existing range?'
    return f'Supply inquiry about {en} for {name}', f'Hi {name} team,\n\nI saw {en} mentioned on your {observed}. I’m Wendy with Sunpower. {inquiry}\n\nIf you share a capacity or specification you use often, I can check whether we have a suitable option to compare.\n\nBest,\nWendy | Sunpower'


def candidates_from_results(pages, posts, terms):
    posted = {}
    for row in posts:
        url = safe_url(row.get('url'))
        owner = page_url(url, from_post=True)
        body = named_text(row.get('text') or row.get('message') or row.get('caption'))
        if owner and body and not re.search(OUT_OF_SCOPE, body, re.I) and matching_product(body, terms):
            posted.setdefault(owner.casefold(), (url, body, line(row.get('time'), 10)))
    result = {}
    for row in pages:
        details = profile(row)
        if not details:
            continue
        source = details['source']
        about = f"{details['name']} {details['category']} {details['business']}"
        if re.search(r'\b(?:personal blog|band|beauty salon|gaming video creator)\b', details['category'], re.I):
            continue
        post_url, post, post_date = posted.get(source.casefold(), ('', '', ''))
        product_match = matching_product(post, terms) or matching_product(about, terms)
        if not product_match or re.search(OUT_OF_SCOPE, about, re.I):
            continue
        product, term = product_match
        evidence = post or details['business'] or details['name']
        role, role_score = classify(f'{about} {post}')
        is_china = re.search(r'\b(?:China|Zhejiang|Guangdong|Wenzhou|Jiaxing|Haining)\b|中国|浙江|广东', details['market'], re.I)
        if role_score == 14 and is_china:
            continue
        market = details['market']
        contact = details['phone']
        name = details['name'].split(' | ', 1)[0]
        email = details['email']
        lang = 'pt' if re.search(r'aquecedor|distribui[cç][aã]o|brasil', about, re.I) else 'es' if re.search(r'calentador|ventas|instalaci[oó]n', about, re.I) else 'en'
        subject, body = make_draft(name, product, role_score, lang, 'post' if post_url else 'page')
        reason = f"{'公开产品帖' if post_url else 'Facebook 主页'}{f'（{post_date}）' if post_date else ''}显示：{line(evidence, 420)}"
        pending = ['自动筛选。确认实际采购角色、在营状态及常用规格。']
        if not email:
            pending.append('未返回公开业务邮箱。')
        if not market:
            pending.append('地区待核。')
        details.update(name=name, role=role, product=product, keyword=term, evidence=post_url or source, contact=contact or 'Facebook 主页',
                       reason=reason, pending=''.join(pending), subject=subject, body=body, review='', sample=False,
                       viewed=datetime.now(timezone(timedelta(hours=8))).date().isoformat(), channelScore=role_score,
                       productScore=30 if post else 27 if details['business'] else 23,
                       evidenceScore=17 if post else 13 if details['business'] and market else 9,
                       contactScore=15 if email and contact else 13 if email else 10 if contact else 5)
        key = details.pop('page_id') or source.casefold()
        details.pop('category')
        details.pop('phone')
        if key not in result or (post_url and result[key]['evidence'] == result[key]['source']):
            result[key] = details
    return list(result.values())


def normalized_name(value):
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().split())


class Apify:
    def __init__(self, token):
        self.token = token

    def request(self, path, payload=None):
        request = Request('https://api.apify.com/v2/' + path, json.dumps(payload).encode() if payload is not None else None,
                          {'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/json', 'Accept': 'application/json'})
        try:
            with urlopen(request, timeout=30) as response:
                return json.load(response)
        except HTTPError as exc:
            explanations = {401: 'Apify 拒绝了访问令牌。', 403: 'Apify 账号无权调用该服务。', 402: 'Apify 账号额度不足。', 429: 'Apify 限流，请稍后重试。'}
            raise ProviderError(explanations.get(exc.code, f'Apify 请求失败（HTTP {exc.code}）。')) from exc
        except (URLError, TimeoutError, ValueError) as exc:
            raise ProviderError('暂时无法读取 Apify，请检查服务端网络。') from exc

    def actor(self, actor, payload, limit, charge):
        options = urlencode(dict(timeout=150, maxItems=limit, maxTotalChargeUsd=charge))
        run = self.request(f'acts/{actor}/runs?{options}', payload)['data']
        if not re.fullmatch(r'[A-Za-z0-9]+', str(run.get('id'))):
            raise ProviderError('Apify 未返回有效的任务编号。')
        start = time.monotonic()
        while run['status'] in ('READY', 'RUNNING', 'TIMING-OUT', 'ABORTING') and time.monotonic() - start < 180:
            time.sleep(4)
            run = self.request('actor-runs/' + run['id'])['data']
        if run['status'] != 'SUCCEEDED':
            raise ProviderError(f'Apify 检索任务未完成（{run["status"]}）。')
        dataset = str(run.get('defaultDatasetId', ''))
        if not re.fullmatch(r'[A-Za-z0-9]+', dataset):
            raise ProviderError('Apify 未返回有效的结果集。')
        items = self.request(f'datasets/{dataset}/items?clean=true&limit={limit}')
        return [row for item in items for row in (item if isinstance(item, list) else [item]) if isinstance(row, dict)]

    def search(self, terms, limit, progress):
        progress('正在检索 Facebook 企业主页…')
        pages = []
        warnings = []
        posts = []
        try:
            pages = self.actor(SEARCH_ACTOR, dict(categories=terms, searchType='pages', resultsLimit=limit), limit, 1)
        except ProviderError as exc:
            if str(exc) in ('Apify 拒绝了访问令牌。', 'Apify 账号无权调用该服务。', 'Apify 账号额度不足。'):
                raise
            warnings.append(str(exc))
        try:
            progress('正在检索 Facebook 公开产品帖子…')
            posts = self.actor(SEARCH_ACTOR, dict(categories=terms, searchType='posts', resultsLimit=limit), limit, 1)
            known = {details['source'].casefold() for page in pages if (details := profile(page))}
            extra = dict.fromkeys(page_url(row.get('url'), from_post=True) for row in posts
                                  if matching_product(named_text(row.get('text') or row.get('message') or row.get('caption')), terms))
            urls = [url for url in extra if url and url.casefold() not in known][:limit]
            if urls:
                progress('正在补查发帖企业的公开主页…')
                pages.extend(self.actor(PAGES_ACTOR, {'startUrls': [{'url': url} for url in urls]}, limit, 1))
        except ProviderError as exc:
            warnings.append(str(exc))
        if not (pages or posts) and len(warnings) >= 2:
            raise ProviderError(' '.join(dict.fromkeys(warnings)))
        progress('正在筛选证据、评分并生成邮件草稿…')
        return candidates_from_results(pages, posts, terms), warnings
