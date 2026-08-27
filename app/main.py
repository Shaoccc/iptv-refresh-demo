import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from playwright.async_api import Browser, BrowserContext, Page, Playwright, async_playwright


DEFAULT_SOURCE_URL = "https://iptv.cqshushu.com/index.php?t=all&province=tj&limit=6"
M3U_URL_PATTERN = re.compile(r"copyToClipboard\(['\"]([^'\"]+format=m3u[^'\"]*)['\"]\)")


class VerificationRequiredError(RuntimeError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_https(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme == "http":
        parts = parts._replace(scheme="https")
    return urlunsplit(parts)


def extract_m3u_url(onclick: str) -> str:
    match = M3U_URL_PATTERN.search(onclick or "")
    if not match:
        raise ValueError("M3U interface URL was not found on the channel page")
    return normalize_https(match.group(1).replace("&amp;", "&"))


def resolve_m3u_url(clipboard_text: str, onclick: str) -> str:
    copied = (clipboard_text or "").strip().replace("&amp;", "&")
    if "format=m3u" in copied and copied.startswith(("http://", "https://")):
        return normalize_https(copied)
    return extract_m3u_url(onclick)


def validate_playlist(content: bytes) -> None:
    text = content.decode("utf-8-sig", errors="replace")
    if not text.lstrip().startswith("#EXTM3U") or "#EXTINF" not in text:
        raise ValueError("Upstream response is not a valid M3U playlist")


@dataclass(frozen=True)
class Settings:
    source_url: str
    refresh_interval_minutes: int
    page_timeout_seconds: int
    data_dir: Path
    history_limit: int = 100

    @classmethod
    def from_env(cls) -> "Settings":
        interval = int(os.getenv("REFRESH_INTERVAL_MINUTES", "360"))
        timeout = int(os.getenv("PAGE_TIMEOUT_SECONDS", "60"))
        history_limit = int(os.getenv("HISTORY_LIMIT", "100"))
        if interval < 1:
            raise ValueError("REFRESH_INTERVAL_MINUTES must be at least 1")
        if timeout < 10:
            raise ValueError("PAGE_TIMEOUT_SECONDS must be at least 10")
        if history_limit < 1:
            raise ValueError("HISTORY_LIMIT must be at least 1")
        return cls(
            source_url=os.getenv("SOURCE_URL", DEFAULT_SOURCE_URL),
            refresh_interval_minutes=interval,
            page_timeout_seconds=timeout,
            data_dir=Path(os.getenv("DATA_DIR", "/data")),
            history_limit=history_limit,
        )


@dataclass
class RefreshState:
    status: str = "never_run"
    last_attempt_at: str | None = None
    last_success_at: str | None = None
    last_error: str | None = None
    selected_ip: str | None = None
    selected_type: str | None = None
    upstream_m3u_url: str | None = None
    channel_count: int | None = None


class RefreshService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.playlist_path = settings.data_dir / "playlist.m3u"
        self.state_path = settings.data_dir / "status.json"
        self.history_path = settings.data_dir / "history.json"
        self.state = self._load_state()
        self.history = self._load_history()
        self._backfill_history_from_state()
        self.lock = asyncio.Lock()
        self.playwright: Playwright | None = None
        self.browser: Browser | None = None
        self.context: BrowserContext | None = None
        self.manual_page: Page | None = None

    def _load_state(self) -> RefreshState:
        if not self.state_path.exists():
            return RefreshState()
        try:
            saved = json.loads(self.state_path.read_text(encoding="utf-8"))
            allowed = RefreshState.__dataclass_fields__.keys()
            return RefreshState(**{key: saved[key] for key in allowed if key in saved})
        except (OSError, ValueError, TypeError):
            return RefreshState(status="cache_state_invalid")

    def _write_state(self) -> None:
        temporary = self.state_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(asdict(self.state), ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.state_path)

    def _load_history(self) -> list[dict[str, Any]]:
        if not self.history_path.exists():
            return []
        try:
            saved = json.loads(self.history_path.read_text(encoding="utf-8"))
            if not isinstance(saved, list):
                return []
            valid = [item for item in saved if isinstance(item, dict) and isinstance(item.get("upstream_m3u_url"), str)]
            valid.sort(key=lambda item: str(item.get("last_success_at", "")), reverse=True)
            return valid[: self.settings.history_limit]
        except (OSError, ValueError, TypeError):
            return []

    def _write_history(self) -> None:
        temporary = self.history_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(self.history, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.history_path)

    def _backfill_history_from_state(self) -> None:
        url = self.state.upstream_m3u_url
        timestamp = self.state.last_success_at
        if not url or not timestamp or any(item["upstream_m3u_url"] == url for item in self.history):
            return
        self.history.insert(
            0,
            {
                "upstream_m3u_url": url,
                "first_seen_at": timestamp,
                "last_success_at": timestamp,
                "success_count": 1,
                "selected_ip": self.state.selected_ip,
                "selected_type": self.state.selected_type,
                "channel_count": self.state.channel_count,
            },
        )
        self.history = self.history[: self.settings.history_limit]
        self._write_history()

    def _record_history(self, result: dict[str, Any], timestamp: str) -> None:
        url = result["upstream_m3u_url"]
        existing = next((item for item in self.history if item["upstream_m3u_url"] == url), None)
        if existing:
            self.history.remove(existing)
            existing.update(
                {
                    "last_success_at": timestamp,
                    "success_count": int(existing.get("success_count", 0)) + 1,
                    "selected_ip": result["selected_ip"],
                    "selected_type": result["selected_type"],
                    "channel_count": result["channel_count"],
                }
            )
            entry = existing
        else:
            entry = {
                "upstream_m3u_url": url,
                "first_seen_at": timestamp,
                "last_success_at": timestamp,
                "success_count": 1,
                "selected_ip": result["selected_ip"],
                "selected_type": result["selected_type"],
                "channel_count": result["channel_count"],
            }
        self.history.insert(0, entry)
        self.history = self.history[: self.settings.history_limit]
        self._write_history()

    def public_history(self) -> dict[str, Any]:
        return {
            "items": [dict(item) for item in self.history],
            "count": len(self.history),
            "limit": self.settings.history_limit,
        }

    def public_status(self) -> dict[str, Any]:
        return {
            **asdict(self.state),
            "refresh_interval_minutes": self.settings.refresh_interval_minutes,
            "source_url": self.settings.source_url,
            "playlist_ready": self.playlist_path.exists(),
            "refresh_in_progress": self.lock.locked(),
            "history_count": len(self.history),
            "history_limit": self.settings.history_limit,
            "manual_verification_url": "http://127.0.0.1:6080/vnc.html",
        }

    async def start(self) -> None:
        self.playwright = await async_playwright().start()
        await self._open_context()

    async def stop(self) -> None:
        if self.browser:
            await self.browser.close()
            self.browser = None
            self.context = None
        if self.playwright:
            await self.playwright.stop()
            self.playwright = None

    async def _open_context(self) -> None:
        if not self.playwright:
            raise RuntimeError("Browser runtime has not started")
        cdp_url = os.getenv("CHROMIUM_CDP_URL", "http://127.0.0.1:9222")
        last_error: Exception | None = None
        for _ in range(30):
            try:
                self.browser = await self.playwright.chromium.connect_over_cdp(cdp_url, timeout=2_000)
                if not self.browser.contexts:
                    raise RuntimeError("Chromium did not expose its default browser context")
                self.context = self.browser.contexts[0]
                return
            except Exception as exc:
                last_error = exc
                await asyncio.sleep(1)
        raise RuntimeError(f"Could not connect to normal Chromium at {cdp_url}: {last_error}")

    async def _new_page(self) -> Page:
        if not self.context:
            await self._open_context()
        assert self.context is not None
        if self.manual_page and not self.manual_page.is_closed():
            page = self.manual_page
            self.manual_page = None
        else:
            page = await self.context.new_page()
            page.on("popup", lambda popup: asyncio.create_task(popup.close()))

        for extra_page in self.context.pages:
            if extra_page != page and not extra_page.is_closed():
                await extra_page.close()
        return page

    async def refresh(self) -> dict[str, Any]:
        if self.lock.locked():
            return self.public_status()

        async with self.lock:
            self.state.status = "refreshing"
            self.state.last_attempt_at = utc_now()
            self.state.last_error = None
            self._write_state()

            try:
                result = await self._fetch_playlist()
                temporary = self.playlist_path.with_suffix(".m3u.tmp")
                temporary.write_bytes(result["content"])
                temporary.replace(self.playlist_path)

                self.state.status = "ok"
                self.state.last_success_at = utc_now()
                self.state.selected_ip = result["selected_ip"]
                self.state.selected_type = result["selected_type"]
                self.state.upstream_m3u_url = result["upstream_m3u_url"]
                self.state.channel_count = result["channel_count"]
                assert self.state.last_success_at is not None
                self._record_history(result, self.state.last_success_at)
            except VerificationRequiredError as exc:
                self.state.status = "verification_required"
                self.state.last_error = str(exc)
            except Exception as exc:
                self.state.status = "error"
                self.state.last_error = f"{type(exc).__name__}: {exc}"
            finally:
                self._write_state()

        return self.public_status()

    async def _wait_for_listing(self, page: Page) -> None:
        timeout_ms = self.settings.page_timeout_seconds * 1000

        async def wait_until_visible() -> None:
            try:
                await page.locator("a.ip-link").first.wait_for(state="visible", timeout=timeout_ms)
            except Exception as exc:
                body = (await page.locator("body").inner_text())[:500]
                if "not a robot" in body.lower() or "安全验证" in body:
                    raise VerificationRequiredError(
                        "Site security verification is waiting for manual browser access at http://127.0.0.1:6080/vnc.html"
                    ) from exc
                raise VerificationRequiredError(
                    "IP source list did not become available; inspect the retained browser at http://127.0.0.1:6080/vnc.html"
                ) from exc

        await page.goto(self.settings.source_url, wait_until="domcontentloaded", timeout=timeout_ms)
        await wait_until_visible()

        if page.url != self.settings.source_url:
            await page.goto(self.settings.source_url, wait_until="domcontentloaded", timeout=timeout_ms)
            await wait_until_visible()

    async def _select_source(self, page: Page) -> tuple[str, str, int]:
        rows = await page.locator("table tbody tr").all()
        for row in rows:
            link = row.locator("a.ip-link")
            if await link.count() != 1:
                continue
            cells = await row.locator("td").all()
            if len(cells) < 3:
                continue
            count_text = (await cells[1].inner_text()).strip()
            if not count_text.isdigit() or int(count_text) < 1:
                continue

            selected_ip = (await link.inner_text()).strip()
            onclick = await link.get_attribute("onclick") or ""
            type_match = re.search(r"gotoIP\([^,]+,\s*['\"]([^'\"]+)['\"]\)", onclick)
            selected_type = type_match.group(1) if type_match else "unknown"
            await link.click()
            return selected_ip, selected_type, int(count_text)

        raise RuntimeError("No source with channels was found on the listing page")

    async def _fetch_playlist(self) -> dict[str, Any]:
        page = await self._new_page()
        timeout_ms = self.settings.page_timeout_seconds * 1000
        try:
            await self._wait_for_listing(page)
            selected_ip, selected_type, channel_count = await self._select_source(page)
            await page.wait_for_url(re.compile(r"[?&]p="), timeout=timeout_ms)

            channel_link = page.locator("a[href*='?s=']")
            try:
                await channel_link.first.wait_for(state="visible", timeout=timeout_ms)
            except Exception as exc:
                raise RuntimeError("Channel-list link was not found on the source detail page") from exc
            if await channel_link.count() < 1:
                raise RuntimeError("Channel-list link was not found on the source detail page")
            await channel_link.first.click()
            await page.locator("a[onclick*='format=m3u']").wait_for(state="visible", timeout=timeout_ms)

            interface_link = page.locator("a[onclick*='format=m3u']")
            if await interface_link.count() != 1:
                raise RuntimeError("M3U interface button was not uniquely identified")
            onclick = await interface_link.get_attribute("onclick") or ""
            clipboard_text = ""
            try:
                assert self.context is not None
                await self.context.grant_permissions(
                    ["clipboard-read", "clipboard-write"],
                    origin="https://iptv.cqshushu.com",
                )
            except Exception:
                pass
            await interface_link.click()
            try:
                clipboard_text = await page.evaluate("navigator.clipboard.readText()")
            except Exception:
                # Older Chromium builds may not expose a readable headless clipboard,
                # so the same clicked button value is the fallback.
                pass
            upstream_url = resolve_m3u_url(clipboard_text, onclick)

            assert self.context is not None
            response = await self.context.request.get(upstream_url, timeout=timeout_ms)
            content = await response.body()
            if not response.ok:
                raise RuntimeError(f"M3U interface returned HTTP {response.status}")
            validate_playlist(content)

            result = {
                "content": content,
                "selected_ip": selected_ip,
                "selected_type": selected_type,
                "upstream_m3u_url": upstream_url,
                "channel_count": channel_count,
            }
            self.manual_page = page
            return result
        except VerificationRequiredError:
            self.manual_page = page
            await page.bring_to_front()
            raise
        except Exception:
            self.manual_page = page
            await page.bring_to_front()
            raise


settings = Settings.from_env()
service = RefreshService(settings)


async def scheduler() -> None:
    while True:
        await service.refresh()
        await asyncio.sleep(settings.refresh_interval_minutes * 60)


@asynccontextmanager
async def lifespan(_: FastAPI):
    await service.start()
    task = asyncio.create_task(scheduler())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await service.stop()


app = FastAPI(title="IPTV Refresh Service", lifespan=lifespan)


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>IPTV 自动刷新</title>
  <style>
    body{font-family:system-ui,sans-serif;max-width:760px;margin:40px auto;padding:0 20px;background:#f6f7fb;color:#1d2433}
    main{background:#fff;border-radius:16px;padding:24px;box-shadow:0 8px 30px #1d243314}
    code{word-break:break-all;background:#eef1f6;padding:3px 6px;border-radius:5px}button{padding:10px 16px;border:0;border-radius:8px;background:#1867c0;color:#fff;cursor:pointer}
    pre{white-space:pre-wrap;background:#111827;color:#d1fae5;padding:16px;border-radius:10px;min-height:200px}.hint{color:#5f6b7a}
    #history{min-height:80px}
  </style>
</head>
<body><main>
  <h1>IPTV 自动刷新</h1>
  <p>APTV 固定订阅地址：<code id="playlist"></code></p>
  <p class="hint">上游地址变化后，只需在 APTV 中刷新当前订阅，无需修改配置地址。</p>
  <p class="hint">若状态为 verification_required，请打开 <a href="http://127.0.0.1:6080/vnc.html" target="_blank">浏览器验证页面</a>，完成验证后再点击刷新。</p>
  <button id="refresh">立即获取最新地址</button>
  <pre id="status">正在读取状态…</pre>
  <h2>&#21382;&#21490; M3U &#22320;&#22336;</h2>
  <pre id="history">Loading...</pre>
</main>
<script>
const statusEl=document.querySelector('#status');
const historyEl=document.querySelector('#history');
async function loadHistory(){const r=await fetch('/api/history');historyEl.textContent=JSON.stringify(await r.json(),null,2)}
document.querySelector('#playlist').textContent=location.origin+'/playlist.m3u';
async function load(){const r=await fetch('/api/status');statusEl.textContent=JSON.stringify(await r.json(),null,2)}
document.querySelector('#refresh').onclick=async()=>{const b=document.querySelector('#refresh');b.disabled=true;b.textContent='刷新中…';try{const r=await fetch('/api/refresh',{method:'POST'});statusEl.textContent=JSON.stringify(await r.json(),null,2)}finally{b.disabled=false;b.textContent='立即获取最新地址'}};
load();loadHistory();setInterval(loadHistory,5000);
</script></body></html>"""


@app.get("/playlist.m3u")
async def playlist() -> FileResponse:
    if not service.playlist_path.exists():
        raise HTTPException(status_code=503, detail="Playlist is not ready; trigger a refresh and check /api/status")
    return FileResponse(
        service.playlist_path,
        media_type="application/vnd.apple.mpegurl",
        filename="playlist.m3u",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/api/status")
async def status() -> JSONResponse:
    return JSONResponse(service.public_status())


@app.get("/api/history")
async def history() -> JSONResponse:
    return JSONResponse(service.public_history())


@app.post("/api/refresh")
async def refresh() -> JSONResponse:
    result = await service.refresh()
    status_code = 200 if result["status"] == "ok" else 409 if result["status"] == "verification_required" else 502
    return JSONResponse(result, status_code=status_code)


@app.get("/healthz")
async def health() -> dict[str, str]:
    return {"status": "ok"}
