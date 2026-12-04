#!/usr/bin/env python3
"""site-rag-kb：本地知识库问答＋固定站点定时抓取合并（只用 Python 标准库）。

- 文档入库：txt / md / html / csv / docx，切片后存本地 SQLite，检索用中文二元切词 BM25，不用向量库、不用装依赖。
- 固定站点：sites.json 列出要跟踪的公开页面，按间隔抓取；遵守 robots.txt，带 ETag / Last-Modified 条件请求，
  内容没变不重建，变了整页替换旧切片并记一条变更日志；HTML 表格按“列名：值”展开，方便问到具体数据。
- 回答：检索不到就直说没找到，不让模型编；每条依据带来源和抓取时间，网页和文档说法冲突时按时间新的为准并标出来。
- 大模型可选（任何 OpenAI 兼容接口）；没配就返回摘取式答案。
- 自带网页对话框和对话记录（SQLite），`python ragkb.py serve` 即可。
"""
import argparse
import csv
import datetime as dt
import hashlib
import html
import io
import json
import math
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import zipfile
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

__version__ = '0.1.0'
UA = 'site-rag-kb/0.1 (self-hosted crawler; respects robots.txt)'
CHUNK_CHARS = 320
CHUNK_OVERLAP = 60
MIN_SCORE = 1.0
TOP_K = 4
CJK = '一-鿿㐀-䶿'
TOKEN_RE = re.compile(f'[{CJK}]+|[a-z0-9]+(?:[.\\-][a-z0-9]+)*')

SCHEMA = '''
create table if not exists docs(
  id integer primary key, source text unique, kind text, title text,
  fetched_at text, etag text, last_modified text, hash text, active integer default 1);
create table if not exists chunks(id integer primary key, doc_id integer, ord integer, text text);
create table if not exists changes(id integer primary key, ts text, source text, what text);
create table if not exists messages(id integer primary key, conv text, ts text, role text, content text, cites text);
'''


def now_iso():
    return dt.datetime.now().replace(microsecond=0).isoformat()


# ---------------------------------------------------------------- 切词与切片

def tokens(text):
    out = []
    for t in TOKEN_RE.findall((text or '').lower()):
        if '㐀' <= t[0] <= '鿿':
            out.extend(t[i:i + 2] for i in range(len(t) - 1)) if len(t) > 1 else out.append(t)
        else:
            out.append(t)
    return out


def chunk_text(text, size=CHUNK_CHARS, overlap=CHUNK_OVERLAP):
    paras = [p.strip() for p in re.split(r'\n\s*\n|\n', text or '') if p.strip()]
    chunks, cur = [], ''
    for p in paras:
        while len(p) > size:                      # 超长段落硬切
            if cur:
                chunks.append(cur)
                cur = ''
            chunks.append(p[:size])
            p = p[size - overlap:]
        if len(cur) + len(p) + 1 > size and cur:
            chunks.append(cur)
            cur = cur[-overlap:] + '\n' + p if overlap else p
        else:
            cur = (cur + '\n' + p) if cur else p
    if cur:
        chunks.append(cur)
    return chunks


# ---------------------------------------------------------------- 文档解析

class _HTMLText:
    SKIP = {'script', 'style', 'noscript', 'nav', 'footer', 'header', 'aside', 'form', 'svg'}
    BLOCK = {'p', 'div', 'br', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'section', 'article', 'tr', 'table', 'dd', 'dt'}


