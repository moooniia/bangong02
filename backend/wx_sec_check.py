# -*- coding: utf-8 -*-
"""微信小程序内容安全检查（仅对来自小程序的请求生效，网站请求不受影响）。

- 文本：POST /wxa/msg_sec_check。有用户 openid 时用 2.0（version=2 + openid），
  否则用 1.0（仅 content；2.0 强制要求 openid，而小程序没有登录）。
- 图片：POST /wxa/img_sec_check（同步返回，可在处理前直接拦截）。
  官方 2.0 的 media_check_async 是异步接口，结果最多 30 分钟后推送到「消息接收服务器」，
  无法在同一次请求里拦截，且同样要求 openid，因此不用它做同步拦截。
- AppID / AppSecret 只从环境变量 WX_MP_APPID / WX_MP_APPSECRET 读取，不写进代码，不打印。
- 违规：HTTP 400，{"success": false, "error": "所发布内容含违规信息", "code": "risky_content"}
- 检查服务不可用（未配置密钥、微信接口报错等）：HTTP 503，提示稍后再试（不放行）。
"""
import hashlib
import hmac
import io
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

from flask import jsonify, request

RISKY_MESSAGE = '所发布内容含违规信息'
UNAVAILABLE_MESSAGE = '内容安全检查暂时不可用，请稍后再试'
CLIENT_HEADER = 'X-BG-Client'
LOGIN_CODE_HEADER = 'X-WX-Login-Code'
WX_API = 'https://api.weixin.qq.com'

IMAGE_EXTS = {'jpg', 'jpeg', 'png', 'gif', 'bmp', 'webp', 'tif', 'tiff'}
MAX_PDF_PAGES = 60          # PDF 最多渲染检查的页数（均匀抽样）
MAX_DOC_IMAGES = 30         # Office 文档内嵌图片最多检查张数
TEXT_CHUNK = 2400           # msg_sec_check 上限 2500 字
MAX_TEXT_CHARS = 60000

# 需要检查的接口（POST）。值为该接口里属于“用户输入文字”的表单/JSON 字段。
CHECKED_PATHS = {
    '/api/convert': [],
    '/api/ocr': [],
    '/api/extract-seal': [],
    '/api/feedback': ['message'],
    '/api/translate': ['text'],
    '/api/translate/file': [],
    '/api/pdf/merge': [],
    '/api/pdf/split': [],
    '/api/pdf/rotate': [],
    '/api/pdf/compress': [],
    '/api/pdf/to-images': [],
    '/api/images/to-pdf': [],
    '/api/images/to-pdf/export': [],
    '/api/image/compress': [],
    '/api/image/resize': [],
    '/api/image/rotate': [],
    '/api/image/convert': [],
    '/api/pdf/delete-pages': [],
    '/api/pdf/watermark': ['text'],
    '/api/pdf/encrypt': [],
    '/api/pdf/decrypt': [],
    '/api/pdf/grayscale': [],
    '/api/image/watermark': ['text'],
    '/api/image/timestamp': [],
    '/api/pdf/extract-images': [],
    '/api/pdf/thumbnails': [],
    '/api/pdf/editor/export': ['watermark_text'],
}
# 处理完成后还要检查输出文字的接口（识别/翻译出来的文字同样是展示给用户的内容）
OUTPUT_TEXT_PATHS = {'/api/ocr', '/api/translate'}

_logger = None


class RiskyContent(Exception):
    pass


class CheckUnavailable(Exception):
    pass


def _log(msg):
    if _logger:
        _logger.warning('[sec-check] ' + msg)


# ---------------------------------------------------------------- 配置 / 凭证
def _appid():
    return (os.environ.get('WX_MP_APPID') or '').strip()


def _secret():
    return (os.environ.get('WX_MP_APPSECRET') or '').strip()


def configured():
    return bool(_appid() and _secret())


_token_lock = threading.Lock()
_token_cache = {'token': '', 'expires_at': 0}


