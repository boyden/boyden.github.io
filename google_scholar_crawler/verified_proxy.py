"""Compatibility adapter for scholarly 1.7.11's free-proxy support."""
import ipaddress
from urllib.parse import urlencode

from bs4 import BeautifulSoup
import httpx
import requests
from scholarly import DOSException, MaxTriesExceededException, ProxyGenerator
from scholarly.data_types import ProxyMode

PROXY_LIST_URL = 'https://www.sslproxies.org/'


def parse_proxy_list(html):
    """Accept both IP/Port columns and IP:Port/Protocol columns."""
    soup = BeautifulSoup(html, 'html.parser')
    rows = soup.select('#list tr')
    if not rows:
        raise ValueError('Proxy list table was not found')
    headers = [''.join(cell.get_text().lower().split())
               for cell in rows[0].find_all(['th', 'td'])]
    if not ({'ip:port', 'ipaddress:port'} & set(headers) or
            ('port' in headers and {'ip', 'ipaddress'} & set(headers))):
        raise ValueError('Unrecognized proxy list columns: ' + ', '.join(headers))
    proxies = []
    for row in rows[1:]:
        values = dict(zip(headers, [c.get_text(strip=True) for c in row.find_all(['td', 'th'])]))
        try:
            if values.get('protocol', 'HTTP').upper() not in ('HTTP', 'HTTPS'):
                continue
            address = values.get('ip:port') or values.get('ipaddress:port')
            if address is None:
                address = f"{values.get('ipaddress', values.get('ip', ''))}:{values.get('port', '')}"
            host, port = address.rsplit(':', 1)
            ip = ipaddress.ip_address(host.strip('[]'))
            # Public lists must not cause requests to loopback/private networks.
            if not ip.is_global or not port.isdecimal() or not 1 <= int(port) <= 65535:
                continue
            host = f'[{ip}]' if ip.version == 6 else str(ip)
            proxy = f'http://{host}:{int(port)}'
            if proxy not in proxies:
                proxies.append(proxy)
        except ValueError:
            continue
    if not proxies:
        raise ValueError('Proxy list contains no valid HTTP proxy addresses')
    return proxies


def is_profile_response(response, scholar_id):
    """Reject errors, CAPTCHA redirects, and unrelated successful pages."""
    if response.status_code != 200 or response.url.host != 'scholar.google.com':
        return False
    if response.url.path != '/citations' or response.url.params.get('user') != scholar_id:
        return False
    soup = BeautifulSoup(response.text, 'html.parser')
    if soup.select_one('#gs_captcha_ccl, #recaptcha, .g-recaptcha'):
        return False
    return soup.select_one('#gsc_prf_in') is not None and soup.select_one('#gsc_rsb_st') is not None


class VerifiedProxyGenerator(ProxyGenerator):
    """Use a bounded candidate pool and test the actual HTTPS Scholar route."""
    def __init__(self, scholar_id):
        super().__init__()
        self.scholar_id = scholar_id
        self.probe_url = 'https://scholar.google.com/citations?' + urlencode({'hl': 'en', 'user': scholar_id})
        self._tested = 0

    def FreeProxies(self, timeout=5, max_candidates=30):
        self._TIMEOUT = timeout
        response = requests.get(PROXY_LIST_URL, timeout=15)
        response.raise_for_status()
        proxies = parse_proxy_list(response.text)
        self.logger.info('Parsed %d valid proxy addresses; testing at most %d.', len(proxies), max_candidates)
        candidates = iter(proxies[:max_candidates])
        self.proxy_mode = ProxyMode.FREE_PROXIES
        # scholarly calls this same iterator when a selected proxy stops working.
        self._proxy_gen = lambda _old_proxy: next(candidates)
        for proxy in candidates:
            if self._use_proxy(proxy):
                return True
        raise MaxTriesExceededException('No verified Google Scholar proxy available')

    def _new_session(self, **kwargs):
        kwargs['trust_env'] = False
        return super()._new_session(**kwargs)

    def _check_proxy(self, proxies):
        self._tested += 1
        # httpx uses these scheme keys. trust_env=False prevents an ambient
        # HTTP(S)_PROXY from making the candidate's health check a false positive.
        try:
            with httpx.Client(proxies=proxies, trust_env=False, follow_redirects=True,
                              timeout=self._TIMEOUT, headers=dict(self.get_session().headers)) as client:
                response = client.get(self.probe_url)
                valid = is_profile_response(response, self.scholar_id)
                self.logger.info('Proxy check %d: HTTP %d; valid Scholar profile=%s',
                                 self._tested, response.status_code, valid)
                return valid
        except (httpx.HTTPError, ValueError) as exc:
            self.logger.info('Proxy check %d: %s: %s', self._tested, type(exc).__name__, exc)
            return False

    def _handle_captcha2(self, _url):
        # Scheduled jobs cannot complete an interactive CAPTCHA. Let scholarly
        # reject this connection and advance to the next bounded candidate.
        raise DOSException('Google Scholar returned a CAPTCHA; rejecting this proxy')
