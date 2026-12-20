"""Generate a content-addressed LenBot panel and check only local public frontend assets."""
import hashlib
import json
from pathlib import Path
import re

# BEGIN panel revision code
_PANEL_SLOT = '<script id="panel-revisions" type="application/json">'
_PANEL_DATA = re.compile(re.escape(_PANEL_SLOT) + r'([^<]*)</script>')


def panel_render(dist, html):
    """No state from users or plugins. Serve the same version for the same bytes."""
    if _PANEL_SLOT not in html:
        return html
    template, count = _PANEL_DATA.subn(_PANEL_SLOT + '</script>', html)
    if count != 1:
        raise ValueError("unexpected panel revision slots")
    files = {}
    for asset in sorted((dist / 'assets').iterdir()):
        if not re.fullmatch(r'[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*\.(?:js|css|svg)', asset.name):
            continue
        if '.bak.' in asset.name or asset.is_symlink() or not asset.is_file():
            continue
        files['/assets/' + asset.name] = hashlib.sha256(asset.read_bytes()).hexdigest()[:12]
    if not files:
        raise ValueError("panel assets missing")
    fingerprint = template.replace('\r\n', '\n') + json.dumps(files, sort_keys=True)
    version = hashlib.sha256(fingerprint.encode()).hexdigest()[:10]
    data = json.dumps(dict(version=version, files=files), separators=(',', ':'))
    return template.replace(_PANEL_SLOT, _PANEL_SLOT + data, 1)
# END panel revision code


def update(dist, mode):
    index = dist / 'index.html'
    html = index.read_bytes().decode()
    if html.count(_PANEL_SLOT) != 1:
        raise ValueError("missing or duplicate panel revision slot")
    out = panel_render(dist, html)
    if out != html:
        if mode == 'check':
            raise ValueError('面板版本清单与磁盘不符，请运行 panel_assets.py --publish')
        import tempfile
        with tempfile.NamedTemporaryFile(dir=dist, suffix='.tmp', delete=False) as tmp:
            temp = Path(tmp.name)
            tmp.write(out.encode())
        try:
            temp.replace(index)
        finally:
            temp.unlink(missing_ok=True)
    meta = json.loads(_PANEL_DATA.search(out)[1])
    print('Panel ' + meta['version'] + ' | ' + str(len(meta['files'])) + ' assets')
    return out, meta


def verify(dist, expected, meta, *, optional=False):
    from http.client import HTTPConnection
    client = HTTPConnection('127.0.0.1', 8088, timeout=5)
    def read(url):
        client.request('GET', url, headers={'Cache-Control':'no-cache'})
        res = client.getresponse()
        if res.status != 200:
            raise ValueError('HTTP %d: %s' % (res.status, url))
        return res.read(4 * 1024 * 1024)
    try:
        try:
            client.connect()
        except ConnectionRefusedError:
            if not optional:
                raise
            print('8088 未运行，已校验磁盘，尚未完成在线校验。')
            return
        if read('/') != expected.encode():
            raise ValueError('8088 面板入口与当前部署不一致')
        for url, revision in meta['files'].items():
            raw = read(url + '?rev=' + revision)
            if raw != (dist / url[1:]).read_bytes() or hashlib.sha256(raw).hexdigest()[:12] != revision:
                raise ValueError('8088 返回内容与部署不一致: ' + url)
        print('PASS 8088: index and all versioned assets match')
    finally:
        client.close()


def run(dist, mode, live=False, optional=False):
    import http.client
    try:
        result = update(dist, mode)
        if live and result:
            verify(dist, *result, optional=optional)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        print('Panel check failed:', exc)
        return 2
    return 0


if __name__ == '__main__':
    import argparse
    import sys
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser()
    parser.add_argument('--publish', action='store_true', help='更新版本并校验本机面板；默认只读验证')
    args = parser.parse_args()
    root = Path(__file__).resolve().parent.parent
    release = json.loads((root / 'current.json').read_bytes())['version']
    dist = root/'releases'/release/'python/Lib/site-packages/len_bot/web/static/dist'
    raise SystemExit(run(dist, 'apply' if args.publish else 'check', live=True))
