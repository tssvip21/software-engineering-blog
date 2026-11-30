#!/usr/bin/env python3
"""Export the actual six Django overview designs as one offline review file.

This is an export, not a screenshot test or an alternative statistics engine.
The original SQLite snapshot is opened read-only and backed up into an isolated
temporary database. All values and markup come from the ordinary overview view.
Assets, including local fonts, are stored once and reused by every srcdoc frame.
"""
from __future__ import annotations

import argparse
import base64
from datetime import date
import hashlib
from html import escape
from html.parser import HTMLParser
import json
import mimetypes
import os
from pathlib import Path
import posixpath
import re
import secrets
import sqlite3
import sys
import tempfile
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[2]
NAMES = ('한눈에', '다섯 줄', '집중', '비교', '시간', '기록판')
DESCRIPTIONS = ('큰 흐름과 다섯 가지 변화', '같은 폭으로 차분하게 비교',
                '체중과 생활에 시선을 모으기', '이전과 최근을 나란히',
                '같은 날짜 위에 기록 연결', '숫자와 실제 측정점을 분리')
URL_RE = re.compile(r'url\(\s*([\'\"]?)(.*?)\1\s*\)', re.I)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class AssetLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths = set()

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        attribute = 'href' if tag == 'link' else 'src' if tag in ('script', 'img', 'source') else None
        if attribute and data.get(attribute, '').startswith('/static/'):
            self.paths.add(urlsplit(data[attribute]).path)


def local_asset(path: str) -> Path:
    if not path.startswith('/static/'):
        raise ValueError(f'Not an application asset: {path}')
    relative = unquote(path.removeprefix('/static/'))
    resolved = (ROOT / 'static' / relative).resolve()
    resolved.relative_to((ROOT / 'static').resolve())
    return resolved


def collect_assets(pages: dict) -> dict:
    queue = set()
    for room in pages.values():
        for layouts in room.values():
            for markup in layouts.values():
                parser = AssetLinks()
                parser.feed(markup)
                queue.update(parser.paths)
    assets = {}
    while queue:
        path = queue.pop()
        if path in assets:
            continue
        source = local_asset(path)
        if not source.is_file():
            raise FileNotFoundError(f'An exact export requires the original asset: {source}')
        raw = source.read_bytes()
        mime = mimetypes.guess_type(source.name)[0] or 'application/octet-stream'
        if source.suffix == '.js':
            mime = 'application/javascript'
        if source.suffix == '.css':
            content = raw.decode('utf-8-sig')
            def replace_url(match):
                target = match.group(2)
                if target.startswith(('data:', '#', 'blob:')) or not target:
                    return match.group(0)
                if urlsplit(target).scheme or target.startswith('//'):
                    raise ValueError(f'External stylesheet resource cannot be silently omitted: {target}')
                dependency = urlsplit(target).path
                if not dependency.startswith('/'):
                    dependency = posixpath.normpath(posixpath.join(posixpath.dirname(path), dependency))
                if not dependency.startswith('/static/'):
                    raise ValueError(f'Unexpected stylesheet dependency: {dependency}')
                queue.add(dependency)
                return f'url("{dependency}")'
            content = URL_RE.sub(replace_url, content)
            raw = content.encode('utf-8')
        assets[path] = {'mime': mime, 'base64': base64.b64encode(raw).decode('ascii'),
                        'sha256': digest(source.read_bytes()), 'size': source.stat().st_size}
    return assets


def safe_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).replace('<', '\\u003c').replace('\u2028', '\\u2028').replace('\u2029', '\\u2029')


