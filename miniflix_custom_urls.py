"""Custom movie URL controls for MiniFlix Online. No extra dependencies."""
import contextlib
import copy
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

VERSION = "2026.09.30.1"
DUBBED_URL = "https://www.5movierulz.forex/language/telugu-dubbed"


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def web_url(value):
    if not isinstance(value, str) or len(value) > 8192:
        raise ValueError("Enter a valid HTTP or HTTPS URL.")
    value = value.strip()
    parts = urlsplit(value)
    if (parts.scheme not in ("https", "http") or not parts.hostname
            or parts.username or parts.password or any(ord(c) < 33 for c in value)):
        raise ValueError("Enter a valid HTTP or HTTPS URL without a username or password.")
    try:
        parts.port
    except ValueError as exc:
        raise ValueError("The URL has an invalid port.") from exc
    return urlunsplit(parts._replace(fragment=""))


def source_key(value):
    parts = urlsplit(value or "")
    host = (parts.hostname or "").lower()
    if re.fullmatch(r"(?:www\.|ww\d+\.)?[345]movierulz\.[a-z.]+", host):
        host = "movierulz"
    return host, parts.path.rstrip("/"), parts.query


def public_url(value):
    value = web_url(value)
    parts = urlsplit(value)
    try:
        addresses = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError("The movie website could not be resolved.") from exc
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise ValueError("Movie-page lookups require a public website address.")
    return value


