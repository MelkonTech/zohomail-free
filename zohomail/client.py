"""
Core Zoho Mail client.

Uses Playwright to authenticate and hit Zoho's internal API from within
the browser context. Works on free-tier accounts where IMAP/POP3 are
locked behind paid plans.

Example:
    >>> import asyncio
    >>> from zohomail.client import ZohoMailClient
    >>> client = ZohoMailClient(email="you@example.com", password="secret")
    >>> emails = asyncio.run(client.list_emails(limit=5))
    >>> print(emails[0]["subject"])
"""

import asyncio
import json
import pickle
import re
import ssl
import time
import urllib.error
import urllib.request
import html as html_lib
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse, parse_qs, urlencode

from playwright.async_api import async_playwright

import os
# Lambda only allows writes to /tmp; use it when HOME isn't writable
_default_session_dir = Path("/tmp") if os.environ.get("AWS_LAMBDA_FUNCTION_NAME") else Path.home()
SESSION_FILE = _default_session_dir / ".zohomail_session.pkl"


def _unescape(value: str) -> str:
    """Zoho double-escapes header values in listings ("&lt;a@b&gt;")."""
    return html_lib.unescape(html_lib.unescape(value or "")).strip()


def _first_epoch_ms(row: dict, *keys: str) -> int:
    """First key in `keys` whose value looks like an epoch-ms integer, else 0."""
    for k in keys:
        v = row.get(k)
        if isinstance(v, int):
            return v
        if isinstance(v, str) and v.isdigit():
            return int(v)
    return 0


class ZohoMailError(Exception):
    """Base exception for all zohomail-free errors."""


class SessionExpiredError(ZohoMailError):
    """Raised when the Zoho session expires and re-authentication fails."""


class _HTMLStripper(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, d):
        self.parts.append(d)

    def get_text(self):
        return " ".join(self.parts).strip()


def strip_html(html: str) -> str:
    """Strip HTML tags and return plain text.

    Args:
        html: Raw HTML string.

    Returns:
        Plain text with tags removed and whitespace normalised.
    """
    p = _HTMLStripper()
    p.feed(html)
    return p.get_text()