def export(args):
    original = Path(args.database).resolve()
    output = Path(args.output).resolve()
    if not original.is_file():
        raise FileNotFoundError(original)
    before_hash = digest(original.read_bytes())
    with tempfile.TemporaryDirectory(prefix='petnote-design-export-') as temporary:
        copied = Path(temporary) / 'demo.sqlite3'
        with sqlite3.connect(f'file:{original}?mode=ro', uri=True) as source:
            with sqlite3.connect(copied) as destination:
                source.backup(destination)
        os.environ.update(DJANGO_SETTINGS_MODULE='config.settings', CARE_DATA_DIR=temporary,
                          CARE_DEMO_MODE='1', CARE_PUBLIC_DEMO='0', CARE_PUBLIC_DEMO_ENTRY='0',
                          DJANGO_DEBUG='1', DJANGO_ALLOWED_HOSTS='testserver,127.0.0.1,localhost',
                          DJANGO_SECRET_KEY=secrets.token_urlsafe(64))
        os.environ.pop('POSTGRES_HOST', None)
        os.environ.pop('VERCEL', None)
        sys.path.insert(0, str(ROOT))
        import django
        django.setup()
        from django.db import connection
        from django.test import Client
        from django.test.utils import setup_test_environment, teardown_test_environment
        from django.urls import reverse
        from care.models import Activity, Membership, Room
        from care import services
        setup_test_environment()
        start_count = Activity.objects.count()
        rooms = Room.objects.filter(archived_at__isnull=True).order_by('name')
        if args.room:
            rooms = rooms.filter(pk=args.room)
        pages, metadata, fingerprints = {}, [], {}
        for room in rooms:
            member = Membership.objects.filter(room=room, active=True, role='owner', user__isnull=False).select_related('user').first()
            if member is None:
                raise RuntimeError(f'No existing signed-in owner for the requested snapshot: {room.name}')
            client = Client()
            client.force_login(member.user)
            key = str(room.pk)
            pages[key] = {}
            endpoint = reverse('overview', args=[room.pk])
            expected = None
            for design in range(1, 7):
                pages[key][str(design)] = {}
                for layout in ('desktop', 'mobile'):
                    query = {'days': args.days, 'design': str(design), 'layout': layout}
                    if args.end:
                        query['end'] = args.end
                    response = client.get(endpoint, query,
                                          HTTP_USER_AGENT='Mozilla/5.0 Mobile' if layout == 'mobile' else 'Mozilla/5.0 Desktop')
                    if response.status_code != 200:
                        raise RuntimeError(f'Overview did not render: {room.name} design {design} {layout}: {response.status_code}')
                    report = response.context['report']
                    integrated = report['integrated']
                    signature = json.dumps(integrated, ensure_ascii=False, sort_keys=True, default=str)
                    if expected is None:
                        expected = signature
                        metadata.append({'id': key, 'name': room.name, 'species': room.get_species_display(),
                                         'start': report['start'].isoformat(), 'end': report['end'].isoformat(),
                                         'previous_start': report['previous_start'].isoformat(),
                                         'previous_end': report['previous_end'].isoformat(),
                                         'record_count': report['record_count'], 'path': endpoint})
                    elif signature != expected:
                        raise RuntimeError('A design or layout changed the underlying integrated report.')
                    markup = response.content.decode(response.charset or 'utf-8')
                    # Exported forms are inert; do not retain generated anti-CSRF tokens.
                    markup = re.sub(r'(<input\b[^>]*name="csrfmiddlewaretoken"[^>]*value=")[^"]*(")', r'\1\2', markup)
                    pages[key][str(design)][layout] = markup
            fingerprints[key] = digest(expected.encode('utf-8'))
        if not pages:
            raise RuntimeError('No room matched the export request.')
        if Activity.objects.count() != start_count:
            raise RuntimeError('Opening the snapshot generated records. Export a settled database snapshot instead.')
        teardown_test_environment()
        connection.close()
    if digest(original.read_bytes()) != before_hash:
        raise RuntimeError('The source database changed during export; repeat with a settled snapshot.')
    assets = collect_assets(pages)
    bundle = {'rooms': metadata, 'pages': pages, 'assets': assets,
              'designs': [{'id': str(i + 1), 'name': name, 'description': DESCRIPTIONS[i]} for i, name in enumerate(NAMES)],
              'app_origin': args.app_origin.rstrip('/'),
              'provenance': {'record_count': start_count, 'database_sha256': before_hash,
                             'integrated_fingerprints': fingerprints, 'source': 'Django overview response'}}
    html = SHELL.replace('__BUNDLE__', safe_json(bundle))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(html, encoding='utf-8')
    result = {'file': str(output), 'bytes': output.stat().st_size, 'rooms': metadata,
              'documents': sum(len(layouts) for room in pages.values() for layouts in room.values()),
              'shared_assets': len(assets), 'fonts': sum(path.endswith('.woff2') for path in assets),
              'database_unchanged': True, 'identical_reports': True,
              'visual_browser_test': 'not_performed'}
    print(json.dumps(result, ensure_ascii=False, indent=2))