def html_to_text(src):
    """去掉脚本、导航、页脚；表格每行展开成“列名：值；列名：值”。返回 (标题, 正文)。"""
    from html.parser import HTMLParser

    class P(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.out, self.skip, self.title, self.in_title = [], 0, '', False
            self.table = None   # {'head': [...], 'rows': [[...]], 'row': [...], 'cell': str or None, 'th': bool}

        def handle_starttag(self, tag, attrs):
            if tag in _HTMLText.SKIP:
                self.skip += 1
            elif tag == 'title':
                self.in_title = True
            elif tag == 'table':
                self.table = {'head': [], 'rows': [], 'row': None, 'cell': None}
            elif self.table is not None and tag == 'tr':
                self.table['row'] = []
            elif self.table is not None and tag in ('td', 'th'):
                self.table['cell'] = ''
                self.table['th'] = tag == 'th'
            elif tag in _HTMLText.BLOCK:
                self.out.append('\n')

        def handle_endtag(self, tag):
            if tag in _HTMLText.SKIP:
                self.skip = max(0, self.skip - 1)
            elif tag == 'title':
                self.in_title = False
            elif self.table is not None and tag in ('td', 'th') and self.table['cell'] is not None:
                self.table['row'].append(' '.join(self.table['cell'].split()))
                self.table['cell'] = None
            elif self.table is not None and tag == 'tr' and self.table['row'] is not None:
                row = self.table['row']
                if not self.table['head'] and self.table.get('th'):
                    self.table['head'] = row
                elif row:
                    self.table['rows'].append(row)
                self.table['row'] = None
            elif tag == 'table' and self.table is not None:
                head = self.table['head']
                for row in self.table['rows']:
                    if head and len(head) == len(row):
                        self.out.append('\n' + '；'.join(f'{h}：{v}' for h, v in zip(head, row)) + '\n')
                    else:
                        self.out.append('\n' + ' | '.join(row) + '\n')
                self.table = None
            elif tag in _HTMLText.BLOCK:
                self.out.append('\n')

        def handle_data(self, data):
            if self.in_title:
                self.title += data
            elif self.skip:
                return
            elif self.table is not None and self.table['cell'] is not None:
                self.table['cell'] += data
            elif self.table is None:
                self.out.append(data)

    p = P()
    p.feed(src)
    text = re.sub(r'[ \t\r\f\v]+', ' ', ''.join(p.out))
    text = '\n'.join(l.strip() for l in text.split('\n') if l.strip())
    return p.title.strip(), text


def docx_to_text(data):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        xml = z.read('word/document.xml').decode('utf-8')
    xml = re.sub(r'</w:p>', '\n', xml)
    xml = re.sub(r'<w:tab/>', '\t', xml)
    return html.unescape(re.sub(r'<[^>]+>', '', xml)).strip()


def csv_to_text(text):
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        return ''
    head = rows[0]
    return '\n'.join('；'.join(f'{h}：{v}' for h, v in zip(head, r) if v) for r in rows[1:] if any(r))


def file_to_text(path):
    ext = os.path.splitext(path)[1].lower()
    with open(path, 'rb') as f:
        raw = f.read()
    if ext == '.docx':
        return os.path.basename(path), docx_to_text(raw)
    text = raw.decode('utf-8-sig', errors='replace')
    if ext in ('.html', '.htm'):
        title, body = html_to_text(text)
        return title or os.path.basename(path), body
    if ext == '.csv':
        return os.path.basename(path), csv_to_text(text)
    if ext in ('.txt', '.md'):
        return os.path.basename(path), text
    raise ValueError(f'不支持的文件类型：{ext}（支持 txt/md/html/csv/docx）')


# ---------------------------------------------------------------- 知识库

class KB:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript(SCHEMA)
        self._index = None

    def close(self):
        self.db.close()

    def upsert(self, source, kind, title, text, **meta):
        """整份替换。内容哈希没变就只更新抓取时间，返回 'same' / 'new' / 'changed'。"""
        h = hashlib.sha256(text.encode('utf-8')).hexdigest()
        with self.lock:
            row = self.db.execute('select id, hash from docs where source=?', (source,)).fetchone()
            ts = meta.get('fetched_at') or now_iso()
            if row and row[1] == h:
                self.db.execute('update docs set fetched_at=?, etag=?, last_modified=?, active=1 where id=?',
                                (ts, meta.get('etag'), meta.get('last_modified'), row[0]))
                self.db.commit()
                return 'same'
            if row:
                doc_id = row[0]
                self.db.execute('delete from chunks where doc_id=?', (doc_id,))
                self.db.execute('update docs set title=?, fetched_at=?, etag=?, last_modified=?, hash=?, active=1 where id=?',
                                (title, ts, meta.get('etag'), meta.get('last_modified'), h, doc_id))
                status = 'changed'
            else:
                cur = self.db.execute('insert into docs(source, kind, title, fetched_at, etag, last_modified, hash) values (?,?,?,?,?,?,?)',
                                      (source, kind, title, ts, meta.get('etag'), meta.get('last_modified'), h))
                doc_id = cur.lastrowid
                status = 'new'
            for i, c in enumerate(chunk_text(text)):
                self.db.execute('insert into chunks(doc_id, ord, text) values (?,?,?)', (doc_id, i, c))
            self.db.execute('insert into changes(ts, source, what) values (?,?,?)', (now_iso(), source, status))
            self.db.commit()
            self._index = None
            return status

    def doc(self, source):
        r = self.db.execute('select id, source, kind, title, fetched_at, etag, last_modified, hash from docs where source=?',
                            (source,)).fetchone()
        return dict(zip(('id', 'source', 'kind', 'title', 'fetched_at', 'etag', 'last_modified', 'hash'), r)) if r else None

    def touch(self, source, ts=None):
        with self.lock:
            self.db.execute('update docs set fetched_at=? where source=?', (ts or now_iso(), source))
            self.db.commit()

    def build_index(self):
        rows = self.db.execute('select c.id, c.text, d.source, d.kind, d.title, d.fetched_at from chunks c '
                               'join docs d on d.id=c.doc_id where d.active=1').fetchall()
        docs, df = [], Counter()
        for cid, text, source, kind, title, fetched in rows:
            tf = Counter(tokens(title + '\n' + text))
            docs.append({'id': cid, 'text': text, 'source': source, 'kind': kind, 'title': title,
                         'fetched_at': fetched, 'tf': tf, 'len': sum(tf.values()) or 1})
            df.update(tf.keys())
        avg = sum(d['len'] for d in docs) / len(docs) if docs else 1
        self._index = (docs, df, avg)
        return self._index

    def search(self, query, k=TOP_K, k1=1.5, b=0.75):
        with self.lock:
            docs, df, avg = self._index or self.build_index()
        n = len(docs)
        q = set(tokens(query))
        scored = []
        for d in docs:
            s = 0.0
            for t in q:
                f = d['tf'].get(t)
                if f:
                    idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                    s += idf * f * (k1 + 1) / (f + k1 * (1 - b + b * d['len'] / avg))
            if s > 0:
                scored.append((s, d))
        scored.sort(key=lambda x: -x[0])
        return [dict(d, score=round(s, 3)) for s, d in scored[:k]]

    def stats(self):
        n_docs = self.db.execute('select kind, count(*) from docs where active=1 group by kind').fetchall()
        n_chunks = self.db.execute('select count(*) from chunks').fetchone()[0]
        return {'docs': dict(n_docs), 'chunks': n_chunks}

    # 对话记录
    def history(self, conv, limit=10):
        rows = self.db.execute('select role, content from messages where conv=? order by id desc limit ?',
                               (conv, limit)).fetchall()
        return [{'role': r, 'content': c} for r, c in reversed(rows)]

    def append(self, conv, role, content, cites=None):
        with self.lock:
            self.db.execute('insert into messages(conv, ts, role, content, cites) values (?,?,?,?,?)',
                            (conv, now_iso(), role, content, json.dumps(cites or [], ensure_ascii=False)))
            self.db.commit()


def ingest_paths(kb, paths):
    out = []
    for p in paths:
        files = [os.path.join(r, f) for r, _, fs in os.walk(p) for f in sorted(fs)] if os.path.isdir(p) else [p]
        for f in files:
            try:
                title, text = file_to_text(f)
            except ValueError as e:
                out.append((f, f'跳过：{e}'))
                continue
            out.append((f, kb.upsert('file:' + os.path.abspath(f), 'file', title, text)))
    return out


# ---------------------------------------------------------------- 固定站点抓取

class Fetcher:
    """遵守 robots.txt，条件请求，限速。fetch 返回 (状态码, 头, 文本)。"""

    def __init__(self, ua=UA, timeout=20, min_gap=2.0):
        self.ua, self.timeout, self.min_gap = ua, timeout, min_gap
        self.robots = {}
        self.last = {}

    def allowed(self, url):
        parts = urllib.parse.urlsplit(url)
        base = f'{parts.scheme}://{parts.netloc}'
        if base not in self.robots:
            rp = urllib.robotparser.RobotFileParser()
            try:
                req = urllib.request.Request(base + '/robots.txt', headers={'User-Agent': self.ua})
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    rp.parse(r.read().decode('utf-8', errors='replace').splitlines())
            except urllib.error.HTTPError as e:
                e.close()
                rp.parse([] if e.code in (404, 410) else ['User-agent: *', 'Disallow: /'])
            except Exception:
                rp.parse([])
            self.robots[base] = rp
        return self.robots[base].can_fetch(self.ua, url)

    def fetch(self, url, etag=None, last_modified=None):
        host = urllib.parse.urlsplit(url).netloc
        gap = time.time() - self.last.get(host, 0)
        if gap < self.min_gap:
            time.sleep(self.min_gap - gap)
        self.last[host] = time.time()
        headers = {'User-Agent': self.ua}
        if etag:
            headers['If-None-Match'] = etag
        if last_modified:
            headers['If-Modified-Since'] = last_modified
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw = r.read(5 * 1024 * 1024)
                charset = r.headers.get_content_charset() or 'utf-8'
                return r.status, dict(r.headers), raw.decode(charset, errors='replace')
        except urllib.error.HTTPError as e:
            hdrs = dict(e.headers or {})
            e.close()
            return e.code, hdrs, ''


def load_sites(path):
    with open(path, encoding='utf-8') as f:
        sites = json.load(f)
    for s in sites:
        if urllib.parse.urlsplit(s['url']).scheme not in ('http', 'https'):
            raise ValueError(f'只抓 http/https 公开页面：{s["url"]}')
    return sites


def due(kb, site, now=None):
    d = kb.doc('site:' + site['url'])
    if not d or not d['fetched_at']:
        return True
    now = now or dt.datetime.now()
    return now - dt.datetime.fromisoformat(d['fetched_at']) >= dt.timedelta(minutes=int(site.get('every_min', 60)))


def sync(kb, sites, fetcher=None, force=False, now=None):
    fetcher = fetcher or Fetcher()
    report = []
    for s in sites:
        src = 'site:' + s['url']
        if not force and not due(kb, s, now):
            report.append((s['url'], 'not_due'))
            continue
        if not fetcher.allowed(s['url']):
            report.append((s['url'], 'robots_disallow'))
            continue
        old = kb.doc(src) or {}
        code, headers, body = fetcher.fetch(s['url'], old.get('etag'), old.get('last_modified'))
        if code == 304:
            kb.touch(src)
            report.append((s['url'], 'not_modified'))
            continue
        if code != 200 or not body:
            report.append((s['url'], f'http_{code}'))       # 抓失败保留旧数据，不清空
            continue
        title, text = html_to_text(body)
        st = kb.upsert(src, 'site', s.get('name') or title or s['url'], text,
                       etag=headers.get('ETag') or headers.get('Etag'),
                       last_modified=headers.get('Last-Modified'))
        report.append((s['url'], st))
    return report


# ---------------------------------------------------------------- 回答

def llm_call(messages, timeout=60):
    base, key, model = (os.environ.get(k) for k in ('RAG_LLM_BASE', 'RAG_LLM_KEY', 'RAG_LLM_MODEL'))
    if not (base and key and model):
        return None
    req = urllib.request.Request(
        base.rstrip('/') + '/chat/completions',
        data=json.dumps({'model': model, 'messages': messages, 'temperature': 0.2}).encode(),
        headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())['choices'][0]['message']['content']


def source_label(h):
    where = h['source'].split(':', 1)[1]
    if h['kind'] == 'file':
        where = os.path.basename(where)
    kind = '网页' if h['kind'] == 'site' else '文档'
    return f'{kind}《{h["title"]}》（{where}，{"抓取" if h["kind"] == "site" else "入库"}于 {h["fetched_at"]}）'


def build_messages(question, hits, past=(), system_extra=''):
    ctx = '\n\n'.join(f'[S{i + 1}] 来源：{source_label(h)}\n{h["text"]}' for i, h in enumerate(hits))
    system = ('你是知识库问答助手。只能依据给出的资料回答，资料里没有的就说“知识库里没有找到”，不要编。'
              '每个结论后用 [S编号] 标出依据。网页资料和文档说法不一致时，以时间更新的为准，并说明是哪天的数据。'
              + system_extra)
    msgs = [{'role': 'system', 'content': system}]
    msgs += list(past)
    msgs.append({'role': 'user', 'content': f'资料：\n{ctx}\n\n问题：{question}'})
    return msgs


def extractive_answer(question, hits):
    q = set(tokens(question))
    best = []
    for i, h in enumerate(hits[:2]):
        sents = [s for s in re.split(r'(?<=[。！？!?\n])', h['text']) if s.strip()]
        sents.sort(key=lambda s: -len(q & set(tokens(s))))
        best.append(sents[0].strip() + f' [S{i + 1}]')
    return '根据知识库：\n' + '\n'.join(best)


def answer(kb, question, conv=None, call=llm_call, min_score=MIN_SCORE):
    hits = [h for h in kb.search(question) if h['score'] >= min_score]
    if not hits and conv:
        # 追问（“整机呢”“那 X1 呢”）本身检索不到时，带上上一个问题再检索一次
        prev = [m['content'] for m in kb.history(conv, 6) if m['role'] == 'user']
        if prev:
            hits = [h for h in kb.search(prev[-1] + ' ' + question) if h['score'] >= min_score]
    cites = [{'n': i + 1, 'source': source_label(h), 'score': h['score'], 'kind': h['kind']} for i, h in enumerate(hits)]
    if not hits:
        text = '知识库里没有找到相关内容，换个说法试试，或者请管理员补充资料。'
        mode = 'no_hit'
    else:
        past = kb.history(conv, 6) if conv else []
        out = None
        try:
            out = call(build_messages(question, hits, past))
        except Exception as e:  # 模型挂了退回摘取式，不让用户空等
            out = None
            sys.stderr.write(f'模型调用失败：{e}\n')
        if out:
            used = {int(n) for n in re.findall(r'\[S(\d+)\]', out)}
            if used and not used <= set(range(1, len(hits) + 1)):
                out = None          # 引用了不存在的资料编号，弃用
        text, mode = (out, 'llm') if out else (extractive_answer(question, hits), 'extractive')
        sites = [h for h in hits if h['kind'] == 'site']
        files = [h for h in hits if h['kind'] == 'file']
        if sites and files:
            newest = max(sites, key=lambda h: h['fetched_at'])
            text += f'\n（同时用到了网页和文档资料；网页数据抓取于 {newest["fetched_at"]}，两者不一致时以网页最新数据为准。）'
    if conv:
        kb.append(conv, 'user', question)
        kb.append(conv, 'assistant', text, cites)
    return {'answer': text, 'cites': cites, 'mode': mode}


# ---------------------------------------------------------------- 网页

PAGE = '''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>知识库问答</title>
<style>body{font-family:system-ui,sans-serif;max-width:760px;margin:0 auto;padding:12px}
#log div{margin:10px 0;white-space:pre-wrap}.u{text-align:right;color:#0a58ca}.c{font-size:12px;color:#666}
form{display:flex;gap:8px}input{flex:1;padding:10px}button{padding:10px 16px}</style></head><body>
<h3>知识库问答</h3><div id="log"></div>
<form id="f"><input id="q" placeholder="问点什么…" autocomplete="off"><button>发送</button></form>
<script>
const conv=localStorage.conv||(localStorage.conv=Math.random().toString(36).slice(2));
const log=document.getElementById('log');
function add(cls,t){const d=document.createElement('div');d.className=cls;d.textContent=t;log.appendChild(d);scrollTo(0,1e9)}
fetch('/api/history?conv='+conv).then(r=>r.json()).then(h=>h.forEach(m=>add(m.role=='user'?'u':'a',m.content)));
document.getElementById('f').onsubmit=async e=>{e.preventDefault();const q=document.getElementById('q');const t=q.value.trim();if(!t)return;
q.value='';add('u',t);const r=await fetch('/api/ask',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({conv,q:t})});
const j=await r.json();add('a',j.answer||j.error);(j.cites||[]).forEach(c=>add('c','[S'+c.n+'] '+c.source))};
</script></body></html>'''


def make_handler(kb, admin_token=None, call=llm_call, sites=None, fetcher=None):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, obj, ctype='application/json; charset=utf-8'):
            body = obj.encode() if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            if u.path == '/':
                return self.send(200, PAGE, 'text/html; charset=utf-8')
            if u.path == '/api/history':
                conv = urllib.parse.parse_qs(u.query).get('conv', [''])[0][:64]
                return self.send(200, kb.history(conv, 50) if conv else [])
            if u.path == '/api/stats':
                return self.send(200, kb.stats())
            self.send(404, {'error': 'not found'})

        def do_POST(self):
            n = int(self.headers.get('Content-Length') or 0)
            if n > 64 * 1024:
                return self.send(413, {'error': '请求太大'})
            try:
                body = json.loads(self.rfile.read(n) or b'{}')
            except ValueError:
                return self.send(400, {'error': '不是 JSON'})
            if self.path == '/api/ask':
                q = str(body.get('q', '')).strip()[:500]
                if not q:
                    return self.send(400, {'error': '问题不能为空'})
                return self.send(200, answer(kb, q, str(body.get('conv', ''))[:64] or None, call=call))
            if self.path == '/admin/sync':
                if not admin_token or self.headers.get('X-Admin-Token') != admin_token:
                    return self.send(403, {'error': '口令不对'})
                rep = sync(kb, sites or [], fetcher, force=bool(body.get('force')))
                return self.send(200, {'report': rep})
            self.send(404, {'error': 'not found'})
    return H