def _http_json(url, payload=None, timeout=15, raw_body=None, content_type=None):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    elif raw_body is not None:
        data = raw_body
        headers['Content-Type'] = content_type
    req = urllib.request.Request(url, data=data, headers=headers, method='POST' if data is not None else 'GET')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8', 'ignore'))
    except urllib.error.HTTPError as e:
        raise CheckUnavailable('http %s' % e.code)
    except Exception as e:
        raise CheckUnavailable(type(e).__name__)


def get_access_token(force=False):
    if not configured():
        raise CheckUnavailable('not configured')
    with _token_lock:
        now = time.time()
        if not force and _token_cache['token'] and now < _token_cache['expires_at']:
            return _token_cache['token']
        # stable_token：重复获取不会使之前的 token 失效
        d = _http_json(WX_API + '/cgi-bin/stable_token', {
            'grant_type': 'client_credential',
            'appid': _appid(),
            'secret': _secret(),
            'force_refresh': bool(force),
        })
        tok = d.get('access_token')
        if not tok:
            _log('stable_token failed errcode=%s' % d.get('errcode'))
            raise CheckUnavailable('token errcode %s' % d.get('errcode'))
        _token_cache['token'] = tok
        _token_cache['expires_at'] = now + max(60, int(d.get('expires_in', 7200)) - 300)
        return tok


_TOKEN_ERRORS = {40001, 40014, 42001}
_openid_cache = {}   # sha256(code) -> (openid, expire)
_session_openid = {} # session token -> (openid, expire)
_cache_lock = threading.Lock()


def _sign_key():
    return hashlib.sha256(('bg-sec|' + _secret()).encode()).digest()


def make_session_token(openid):
    exp = int(time.time()) + 90 * 60
    payload = '%s.%d' % (openid, exp)
    sig = hmac.new(_sign_key(), payload.encode(), hashlib.sha256).hexdigest()[:32]
    return payload + '.' + sig