def _parse_attachments(md: dict) -> list[dict]:
    """Extract attachment metadata from a Zoho message-detail (``mdata``) dict.

    Zoho returns attachments under the ``NEWATT`` key (a list of dicts). Each
    entry has a filename, format, byte size, and the part/attachment ids needed
    to reference it. Inline images are flagged so callers can skip them.

    Returns a list of dicts: ``name``, ``format``, ``size_bytes`` (int),
    ``part_id``, ``attachment_id``, ``inline`` (bool). Empty list if none.
    """
    out = []
    for a in md.get("NEWATT") or []:
        if not isinstance(a, dict):
            continue
        try:
            size = int(a.get("fs") or a.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        out.append({
            "name":          a.get("fn") or a.get("name") or "",
            "format":        a.get("fmt") or "",
            "size_bytes":    size,
            "part_id":       a.get("part") or a.get("p") or "",
            "attachment_id": a.get("id") or a.get("Id") or "",
            "inline":        bool(a.get("inline", False)),
        })
    return out


_AV_MARKER = "ANTIVIRUS_CHECK_INPROGRESS"


def _ssl_context() -> ssl.SSLContext:
    """TLS context for attachment downloads. Verification is never disabled.

    Order: ``SSL_CERT_FILE`` / ``REQUESTS_CA_BUNDLE`` (for TLS-inspecting
    proxies whose root CA is not in the default store), then ``certifi`` if
    installed, then the platform default store.
    """
    for var in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        path = os.environ.get(var)
        if path and Path(path).is_file():
            return ssl.create_default_context(cafile=path)
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def _safe_filename(name: str, fallback: str) -> str:
    """Strip path separators and control characters from an attachment name."""
    name = re.sub(r"[\\/\x00-\x1f]", "_", name or "").strip().strip(".")
    return name or fallback


def _cookie_matches(domain: str, host: str) -> bool:
    """True if a cookie set for ``domain`` is sent to ``host`` (RFC 6265 domain match)."""
    domain = domain.lstrip(".").lower()
    return bool(domain) and (host == domain or host.endswith("." + domain))


def _unique_path(dest_dir: Path, name: str) -> Path:
    """``dest_dir/name``, or ``name (1).ext``, ``name (2).ext`` if taken."""
    path = dest_dir / name
    stem, suffix = path.stem, path.suffix
    n = 1
    while path.exists():
        path = dest_dir / f"{stem} ({n}){suffix}"
        n += 1
    return path


def _http_download(url: str, cookie_header: str, referer: str,
                   retries: int = 8, delay: float = 4.0, sid: str = "") -> bytes:
    """GET ``url`` with session cookies, retrying while Zoho's antivirus scan runs.

    ``sid`` is the web client's session id (``window.zmail._ws.sessionId``),
    sent as the ``sid`` header like the SPA does. Attachments of about 1 MB and
    up answer HTTP 401 with an empty body without it.
    """
    ctx = _ssl_context()
    headers = {
        "Cookie": cookie_header,
        "Referer": referer,
        "Origin": referer.rstrip("/"),
        "User-Agent": "Mozilla/5.0 (zohomail-free)",
    }
    if sid:
        headers["sid"] = sid
    req = urllib.request.Request(url, headers=headers)
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=120, context=ctx) as r:
                data = r.read()
        except urllib.error.HTTPError as e:
            raise ZohoMailError(f"Download failed: HTTP {e.code}") from e
        except urllib.error.URLError as e:
            if isinstance(e.reason, ssl.SSLError):
                raise ZohoMailError(
                    f"TLS verification failed ({e.reason}). Behind a TLS-inspecting "
                    "proxy, point SSL_CERT_FILE at a CA bundle that includes its root."
                ) from e
            raise ZohoMailError(f"Download failed: {e.reason}") from e
        # While scanning, Zoho answers 200 with a small JSON error instead of the file.
        if len(data) < 512 and _AV_MARKER.encode() in data:
            if attempt < retries:
                time.sleep(delay)
                continue
            raise ZohoMailError("Attachment still in antivirus check, try again shortly")
        return data
    raise ZohoMailError("Download failed")  # pragma: no cover


