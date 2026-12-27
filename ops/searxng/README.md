# nami-search (SearXNG)

A self-hosted SearXNG for Nami's `web_search` tool. Nami sends only the search keywords. SearXNG sends them to public search engines (Brave, DuckDuckGo, Google and others) and to Wikipedia and Wikidata. No chat line leaves the host.

## Build

```bash
docker build -t nami-search:<tag> ops/searxng
```

## Run

1. Add the service to the stack, on the same network as `nami`. Do not publish a port.

   ```yaml
     nami-search:
       image: nami-search:<tag>
       pull_policy: never
       container_name: nami-search
       restart: unless-stopped
       mem_limit: 300m
       environment:
         SEARXNG_SECRET: "<a random value of 24 characters or more>"
   ```

2. Set `SEARXNG_SECRET` to a random value of 24 characters or more.
3. Wikipedia, Wikidata and OpenStreetMap ask for a contact address with each request. `settings.yml` gives the address of this project. To give your own, set `SEARXNG_CONTACT_URL` in the `environment` of `nami-search`.
4. Keep `mem_limit` at 300m. The service used 157 MB in a test on a 2-core host with 4 GB.
5. In the `nami` environment, set `SEARXNG_BASE_URL=http://nami-search:8080` and `TOOLS_ENABLED=true`.

## Check

From the `nami` container, request `http://nami-search:8080/search?q=test&format=json`. The response must be JSON with a `results` list.

The public engines can refuse a server for some hours, and the list is then empty. If this occurs frequently, set `SEARCH_BACKUP_ENABLED=true`: she then asks a second service, which gets her search words. Read its line in [`docs/PRIVACY.md`](../../docs/PRIVACY.md) first.