def openid_from_session_token(tok):
    try:
        openid, exp, sig = tok.rsplit('.', 2)
        payload = '%s.%s' % (openid, exp)
        good = hmac.new(_sign_key(), payload.encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(good, sig) or int(exp) < time.time():
            return ''
        return openid
    except Exception:
        return ''


def openid_from_code(code):
    if not code or not configured():
        return ''
    key = hashlib.sha256(code.encode()).hexdigest()
    with _cache_lock:
        hit = _openid_cache.get(key)
        if hit and hit[1] > time.time():
            return hit[0]
    q = urllib.parse.urlencode({
        'appid': _appid(), 'secret': _secret(), 'js_code': code, 'grant_type': 'authorization_code',
    })
    try:
        d = _http_json(WX_API + '/sns/jscode2session?' + q)
    except CheckUnavailable:
        return ''
    openid = d.get('openid') or ''
    if openid:
        with _cache_lock:
            _openid_cache[key] = (openid, time.time() + 3600)
            if len(_openid_cache) > 5000:
                _openid_cache.clear()
    return openid


def request_openid():
    tok = request.headers.get('X-WX-Session', '')
    if tok:
        oid = openid_from_session_token(tok)
        if oid:
            return oid
    code = request.headers.get(LOGIN_CODE_HEADER, '')
    if code:
        return openid_from_code(code)
    return ''


# ---------------------------------------------------------------- 微信接口
_result_cache = {}  # 同一内容短期不重复调用，节省未上架小程序的每日额度
_RESULT_TTL = 30 * 60


def _cache_get(k):
    v = _result_cache.get(k)
    if v and v[1] > time.time():
        return v[0]
    return None


def _cache_put(k, risky):
    if len(_result_cache) > 5000:
        _result_cache.clear()
    _result_cache[k] = (risky, time.time() + _RESULT_TTL)


def _call_with_token(fn):
    tok = get_access_token()
    d = fn(tok)
    if d.get('errcode') in _TOKEN_ERRORS:
        tok = get_access_token(force=True)
        d = fn(tok)
    return d


def check_text(text, openid=''):
    """返回 None；违规抛 RiskyContent；服务异常抛 CheckUnavailable。"""
    text = (text or '').strip()
    if not text:
        return
    text = text[:MAX_TEXT_CHARS]
    chunks = [text[i:i + TEXT_CHUNK] for i in range(0, len(text), TEXT_CHUNK)]
    for chunk in chunks:
        key = 't:' + hashlib.sha256((chunk + '|' + (openid or '')).encode()).hexdigest()
        cached = _cache_get(key)
        if cached is True:
            raise RiskyContent()
        if cached is False:
            continue
        if openid:
            payload = {'content': chunk, 'version': 2, 'scene': 2, 'openid': openid}
        else:
            payload = {'content': chunk}

        def call(tok, payload=payload):
            return _http_json(WX_API + '/wxa/msg_sec_check?access_token=' + tok, payload)

        d = _call_with_token(call)
        err = d.get('errcode')
        if err == 87014:
            _cache_put(key, True)
            raise RiskyContent()
        if err != 0:
            _log('msg_sec_check errcode=%s' % err)
            raise CheckUnavailable('msg errcode %s' % err)
        suggest = ((d.get('result') or {}).get('suggest') or 'pass').lower()
        risky = suggest == 'risky'
        _cache_put(key, risky)
        if risky:
            raise RiskyContent()


def _prepare_image(data):
    """转成 img_sec_check 接受的 JPG/PNG，控制在 750x1334 以内、1MB 以内。"""
    from PIL import Image, ImageOps
    im = Image.open(io.BytesIO(data))
    im.seek(0)
    im = ImageOps.exif_transpose(im)
    if im.mode not in ('RGB', 'L'):
        bg = Image.new('RGB', im.size, (255, 255, 255))
        try:
            bg.paste(im.convert('RGBA'), mask=im.convert('RGBA').split()[-1])
        except Exception:
            bg = im.convert('RGB')
        im = bg
    w, h = im.size
    scale = min(750.0 / max(w, 1), 1334.0 / max(h, 1), 1.0)
    if scale < 1.0:
        im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    for q in (88, 75, 60, 45):
        buf = io.BytesIO()
        im.convert('RGB').save(buf, 'JPEG', quality=q)
        if buf.tell() <= 950 * 1024:
            return buf.getvalue(), 'image/jpeg', 'check.jpg'
    return buf.getvalue(), 'image/jpeg', 'check.jpg'


def check_image_bytes(data, openid=''):
    if not data:
        return
    key = 'i:' + hashlib.sha256(data).hexdigest()
    cached = _cache_get(key)
    if cached is True:
        raise RiskyContent()
    if cached is False:
        return
    try:
        body_img, mime, fname = _prepare_image(data)
    except Exception as e:
        # 不是能解析的图片：交给业务接口自己报格式错误
        _log('image prepare skipped: %s' % type(e).__name__)
        return
    boundary = uuid.uuid4().hex
    body = (
        ('--%s\r\nContent-Disposition: form-data; name="media"; filename="%s"\r\n'
         'Content-Type: %s\r\n\r\n' % (boundary, fname, mime)).encode()
        + body_img + ('\r\n--%s--\r\n' % boundary).encode()
    )

    def call(tok):
        return _http_json(WX_API + '/wxa/img_sec_check?access_token=' + tok, raw_body=body,
                          content_type='multipart/form-data; boundary=' + boundary, timeout=30)

    d = _call_with_token(call)
    err = d.get('errcode')
    if err == 87014:
        _cache_put(key, True)
        raise RiskyContent()
    if err != 0:
        _log('img_sec_check errcode=%s' % err)
        raise CheckUnavailable('img errcode %s' % err)
    _cache_put(key, False)


# ---------------------------------------------------------------- 文件内容
def _ext_of(name):
    name = (name or '').lower()
    return name.rsplit('.', 1)[1] if '.' in name else ''


def _sample_indices(n, limit):
    if n <= limit:
        return list(range(n))
    step = n / float(limit)
    return sorted(set(int(i * step) for i in range(limit)))


def check_pdf(path, password=None, openid=''):
    import fitz
    doc = fitz.open(path)
    try:
        if doc.is_encrypted:
            if not password or not doc.authenticate(password):
                return  # 打不开的加密 PDF 交给业务接口提示密码错误
        texts = []
        seen_xref = set()
        for i in _sample_indices(doc.page_count, MAX_PDF_PAGES):
            page = doc.load_page(i)
            try:
                texts.append(page.get_text('text') or '')
            except Exception:
                pass
            pix = page.get_pixmap(dpi=72, alpha=False)
            check_image_bytes(pix.tobytes('jpeg'), openid)
            # 页面里嵌入的原始图片也单独检查（缩到整页后小图可能看不清）
            try:
                for info in page.get_images(full=True):
                    xref = info[0]
                    if xref in seen_xref:
                        continue
                    seen_xref.add(xref)
                    if info[2] < 80 or info[3] < 80:
                        continue
                    img = doc.extract_image(xref)
                    if img and img.get('image'):
                        check_image_bytes(img['image'], openid)
            except RiskyContent:
                raise
            except Exception:
                pass
        joined = '\n'.join(texts).strip()
        if joined:
            check_text(joined, openid)
    finally:
        doc.close()


def _strip_xml(xml_bytes):
    s = xml_bytes.decode('utf-8', 'ignore')
    s = re.sub(r'<[^>]+>', ' ', s)
    return re.sub(r'\s+', ' ', s)


def check_office_zip(path, openid=''):
    texts = []
    imgs = 0
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            low = name.lower()
            if low.endswith('.xml') and (
                low.startswith('word/') or low.startswith('ppt/slides/') or low.startswith('ppt/notesslides/')
                or low.startswith('xl/sharedstrings') or low.startswith('xl/worksheets/')
            ) and '/_rels/' not in low:
                try:
                    texts.append(_strip_xml(z.read(name)))
                except Exception:
                    pass
            elif '/media/' in low and _ext_of(low) in IMAGE_EXTS and imgs < MAX_DOC_IMAGES:
                imgs += 1
                try:
                    check_image_bytes(z.read(name), openid)
                except (RiskyContent, CheckUnavailable):
                    raise
                except Exception:
                    pass
    joined = '\n'.join(t for t in texts if t.strip())
    if joined.strip():
        check_text(joined, openid)


def _convert_legacy_office(path, ext, out_ext):
    outdir = tempfile.mkdtemp(prefix='secchk_')
    import subprocess
    subprocess.run(['libreoffice', '--headless', '--convert-to', out_ext, '--outdir', outdir, path],
                   capture_output=True, text=True, timeout=120)
    base = os.path.splitext(os.path.basename(path))[0]
    out = os.path.join(outdir, base + '.' + out_ext)
    return out if os.path.exists(out) else ''


def check_file(path, filename, password=None, openid=''):
    ext = _ext_of(filename) or _ext_of(path)
    if ext in IMAGE_EXTS:
        with open(path, 'rb') as f:
            check_image_bytes(f.read(), openid)
    elif ext == 'pdf':
        check_pdf(path, password, openid)
    elif ext in ('docx', 'pptx', 'xlsx'):
        try:
            check_office_zip(path, openid)
        except zipfile.BadZipFile:
            pass
    elif ext in ('doc', 'ppt', 'xls'):
        target = {'doc': 'docx', 'ppt': 'pptx', 'xls': 'xlsx'}[ext]
        out = ''
        try:
            out = _convert_legacy_office(path, ext, target)
            if out:
                check_office_zip(out, openid)
        finally:
            if out:
                try:
                    os.remove(out)
                    os.rmdir(os.path.dirname(out))
                except Exception:
                    pass
    elif ext == 'txt':
        with open(path, 'r', encoding='utf-8', errors='ignore') as f:
            check_text(f.read(), openid)


# ---------------------------------------------------------------- Flask 接入
def is_miniprogram_request():
    if request.headers.get(CLIENT_HEADER, '').strip().lower() == 'miniprogram':
        return True
    ref = request.headers.get('Referer', '') or ''
    return 'servicewechat.com' in ref


def risky_response():
    resp = jsonify({'success': False, 'error': RISKY_MESSAGE, 'code': 'risky_content'})
    return resp, 400


def unavailable_response():
    resp = jsonify({'success': False, 'error': UNAVAILABLE_MESSAGE, 'code': 'sec_check_unavailable'})
    return resp, 503


def _collect_texts(fields):
    out = []
    for f in fields:
        v = request.form.get(f)
        if v:
            out.append(v)
    if request.is_json:
        data = request.get_json(silent=True) or {}
        if isinstance(data, dict):
            for f in fields:
                v = data.get(f)
                if isinstance(v, str) and v:
                    out.append(v)
    return out


def _save_upload_tmp(fs):
    suffix = '.' + (_ext_of(fs.filename) or 'bin')
    fd, path = tempfile.mkstemp(prefix='secchk_', suffix=suffix)
    os.close(fd)
    fs.save(path)
    try:
        fs.stream.seek(0)
    except Exception:
        pass
    return path


def check_current_request():
    path = request.path
    if request.method != 'POST' or path not in CHECKED_PATHS:
        return
    openid = request_openid()
    for t in _collect_texts(CHECKED_PATHS[path]):
        check_text(t, openid)
    password = request.form.get('password', '') or None
    files = []
    for key in request.files:
        files.extend(request.files.getlist(key))
    for fs in files:
        if not fs or not fs.filename:
            continue
        tmp = _save_upload_tmp(fs)
        try:
            check_file(tmp, fs.filename, password, openid)
        finally:
            try:
                os.remove(tmp)
            except Exception:
                pass


def _output_texts(path, response):
    """取出 OCR / 翻译结果里的文字。"""
    texts = []
    try:
        if response.mimetype == 'application/json':
            d = response.get_json(silent=True) or {}
            if isinstance(d, dict) and d.get('success'):
                if isinstance(d.get('text'), str):
                    texts.append(d['text'])
    except Exception:
        pass
    return texts


def init_app(app, output_folder=None):
    global _logger
    _logger = app.logger
    out_folder = output_folder

    @app.before_request
    def _sec_before():
        if request.method == 'OPTIONS' or not is_miniprogram_request():
            return None
        if request.path == '/api/mp/session' or request.path == '/api/mp/sec-check-text':
            return None
        if request.method != 'POST' or request.path not in CHECKED_PATHS:
            return None
        try:
            check_current_request()
        except RiskyContent:
            return risky_response()
        except CheckUnavailable as e:
            _log('unavailable on %s: %s' % (request.path, e))
            return unavailable_response()
        except Exception as e:
            _log('unexpected error on %s: %s' % (request.path, type(e).__name__))
            return unavailable_response()
        return None

    @app.after_request
    def _sec_after(response):
        try:
            if (request.method == 'POST' and request.path in OUTPUT_TEXT_PATHS
                    and is_miniprogram_request() and response.status_code == 200):
                texts = _output_texts(request.path, response)
                if texts:
                    try:
                        check_text('\n'.join(texts), request_openid())
                    except RiskyContent:
                        d = response.get_json(silent=True) or {}
                        fn = d.get('filename') if isinstance(d, dict) else None
                        if fn and out_folder:
                            p = os.path.join(out_folder, os.path.basename(fn))
                            if os.path.exists(p):
                                os.remove(p)
                        r, code = risky_response()
                        r.status_code = code
                        return r
                    except CheckUnavailable:
                        r, code = unavailable_response()
                        r.status_code = code
                        return r
        except Exception:
            pass
        return response

    @app.route('/api/mp/session', methods=['POST'])
    def _mp_session():
        data = request.get_json(silent=True) or {}
        code = (data.get('code') or '').strip()
        if not configured():
            return jsonify({'success': False, 'error': 'not configured'}), 503
        openid = openid_from_code(code)
        if not openid:
            return jsonify({'success': False}), 400
        return jsonify({'success': True, 'session': make_session_token(openid)})

    @app.route('/api/mp/sec-check-text', methods=['POST'])
    def _mp_check_text():
        """给在本地生成内容的功能用（如二维码文字）。"""
        data = request.get_json(silent=True) or {}
        text = data.get('text') or ''
        try:
            check_text(text, request_openid())
        except RiskyContent:
            return risky_response()
        except CheckUnavailable:
            return unavailable_response()
        return jsonify({'success': True})

    @app.route('/api/mp/sec-status', methods=['GET'])
    def _mp_status():
        return jsonify({'configured': configured()})