def sync_loop(kb, sites, stop, fetcher=None, tick=60):
    while not stop.is_set():
        try:
            for url, st in sync(kb, sites, fetcher):
                if st not in ('not_due', 'same', 'not_modified'):
                    sys.stderr.write(f'{now_iso()} {st} {url}\n')
        except Exception as e:
            sys.stderr.write(f'同步出错：{e}\n')
        stop.wait(tick)


# ---------------------------------------------------------------- 命令行

def main(argv=None):
    ap = argparse.ArgumentParser(description='本地知识库问答＋固定站点定时抓取合并')
    ap.add_argument('--db', default=os.environ.get('RAG_DB', 'kb.sqlite3'))
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('ingest', help='文档入库（文件或目录）')
    p.add_argument('paths', nargs='+')
    p = sub.add_parser('sync', help='按 sites.json 抓取固定站点')
    p.add_argument('--sites', default='sites.json')
    p.add_argument('--force', action='store_true')
    p = sub.add_parser('ask', help='命令行提问')
    p.add_argument('question')
    p = sub.add_parser('serve', help='网页对话框＋后台定时同步')
    p.add_argument('--port', type=int, default=8790)
    p.add_argument('--host', default='127.0.0.1')
    p.add_argument('--sites', default='sites.json')
    sub.add_parser('stats', help='库里有多少文档和切片')
    a = ap.parse_args(argv)
    kb = KB(a.db)
    if a.cmd == 'ingest':
        for f, st in ingest_paths(kb, a.paths):
            print(f'{st}\t{f}')
    elif a.cmd == 'sync':
        for url, st in sync(kb, load_sites(a.sites), force=a.force):
            print(f'{st}\t{url}')
    elif a.cmd == 'ask':
        r = answer(kb, a.question)
        print(r['answer'])
        for c in r['cites']:
            print(f'  [S{c["n"]}] {c["source"]}  score={c["score"]}')
    elif a.cmd == 'stats':
        print(json.dumps(kb.stats(), ensure_ascii=False))
    elif a.cmd == 'serve':
        sites = load_sites(a.sites) if os.path.exists(a.sites) else []
        stop = threading.Event()
        if sites:
            threading.Thread(target=sync_loop, args=(kb, sites, stop), daemon=True).start()
        token = os.environ.get('RAG_ADMIN_TOKEN')
        srv = ThreadingHTTPServer((a.host, a.port), make_handler(kb, token, sites=sites))
        print(f'http://{a.host}:{a.port}/  （跟踪 {len(sites)} 个站点）')
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            stop.set()
    return 0


if __name__ == '__main__':
    sys.exit(main())
