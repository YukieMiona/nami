# nami-search（SearXNG）

这是给 Nami 的 `web_search` 工具用的自建 SearXNG。Nami 只发送搜索关键词。SearXNG 把关键词发给公共搜索引擎（Brave、DuckDuckGo、Google 等），以及维基百科和 Wikidata。群聊的原话不离开本机。

## 构建

```bash
docker build -t nami-search:<tag> ops/searxng
```

## 运行

1. 把服务加到 stack 里，和 `nami` 在同一个网络。不要发布端口。

   ```yaml
     nami-search:
       image: nami-search:<tag>
       pull_policy: never
       container_name: nami-search
       restart: unless-stopped
       mem_limit: 300m
       environment:
         SEARXNG_SECRET: "<不少于 24 个字符的随机值>"
   ```

2. 把 `SEARXNG_SECRET` 设为一个不少于 24 个字符的随机值。
3. 维基百科、Wikidata 和 OpenStreetMap 要求每个请求带上联系地址。`settings.yml` 里填的是本项目的网址。如果要用你自己的地址，在 `nami-search` 的 `environment` 里设置 `SEARXNG_CONTACT_URL`。
4. `mem_limit` 保持 300m。在 2 核、4 GB 的主机上测试时，服务用了 157 MB。
5. 在 `nami` 的环境里设置 `SEARXNG_BASE_URL=http://nami-search:8080` 和 `TOOLS_ENABLED=true`。

## 检查

在 `nami` 容器里请求 `http://nami-search:8080/search?q=test&format=json`。返回结果必须是 JSON，并且有 `results` 列表。

公共搜索引擎可能会在几小时内拒绝一台服务器，这时列表是空的。如果经常出现这种情况，设置 `SEARCH_BACKUP_ENABLED=true`。之后她会再问另一个服务，那个服务会收到她的搜索词。设置之前，先读 [`docs/PRIVACY_CN.md`](../../docs/PRIVACY_CN.md) 里的说明。
