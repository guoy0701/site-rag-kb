import datetime as dt
import io
import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import ragkb as r

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = {'price': '5999', 'etag': '"v1"', 'hits': 0, 'robots': 'User-agent: *\nDisallow: /private\n'}


class Site(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        STATE['hits'] += 1
        if self.path == '/robots.txt':
            body = STATE['robots'].encode()
            self.send_response(200)
        elif self.path == '/price.html':
            if self.headers.get('If-None-Match') == STATE['etag']:
                self.send_response(304)
                self.end_headers()
                return
            body = (f'<html><head><title>价格</title><script>var x="不要我";</script></head><body>'
                    f'<nav>首页 | 产品</nav><h1>今日报价</h1><table><tr><th>型号</th><th>实时价格</th></tr>'
                    f'<tr><td>X2 Pro</td><td>{STATE["price"]}元</td></tr></table>'
                    f'<footer>版权所有</footer></body></html>').encode()
            self.send_response(200)
            self.send_header('ETag', STATE['etag'])
        elif self.path == '/private/data.html':
            body = '<p>机密</p>'.encode()
            self.send_response(200)
        else:
            body = b'gone'
            self.send_response(500)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(('127.0.0.1', 0), Site)
        cls.base = f'http://127.0.0.1:{cls.srv.server_port}'
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.kb = r.KB(os.path.join(self.tmp, 'kb.sqlite3'))
        r.ingest_paths(self.kb, [os.path.join(HERE, 'sample', 'docs')])
        STATE.update(price='5999', etag='"v1"', hits=0)
        self.fetcher = r.Fetcher(min_gap=0)
        self.sites = [{'name': '价格页', 'url': self.base + '/price.html', 'every_min': 30}]

    def tearDown(self):
        self.kb.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # 切词、切片、解析
    def test_tokens(self):
        self.assertEqual(r.tokens('电池保修'), ['电池', '池保', '保修'])
        self.assertIn('x2', r.tokens('X2 Pro 价格'))
        self.assertIn('1.4kg', r.tokens('重量 1.4kg'))

    def test_chunk(self):
        text = '\n'.join('第%d段' % i + '内容' * 40 for i in range(10))
        cs = r.chunk_text(text, 200, 40)
        self.assertTrue(all(len(c) <= 200 + 100 for c in cs))
        self.assertGreater(len(cs), 3)
        self.assertEqual(r.chunk_text('甲' * 700, 300, 50)[0], '甲' * 300)

    def test_html_table_and_noise(self):
        title, text = r.html_to_text('<title>T</title><script>bad()</script><nav>导航</nav>'
                                     '<table><tr><th>型号</th><th>价格</th></tr><tr><td>A</td><td>1元</td></tr></table>'
                                     '<p>正文&amp;说明</p><footer>脚</footer>')
        self.assertEqual(title, 'T')
        self.assertIn('型号：A；价格：1元', text)
        self.assertIn('正文&说明', text)
        for bad in ('bad()', '导航', '脚'):
            self.assertNotIn(bad, text)

    def test_docx(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as z:
            z.writestr('word/document.xml', '<w:document><w:body><w:p><w:r><w:t>第一段&lt;重要&gt;</w:t></w:r></w:p>'
                                            '<w:p><w:r><w:t>第二段</w:t></w:r></w:p></w:body></w:document>')
        self.assertEqual(r.docx_to_text(buf.getvalue()), '第一段<重要>\n第二段')

    def test_unsupported_skipped(self):
        p = os.path.join(self.tmp, 'a.exe')
        open(p, 'wb').close()
        self.assertIn('跳过', r.ingest_paths(self.kb, [p])[0][1])

    # 检索与回答
    def test_search_and_answer(self):
        res = r.answer(self.kb, '电池保修多久', call=lambda m: None)
        self.assertEqual(res['mode'], 'extractive')
        self.assertIn('6个月', res['answer'])
        self.assertIn('售后政策.md', res['cites'][0]['source'])

    def test_no_hit_refuses(self):
        called = []
        res = r.answer(self.kb, '支持比特币支付吗', call=lambda m: called.append(1) or '编的')
        self.assertEqual(res['mode'], 'no_hit')
        self.assertEqual(called, [])          # 没检索到就不调模型

    def test_llm_used_and_bad_cite_rejected(self):
        res = r.answer(self.kb, '电池保修多久', call=lambda m: '电池保修 6 个月。[S1]')
        self.assertEqual(res['mode'], 'llm')
        res = r.answer(self.kb, '电池保修多久', call=lambda m: '保修十年。[S9]')
        self.assertEqual(res['mode'], 'extractive')

    def test_llm_failure_falls_back(self):
        def boom(m):
            raise OSError('timeout')
        self.assertEqual(r.answer(self.kb, '电池保修多久', call=boom)['mode'], 'extractive')

    def test_prompt_has_sources_and_history(self):
        seen = {}

        def cap(m):
            seen['m'] = m
            return '好的 [S1]'
        r.answer(self.kb, '电池保修多久', conv='c1', call=cap)
        r.answer(self.kb, '整机呢', conv='c1', call=cap)
        msgs = seen['m']
        self.assertIn('只能依据给出的资料', msgs[0]['content'])
        self.assertEqual(msgs[1]['content'], '电池保修多久')          # 多轮记忆
        self.assertIn('[S1] 来源：', msgs[-1]['content'])
        self.assertEqual(len(self.kb.history('c1')), 4)

    # 站点同步
    def test_sync_new_same_304_changed(self):
        rep = r.sync(self.kb, self.sites, self.fetcher)
        self.assertEqual(rep[0][1], 'new')
        res = r.answer(self.kb, 'X2 Pro 实时价格', call=lambda m: None)
        self.assertIn('5999元', res['answer'])
        self.assertEqual(r.sync(self.kb, self.sites, self.fetcher)[0][1], 'not_due')
        self.assertEqual(r.sync(self.kb, self.sites, self.fetcher, force=True)[0][1], 'not_modified')
        STATE.update(price='5799', etag='"v2"')
        self.assertEqual(r.sync(self.kb, self.sites, self.fetcher, force=True)[0][1], 'changed')
        res = r.answer(self.kb, 'X2 Pro 实时价格', call=lambda m: None)
        self.assertIn('5799元', res['answer'])
        first = res['answer'].splitlines()[1]
        self.assertIn('5799元', first)                                # 网页最新价排第一
        self.assertEqual(res['cites'][0]['kind'], 'site')
        self.assertIn('以网页最新数据为准', res['answer'])            # 网页和文档都命中
        self.kb.build_index()
        texts = ' '.join(d['text'] for d in self.kb._index[0])
        self.assertNotIn('不要我', texts)
        self.assertNotIn('首页 | 产品', texts)

    def test_due_by_interval(self):
        r.sync(self.kb, self.sites, self.fetcher)
        later = dt.datetime.now() + dt.timedelta(minutes=31)
        self.assertTrue(r.due(self.kb, self.sites[0], later))
        self.assertFalse(r.due(self.kb, self.sites[0]))

    def test_robots_disallow(self):
        rep = r.sync(self.kb, [{'url': self.base + '/private/data.html'}], self.fetcher)
        self.assertEqual(rep[0][1], 'robots_disallow')
        self.assertIsNone(self.kb.doc('site:' + self.base + '/private/data.html'))

    def test_fetch_error_keeps_old_data(self):
        r.sync(self.kb, self.sites, self.fetcher)
        bad = [{'url': self.base + '/price.html'}]
        Site_get = Site.do_GET

        def fail(h):
            if h.path == '/price.html':
                h.send_response(503)
                h.end_headers()
                return
            Site_get(h)
        Site.do_GET = fail
        try:
            rep = r.sync(self.kb, bad, self.fetcher, force=True)
        finally:
            Site.do_GET = Site_get
        self.assertEqual(rep[0][1], 'http_503')
        self.assertIn('5999元', r.answer(self.kb, 'X2 Pro 实时价格', call=lambda m: None)['answer'])

    def test_only_http(self):
        p = os.path.join(self.tmp, 's.json')
        with open(p, 'w', encoding='utf-8') as f:
            json.dump([{'url': 'file:///etc/passwd'}], f)
        with self.assertRaises(ValueError):
            r.load_sites(p)

    # 网页接口
    def test_http_api(self):
        srv = ThreadingHTTPServer(('127.0.0.1', 0), r.make_handler(self.kb, 'tok', call=lambda m: None,
                                                                  sites=self.sites, fetcher=self.fetcher))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f'http://127.0.0.1:{srv.server_port}'
        try:
            def post(path, obj, headers=None):
                req = urllib.request.Request(base + path, data=json.dumps(obj).encode(),
                                             headers={'Content-Type': 'application/json', **(headers or {})})
                try:
                    with urllib.request.urlopen(req) as resp:
                        return resp.status, json.loads(resp.read())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read())
            code, j = post('/api/ask', {'conv': 'w1', 'q': '电池保修多久'})
            self.assertEqual(code, 200)
            self.assertIn('6个月', j['answer'])
            with urllib.request.urlopen(base + '/api/history?conv=w1') as resp:
                self.assertEqual(len(json.loads(resp.read())), 2)
            self.assertEqual(post('/api/ask', {'q': ''})[0], 400)
            self.assertEqual(post('/admin/sync', {}, {'X-Admin-Token': 'bad'})[0], 403)
            code, j = post('/admin/sync', {'force': True}, {'X-Admin-Token': 'tok'})
            self.assertEqual(j['report'][0][1], 'new')
            with urllib.request.urlopen(base + '/') as resp:
                self.assertIn('知识库问答', resp.read().decode())
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == '__main__':
    unittest.main()
