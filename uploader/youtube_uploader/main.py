# -*- coding: utf-8 -*-
"""YouTube uploader (browser automation via YouTube Studio).

Unlike the other platforms here, YouTube also offers an official Data API. We deliberately
use browser automation instead, because videos uploaded through an *unaudited* API project
are force-locked to private and cannot be made public without passing Google's compliance
audit (which is impractical for personal/single-channel use). Browser automation has no such
restriction and can publish public videos right away, and it matches the cookie-based pattern
used by every other uploader in this project.

Login is interactive (Google account, no QR code): the browser opens, the user signs in, and
the storage_state is saved. Reuse it afterwards for fully unattended uploads.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import re
import unicodedata
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

from patchright.async_api import Page, Playwright, TimeoutError as BrowserTimeout, async_playwright

from conf import DEBUG_MODE
from uploader.base_video import BaseVideoUploader
from utils.base_social_media import set_init_script
from utils.log import youtube_logger

try:
    # 国内直连 youtube.com 会超时，且 patchright 启的 chromium 不吃系统代理。
    # 在 conf.py 设 YT_PROXY = "http://127.0.0.1:7890"（本地代理端口）即可；不设则不走代理。
    from conf import YT_PROXY
except Exception:
    YT_PROXY = None

STUDIO_URL = "https://studio.youtube.com"
UPLOAD_URL = "https://www.youtube.com/upload"
VISIBILITY = {"public": "PUBLIC", "unlisted": "UNLISTED", "private": "PRIVATE"}
SCHEDULE_TZ = timezone(timedelta(hours=8))
UPLOAD_DIALOG = "ytcp-uploads-dialog tp-yt-paper-dialog#dialog:visible, ytcp-video-uploads-dialog:visible"
VISIBILITY_PANEL = "ytcp-video-visibility-select"
SCHEDULE_LABELS = {"预定", "安排", "排定", "Schedule"}
PUBLISH_LABELS = {"发布", "發佈", "Publish"}
SAVE_LABELS = {"保存", "儲存", "Save"}


def _msg(emoji: str, text: str) -> str:
    return f"{emoji} {text}"


def _build_login_result(success, status, message, account_file, current_url=""):
    return {
        "success": success,
        "status": status,
        "message": message,
        "account_file": str(account_file),
        "current_url": current_url,
    }


async def cookie_auth(account_file) -> bool:
    """登录态是否仍有效：带 cookie 打开 Studio，没被踢到 Google 登录页且进入了频道页即有效。"""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            headless=True, channel="chrome",
            proxy={"server": YT_PROXY} if YT_PROXY else None)
        try:
            context = await browser.new_context(storage_state=account_file)
            context = await set_init_script(context)
            page = await context.new_page()
            await page.goto(STUDIO_URL, wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)
            url = page.url
            if "accounts.google.com" in url or "/signin" in url.lower():
                return False
            return "studio.youtube.com" in url or "/channel/" in url
        except Exception:
            return False
        finally:
            await browser.close()


async def youtube_cookie_gen(account_file, headless: bool = False):
    """交互式登录：开浏览器让用户登录 Google/YouTube，进入频道页后保存 storage_state。"""
    async with async_playwright() as playwright:
        # 登录必须显形，让用户输账号密码/二步验证
        browser = await playwright.chromium.launch(
            headless=False, channel="chrome",
            proxy={"server": YT_PROXY} if YT_PROXY else None)
        context = await browser.new_context()
        context = await set_init_script(context)
        page = await context.new_page()
        await page.goto(STUDIO_URL, wait_until="domcontentloaded")
        youtube_logger.info(_msg("🔐", "请在弹出的浏览器里登录 Google / YouTube 账号，登录后会自动保存"))
        ok = False
        for _ in range(600):  # 最多等 10 分钟
            if "/channel/" in page.url or ("studio.youtube.com" in page.url and "accounts.google.com" not in page.url):
                await page.wait_for_timeout(2000)  # 让 cookie 落定
                ok = True
                break
            await asyncio.sleep(1)
        if ok:
            await context.storage_state(path=account_file)
            youtube_logger.success(_msg("✅", f"YouTube 登录态已保存: {account_file}"))
        else:
            youtube_logger.error(_msg("😵", "等待登录超时，未保存登录态"))
        await browser.close()
        return _build_login_result(ok, "logged_in" if ok else "timeout",
                                   "登录成功" if ok else "登录超时", account_file, page.url)


async def youtube_setup(account_file, handle: bool = False, return_detail: bool = False, headless: bool = False):
    """校验登录态，失效且 handle=True 时拉起交互式登录。"""
    if not Path(account_file).exists() or not await cookie_auth(account_file):
        if not handle:
            result = _build_login_result(False, "cookie_invalid", "登录态不存在或已失效", account_file)
            return result if return_detail else False
        youtube_logger.info(_msg("🥹", "YouTube 登录态不存在或失效，准备打开浏览器登录"))
        result = await youtube_cookie_gen(account_file, headless=headless)
        return result if return_detail else result["success"]
    result = _build_login_result(True, "cookie_valid", "登录态有效", account_file)
    return result if return_detail else True


async def _dismiss_autocomplete(page: Page):
    """关掉 # 话题 / @ 提及 自动补全下拉浮层（会挡住后续“继续/发布”按钮）。

    先 blur 失焦；若浮层仍可见再补一次 Escape——仅在检测到浮层时才按，
    避免在没有浮层时误关掉整个上传对话框。"""
    try:
        await page.evaluate("() => { const a = document.activeElement; if (a && a.blur) a.blur(); }")
    except Exception:
        pass
    try:
        dropdown = page.locator("tp-yt-iron-dropdown:visible")
        if await dropdown.count() > 0:
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(200)
    except Exception:
        pass


async def _fill_editable(page: Page, selector: str, text: str):
    """填 YouTube Studio 的 contenteditable 富文本框（标题/简介），先清空再输入。

    用 fill() 一次性灌入而非逐字 type()：标题/简介里的 # 字符（如 #Shorts）会触发
    YouTube 的话题自动补全下拉浮层；逐字输入会让浮层持续跟随光标弹出、盖住输入框与
    后续“继续/发布”按钮，导致上传流程卡死。fill() 一次性写入不会逐字触发补全。"""
    box = page.locator(selector).first
    await box.wait_for(state="visible", timeout=30000)
    await box.click()
    await page.keyboard.press("Control+A")
    await page.keyboard.press("Delete")
    try:
        await box.fill(text)            # 一次性灌入，不逐字触发 # 话题自动补全
    except Exception:
        await box.type(text, delay=6)   # 个别 contenteditable 不支持 fill 时退回逐字输入
    await page.wait_for_timeout(400)
    await _dismiss_autocomplete(page)   # 收尾关掉可能弹出的补全浮层


async def _click_if_present(page: Page, selector: str, timeout: int = 4000) -> bool:
    try:
        el = page.locator(selector).first
        await el.wait_for(state="visible", timeout=timeout)
        await el.click(timeout=timeout)
        return True
    except Exception:
        return False


async def _wait_upload_complete(page: Page, max_polls: int = 360) -> bool:
    """等网页上传从 X% 跑到 100% 再发布。浏览器上传靠窗口开着才传得完，
    若上传到一半就点发布并关闭浏览器，上传会被掐断卡在中途（如 76%）。
    出现处理、检查或上传完成状态即视为传完。max_polls*5s=30min 上限。"""
    last = ""
    for _ in range(max_polls):
        txt = ""
        for sel in (".progress-label", "span.progress-label", "ytcp-video-upload-progress"):
            loc = page.locator(sel).first
            try:
                if await loc.count():
                    txt = (await loc.inner_text()).strip()
                    if txt:
                        break
            except Exception:
                pass
        if txt:
            if any(k in txt for k in ("处理", "检查", "上传完成", "已上传", "Processing", "complete", "Checks", "Finished")):
                youtube_logger.info(_msg("✅", f"上传完成: {txt[:40]}"))
                return True
            if txt != last:
                youtube_logger.info(_msg("⏳", f"上传中: {txt[:40]}"))
                last = txt
        await page.wait_for_timeout(5000)
    youtube_logger.warning(_msg("⚠️", "等待上传完成超时"))
    return False


def _date_from_label(value):
    value = " ".join(value.split())
    match = re.search(r"(?<!\d)(\d{4})\s*(?:年|[-/])\s*(\d{1,2})\s*(?:月|[-/])\s*(\d{1,2})(?:日|\b)", value)
    if match:
        try:
            return datetime(*map(int, match.groups())).date()
        except ValueError:
            return None
    match = re.search(r"\b([A-Za-z]{3,9}\.? \d{1,2},? \d{4}|\d{1,2} [A-Za-z]{3,9}\.? \d{4})\b", value)
    if match:
        value = match[1].replace(",", "").replace(".", "")
        for fmt in ("%b %d %Y", "%B %d %Y", "%d %b %Y", "%d %B %Y"):
            try:
                return datetime.strptime(value, fmt).date()
            except ValueError:
                continue
    return None


async def _visible_one(locator):
    visible = [item for item in await locator.all() if await item.is_visible()]
    if len(visible) == 1:
        return visible[0]
    return None


async def _time_input(page):
    matches = []
    for item in await page.locator("input:visible").all():
        if re.fullmatch(r"\d{1,2}:\d{2}", (await item.input_value(timeout=1500)).strip()):
            matches.append(item)
    if len(matches) != 1:
        raise RuntimeError(f"时间输入框无法唯一识别（匹配 {len(matches)} 个）")
    return matches[0]


async def _select_calendar_date(page, calendar, target):
    day_selector = ".calendar-day, #calendar-day, [role='gridcell'], [data-date]"
    for _ in range(45):
        days = calendar.locator(day_selector)
        labels = await days.evaluate_all("""items => items.map(item =>
            item.hasAttribute('disabled') || item.getAttribute('aria-disabled') === 'true' ? [] : [
                item.getAttribute('aria-label'), item.getAttribute('data-date'),
                item.getAttribute('title'), item.textContent])""")
        for i, values in enumerate(labels):
            if any(_date_from_label(value) == target for value in values if value) and await days.nth(i).is_visible():
                await days.nth(i).click(timeout=5000)
                return
        # Some Studio versions label the month and show only a day number in each cell.
        month = re.compile(rf"^\s*(?:{target.year}\s*年\s*0?{target.month}\s*月|"
                           rf"{target.strftime('%B')}\s+{target.year}|{target.strftime('%b')}\s+{target.year})\s*$", re.I)
        header = await _visible_one(calendar.locator("#calendar-month-label, .calendar-month-label").filter(has_text=month))
        if header is not None:
            group = header.locator("xpath=..").locator(day_selector).filter(has_text=re.compile(rf"^\s*{target.day}\s*$"))
            day = await _visible_one(group)
            if day is not None and await day.get_attribute("aria-disabled") != "true":
                await day.click(timeout=5000)
                return
        next_button = await _visible_one(calendar.locator("#next-month, [aria-label='Next month'], [aria-label='下个月']"))
        if next_button is not None and await next_button.is_enabled():
            await next_button.click(timeout=3000)
        else:
            box = await calendar.bounding_box()
            if not box:
                break
            await page.mouse.move(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
            await page.mouse.wheel(0, 250)
        await page.wait_for_timeout(180)
    raise RuntimeError(f"日历中未找到完整匹配的日期 {target}")


async def _set_schedule(page, panel, sched):
    date = panel.locator("#datepicker-trigger").first
    async def _date_ready():
        return await date.is_visible()

    if not await _date_ready():
        opener = panel.locator("#second-container-expand-button:visible").first
        await opener.wait_for(state="visible", timeout=8000)
        if not await _date_ready():
            await opener.click(timeout=8000)
    await date.wait_for(state="visible", timeout=8000)

    # Match the visible field by its value because the native input is slotted.
    time_input = await _time_input(page)
    expected_time = sched.strftime("%H:%M")
    await time_input.fill(expected_time, timeout=5000)
    await time_input.press("Tab", timeout=5000)
    await date.click(timeout=5000)
    calendar = page.locator("ytcp-scrollable-calendar:visible").first
    await calendar.wait_for(state="visible", timeout=5000)
    await _select_calendar_date(page, calendar, sched.date())
    if await calendar.is_visible():
        await panel.locator("#visibility-title").first.click(timeout=5000)
    await date.wait_for(state="visible", timeout=5000)
    date_text = (await date.inner_text(timeout=3000)).strip()
    date_label = await date.get_attribute("aria-label") or ""
    time_text = (await (await _time_input(page)).input_value(timeout=3000)).strip()
    youtube_logger.info(f"定时表单回读：日期={date_text!r}，时间={time_text!r}，浏览器时区 UTC+8")
    if sched.date() not in (_date_from_label(date_text), _date_from_label(date_label)):
        raise RuntimeError(f"日期回读不匹配，预期 {sched.date()}，实际 {date_text!r}")
    if time_text.zfill(5) != expected_time:
        raise RuntimeError(f"时间回读不匹配，预期 {expected_time}，实际 {time_text!r}")


def _video_id(href):
    url = urlsplit(urljoin(STUDIO_URL, href))
    if url.hostname == "youtu.be":
        value = url.path.strip("/")
    elif url.hostname in {"youtube.com", "www.youtube.com"} and url.path == "/watch":
        value = parse_qs(url.query).get("v", [""])[0]
    elif url.hostname == "studio.youtube.com":
        match = re.match(r"^/video/([^/]+)(?:/|$)", url.path)
        value = match[1] if match else ""
    else:
        return None
    return value if re.fullmatch(r"[A-Za-z0-9_-]{11}", value) else None


async def _dialog_video_id(dialog):
    for _ in range(12):
        ids = await dialog.locator("ytcp-video-info a#video-link[href]:visible").evaluate_all(
            "links => links.map(link => link.getAttribute('href'))")
        ids = {value for href in ids if (value := _video_id(href))}
        if len(ids) == 1:
            return ids.pop()
        if len(ids) > 1:
            break
        await asyncio.sleep(.5)
    return None


async def _click_action_if_ready(scope, labels, selector="ytcp-button"):
    exact = re.compile(r"^\s*(?:" + "|".join(map(re.escape, sorted(labels))) + r")\s*$", re.I)
    action = await _visible_one(scope.locator(selector).filter(has_text=exact))
    if (action is None or not await action.is_enabled()
            or await action.get_attribute("disabled") is not None
            or await action.get_attribute("aria-disabled") == "true"):
        return False
    label = (await action.inner_text(timeout=2000)).strip()
    if label.casefold() not in {value.casefold() for value in labels}:
        return False
    await action.click(timeout=5000)
    youtube_logger.info(f"已点击提交按钮 {label!r}")
    return True


async def _click_action(dialog, labels):
    for _ in range(20):
        if await _click_action_if_ready(dialog, labels):
            return
        await asyncio.sleep(.5)
    buttons = await dialog.locator("ytcp-button:visible").all_inner_texts()
    raise RuntimeError(f"未找到可用的 {sorted(labels)} 提交按钮，当前按钮={buttons!r}")


async def _confirm_submission(page, labels):
    dialogs = page.locator("ytcp-confirmation-dialog:visible, tp-yt-paper-dialog:visible")
    checks_heading = re.compile(r"我们仍在检查你的内容|We(?:'re| are) still checking your content", re.I)
    acknowledged = {"知道了", "Got it"}
    for _ in range(15):
        # The Studio upload wizard remains open underneath this modal. Only
        # click the acknowledgement inside the matching content-check prompt.
        checks = dialogs.filter(has=page.get_by_text(checks_heading, exact=True))
        if (await _click_action_if_ready(checks, acknowledged)
                or await _click_action_if_ready(checks, acknowledged, "button")):
            return True
        confirmation = page.locator("ytcp-confirmation-dialog:visible")
        if await _click_action_if_ready(confirmation, labels):
            break
        await asyncio.sleep(.4)
    return False


STUDIO_STATES = {
    "已安排": "scheduled", "已排定": "scheduled", "已排定时间": "scheduled",
    "已安排发布": "scheduled", "已安排发布时间": "scheduled", "已预定发布": "scheduled",
    "定时发布": "scheduled", "预定发布": "scheduled", "即将发布": "scheduled",
    "已排程": "scheduled", "預定發布": "scheduled", "即將發布": "scheduled",
    "scheduled": "scheduled", "scheduled to publish": "scheduled", "upcoming": "scheduled",
    "公开": "published", "公開": "published", "public": "published",
    "已发布": "published", "published": "published",
    "草稿": "draft", "draft": "draft",
    "私享": "private", "私密": "private", "private": "private",
    "不公开列出": "unlisted", "不公開": "unlisted", "unlisted": "unlisted",
    "正在检查": "processing", "检查中": "processing", "处理中": "processing",
    "正在处理": "processing", "processing": "processing", "checking": "processing",
    "checks running": "processing", "processing video": "processing",
}


def _normalized_title(value):
    return " ".join(unicodedata.normalize("NFKC", value).split())


async def _read_video_state(page, video_id, title, *, diagnostic=None):
    rows = await page.locator("ytcp-video-row").evaluate_all("""rows => rows.map(row => ({
        title: row.querySelector('#video-title')?.textContent || '',
        hrefs: Array.from(row.querySelectorAll('a[href*="/video/"]'), link => link.getAttribute('href')),
        visibility: Array.from(row.querySelectorAll('.tablecell-visibility'), cell => cell.innerText),
        labels: Array.from(row.querySelectorAll('.tablecell-visibility .label-span'), label => label.innerText),
        draft: Array.from(row.querySelectorAll('button'), button => button.getAttribute('aria-label'))
            .some(label => label === '编辑草稿' || label === 'Edit draft'),
    }))""")
    expected_title = _normalized_title(title)
    matches = []
    for row in rows:
        row['ids'] = {value for href in row['hrefs'] if (value := _video_id(href))}
        row['title_match'] = _normalized_title(row['title']) == expected_title
        if row['title_match'] or video_id in row['ids']:
            matches.append(row)
    title_count = sum(row['title_match'] for row in matches)
    if diagnostic is not None:
        cells = [{"video_ids": sorted(row['ids']), "title_match": row['title_match'],
                  "visibility_raw": row['visibility'], "labels_raw": row['labels']} for row in matches]
        youtube_logger.info(f"Studio 轮询 {diagnostic} url={page.url} list_loaded={bool(rows)} "
                            f"rows={len(rows)} title_matches={title_count} visibility={cells!r}")

    state = "unknown"
    for row in matches:
        text_lines = [line.strip().casefold() for text in row['labels'] for line in text.splitlines()]
        values = {STUDIO_STATES[line] for line in text_lines if line in STUDIO_STATES}
        if not values:
            values = {STUDIO_STATES[line.strip().casefold()] for text in row['visibility'] for line in text.splitlines()
                      if line.strip().casefold() in STUDIO_STATES}
        if video_id in row['ids']:
            if len(values) == 1:
                return values.pop()
            if row['draft']:
                return "draft"
        elif not row['ids'] and row['title_match'] and title_count == 1 and ("draft" in values or row['draft']):
            # Use title-only evidence for diagnosis, never to confirm a submission.
            state = "draft"
    return state


async def _submission_receipt(page, video_id, expected):
    headings = {
        "scheduled": r"已安排好视频发布时间|已排定影片發布時間|Video scheduled|Your video is scheduled",
        "published": r"视频已发布|影片已發布|Video published|Your video is published",
    }
    if expected not in headings:
        return False
    heading = page.get_by_text(re.compile(headings[expected], re.I), exact=True)
    dialogs = page.locator("tp-yt-paper-dialog:visible, [role='dialog']:visible").filter(has=heading)
    for dialog in await dialogs.all():
        hrefs = await dialog.locator("a[href]:visible").evaluate_all("links => links.map(link => link.getAttribute('href'))")
        if video_id in {_video_id(href) for href in hrefs}:
            return True
    return False


async def _read_editor_state(page, video_id, timeout):
    target = f"{STUDIO_URL}/video/{video_id}/edit"
    await page.goto(target, wait_until="domcontentloaded", timeout=timeout)
    if urlsplit(page.url).path != urlsplit(target).path or urlsplit(page.url).hostname != "studio.youtube.com":
        return "unknown"
    visibility = page.locator("#visibility-text:visible").first
    try:
        await visibility.wait_for(timeout=5500)
    except BrowserTimeout:
        pass
    values = await visibility.all_inner_texts()
    draft = await page.get_by_text(re.compile(r"此视频处于草稿状态|This video is a draft", re.I), exact=True).first.is_visible()
    state = STUDIO_STATES.get(values[0].strip().casefold(), "unknown") if values else "draft" if draft else "unknown"
    youtube_logger.info(f"Studio 编辑页交叉核对 url={page.url} video_id={video_id} visibility_raw={values!r} state={state}")
    return state


async def _wait_video_state(context, contents_url, video_id, title, expected, *, source=None,
                            timeout=180, interval=5, retry_draft=False):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    probe = await context.new_page()
    state = "unknown"
    receipt = False
    round_no = 0
    try:
        while loop.time() < deadline:
            round_no += 1
            if source is not None and not source.is_closed() and not receipt:
                receipt = await _submission_receipt(source, video_id, expected)
                if receipt:
                    youtube_logger.info(f"Studio 已确认提交（回执 state={expected}，video_id={video_id}），继续核对内容列表")
            for tab in ("upload", "short"):
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    async with asyncio.timeout(remaining):
                        await probe.goto(f"{contents_url}/{tab}", wait_until="domcontentloaded", timeout=12000)
                        try:
                            await probe.locator("ytcp-video-row #video-title").first.wait_for(timeout=7000)
                        except BrowserTimeout:
                            pass
                        found = await _read_video_state(probe, video_id, title, diagnostic=f"{round_no}/{tab}")
                except (BrowserTimeout, TimeoutError) as exc:
                    youtube_logger.info(f"Studio 轮询 {round_no}/{tab} url={probe.url} list_loaded=False "
                                        f"title_matches=未读取 visibility=未读取 navigation={type(exc).__name__}")
                    continue
                if found == expected or found in {"scheduled", "published"}:
                    return found, receipt
                if found != "unknown":
                    state = found
            remaining = deadline - loop.time()
            if remaining > 0:
                try:
                    async with asyncio.timeout(remaining):
                        found = await _read_editor_state(probe, video_id, timeout=12000)
                except (BrowserTimeout, TimeoutError):
                    found = "unknown"
                if found == expected or found in {"scheduled", "published"}:
                    return found, receipt
                if found != "unknown":
                    state = found
                if found == "draft" and retry_draft and not receipt:
                    return found, receipt
            await asyncio.sleep(min(interval, max(0, deadline - loop.time())))
    finally:
        await probe.close()
    return state, receipt


class StudioStatusTimeout(RuntimeError):
    pass


class YouTubeVideo(BaseVideoUploader):
    def __init__(self, title, file_path, tags, account_file, *,
                 description="", thumbnail_path=None, playlist=None,
                 visibility="public", debug=DEBUG_MODE, headless=False, schedule=None):
        self.title = title
        self.file_path = str(file_path)
        self.tags = tags or []
        self.account_file = str(account_file)
        self.description = description or ""
        self.thumbnail_path = str(thumbnail_path) if thumbnail_path else None
        self.playlist = playlist
        self.visibility = visibility if visibility in VISIBILITY else "public"
        self.debug = debug
        self.headless = headless
        self.schedule = schedule

    async def upload(self, playwright: Playwright) -> None:
        sched = self.schedule
        if isinstance(sched, (int, float)) and sched > 0:
            sched = datetime.fromtimestamp(sched, SCHEDULE_TZ)
        if sched and (not isinstance(sched, datetime) or
                      (sched.replace(tzinfo=SCHEDULE_TZ) if sched.tzinfo is None else sched) <= datetime.now(SCHEDULE_TZ)):
            raise ValueError("YouTube 定时时间须为将来的日期和时间（UTC+8）")
        if sched and sched.tzinfo is not None:
            sched = sched.astimezone(SCHEDULE_TZ)
        browser = await playwright.chromium.launch(
            headless=self.headless, channel="chrome",
            proxy={"server": YT_PROXY} if YT_PROXY else None,
        )
        context = await browser.new_context(
            storage_state=self.account_file,
            timezone_id="Asia/Hong_Kong",
            viewport={"width": 1440, "height": 900},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        )
        context = await set_init_script(context)
        page = await context.new_page()
        page.set_default_timeout(60000)

        youtube_logger.info(_msg("🎬", f"开始上传: {Path(self.file_path).name}"))
        # 先访问 Studio 建立会话，再进上传页；直接开 /upload 有时只会停在内容页
        await page.goto(STUDIO_URL, wait_until="domcontentloaded")
        channel_url = re.compile(r"^https://studio\.youtube\.com/channel/([A-Za-z0-9_-]+)(?:[/?#]|$)")
        try:
            await page.wait_for_url(channel_url, wait_until="domcontentloaded", timeout=25000)
        except BrowserTimeout as exc:
            url = urlsplit(page.url)
            raise RuntimeError(f"未进入已登录的 YouTube Studio 频道（{url.hostname}{url.path}）") from exc
        channel = channel_url.match(page.url)
        contents_url = f"{STUDIO_URL}/channel/{channel[1]}/videos"
        await page.goto(UPLOAD_URL, wait_until="domcontentloaded")
        await page.wait_for_timeout(6000)
        if "accounts.google.com" in page.url or "signin" in page.url.lower():
            await browser.close()
            raise RuntimeError("YouTube 登录态失效，请重新执行 login")

        # 1) 选择视频文件（页面跳转到 Studio 上传页有时较慢，重试一次）
        file_input = page.locator('input[type="file"]').first
        try:
            await file_input.wait_for(state="attached", timeout=30000)
        except Exception:
            await page.goto(UPLOAD_URL, wait_until="domcontentloaded")
            await page.wait_for_timeout(8000)
            file_input = page.locator('input[type="file"]').first
            try:
                await file_input.wait_for(state="attached", timeout=60000)
            except Exception:
                print("[upload-debug] url=", page.url, "fileInputs=", await page.locator('input[type="file"]').count())
                try:
                    await page.screenshot(path=r"F:\Content\GameNPC_story\SleepStory2\.tools\social-auto-upload\_upload_fail.png", full_page=True)
                except Exception:
                    pass
                raise
        await file_input.set_input_files(self.file_path)

        # 2) 等详情对话框（大文件在检查阶段耗时更久，放宽到 15 分钟）
        await page.locator("#title-textarea").wait_for(state="visible", timeout=900000)

        # 3) 标题
        youtube_logger.info(_msg("✍️", "填写标题"))
        await _fill_editable(page, "#title-textarea #textbox", self.title[:100])

        # 4) 简介
        if self.description.strip():
            youtube_logger.info(_msg("✍️", "填写简介"))
            await _fill_editable(page, "#description-textarea #textbox", self.description)

        # 5) 封面（处理到一定进度才允许传，失败不致命）
        if self.thumbnail_path and Path(self.thumbnail_path).exists():
            try:
                thumb_input = page.locator(
                    "#file-loader input[type='file'], ytcp-thumbnail-uploader input[type='file']"
                ).first
                await thumb_input.wait_for(state="attached", timeout=20000)
                await thumb_input.set_input_files(self.thumbnail_path)
                await page.wait_for_timeout(2000)
                youtube_logger.info(_msg("🖼️", "封面已上传"))
            except Exception as exc:
                youtube_logger.warning(_msg("⚠️", f"封面上传跳过（不影响发布）: {exc}"))

        # 6) 加入播放列表（连载/系列追更）。弹窗务必关闭，否则挡住后续步骤。
        if self.playlist:
            try:
                await _click_if_present(
                    page, "#basics ytcp-text-dropdown-trigger, ytcp-video-metadata-playlists ytcp-dropdown-trigger", 8000)
                await page.wait_for_timeout(1200)
                existing = page.locator(
                    f"tp-yt-paper-checkbox:has-text('{self.playlist}'), "
                    f"ytcp-checkbox-group:has-text('{self.playlist}')").first
                if await existing.count():
                    await existing.click()
                else:
                    if await _click_if_present(page, "ytcp-button:has-text('New playlist'), ytcp-button:has-text('创建播放列表')", 4000):
                        await page.wait_for_timeout(800)
                        await _click_if_present(page, "tp-yt-paper-item:has-text('New playlist'), tp-yt-paper-item:has-text('新建播放列表')", 3000)
                        title_box = page.locator("ytcp-playlist-metadata-editor #textbox, #create-playlist-form #textbox").first
                        if await title_box.count():
                            await title_box.click()
                            await title_box.type(self.playlist, delay=6)
                            await _click_if_present(page, "ytcp-button#create-button, tp-yt-paper-dialog ytcp-button:has-text('Create'), tp-yt-paper-dialog ytcp-button:has-text('创建')", 4000)
            except Exception as exc:
                youtube_logger.warning(_msg("⚠️", f"播放列表处理跳过（不影响发布）: {exc}"))
            finally:
                await _click_if_present(page, "ytcp-playlist-dialog #save-button, ytcp-button:has-text('Done'), ytcp-button:has-text('完成')", 3000)
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(600)

        # 7) 受众：非儿童向（必填）
        if not await _click_if_present(page, "tp-yt-paper-radio-button[name='VIDEO_MADE_FOR_KIDS_NOT_MFK']", 10000):
            await _click_if_present(page, "tp-yt-paper-radio-button:has-text('not made for kids'), tp-yt-paper-radio-button:has-text('不是面向儿童')", 6000)

        # 8) 标签（“显示更多”里）
        if self.tags:
            try:
                await _click_if_present(page, "#toggle-button", 6000)
                await page.wait_for_timeout(800)
                tag_input = page.locator("#tags-container #text-input, ytcp-form-input-container#tags-container input").first
                await tag_input.click()
                await tag_input.type(",".join(self.tags)[:500] + ",", delay=4)
            except Exception as exc:
                youtube_logger.warning(_msg("⚠️", f"标签填写跳过（不影响发布）: {exc}"))

        # The schedule card can hide all three visibility radios.
        for _ in range(5):
            if await page.locator(UPLOAD_DIALOG).locator(VISIBILITY_PANEL).is_visible():
                break
            if not await _click_if_present(page, "#next-button", 6000):
                await page.wait_for_timeout(1200)
            await page.wait_for_timeout(1000)

        try:
            dialog = page.locator(UPLOAD_DIALOG)
            panel = dialog.locator(VISIBILITY_PANEL)
            if not await panel.is_visible():
                raise RuntimeError("上传向导没有进入公开范围步骤")

            if sched:
                await _set_schedule(page, panel, sched)
                labels = SCHEDULE_LABELS
                expected = "scheduled"
            else:
                radio = panel.locator(f"tp-yt-paper-radio-button[name='{VISIBILITY[self.visibility]}']")
                if not await radio.is_visible():
                    opener = await _visible_one(panel.locator("#first-container-expand-button"))
                    if opener is not None:
                        await opener.click(timeout=5000)
                await radio.click(timeout=10000)
                if await radio.get_attribute("aria-checked") != "true" and await radio.get_attribute("checked") is None:
                    raise RuntimeError(f"可见性未选中：{self.visibility}")
                labels = PUBLISH_LABELS if self.visibility == "public" else SAVE_LABELS
                expected = "published" if self.visibility == "public" else self.visibility

            youtube_logger.info(_msg("📤", "等待上传完成…"))
            if not await _wait_upload_complete(page):
                raise RuntimeError("上传进度未确认完成")
            # Read the current upload's own preview link before the wizard closes.
            video_id = await _dialog_video_id(dialog)
            if not video_id:
                raise RuntimeError("上传向导未提供可唯一识别当前稿件的视频链接")
            youtube_logger.info(f"当前上传 video_id={video_id}")
            for attempt in range(2):
                await _click_action(dialog, labels)
                checks_pending = await _confirm_submission(page, labels)
                state, receipt = await _wait_video_state(
                    context, contents_url, video_id, self.title[:100], expected,
                    source=page, retry_draft=attempt == 0 and checks_pending,
                )
                if not (attempt == 0 and checks_pending and not receipt and state == "draft"
                        and await dialog.is_visible() and await _dialog_video_id(dialog) == video_id):
                    break
                youtube_logger.info(f"内容检查提示结束后仍为草稿，重试一次同一稿件 video_id={video_id}")
            if state != expected:
                detail = f"state={state}，expected={expected}，video_id={video_id}"
                if state in {"scheduled", "published"}:
                    raise RuntimeError(f"Studio 显示非预期状态（{detail}）")
                if state == "draft" and not receipt:
                    raise RuntimeError(f"Studio 仍显示草稿，提交尚未完成（{detail}）")
                prefix = "Studio 已确认提交，状态读取超时" if receipt else "已点击提交，Studio 状态读取超时，提交结果未确认"
                raise StudioStatusTimeout(f"{prefix}（{detail}）")
            youtube_logger.success(f"YouTube state={state} https://www.youtube.com/watch?v={video_id}")
        except Exception as exc:
            if isinstance(exc, StudioStatusTimeout):
                youtube_logger.error(str(exc))
            else:
                youtube_logger.error(f"YouTube 上传/提交失败：{exc}")
            if not self.headless and browser.is_connected() and not page.is_closed():
                youtube_logger.info("浏览器保留供人工确认。关闭窗口后，命令会以失败退出。")
                while browser.is_connected() and not page.is_closed():
                    await asyncio.sleep(1)
            raise

        # 刷新 cookie
        try:
            await context.storage_state(path=self.account_file)
        except Exception:
            pass
        await page.wait_for_timeout(2000)
        await browser.close()

    async def main(self):
        async with async_playwright() as playwright:
            await self.upload(playwright)
