# Checks that need the live site

The unit tests never touch the network, so a few behaviours are only covered by
running something against Lanzou by hand. These are the procedures used to
establish them, kept here so they can be repeated rather than re-derived.

Every command below needs a share link. Use one you own, pass the password with
`-p`, and check the site's terms before pointing anything at a share you do not
control.

## 1. The `acw_sc__v2` constants

The challenge is answered with a fixed permutation table and a fixed key in
`src/lanzou_dl/acw.py`. If Aliyun rotates either, every request starts coming
back as the challenge script and `ChallengeFailed` is raised. To re-derive them,
run the site's own script and compare:

1. Fetch any share page with a client that does not answer the challenge, and
   save the body. It is a single `<script>` with `var arg1='<40 hex>'`.
2. Run that script in Node with a stub `document` whose `cookie` setter prints
   what the script assigns:

   ```js
   const fs = require("fs");
   const vm = require("vm");
   const html = fs.readFileSync(process.argv[2], "utf8");
   const code = html.match(/<script[^>]*>([\s\S]*?)<\/script>/)[1];
   let cookie = "";
   const document = { location: { reload() {} }, getElementById: () => ({ style: {} }) };
   Object.defineProperty(document, "cookie", {
     get: () => cookie,
     set: (v) => { cookie = v; },
   });
   const sandbox = { document, window: {}, navigator: {}, console, Date, Math, RegExp,
                     String, parseInt, decodeURIComponent, Boolean };
   vm.createContext(sandbox);
   vm.runInContext(code, sandbox, { timeout: 5000 });
   console.log(cookie);
   ```

3. Feed the same `arg1` to `python -c "from lanzou_dl import acw; print(acw.solve('...'))"`
   and compare. They must match exactly; a near miss means a wrong constant.

The script reloads the page after setting the cookie, which is why it must run
in a sandbox rather than being pasted into a browser console.

## 2. Which `/fn` page variant came back

Lanzou serves more than one variant of the `/fn` page and `src/lanzou_dl/share.py`
reads the request out of the page's own `$.ajax` call to survive all of them. The
variants seen so far:

| marker | endpoint | notes |
| --- | --- | --- |
| `var domain1` | absolute `apifile.woozooo.com/ajaxfile.php` | the common one |
| `var kweb` | absolute, same host | narrower `data` object |
| neither | relative `/ajaxfiles.php` | script name is plural |

To see which one a request returned, resolve a file and print the body:

```python
import asyncio
from lanzou_dl.client import Client
from lanzou_dl.share import parse_share_url, list_files, resolve_download_url


async def main(share, password):
    ref = parse_share_url(share)
    async with Client() as client:
        remote = (await list_files(client, ref, password))[0]
        print(await resolve_download_url(client, ref, remote, password))


asyncio.run(main("<share>", "<password>"))
```

The captured variants are in `tests/fixtures/`. Add a fixture when a new one
appears, and a test alongside it.

A relative endpoint has to be resolved against the page that published it, the
way a browser does. Handing the bare path to httpx raises
`ValueError: unknown url type` out of urllib, which surfaces as a traceback
rather than a message, so `share.py` joins it with the page URL and `client.py`
refuses anything still relative.

## 3. Resume

`_fetch` sends `Range` when a `.part` file is already there. Confirming that the
CDN honours it takes a deliberate probe, because a server that ignores `Range`
still produces a correct file by restarting, so the final hash alone proves
nothing.

1. Download a file once and record its SHA-256.
2. Follow the redirect chain to the real host and ask for a small range. A
   `206` with a `Content-Range` header means resume is real; `200` means the
   download would silently restart from zero.
3. Seed a `.part` file with the first N bytes of the known-good copy, run the
   download into that directory, and check the result is byte-identical and no
   `.part` survives.

Step 2 has to follow redirects. The first response is a `302` to a per-file CDN
host such as `pdf2.webgetstore.com`, and probing only that first hop reports
`302` and 0 bytes, which says nothing.

## 4. Rate limiting and transient failures

A burst of link-signing requests makes `apifile.woozooo.com` answer `HTTP 409`
with a body of `<body> 403 </body>`. This shows up as the last file or two of a
large share failing when `-j` is raised. `Client.resolve_gate` spaces those
requests out; if this returns, look at `DEFAULT_RESOLVE_INTERVAL` and at the
error text, which reports the status and the body rather than just "not JSON".

Failures also happen on their own: a download that takes about 75 seconds and
then fails, where the same file succeeds in two seconds on the next run, is a
transient network fault rather than a rejected request. Two things make that
diagnosable instead of frustrating:

- every failed entry records the exception type, because `TimeoutError` and a
  bare `OSError` stringify to nothing and an empty `error` field explains
  neither the failure nor the retry that followed;
- `attempts` is recorded per file and shown as `(after N attempts)`, so a run
  that silently retried twice does not look like a mystery.

Rerunning several times and watching whether `attempts` climbs is the cheap way
to tell a site-side throttle from a flaky link.

## Known gap

Subfolders inside a share are a paid Lanzou feature. No account available here
had it, so it was never observed whether the listing reports them at all: every
listing read returned plain files (`t = 0`) and, on the site's own page, a
promoted row (`t = 1`) that points off-site. A share that contains a subfolder
may therefore come through incomplete, and this is the one path in the tool with
no live evidence behind it.
