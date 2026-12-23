#!/usr/bin/env python3
"""Pre-generate Slink's image cache by requesting every collection image once.

Slink creates cached variants only when an image is first requested, so the
first visit to a large collection is slow. This requests the same URLs the
collection page loads, a few at a time, and backs off when Slink returns errors.

Standard library only. Credentials come from SLINK_USER/SLINK_PASSWORD or a
"username:password" file (--login-file).

  python3 warm-cache.py --base https://i.love404.io --login-file slink-login
  python3 warm-cache.py --base http://127.0.0.1:5949 --origin https://i.love404.io \\
      --login-file slink-login --cache-dir ~/image-share-stack/slink-burner/cache
"""

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor


class Slink:
    def __init__(self, base: str, origin: str, username: str, password: str):
        self.base = base.rstrip("/")
        self.origin = origin.rstrip("/")
        self.username, self.password = username, password
        self.token = ""
        self.lock = threading.Lock()
        self.login()

    def _open(self, method: str, path: str, body: dict | None = None, auth: bool = True):
        headers = {"Origin": self.origin, "User-Agent": "slink-warm-cache/1", "Accept": "*/*"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        return urllib.request.urlopen(req, timeout=300)

    def login(self) -> None:
        with self._open("POST", "/api/auth/login", {"username": self.username, "password": self.password}, auth=False) as r:
            self.token = json.load(r)["access_token"]

    def request(self, path: str, read_json: bool = True):
        token = self.token
        try:
            with self._open("GET", path) as r:
                return json.load(r) if read_json else len(r.read())
        except urllib.error.HTTPError as e:
            if e.code != 401:
                raise
        with self.lock:  # token expired: log in once, then retry
            if self.token == token:
                self.login()
        with self._open("GET", path) as r:
            return json.load(r) if read_json else len(r.read())

    def paged(self, path: str):
        cursor = page = None
        while True:
            params = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            if page:
                params["page"] = page
            d = self.request(f"{path}?{urllib.parse.urlencode(params)}")
            yield from d["data"]
            meta = d.get("meta", {})
            cursor = meta.get("nextCursor")
            if cursor:
                continue
            if "page" in meta and meta.get("total", 0) > meta["page"] * meta.get("size", 100):
                page = meta["page"] + 1
                continue
            return


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--base", required=True, help="Slink address to send requests to")
    p.add_argument("--origin", help="Public Slink address, sent as Origin (default: --base)")
    p.add_argument("--login-file", help='File with "username:password"')
    p.add_argument("--collection", action="append", default=[], help="Collection ID or name (repeatable; default: all)")
    p.add_argument("--concurrency", type=int, default=4, help="Parallel requests (default 4)")
    p.add_argument("--cache-dir", help="Slink cache directory on this host; already cached images are skipped")
    args = p.parse_args()

    if args.login_file:
        username, password = open(os.path.expanduser(args.login_file)).read().strip().split(":", 1)
    else:
        username, password = os.environ.get("SLINK_USER", ""), os.environ.get("SLINK_PASSWORD", "")
    if not username or not password:
        sys.exit("set SLINK_USER/SLINK_PASSWORD or pass --login-file")

    slink = Slink(args.base, args.origin or args.base, username, password)
    collections = list(slink.paged("/api/collections"))
    if args.collection:
        wanted = set(args.collection)
        collections = [c for c in collections if c["id"] in wanted or c["name"] in wanted]

    cached = set()
    if args.cache_dir:
        cached = {name.split("-w", 1)[0] for name in os.listdir(os.path.expanduser(args.cache_dir))}

    urls, seen = [], set()
    for c in collections:
        n = 0
        for item in slink.paged(f"/api/collection/{c['id']}/items"):
            if item.get("itemType") != "image" or item["itemId"] in seen or item["itemId"] in cached:
                continue
            seen.add(item["itemId"])
            urls.append(item["url"])
            n += 1
        print(f"{c['name']}: {n} to warm", flush=True)
    print(f"{len(urls)} images to warm ({len(cached)} already cached)", flush=True)

    done = failed = 0
    count_lock = threading.Lock()
    start = time.monotonic()

    def warm(url: str) -> None:
        nonlocal done, failed
        delay = 5
        for attempt in range(6):
            try:
                slink.request(url, read_json=False)
                ok = True
                break
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                ok = False
                code = getattr(e, "code", None)
                if code is not None and code < 500 and code != 429:
                    break
                time.sleep(delay)  # Slink is overloaded: give it time to recover
                delay = min(delay * 2, 120)
        with count_lock:
            done += 1
            failed += not ok
            if not ok:
                print(f"FAIL {url}", flush=True)
            if done % 50 == 0 or done == len(urls):
                rate = done / (time.monotonic() - start)
                print(f"{done}/{len(urls)}  {rate:.1f}/s  failed {failed}", flush=True)

    with ThreadPoolExecutor(args.concurrency) as pool:
        list(pool.map(warm, urls))
    print(f"done: {done - failed} warmed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
