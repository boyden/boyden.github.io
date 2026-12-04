import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import httpx
from scholarly import DOSException, MaxTriesExceededException
from verified_proxy import VerifiedProxyGenerator, is_profile_response, parse_proxy_list


def table(headers, rows):
    return '<table id="list"><tr>' + ''.join('<th>'+x+'</th>' for x in headers) + '</tr>' + ''.join('<tr>'+''.join('<td>'+x+'</td>' for x in row)+'</tr>' for row in rows) + '</table>'


def response(status=200, body='<div id="gsc_prf_in">Test Author</div><table id="gsc_rsb_st"></table>', url='https://scholar.google.com/citations?user=test'):
    return httpx.Response(status, text=body, request=httpx.Request('GET', url))


class ProxyTests(unittest.TestCase):
    def test_current_table(self):
        self.assertEqual(parse_proxy_list(table(['IP:Port','Protocol'], [['8.8.8.8:80','HTTP'], ['1.1.1.1:3128','HTTPS']])), ['http://8.8.8.8:80','http://1.1.1.1:3128'])

    def test_legacy_table(self):
        self.assertEqual(parse_proxy_list(table(['IP Address','Port'], [['8.8.8.8','8080']])), ['http://8.8.8.8:8080'])

    def test_reordered_columns(self):
        self.assertEqual(parse_proxy_list(table(['Protocol','IP:Port'], [['HTTP','8.8.8.8:80']])), ['http://8.8.8.8:80'])

    def test_invalid_private_duplicate_and_socks_are_filtered(self):
        rows=[['8.8.8.8:80:HTTP','HTTP'], ['127.0.0.1:80','HTTP'], ['10.0.0.1:80','HTTP'], ['8.8.8.8:0','HTTP'], ['8.8.8.8:65536','HTTP'], ['8.8.8.8:80','SOCKS5'], ['8.8.8.8:80','HTTP'], ['8.8.8.8:80','HTTP']]
        self.assertEqual(parse_proxy_list(table(['IP:Port','Protocol'], rows)), ['http://8.8.8.8:80'])

    def test_unknown_or_empty_table_fails(self):
        for html in ('<html/>',table(['Address'],[]),table(['IP:Port','Protocol'],[])):
            with self.assertRaises(ValueError):
                parse_proxy_list(html)

    def test_actual_profile_required(self):
        self.assertTrue(is_profile_response(response(), 'test'))
        for r in (response(status=429),response(status=403),response(body='{"origin":"1.2.3.4"}'),response(body='<div id="recaptcha"></div>'), response(url='https://example.com/citations?user=test'),response(url='https://scholar.google.com/sorry?user=test'),response(url='https://scholar.google.com/citations?user=wrong')):
            self.assertFalse(is_profile_response(r,'test'))

    def test_check_uses_candidate_and_ignores_environment_proxy(self):
        pg=VerifiedProxyGenerator('test')
        proxies={'http://':'http://8.8.8.8:80','https://':'http://8.8.8.8:80'}
        try:
            with patch('verified_proxy.httpx.Client') as client:
                session=client.return_value.__enter__.return_value
                session.get.return_value=response()
                self.assertTrue(pg._check_proxy(proxies))
                self.assertEqual(client.call_args.kwargs['proxies'], proxies)
                self.assertFalse(client.call_args.kwargs['trust_env'])
                self.assertTrue(client.call_args.kwargs.get('verify', True))
                session.get.assert_called_once_with(pg.probe_url)
        finally:
            pg._close_session()

    def test_connection_failure_is_rejected(self):
        pg=VerifiedProxyGenerator('test')
        try:
            with patch('verified_proxy.httpx.Client') as client:
                client.return_value.__enter__.return_value.get.side_effect=httpx.ConnectError('refused')
                self.assertFalse(pg._check_proxy({'https://':'http://8.8.8.8:80'}))
        finally:
            pg._close_session()

    def test_exhaustion_is_bounded(self):
        pg=VerifiedProxyGenerator('test')
        try:
            with patch('verified_proxy.requests.get') as get, patch.object(pg,'_check_proxy',return_value=False) as check:
                get.return_value.text=table(['IP:Port','Protocol'],[['8.8.8.8:80','HTTP'],['1.1.1.1:80','HTTP']])
                with self.assertRaises(MaxTriesExceededException):
                    pg.FreeProxies(max_candidates=1)
                self.assertEqual(check.call_count,1)
        finally:
            pg._close_session()

    def test_failover_and_no_interactive_captcha(self):
        pg=VerifiedProxyGenerator('test')
        try:
            with patch('verified_proxy.requests.get') as get, patch.object(pg,'_check_proxy',side_effect=[False,True]):
                get.return_value.text=table(['IP:Port','Protocol'],[['8.8.8.8:80','HTTP'],['1.1.1.1:80','HTTP']])
                self.assertTrue(pg.FreeProxies())
                self.assertEqual(pg._proxies['https://'],'http://1.1.1.1:80')
            with self.assertRaises(DOSException):
                pg._handle_captcha2(pg.probe_url)
        finally:
            pg._close_session()

    def test_crawler_output_and_failure_preserves_existing_data(self):
        script=Path(__file__).resolve().parents[1]/'main.py'
        for success in (True,False):
            with tempfile.TemporaryDirectory() as tmp:
                old=os.getcwd()
                try:
                    os.chdir(tmp)
                    Path('results').mkdir()
                    Path('results/gs_data.json').write_text('old data')
                    with patch.dict(os.environ,{'GOOGLE_SCHOLAR_ID':'test'}), patch('verified_proxy.VerifiedProxyGenerator') as cls, patch('scholarly.scholarly') as api, contextlib.redirect_stdout(io.StringIO()):
                        if success:
                            api.search_author_id.return_value={'name':'Test','citedby':7,'publications':[{'author_pub_id':'test:p'}]}
                            runpy.run_path(str(script),run_name='__main__')
                            api.use_proxy.assert_called_once_with(cls.return_value,cls.return_value)
                            self.assertEqual(json.loads(Path('results/gs_data.json').read_text())['citedby'],7)
                            self.assertEqual(json.loads(Path('results/gs_data_shieldsio.json').read_text())['message'],'7')
                        else:
                            cls.return_value.FreeProxies.side_effect=MaxTriesExceededException('no proxy')
                            with self.assertRaises(MaxTriesExceededException):
                                runpy.run_path(str(script),run_name='__main__')
                            self.assertEqual(Path('results/gs_data.json').read_text(),'old data')
                            self.assertFalse(Path('results/gs_data_shieldsio.json').exists())
                            api.search_author_id.assert_not_called()
                finally:
                    os.chdir(old)

if __name__ == '__main__':
    unittest.main()
