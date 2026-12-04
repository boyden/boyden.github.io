"""Compatibility adapter for scholarly 1.7.11's free-proxy support."""
import ipaddress
import time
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
    combined = next((i for i, h in enumerate(headers) if h in ('ip:port', 'ipaddress:port')), None)
    ip_column = next((i for i, h in enumerate(headers) if h in ('ip', 'ipaddress')), None)
    port_column = headers.index('port') if 'port' in headers else None
    protocol_column = headers.index('protocol') if 'protocol' in headers else None
    if combined is None and (ip_column is None or port_column is None):
        raise ValueError('Unrecognized proxy list columns: ' + ', '.join(headers))
    proxies = []
    for row in rows[1:]:
        cells = [cell.get_text(strip=True) for cell in row.find_all(['td', 'th'])]
        try:
            if protocol_column is not None and cells[protocol_column].upper() not in ('HTTP', 'HTTPS'):
                continue
            address = cells[combined] if combined is not None else f'{cells[ip_column]}:{cells[port_column]}'
            host, port = address.rsplit(':', 1)
            ip = ipaddress.ip_address(host.strip('[]'))
            # Public lists must not cause requests to loopback/private networks.
            if not ip.is_global or not port.isdecimal() or not 1 <= int(port) <= 65535:
                continue
            host = f'[{ip}]' if ip.version == 6 else str(ip)
            proxy = f'http://{host}:{int(port)}'
            if proxy not in proxies:
                proxies.append(proxy)
        except (ValueError, IndexError):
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
        self._candidates = iter(())
        self._deadline = 0
        self._tested = 0

    def FreeProxies(self, timeout=5, wait_time=180, max_candidates=30):
        self._TIMEOUT = timeout
        self._deadline = time.monotonic() + wait_time
        response = requests.get(PROXY_LIST_URL, timeout=15)
        response.raise_for_status()
        proxies = parse_proxy_list(response.text)
        self.logger.info('Parsed %d valid proxy addresses; testing at most %d.', len(proxies), max_candidates)
        self._candidates = iter(proxies[:max_candidates])
        self.proxy_mode = ProxyMode.FREE_PROXIES
        self._proxy_gen = self._next_candidate
        while True:
            proxy = self._next_candidate(None)
            if self._use_proxy(proxy):
                return True

    def _next_candidate(self, _old_proxy):
        if time.monotonic() < self._deadline:
            proxy = next(self._candidates, None)
            if proxy is not None:
                return proxy
        raise MaxTriesExceededException(
            f'No verified Google Scholar proxy available after {self._tested} checks; '
            'existing citation data was not updated.'
        )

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