SHELL = r'''<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>펫노트 · 통계 여섯 가지 보기</title>
<style>
*{box-sizing:border-box}html{color-scheme:light}body{margin:0;background:#f4f5f2;color:#263a30;font-family:"Pretendard",-apple-system,BlinkMacSystemFont,"Malgun Gothic",sans-serif;font-size:14px;line-height:1.5}button,select{font:inherit;color:inherit}button,a,select{-webkit-tap-highlight-color:transparent}button{cursor:pointer}a{color:inherit;text-decoration:none}button:focus-visible,a:focus-visible,select:focus-visible{outline:3px solid #7c9b77;outline-offset:3px}header{background:#fbfcf9;border-bottom:1px solid #e2e7dd;padding:22px max(20px,calc((100vw - 1440px)/2));position:sticky;top:0;z-index:3}.top{display:flex;align-items:center;justify-content:space-between;gap:20px}.title{display:flex;align-items:baseline;gap:12px}.title span{color:#8a9789;font-size:12px}.title h1{margin:0;font-size:24px;letter-spacing:-.8px}.app-link{font-size:12px;padding:8px 12px;border:1px solid #dce4d5;border-radius:9px;background:#eff4e9;white-space:nowrap;color:#526c49}.controls{display:flex;align-items:center;gap:8px;margin-top:16px;flex-wrap:wrap}.controls label{font-size:11px;color:#7b8c77;margin-right:3px}.controls select{border:1px solid #dce3d5;border-radius:8px;padding:7px 10px;background:white;font-size:12px}.viewport-buttons{display:flex;gap:3px;background:#eaf0e5;padding:3px;border-radius:9px}.viewport-buttons button{border:0;border-radius:6px;background:none;padding:6px 10px;font-size:11px;color:#778773}.viewport-buttons button[aria-pressed=true]{background:white;color:#36503b;box-shadow:0 1px 4px #2030200c}.period{font-size:11px;color:#7c8a76;margin-left:auto}.note{max-width:1440px;margin:18px auto 0;padding:0 20px;font-size:12px;color:#7d8a76}.note strong{font-weight:600;color:#596d50}main{max-width:1480px;margin:0 auto;padding:18px 20px 45px}.gallery{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:24px}.option{min-width:0;background:#fcfdfb;border:1px solid #dde5d7;border-radius:15px;overflow:hidden;box-shadow:0 7px 22px #27382004}.option-head{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:15px 17px;border-bottom:1px solid #e5eadf}.option-title{display:flex;align-items:baseline;gap:8px}.option-title span{font-size:12px;color:#9aa792}.option-title h2{font-size:17px;margin:0}.option-head p{font-size:11px;color:#829078;margin:3px 0 0}.option-head button,.focus-tools button{border:1px solid #d9e2d2;border-radius:8px;background:#f2f6ed;padding:7px 10px;font-size:11px;flex:none}.viewport-holder{width:100%;overflow:hidden;position:relative;background:#e6ebe2;min-height:50px}.viewport-frame{display:block;border:0;position:absolute;top:0;left:50%;transform-origin:top center;background:#fff}.focus-tools{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:15px}.focus-tools h2{font-size:19px;margin:0}.focus-tools>div{display:flex;align-items:center;gap:10px}.focus-tools .cycle{display:flex;gap:5px}.focus-surface{max-width:1366px;margin:auto;background:white;border:1px solid #d9e2d0;border-radius:12px;overflow:hidden;box-shadow:0 12px 40px #1b2c1b0d}.focus-surface.is-phone{max-width:420px;border:8px solid #25332b;border-radius:25px}.status{position:fixed;left:50%;bottom:22px;transform:translateX(-50%);max-width:calc(100vw - 40px);background:#263a30;color:#fff;padding:11px 18px;border-radius:10px;font-size:12px;z-index:10;box-shadow:0 7px 20px #263a3030}.hidden{display:none!important}.loading{padding:40px 20px;text-align:center;color:#72816b}footer{font-size:11px;color:#8a9784;text-align:center;margin-top:25px}.viewport-caption{display:flex;justify-content:space-between;font-size:10px;color:#8b9786;padding:7px 12px;border-top:1px solid #e5eadf}.viewport-caption span:last-child{color:#6e8264}.focus-layout-label{font-size:11px;color:#87947e}.inline-error{padding:20px;color:#8c4a38;background:#fff5ef;border-radius:12px}
@media(max-width:800px){header{padding:14px 14px 12px}.title{display:block}.title h1{font-size:20px}.title span{display:block;font-size:10px;margin-top:2px}.app-link{font-size:10px;padding:7px 9px}.controls{margin-top:12px;gap:6px}.controls label{font-size:10px}.controls select{font-size:11px;padding:6px 8px}.viewport-buttons button{font-size:10px;padding:6px 8px}.period{width:100%;margin-left:0;font-size:10px}.note{margin-top:13px;padding:0 14px;font-size:11px}.gallery{grid-template-columns:1fr;gap:18px}main{padding:14px}.option-head{padding:12px 13px}.option-head h2{font-size:16px}.option-head p{font-size:10px}.focus-tools h2{font-size:16px}.focus-tools button{padding:7px 9px}.focus-surface.is-phone{border-width:5px}.focus-tools{flex-wrap:wrap}.focus-layout-label{font-size:10px}}
</style></head><body>
<header><div class="top"><div class="title"><h1>통계, 여섯 가지 보기</h1><span>펫노트 디자인 비교</span></div><a class="app-link" id="app-link" target="_blank" rel="noopener noreferrer">실제 앱 열기 ↗</a></div><div class="controls"><label for="room-select">돌봄 공간</label><select id="room-select"></select><div class="viewport-buttons" aria-label="화면 크기"><button type="button" data-viewport="desktop" aria-pressed="true">PC 1366 × 768</button><button type="button" data-viewport="phone" aria-pressed="false">390 × 844</button><button type="button" data-viewport="compact" aria-pressed="false">375 × 667</button></div><span class="period" id="period"></span></div></header>
<p class="note"><strong>같은 실제 기록</strong>을 서로 다른 배치로 비교합니다. 이 파일은 고정된 기록의 검토본이며, 기록 변경과 다른 기간 조회는 실제 앱에서 할 수 있습니다.</p>
<main><div id="loading" class="loading">저장된 화면을 준비하고 있어요.</div><section id="gallery" class="gallery" aria-label="여섯 가지 통계 디자인"></section><section id="focus" class="hidden" aria-label="선택한 디자인"><div class="focus-tools"><div><button type="button" id="back">← 여섯 가지 보기</button><h2 id="focus-title"></h2></div><div class="cycle"><button type="button" id="previous" aria-label="이전 디자인">←</button><span class="focus-layout-label" id="focus-index"></span><button type="button" id="next" aria-label="다음 디자인">→</button></div></div><div id="focus-surface" class="focus-surface"></div></section><footer>그래프와 숫자는 앱의 서버 응답을 그대로 저장했습니다. 화면의 기능별 상세와 근거 창도 펼쳐볼 수 있습니다.</footer></main><div id="status" class="status hidden" role="status"></div>
<script id="preview-bundle" type="application/json">__BUNDLE__</script>
<script>
(() => {
  'use strict';
  const bundle = JSON.parse(document.getElementById('preview-bundle').textContent);
  const viewportOptions = {desktop:{width:1366,height:768,layout:'desktop'},phone:{width:390,height:844,layout:'mobile'},compact:{width:375,height:667,layout:'mobile'}};
  const state = {room:bundle.rooms[0].id,viewport:'desktop',focus:null};
  const urls = new Map(), rendered = new Map();
  const decoder = new TextDecoder();
  let statusTimer;
  const bytes = text => Uint8Array.from(atob(text), character => character.charCodeAt(0));
  const assetURL = path => {
    path = path.split('?')[0];
    if (urls.has(path)) return urls.get(path);
    const item = bundle.assets[path];
    if (!item) throw new Error('저장된 화면 파일을 찾을 수 없어요: ' + path);
    let content = bytes(item.base64);
    if (item.mime === 'text/css') {
      content = decoder.decode(content).replace(/url\(\s*(['"]?)(\/static\/[^)'"\s]+)\1\s*\)/g, (_,quote,dependency) => 'url("' + assetURL(dependency) + '")');
    }
    const url = URL.createObjectURL(new Blob([content],{type:item.mime}));
    urls.set(path,url);
    return url;
  };
  const source = (design,layout) => {
    const key = state.room + ':' + design + ':' + layout;
    if (rendered.has(key)) return rendered.get(key);
    const documentCopy = new DOMParser().parseFromString(bundle.pages[state.room][design][layout],'text/html');
    documentCopy.querySelectorAll('script[src],link[href],img[src],source[src]').forEach(node => {
      const attribute = node.tagName === 'LINK' ? 'href' : 'src';
      const original = node.getAttribute(attribute);
      if (original?.startsWith('/static/')) node.setAttribute(attribute,assetURL(original));
    });
    const policy = documentCopy.createElement('meta');
    policy.httpEquiv = 'Content-Security-Policy';
    policy.content = "default-src 'none'; script-src 'unsafe-inline' blob:; style-src 'unsafe-inline' blob:; img-src data: blob:; font-src data: blob:; connect-src 'none'; form-action 'none'; base-uri 'none'";
    documentCopy.head.prepend(policy);
    const html = '<!doctype html>\n' + documentCopy.documentElement.outerHTML;
    rendered.set(key,html);
    return html;
  };
  const notify = text => {
    clearTimeout(statusTimer);
    const status = document.getElementById('status');
    status.textContent=text;status.classList.remove('hidden');
    statusTimer=setTimeout(()=>status.classList.add('hidden'),3600);
  };
  const fit = holder => {
    const viewport = viewportOptions[state.viewport];
    const frame = holder.querySelector('iframe');
    if (!frame) return;
    const scale = Math.min(1,holder.clientWidth/viewport.width);
    frame.style.width=viewport.width+'px';frame.style.height=viewport.height+'px';
    frame.style.transform='translateX(-50%) scale('+scale+')';
    holder.style.height=(viewport.height*scale)+'px';
  };
  const fitAll = () => document.querySelectorAll('.viewport-holder').forEach(fit);
  const attachFrame = (holder,design) => {
    const frame=document.createElement('iframe');
    frame.className='viewport-frame';frame.title=bundle.designs.find(item=>item.id===design).name+' 통계 디자인';
    frame.setAttribute('sandbox','allow-scripts allow-same-origin');
    frame.setAttribute('loading','lazy');
    frame.srcdoc=source(design,viewportOptions[state.viewport].layout);
    frame.addEventListener('load',()=>{
      const inner=frame.contentDocument;
      if (!inner) return;
      inner.addEventListener('click',event=>{
        const anchor=event.target.closest('a[href]');
        if (!anchor) return;
        const href=anchor.getAttribute('href');
        if (href.startsWith('#')) return;
        event.preventDefault();event.stopImmediatePropagation();
        const destination=new URL(href,bundle.app_origin);
        const selected=destination.searchParams.get('design');
        if (selected==='gallery') {state.focus=null;render();return;}
        if (/^[1-6]$/.test(selected||'')) {state.focus=selected;render();return;}
        notify('이 검토본은 저장된 기간의 화면입니다. 원기록과 다른 기간은 실제 앱에서 확인해 주세요.');
      },true);
      inner.addEventListener('submit',event=>{event.preventDefault();event.stopImmediatePropagation();notify('기록 변경은 실제 앱에서 할 수 있어요.');},true);
    });
    holder.replaceChildren(frame);fit(holder);
  };
  const render = () => {
    const room=bundle.rooms.find(item=>item.id===state.room);
    const viewport=viewportOptions[state.viewport];
    document.getElementById('period').textContent=room.start+' — '+room.end+' · 이전 '+room.previous_start+' — '+room.previous_end+' 비교';
    document.getElementById('app-link').href=bundle.app_origin+room.path+'?design='+(state.focus||'1');
    document.querySelectorAll('[data-viewport]').forEach(button=>button.setAttribute('aria-pressed',String(button.dataset.viewport===state.viewport)));
    const gallery=document.getElementById('gallery'), focus=document.getElementById('focus');
    gallery.classList.toggle('hidden',Boolean(state.focus));focus.classList.toggle('hidden',!state.focus);
    gallery.replaceChildren();document.getElementById('focus-surface').replaceChildren();
    if (state.focus) {
      const design=bundle.designs.find(item=>item.id===state.focus);
      document.getElementById('focus-title').textContent=design.name;
      document.getElementById('focus-index').textContent='0'+design.id+' / 06';
      const surface=document.getElementById('focus-surface');surface.classList.toggle('is-phone',viewport.layout==='mobile');
      const holder=document.createElement('div');holder.className='viewport-holder';surface.append(holder);attachFrame(holder,design.id);
    } else {
      for (const design of bundle.designs) {
        const option=document.createElement('article');option.className='option';
        const heading=document.createElement('div');heading.className='option-head';
        const text=document.createElement('div');
        const title=document.createElement('div');title.className='option-title';
        const index=document.createElement('span');index.textContent='0'+design.id;
        const name=document.createElement('h2');name.textContent=design.name;title.append(index,name);
        const description=document.createElement('p');description.textContent=design.description;text.append(title,description);
        const open=document.createElement('button');open.type='button';open.textContent='크게 보기 ↗';open.addEventListener('click',()=>{state.focus=design.id;render();});
        heading.append(text,open);option.append(heading);
        const holder=document.createElement('div');holder.className='viewport-holder';option.append(holder);
        const caption=document.createElement('div');caption.className='viewport-caption';
        const size=document.createElement('span');size.textContent=viewport.width+' × '+viewport.height;
        const scope=document.createElement('span');scope.textContent=room.name+' · 같은 기록';caption.append(size,scope);option.append(caption);
        gallery.append(option);attachFrame(holder,design.id);
      }
    }
    requestAnimationFrame(fitAll);
  };
  try {
    const originalFontCSS='/static/care/fonts/pretendard.css';
    if (bundle.assets[originalFontCSS]) {const link=document.createElement('link');link.rel='stylesheet';link.href=assetURL(originalFontCSS);document.head.append(link);}
    const selector=document.getElementById('room-select');
    bundle.rooms.forEach(room=>{const option=document.createElement('option');option.value=room.id;option.textContent=room.name;selector.append(option);});
    selector.addEventListener('change',()=>{state.room=selector.value;render();});
    document.querySelectorAll('[data-viewport]').forEach(button=>button.addEventListener('click',()=>{state.viewport=button.dataset.viewport;render();}));
    document.getElementById('back').addEventListener('click',()=>{state.focus=null;render();});
    document.getElementById('previous').addEventListener('click',()=>{state.focus=String((Number(state.focus)+4)%6+1);render();});
    document.getElementById('next').addEventListener('click',()=>{state.focus=String(Number(state.focus)%6+1);render();});
    new ResizeObserver(fitAll).observe(document.querySelector('main'));
    window.addEventListener('resize',fitAll);
    document.getElementById('loading').remove();render();
  } catch(error) {
    const message=document.getElementById('loading')||document.createElement('div');message.className='inline-error';message.textContent='검토 화면을 열지 못했어요. '+error.message;document.querySelector('main').prepend(message);
  }
})();
</script></body></html>'''


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', required=True, help='Existing SQLite demo snapshot; never modified')
    parser.add_argument('--output', required=True, help='Standalone HTML output outside the source repository')
    parser.add_argument('--days', type=int, choices=(7, 30, 90), default=7)
    parser.add_argument('--end', type=date.fromisoformat)
    parser.add_argument('--room', help='Optional room UUID; otherwise export all existing rooms')
    parser.add_argument('--app-origin', default='http://127.0.0.1:8037')
    export(parser.parse_args())