class PublicSession:
    """Bounded page/iframe requests, checking each redirect before following it."""
    def __init__(self):
        import requests
        self.session = requests.Session()
        self.deadline = time.monotonic() + 60
        self.calls = 0
        self.cached = {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.session.close()

    def get(self, url, **kwargs):
        if url in self.cached:
            return self.cached[url]
        kwargs.pop("timeout", None)
        kwargs.pop("allow_redirects", None)
        kwargs.pop("stream", None)
        for _ in range(5):
            remaining = self.deadline - time.monotonic()
            if remaining <= 0 or self.calls >= 14:
                raise ValueError("Movie lookup timed out. Try again or enter a direct stream URL.")
            url = public_url(url)
            self.calls += 1
            response = self.session.get(url, timeout=(min(5, remaining), min(10, remaining)), allow_redirects=False, stream=True, **kwargs)
            if response.is_redirect:
                destination = urljoin(url, response.headers.get("Location", ""))
                response.close()
                url = destination
                continue
            try:
                response.raise_for_status()
                chunks, length = [], 0
                for chunk in response.iter_content(32768):
                    length += len(chunk)
                    if length > 3 * 1024 * 1024 or time.monotonic() > self.deadline:
                        raise ValueError("Movie page is too large or too slow to inspect.")
                    chunks.append(chunk)
                response._content = b"".join(chunks)
                response._content_consumed = True
                return response
            finally:
                response.close()
        raise ValueError("The movie page redirected too many times.")


class PageMetadata(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta, self.texts, self.active, self.image = {}, {"h1": [], "title": []}, None, ""

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta":
            self.meta[(attrs.get("property") or attrs.get("name") or "").lower()] = attrs.get("content", "")
        if tag in ("h1", "title") and not self.texts[tag]:
            self.active = tag
        if tag == "img" and not self.image and "/uploads/" in attrs.get("src", ""):
            self.image = attrs["src"]

    def handle_endtag(self, tag):
        if self.active == tag:
            self.active = None

    def handle_data(self, data):
        if self.active:
            self.texts[self.active].append(data)


def resolve_movie(payload, current=None):
    import addmovie
    kind = payload.get("kind", "page")
    address = web_url(payload.get("url", ""))
    title = str(payload.get("title") or "").strip()[:300]
    poster = str(payload.get("poster") or "").strip()
    if poster:
        poster = web_url(poster)
    if kind == "direct":
        title = title or (current or {}).get("title", "")
        if not title:
            raise ValueError("Enter a movie name when adding a direct stream or embed URL.")
        result = {"title": addmovie.clean_title(title), "url": address, "poster": poster or (current or {}).get("poster", "")}
        if (current or {}).get("sourceUrl"):
            result["sourceUrl"] = current["sourceUrl"]
        return result
    if kind != "page":
        raise ValueError("Choose Movie page or Direct stream / embed.")
    if re.match(r"^/(?:language|category|tag|page)(?:/|$)", urlsplit(address).path):
        raise ValueError("Paste one movie's page here. Category pages are handled by the automatic scanner.")
    import playlist_builder as builder
    with PublicSession() as session:
        response = session.get(address, headers=builder.HEADERS)
        page = PageMetadata()
        page.feed(response.text)
        name = (page.meta.get("og:title") or "".join(page.texts["h1"]) or "".join(page.texts["title"])).strip()
        name = re.split(r"\s+(?:\||–|—|-)\s+(?:[345]?MovieRulz|Watch Online)", name, maxsplit=1, flags=re.I)[0]
        name = re.sub(r"\s+(?:Full Movie )?Watch Online(?: Free)?(?: Download)?(?:.*)$", "", name, flags=re.I)
        title = title or addmovie.clean_title(name)
        if not title:
            raise ValueError("The page has no movie name. Enter a title and inspect again.")
        movie = {"title": title, "url": response.url, "year": builder._guess_year(name), "language": builder._guess_language(name, response.url)}
        session.cached[address] = session.cached[response.url] = response
        resolved = builder.extract_streams(session, [movie])
        if not resolved or not resolved[0].get("stream_url"):
            raise ValueError("No playable stream could be extracted. You can enter a direct stream or embed URL instead.")
        raw_stream = web_url(resolved[0]["stream_url"])
        stream = web_url(builder.PROXY_TEMPLATE.replace("{url}", builder.requests.utils.quote(raw_stream, safe="")))
        detected_poster = page.meta.get("og:image") or resolved[0].get("logo") or page.image
        if not poster and detected_poster:
            try:
                poster = web_url(urljoin(response.url, detected_poster))
            except ValueError:
                pass
        return {"title": addmovie.clean_title(title), "url": stream, "poster": poster or (current or {}).get("poster", ""), "sourceUrl": web_url(response.url)}


def read_catalog(path):
    if not path.exists():
        raise ValueError("movies.json is missing. Restore the catalogue before making changes.")
    raw = path.read_bytes()
    try:
        movies = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise ValueError("movies.json is invalid. No changes were saved.") from exc
    if not isinstance(movies, list) or any(not isinstance(m, dict) or not isinstance(m.get("title"), str) for m in movies):
        raise ValueError("movies.json has an unexpected format. No changes were saved.")
    return movies, raw


@contextlib.contextmanager
def catalog_lock(path):
    with open(str(path) + ".lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("The scanner is updating movies. Wait a moment, then save again.") from exc
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def atomic_catalog(path, movies, expected):
    data = (json.dumps(movies, ensure_ascii=False, indent=2) + "\n").encode()
    if path.read_bytes() != expected:
        raise ValueError("The catalogue changed. Reload and try again.")
    backup_dir = path.parent / "movie-backups"
    backup_dir.mkdir(exist_ok=True)
    backup = backup_dir / ("movies_custom_url_" + datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f") + ".json")
    shutil.copy2(path, backup)
    fd, tmp = tempfile.mkstemp(prefix=".custom-movies-", dir=str(path.parent))
    try:
        info = path.stat()
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            os.fchmod(handle.fileno(), info.st_mode & 0o7777)
            if os.geteuid() == 0:
                os.fchown(handle.fileno(), info.st_uid, info.st_gid)
        if path.read_bytes() != expected:
            raise ValueError("The catalogue changed. Reload and try again.")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def fingerprint(movie):
    return hashlib.sha256(json.dumps(movie, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def matches(movies, candidate):
    from addmovie import title_key
    return [m for m in movies if (candidate.get("sourceUrl") and m.get("sourceUrl") and source_key(candidate["sourceUrl"]) == source_key(m["sourceUrl"])) or title_key(m["title"]) == title_key(candidate["title"])]


def install_admin(app, namespace):
    from flask import abort, jsonify, request
    if app.extensions.get("miniflix_custom_urls"):
        return
    app.extensions["miniflix_custom_urls"] = VERSION
    from firebase_catalog import store
    drafts, drafts_lock, inspect_gate = {}, threading.Lock(), threading.BoundedSemaphore(1)

    namespace["ADMIN"] = namespace["ADMIN"].replace("</header>", "</header>\n" + ADMIN_PANEL, 1)

    @app.before_request
    def custom_url_before_request():
        if request.path.startswith("/admin/custom-movie/") and request.method == "POST":
            if (request.headers.get("X-MiniFlix-Action") != "url-admin"
                    or urlsplit(request.headers.get("Origin", request.host_url)).netloc != request.host):
                return jsonify(ok=False, message="Use the MiniFlix admin panel."), 403
            if request.content_length and request.content_length > 32768:
                abort(413)
    @app.get("/admin/custom-movie/source/<movie_id>")
    def custom_movie_source(movie_id):
        try:
            movies = namespace["load_movies"]()
            movie = next((m for m in movies if str(m.get("id")) == movie_id), None)
            if movie is None:
                return jsonify(ok=False, message="Movie not found."), 404
            source = movie.get("sourceUrl", "")
            if not source and callable(namespace.get("_torrent_movie_page")):
                try:
                    source = namespace["_torrent_movie_page"](movie)
                except (ValueError, OSError):
                    pass
            return jsonify(ok=True, source=source)
        except ValueError as exc:
            return jsonify(ok=False, message=str(exc)), 400

    @app.post("/admin/custom-movie/inspect")
    def custom_movie_inspect():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify(ok=False, message="Invalid request."), 400
        if not inspect_gate.acquire(blocking=False):
            return jsonify(ok=False, message="Another movie lookup is running. Please try again shortly."), 409
        try:
            movies = namespace["load_movies"]()
            movie_id = str(payload.get("movie_id") or "")
            current = next((m for m in movies if str(m.get("id")) == movie_id), None) if movie_id else None
            if movie_id and current is None:
                raise ValueError("The selected movie no longer exists.")
            candidate = resolve_movie(payload, current)
            duplicates = [m for m in matches(movies, candidate) if str(m.get("id")) != movie_id]
            if duplicates:
                raise ValueError("This movie is already in MiniFlix. Select it under Update existing movie.")
            token = uuid.uuid4().hex + uuid.uuid4().hex
            with drafts_lock:
                for key in list(drafts):
                    if time.monotonic() - drafts[key]["created"] > 600:
                        drafts.pop(key)
                if len(drafts) >= 32:
                    drafts.pop(next(iter(drafts)))
                drafts[token] = {"created": time.monotonic(), "candidate": candidate, "movie_id": movie_id, "before": fingerprint(current) if current else None}
            return jsonify(ok=True, token=token, movie=candidate, operation="update" if current else "add")
        except ValueError as exc:
            return jsonify(ok=False, message=str(exc)), 400
        except Exception:
            app.logger.exception("Custom movie lookup failed")
            return jsonify(ok=False, message="Could not inspect this page. Check the address or try Direct stream / embed."), 502
        finally:
            inspect_gate.release()

    @app.post("/admin/custom-movie/save")
    def custom_movie_save():
        payload = request.get_json(silent=True)
        token = str(payload.get("token") or "") if isinstance(payload, dict) else ""
        try:
            with drafts_lock:
                draft = drafts.get(token)
                if not draft or time.monotonic() - draft["created"] > 600:
                    raise ValueError("This preview expired or was saved already. Inspect the URL again.")
                candidate, movie_id = draft["candidate"], draft["movie_id"]
                new_id = movie_id or str(uuid.uuid4())
                stamp = now_iso()

                def save(data):
                    catalogue = data.setdefault("source_catalog", {}).setdefault("movies", {})
                    current = catalogue.get(movie_id) if movie_id else None
                    if movie_id and (current is None or fingerprint(current) != draft["before"]):
                        raise ValueError("This movie changed after your preview. Inspect it again before saving.")
                    if any(str(m.get("id")) != movie_id for m in matches(catalogue.values(), candidate)):
                        raise ValueError("This movie was added meanwhile. Reload and update that entry.")
                    if current is None:
                        current = {"id": new_id, "addedAt": stamp, "isNew": True}
                        catalogue[new_id] = current
                    elif current.get("url") != candidate["url"]:
                        current["streamUpdatedAt"] = stamp
                    current.update(copy.deepcopy(candidate))
                    current.update({"streamStatus": "ready", "manualUpdatedAt": stamp})

                data = store().update(save)
                current = data["source_catalog"]["movies"][new_id]
                drafts.pop(token)
            return jsonify(ok=True, message=("Updated: " if movie_id else "Added: ") + current["title"], movie_id=current["id"])
        except ValueError as exc:
            return jsonify(ok=False, message=str(exc)), 409
        except Exception:
            app.logger.exception("Custom movie save failed")
            return jsonify(ok=False, message="Could not save to Firebase. Check the app log."), 500


def install_scanner(namespace):
    """Keep the original scan and append the supplied Telugu-dubbed first page."""
    if namespace.get("_custom_urls_scanner_installed"):
        return
    namespace["_custom_urls_scanner_installed"] = True
    original_discover = namespace["discover_listing_pages"]
    original_group = namespace["_guess_group"]
    dubbed_keys = set()
    domains = namespace["MOVIERULZ_DOMAINS"]
    forex = "https://www.5movierulz.forex"
    namespace["MOVIERULZ_DOMAINS"] = [forex] + [d for d in domains if d.rstrip("/") != forex]

    def discover(session, base_url, page_cache=None):
        urls, cache = original_discover(session, base_url, page_cache)
        movies = list(cache.get("_current_movies", []))
        fresh = getattr(session, "_miniflix_dubbed_page", None)
        if fresh is None:
            fresh = ([], {})
            candidates = list(dict.fromkeys([DUBBED_URL, base_url.rstrip("/") + "/language/telugu-dubbed"]))
            for address in candidates:
                response = namespace["_get"](session, address)
                if response is None or response.status_code != 200:
                    continue
                # Keep the category's cards, excluding the site's unrelated sidebar.
                cards = re.findall(r'<div class="boxed film">(.*?)</div>\s*</li>', response.text, re.DOTALL)
                if not cards:
                    continue
                listing_html = "".join('<div class="boxed film">' + card + '</div></li>' for card in cards)
                class ListingResponse:
                    status_code = 200
                    text = listing_html
                class FetchedPage:
                    def get(self, requested_url, **kwargs):
                        if requested_url != address:
                            raise ValueError("Only this listing's first page is available")
                        return ListingResponse()
                found, found_cache = namespace["extract_movie_links"](FetchedPage(), [address], {})
                if found:
                    fresh = (found, found_cache)
                    break
            session._miniflix_dubbed_page = fresh
        found, found_cache = fresh
        dubbed_keys.update(source_key(m["url"]) for m in found)
        seen = {source_key(m["url"]) for m in movies}
        for movie in found:
            if source_key(movie["url"]) not in seen:
                movies.append(movie)
                seen.add(source_key(movie["url"]))
        cache.update(found_cache)
        if movies:
            cache["_current_movies"] = movies
        urls = list(dict.fromkeys(list(urls) + list(found_cache)))
        print(f"[scraper] Telugu dubbed, first page only: {len(found)} listings")
        if not found:
            print("[warn] Telugu-dubbed source unavailable; existing movies are retained")
        return urls, cache

    def group(movie):
        result = original_group(movie)
        if source_key(movie.get("url")) in dubbed_keys and "Dubbed" not in result:
            return result + " / Dubbed"
        return result

    namespace["discover_listing_pages"] = discover
    namespace["_guess_group"] = group


ADMIN_PANEL = r'''
<section id="custom-movie-panel" class="panel add-panel" style="margin-top:20px">
<h2>Add or update by URL</h2>
<p class="muted">Paste one movie page to look up its name, poster and stream, or enter your own stream / embed link.</p>
<form id="custom-movie-form">
<div class="add-grid">
<label>Action<select id="custom-action"><option value="add">Add a movie</option><option value="update">Update existing movie</option></select></label>
<label>URL type<select id="custom-kind"><option value="page">Movie page</option><option value="direct">Direct stream / embed</option></select></label>
<label id="custom-target-label" class="wide" hidden>Movie to update<select id="custom-target"><option value="">Select a movie…</option>{% for m in movies %}<option value="{{ m.id }}">{{ m.title }}</option>{% endfor %}</select></label>
<label class="wide">Movie URL<input id="custom-url" type="url" required placeholder="https://…"></label>
<label>Movie name <span class="muted">(optional for movie pages)</span><input id="custom-title" maxlength="300" placeholder="Look up automatically"></label>
<label>Poster URL <span class="muted">(optional)</span><input id="custom-poster" type="url" placeholder="https://…"></label>
</div>
<button id="custom-inspect" class="primary" style="margin-top:15px" type="submit">Inspect URL</button>
<p id="custom-message" class="muted" role="status" aria-live="polite"></p>
</form>
<div id="custom-preview" hidden style="border-top:1px solid #253044;padding-top:15px">
<div style="display:flex;gap:15px;align-items:center"><img id="custom-preview-poster" alt="Movie poster" style="width:76px;max-height:114px;object-fit:cover;border-radius:7px" hidden><div><strong id="custom-preview-title"></strong><p id="custom-preview-note" class="muted"></p></div></div>
<details class="link-detail"><summary>View new stream link</summary><code id="custom-preview-link"></code></details>
<button id="custom-save" class="primary" type="button" style="margin-top:14px">Save movie</button>
</div>
</section>
<style>#custom-movie-panel select{display:block;width:100%;padding:11px 12px;margin-top:6px;border:1px solid #344259;border-radius:7px;background:#0d141f;color:white;font-size:14px}#custom-movie-panel button:disabled{opacity:.5;cursor:wait}</style>
<script>
document.addEventListener('DOMContentLoaded',()=>{
 const data={{ movies|tojson }}, byId=new Map(data.map(m=>[String(m.id),m]));
 const el=id=>document.getElementById('custom-'+id), message=text=>{el('message').textContent=text;};
 let token=null, busy=false, revision=0, sourceRevision=0;
 function invalidate(){revision++;token=null;el('preview').hidden=true;}
 async function api(path,body){const response=await fetch('/admin/custom-movie/'+path,{method:'POST',headers:{'Content-Type':'application/json','X-MiniFlix-Action':'url-admin'},body:JSON.stringify(body)});const result=await response.json();if(!response.ok||!result.ok)throw Error(result.message||'Request failed.');return result;}
 function setBusy(value){busy=value;el('inspect').disabled=value;el('save').disabled=value;}
 async function selectMovie(id,refresh){
   const mine=++sourceRevision,m=byId.get(String(id));invalidate();
   if(!m){el('url').value='';return;}
   el('action').value='update';el('target-label').hidden=false;el('target').value=String(id);
   el('kind').value=refresh?'page':'direct';el('title').value=refresh?'':m.title;el('poster').value='';el('url').value=refresh?(m.sourceUrl||''):(m.url||'');
   if(refresh&&!m.sourceUrl){
     try{const r=await fetch('/admin/custom-movie/source/'+encodeURIComponent(id),{cache:'no-store'});const result=await r.json();if(mine!==sourceRevision)return;if(!r.ok||!result.ok)throw Error(result.message);el('url').value=result.source||'';}catch(error){message(error.message);}
   }
   if(mine!==sourceRevision)return;
   el('panel').scrollIntoView({behavior:'smooth',block:'start'});el('url').focus();
   message(refresh?'Check the source URL, then inspect it to refresh the movie.':'Enter the new URL, inspect it, then save.');
 }
 el('form').addEventListener('input',()=>{sourceRevision++;invalidate();});
 el('form').addEventListener('change',invalidate);
 el('action').addEventListener('change',()=>{sourceRevision++;el('target-label').hidden=el('action').value!=='update';el('target').value='';el('url').value='';el('title').value='';el('poster').value='';message('');});
 el('target').addEventListener('change',()=>selectMovie(el('target').value,el('kind').value==='page'));
 el('kind').addEventListener('change',()=>{if(el('action').value==='update'&&el('target').value)selectMovie(el('target').value,el('kind').value==='page');});
 el('form').addEventListener('submit',async event=>{
   event.preventDefault();if(busy)return;invalidate();const mine=revision;
   const id=el('action').value==='update'?el('target').value:'';
   if(el('action').value==='update'&&!id){message('Select the movie to update.');return;}
   setBusy(true);message('Looking up this movie…');
   try{const result=await api('inspect',{movie_id:id,kind:el('kind').value,url:el('url').value,title:el('title').value,poster:el('poster').value});
     if(mine!==revision){message('The form changed. Inspect the updated URL again.');return;}
     token=result.token;el('preview-title').textContent=result.movie.title;el('preview-link').textContent=result.movie.url;
     el('preview-note').textContent=result.operation==='update'?'This will update the selected movie.':'This will add a new movie.';
     const img=el('preview-poster');img.hidden=!result.movie.poster;img.onerror=()=>{img.hidden=true;};if(result.movie.poster)img.src=result.movie.poster;
     el('save').textContent=result.operation==='update'?'Update movie':'Add movie';el('preview').hidden=false;message('Review the result below. Playback has not been verified.');
   }catch(error){message(error.message);}finally{setBusy(false);}
 });
 el('save').addEventListener('click',async()=>{if(busy||!token)return;setBusy(true);try{const result=await api('save',{token});token=null;message(result.message);el('preview').hidden=true;setTimeout(()=>location.reload(),900);}catch(error){message(error.message);setBusy(false);}});
 document.querySelectorAll('.movie-row').forEach(row=>{
   const edit=row.querySelector('a[href^="/admin/edit/"]'),actions=row.querySelector('.actions');if(!edit||!actions)return;
   const id=decodeURIComponent(edit.getAttribute('href').split('/').pop());
   [['Update URL',false],['Refresh source',true]].forEach(([text,refresh])=>{const button=document.createElement('button');button.type='button';button.textContent=text;button.addEventListener('click',()=>selectMovie(id,refresh));actions.insertBefore(button,edit);});
 });
});
</script>
'''
