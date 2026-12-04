# site-rag-kb

**本地知识库问答＋固定站点定时抓取合并**，一个 Python 文件，只用标准库。

把公司的文档（txt / md / html / csv / docx）放进本地知识库，再列几个要跟踪的公开网页（价格页、公告页、库存页），程序按间隔自动抓取、内容变了就替换旧数据。用户在网页对话框里提问，回答**只依据库里的资料**，每条依据标出来源和抓取时间；检索不到就直说没找到。

- **不用装依赖、不用向量库**：检索用中文二元切词 BM25，数据存本地 SQLite，几千份文档内够用；整套可以离线部署（“本地私有化”）。
- **大模型可选**：配任何 OpenAI 兼容接口（DeepSeek、通义千问兼容模式、本地 Ollama 等）就用模型组织答案；没配就返回摘取式答案。模型引用了不存在的资料编号、或者调用失败，自动退回摘取式。
- 16 项自动测试，站点抓取用本地模拟服务器测（robots、ETag、内容变化、抓取失败）。`sample/` 是虚构示例。

## 和“直接把文档塞给大模型”的区别

| 问题 | 这里的做法 |
|---|---|
| 网页数据变了，知识库还是旧的 | `sites.json` 每个页面单独设间隔；带 ETag / Last-Modified 条件请求，没变只更新抓取时间，变了整页替换旧切片并记变更日志 |
| 网页价格和文档里的价格对不上 | 回答里同时列出两处来源和时间，提示“以网页最新数据为准” |
| 网站抓崩了，知识库被清空 | 抓取失败（非 200）保留上一次的数据，不删 |
| 抓了不该抓的 | 只抓 http/https；先读 robots.txt，禁止的路径不抓；同一站点两次请求至少隔 2 秒 |
| 网页里一堆导航、脚本、页脚 | 去掉 script/style/nav/header/footer/aside/form；表格按“列名：值”展开，问具体型号的价格能命中 |
| 模型编答案 | 检索分数不够就不调模型，直接回“没找到”；提示词要求每个结论标 [S编号] |
| 追问“那整机呢”检索不到 | 追问本身检索不到时，带上同一对话里的上一个问题再检索一次；对话记录存 SQLite，刷新不丢 |

## 快速开始

```bash
python ragkb.py ingest sample/docs                     # 文档入库（可以反复跑，内容没变不重建）
python ragkb.py ask "电池保修多久"
cp sample/sites.example.json sites.json                 # 改成你要跟踪的公开页面
python ragkb.py sync                                    # 抓一次（只抓到期的；--force 全部抓）
RAG_ADMIN_TOKEN=换成口令 python ragkb.py serve --port 8790   # 网页对话框 + 后台按间隔自动同步
```

接大模型：

```bash
export RAG_LLM_BASE=https://api.deepseek.com/v1  RAG_LLM_KEY=...  RAG_LLM_MODEL=deepseek-chat
```

## 接口

| 路径 | 说明 |
|---|---|
| `GET /` | 对话页（手机电脑都能用） |
| `POST /api/ask` | `{"conv": "会话ID", "q": "问题"}` → `{"answer", "cites": [{n, source, score, kind}], "mode"}` |
| `GET /api/history?conv=` | 会话记录 |
| `GET /api/stats` | 文档数、切片数 |
| `POST /admin/sync` | 头部 `X-Admin-Token`，`{"force": true}` 立即同步 |

小程序前端直接调 `/api/ask` 即可；公网部署请放在 HTTPS 反向代理后面并加访问控制。

## sites.json

```json
[{"name": "官网价格页", "url": "https://example.com/price.html", "every_min": 30}]
```

只放**公开、允许抓取**的页面。要登录、有验证码、条款禁止抓取的网站不要放进来。

## 没做的（按项目需要补）

- PDF：标准库读不了，可以先转成 txt，或者装 `pypdf` 后在 `file_to_text` 里加一个分支。
- 向量检索：文档上万份或者需要同义改写时，可以换成 Chroma / pgvector，`KB.search` 接口不变。
- 用户登录和权限、按部门隔离知识库。

## 许可证

MIT

## 作者

格里灰丝 · [myagilab.com](https://myagilab.com)：做 AI 落地和业务自动化。有问题欢迎提 Issue。