class ZohoMailClient:
    """Async Zoho Mail client for free-tier accounts.

    Authenticates via the Zoho web UI using Playwright, then communicates
    with Zoho's internal JSON API (``ml.do`` / ``md.do``). The session
    cookie is cached at ``~/.zohomail_session.pkl`` and reused on subsequent
    calls. If the session expires the client re-authenticates automatically.

    Args:
        email: Your Zoho Mail address (e.g. ``you@yourdomain.com``).
        password: Your Zoho account login password (not an app password).
        region: Zoho data-centre region — ``"eu"`` (default) or ``"com"``.
        account_id: Internal Zoho account ID. Auto-discovered if omitted.
        folder_id: Internal Zoho inbox folder ID. Auto-discovered if omitted.
        session_file: Path for the session cookie cache. Defaults to
            ``~/.zohomail_session.pkl``.

    Example:
        >>> client = ZohoMailClient(
        ...     email="you@yourdomain.com",
        ...     password="your_password",
        ...     region="eu",
        ... )
        >>> emails = asyncio.run(client.list_emails(limit=10))
    """

    def __init__(
        self,
        email: str,
        password: str,
        region: str = "eu",
        account_id: str = "",
        folder_id: str = "",
        session_file: Path | None = None,
    ):
        self.email = email
        self.password = password
        self.region = region.lower()
        self.account_id = account_id
        self.folder_id = folder_id
        self.session_file = session_file or SESSION_FILE
        self._ml_host: str = ""
        self._inbox_data = None

    @property
    def _mail_url(self) -> str:
        return f"https://mail.zoho.{'eu' if self.region == 'eu' else 'com'}"

    @property
    def _accounts_url(self) -> str:
        return f"https://accounts.zoho.{'eu' if self.region == 'eu' else 'com'}"

    # ── internal ──────────────────────────────────────────────────────────────

    async def _make_context(self, p):
        browser = await p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-gpu-sandbox",
                "--single-process",
                "--no-zygote",
                "--use-gl=swiftshader-webgl",
                "--disable-software-rasterizer",
                "--disable-accelerated-2d-canvas",
                "--disable-webgl",
            ],
        )
        ctx = await browser.new_context()
        if self.session_file.exists():
            try:
                cookies = pickle.loads(self.session_file.read_bytes())
                await ctx.add_cookies(cookies)
            except Exception:
                pass
        return browser, ctx

    async def _login(self, page, ctx):
        await page.goto(f"{self._accounts_url}/signin?servicename=ZohoMail")
        await page.wait_for_load_state("domcontentloaded")
        await page.fill("#login_id", self.email)
        await page.click("#nextbtn")
        await page.wait_for_timeout(2000)
        await page.fill("#password", self.password)
        await page.click("#nextbtn")
        await page.wait_for_timeout(4000)
        if "announcement" in page.url or "tfa-banner" in page.url:
            for btn in ["Continue", "I Understand", "Proceed", "OK", "Allow", "Confirm"]:
                try:
                    await page.click(f"text={btn}", timeout=2000)
                    await page.wait_for_timeout(3000)
                    break
                except Exception:
                    pass
        if "/signin" in page.url and "signin-block" not in page.url:
            raise ZohoMailError("Login failed — check ZOHO_EMAIL and ZOHO_PASSWORD")
        cookies = await ctx.cookies()
        self.session_file.write_bytes(pickle.dumps(cookies))

    async def _get_page(self, p):
        browser, ctx = await self._make_context(p)
        page = await ctx.new_page()
        self._inbox_data = None

        async def on_response(res):
            if "ml.do" in res.url:
                parsed = urlparse(res.url)
                qs = parse_qs(parsed.query)
                self.account_id = self.account_id or (qs.get("accId") or [""])[0]
                self.folder_id  = self.folder_id  or (qs.get("folId") or [""])[0]
                self._ml_host   = parsed.netloc
                try:
                    self._inbox_data = await res.json()
                except Exception:
                    pass

        page.on("response", on_response)

        async def _goto_mail(ml_timeout=180.0):
            # The mail SPA fires the listing call (ml.do) long after
            # domcontentloaded, and this browser runs --single-process, so the
            # whole app boots on one thread. Deep-link the inbox route (the bare
            # /zm/ shell often sits idle) and wait on _ml_host, which
            # on_response sets when the call actually goes out.
            try:
                await page.goto(
                    f"{self._mail_url}/zm/#mail/folder/inbox",
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
            except Exception:
                pass
            deadline = time.monotonic() + ml_timeout
            while not self._ml_host and time.monotonic() < deadline:
                if "/signin" in page.url or "accounts.zoho" in page.url:
                    return  # session is gone; the caller re-logins
                await page.wait_for_timeout(500)

        if not self.session_file.exists():
            # No cached session — go straight to login, skip the mail probe
            await self._login(page, ctx)

        await _goto_mail()

        if "/signin" in page.url or "accounts.zoho" in page.url:
            # Cached session expired — clear and re-login
            if self.session_file.exists():
                self.session_file.unlink()
            await self._login(page, ctx)
            self._inbox_data = None
            await _goto_mail()

        # A cold boot occasionally never fires ml.do (seen 2026-11-16 with the
        # 180 s wait): reload the route once; the warm cache boots faster.
        if not self._ml_host and not ("/signin" in page.url or "accounts.zoho" in page.url):
            try:
                await page.reload(wait_until="domcontentloaded", timeout=30000)
            except Exception:
                pass
            deadline = time.monotonic() + 180.0
            while not self._ml_host and time.monotonic() < deadline:
                await page.wait_for_timeout(500)

        if not self._ml_host:
            raise ZohoMailError(
                "Could not discover Zoho API host. "
                "The page may not have loaded correctly."
            )

        return browser, page

    async def _fetch(self, page, url: str, params: dict):
        qs = "&".join(f"{k}={v}" for k, v in params.items())
        full = f"{url}?{qs}"
        result = await page.evaluate(f"""async () => {{
            const r = await fetch({json.dumps(full)}, {{credentials: 'include'}});
            if (!r.ok) throw new Error('HTTP ' + r.status);
            return await r.text();
        }}""")
        if not result:
            raise ZohoMailError(f"Empty response from {url}")
        try:
            return json.loads(result)
        except json.JSONDecodeError:
            raise ZohoMailError(f"Unexpected response from Zoho API: {result[:200]}")

    def _ml_url(self) -> str:
        if not self._ml_host:
            raise ZohoMailError("API host not yet discovered — call list_emails first")
        return f"https://{self._ml_host}/zm/ml.do"

    def _md_url(self) -> str:
        if not self._ml_host:
            raise ZohoMailError("API host not yet discovered — call list_emails first")
        return f"https://{self._ml_host}/zm/md.do"

    # ── public API ────────────────────────────────────────────────────────────


    async def _resolve_folder(self, page, folder: str | None) -> str:
        """Map a folder name ("Inbox", "Sent", "Drafts", "Spam"...) to its folId.

        Zoho's SPA keeps the tree at window.zmail.folTree[0] keyed by folId,
        each entry carrying the display name in FN. None/"" keeps the inbox id
        discovered at page load, so existing callers are unchanged."""
        if not folder or folder.lower() == "inbox":
            return self.folder_id
        fid = await page.evaluate(
            """(name) => {
                const t = (window.zmail && window.zmail.folTree && window.zmail.folTree[0]) || {};
                const want = name.toLowerCase();
                for (const k of Object.keys(t)) {
                    const fn = String((t[k] && t[k].FN) || "").toLowerCase();
                    if (fn === want || fn === want + " items" || fn === want + " mail") return k;
                }
                return "";
            }""", folder)
        if not fid:
            raise ZohoMailError(f"folder not found in Zoho folder tree: {folder!r}")
        return fid

    async def list_emails(self, limit: int = 10, folder: str | None = None,
                          conversations: bool = False) -> list[dict]:
        """List the most recent inbox messages.

        Authenticates if needed, then returns a list of email summaries
        sorted newest-first. The inbox data is captured from network traffic
        during page load, so no extra API call is made.

        Args:
            limit: Maximum number of messages to return. Defaults to ``10``,
                max ``50``.

        Returns:
            A list of dicts, each containing:

            - ``id`` (*str*) — Zoho message ID, used with :meth:`read_email`.
            - ``from`` (*str*) — Sender email address.
            - ``subject`` (*str*) — Message subject.
            - ``time_ms`` (*int*) — Epoch ms. For a message that belongs to a
                thread Zoho reports the thread's last activity here, not the
                message's own time, so treat it as approximate and read the
                message for its true ``Date`` header.
            - ``to`` (*str*) — Recipient, useful in Sent.
            - ``unread`` (*bool*) — ``True`` if the message is unread.

        Raises:
            ZohoMailError: If authentication or the API call fails.

        Example:
            >>> emails = asyncio.run(client.list_emails(limit=5))
            >>> for e in emails:
            ...     print(e["subject"], "-", e["from"])
        """
        async with async_playwright() as p:
            browser, page = await self._get_page(p)
            try:
                # Never reuse the page-load capture here: the SPA fires several
                # ml.do calls and the last one may be a different view (Unread,
                # a smart folder), which silently returns a stale/partial inbox.
                # Always ask for the range we actually want, newest first.
                fol_id = await self._resolve_folder(page, folder)
                # folderSpec 0 lists every individual message; 2 is Zoho's
                # conversation view, where a reply of ours is folded into the
                # thread row and its sender/subject are the counterparty's. That
                # view silently hides sent replies, so it is not the default.
                data = await self._fetch(page, self._ml_url(), {
                    "xhr": int(time.time() * 1000), "mode": "listing",
                    "accId": self.account_id, "from": 1, "to": limit,
                    "summary": "true", "sortBy": "date", "sortOrder": "false",
                    "folderSpec": 2 if conversations else 0, "folId": fol_id,
                })
                msgs = [m for m in data[1] if isinstance(m, dict) and "M" in m]
                return [
                    {
                        "id":      m["M"],
                        "from":    m.get("F", ""),
                        "subject": m.get("SB", ""),
                        # LTIME is the message's own time for a standalone
                        # message, but the thread's last activity for one that
                        # belongs to a thread. Approximate by design; read_email
                        # returns the true Date header.
                        "time_ms": _first_epoch_ms(m, "LTIME", "R", "ST"),
                        "unread":  m.get("RS", 1) != 1,
                        # TOADDR is the recipient; T is the thread id and is
                        # not an address, so it must never be used as a fallback.
                        "to":      _unescape(m.get("TOADDR") or m.get("TO") or ""),
                    }
                    for m in msgs[:limit]
                ]
            finally:
                await browser.close()

    async def read_email(self, msg_id: str, folder: str | None = None) -> dict:
        """Read the full content of a single email.

        Fetches the complete message including HTML body, sender details,
        and threading headers needed for replies.

        Args:
            msg_id: The Zoho message ID (``id`` field from :meth:`list_emails`).

        Returns:
            A dict containing:

            - ``id`` (*str*) — Zoho message ID.
            - ``from`` (*str*) — Sender email address.
            - ``reply_to`` (*str*) — Address to send replies to.
            - ``to`` (*str*) — Recipient address.
            - ``date`` (*str*) — Human-readable sent date.
            - ``subject`` (*str*) — Message subject.
            - ``message_id`` (*str*) — RFC 2822 Message-ID for threading.
            - ``body`` (*str*) — Plain-text body (stripped from HTML).
            - ``body_html`` (*str*) — Raw HTML body.
            - ``attachments`` (*list[dict]*) — One entry per attachment with
                ``name``, ``format``, ``size_bytes``, ``part_id``,
                ``attachment_id``, and ``inline``. Empty list if none.

        Raises:
            ZohoMailError: If authentication or the API call fails.

        Example:
            >>> email = asyncio.run(client.read_email("1782000221530004400"))
            >>> print(email["body"])
        """
        async with async_playwright() as p:
            browser, page = await self._get_page(p)
            try:
                return await self._read_in_page(page, msg_id, folder)
            finally:
                await browser.close()

    async def _read_in_page(self, page, msg_id: str, folder: str | None) -> dict:
        fol_id = await self._resolve_folder(page, folder)
        inbox = await self._fetch(page, self._ml_url(), {
            "xhr": int(time.time() * 1000), "mode": "listing",
            "accId": self.account_id, "from": 1, "to": 50,
            "summary": "true", "sortBy": "date", "sortOrder": "false",
            "folderSpec": 0, "folId": fol_id,
        })
        row = next(
            (m for m in inbox[1] if isinstance(m, dict) and m.get("M") == msg_id),
            {},
        )
        mail_id = row.get("MAILID", "")
        data = await self._fetch(page, self._md_url(), {
            "xhr": int(time.time() * 1000), "accId": self.account_id,
            "summary": "true", "msgId": msg_id, "vfc": "false",
            "split": "true", "folId": fol_id, "mailId": mail_id,
        })
        md = data[1]["mdata"]
        html = md.get("CONTENT", "")
        return {
            "id":          msg_id,
            "from":        html_lib.unescape(md.get("FROM", "")),
            "reply_to":    html_lib.unescape(md.get("REPLYTO") or md.get("FROM", "")),
            "to":          html_lib.unescape(md.get("DELIVEREDTO", "")),
            "date":        md.get("SENTTIME", ""),
            # md.do returns SB empty for some messages; the listing row has it.
            "subject":     html_lib.unescape(md.get("SB") or row.get("SB", "")),
            "message_id":  md.get("MAILID", ""),
            "body":        strip_html(html) if html else "",
            "body_html":   html,
            "attachments": _parse_attachments(md),
        }

    async def download_attachments(self, msg_id: str, dest_dir: str | Path, folder: str | None = None,
                                   include_inline: bool = False) -> list[Path]:
        """Download a message's attachments into ``dest_dir``.

        Metadata and session cookies are collected inside the browser, the
        browser is closed, and the files are then fetched over plain HTTP with
        those cookies (Chromium runs ``--single-process``, which breaks
        in-browser request APIs). TLS is always verified; see ``_ssl_context``
        for how the CA bundle is chosen.

        Args:
            msg_id: Zoho message ID.
            dest_dir: Directory to save into (created if missing).
            folder: Folder the message lives in (default Inbox).
            include_inline: Also download inline images. Skipped by default.

        Returns:
            Saved file paths. Files keep their names; duplicates get
            `` (1)``, `` (2)`` suffixes. Empty list if there is nothing to save.

        Raises:
            ZohoMailError: On auth, API, TLS or download failure, or if a
                downloaded file's size differs from Zoho's metadata.
        """
        async with async_playwright() as p:
            browser, page = await self._get_page(p)
            try:
                msg = await self._read_in_page(page, msg_id, folder)
                cookies = await page.context.cookies()
                sid = ""
                # The SPA sets its session id a little after the listing call;
                # reading it too early gives "" and large files answer HTTP 401.
                for _ in range(180):
                    try:
                        sid = await page.evaluate(
                            "() => (window.zmail && window.zmail._ws "
                            "&& window.zmail._ws.sessionId) || ''")
                    except Exception:
                        sid = ""
                    if sid:
                        break
                    await page.wait_for_timeout(500)
            finally:
                await browser.close()

        atts = [a for a in msg["attachments"]
                if a["attachment_id"] and (include_inline or not a["inline"])]
        if not atts:
            return []
        if not sid:
            # Verified 2026-12-02: without the sid header Zoho answers HTTP 401
            # even for a 73 KB file, so fail with the real cause.
            raise ZohoMailError(
                "Web client session id (sid) not available after 90 s; "
                "downloads need it. Try again.")

        dest = Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        tld = "eu" if self.region == "eu" else "com"
        # Only cookies a browser would send to the download host. Sending the
        # mail.zoho / accounts.zoho host cookies too makes it answer HTTP 401.
        host = f"zmdownload-accl.zoho.{tld}"
        cookie_header = "; ".join(
            f"{c['name']}={c['value']}" for c in cookies
            if _cookie_matches(c.get("domain", ""), host)
        )
        saved: list[Path] = []
        for i, a in enumerate(atts, 1):
            qs = urlencode({
                "pd": f"mail.zoho.{tld}", "entityType": 1, "entityId": msg_id,
                "attachId": a["attachment_id"], "accId": self.account_id,
                "checkOffline": "true",
            })
            url = f"https://{host}/normalDownload?{qs}"
            data = await asyncio.to_thread(
                _http_download, url, cookie_header, self._mail_url + "/",
                sid=sid or "")
            if a["size_bytes"] and len(data) != a["size_bytes"]:
                raise ZohoMailError(
                    f"Size mismatch for {a['name']!r}: got {len(data)} bytes, "
                    f"Zoho metadata says {a['size_bytes']}")
            path = _unique_path(dest, _safe_filename(a["name"], f"attachment-{i}"))
            path.write_bytes(data)
            saved.append(path)
        return saved

    async def get_thread_info(self, msg_id: str) -> dict:
        """Return the minimal headers needed to reply to a message.

        A lightweight alternative to :meth:`read_email` when you only need
        to send a reply and don't need the body.

        Args:
            msg_id: The Zoho message ID.

        Returns:
            A dict with ``reply_to``, ``subject``, and ``message_id`` keys.

        Raises:
            ZohoMailError: If authentication or the API call fails.
        """
        email = await self.read_email(msg_id)
        return {
            "reply_to":   email["reply_to"],
            "subject":    email["subject"],
            "message_id": email["message_id"],
        }
