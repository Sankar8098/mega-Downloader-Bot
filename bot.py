import asyncio
import html
import io
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

LOG = logging.getLogger('mega-bot')
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
LIMIT = 2_000_000_000
PART = 1_900_000_000
BUFFER = 4 * 1024 * 1024
PROGRESS_INTERVAL = 15
WRITE_METHODS = {"sendMessage", "sendDocument", "forwardMessage", "editMessageText"}
FLOOD_BUFFER = 2


def flood_delay(data, http_status=None, retry_header=None):
    """Recognize explicit flood rejections, including local API 400 wrappers."""
    description = str(data.get("description", ""))
    match = re.search(r"retry[ _-]+after[ :_=-]+(\d+)|(?:FLOOD|SLOWMODE)_WAIT_?(\d+)", description, re.I)
    params = data.get("parameters") or {}
    raw = params.get("retry_after")
    if raw is None and match:
        raw = next(x for x in match.groups() if x is not None)
    if raw is None and (http_status == 429 or str(data.get("error_code")) == "429"):
        raw = retry_header or 5
    if raw is None:
        if re.search(r"too[ _-]+many[ _-]+requests|flood[ _-]+wait", description, re.I):
            raw = 5
        else:
            return None
    try:
        return max(1, int(raw)) + FLOOD_BUFFER
    except (TypeError, ValueError, OverflowError):
        return 5 + FLOOD_BUFFER


def natural_key(name):
    return tuple((0, int(x)) if x.isdigit() else (1, x.casefold())
                 for x in re.split(r'(\d+)', name))


def folder_groups(source):
    """Parent files first; each folder's direct files remain contiguous."""
    def walk(folder):
        entries = sorted((p for p in folder.iterdir() if not p.is_symlink()),
                         key=lambda p: natural_key(p.name))
        files = [p for p in entries if p.is_file()]
        if files:
            yield folder, files
        for child in entries:
            if child.is_dir():
                yield from walk(child)
    return list(walk(source))


def size_text(n):
    return f'{n / 1e9:.2f} GB' if n >= 1e9 else (f'{n / 1e6:.2f} MB' if n >= 1e6 else (f'{n / 1000:.2f} KB' if n >= 1000 else f'{n:.0f} B'))


def progress_text(done, total, speed=None):
    pct = min(100, max(0, 100 * done / total)) if total else 100
    filled = int(pct / 10)
    result = f'{"█" * filled}{"░" * (10-filled)} {pct:.1f}%\n{size_text(done)} / {size_text(total)}'
    if speed is not None and speed > 0:
        result += f'\nSpeed: {size_text(speed)}/s'
        if done < total:
            seconds = int((total-done)/speed)
            result += f' | ETA: {seconds//60}m {seconds%60}s'
    return result


def parse_summary(output):
    # MEGAcmd summary: NUM DOWNLOADS, DOWNLOADED, TOTAL, % (then upload columns).
    unit = r'(?:[KMGTPE]i?B|[KMGTPE]Bytes|Bytes|B)'
    pattern = re.compile(r'^\s*(\d+)\s+(\d+(?:\.\d+)?)\s*('+unit+r')\s+(\d+(?:\.\d+)?)\s*('+unit+r')\s+(\d+(?:\.\d+)?)\s*%', re.I)
    def to_bytes(number, u):
        u = u.upper()
        power = ' KMGTPE'.index(u[0]) if u[0] in 'KMGTPE' else 0
        return int(float(number) * (1024 if 'I' in u else 1000)**power)
    for line in output.splitlines():
        m = pattern.match(line)
        if m:
            count, done, du, total, tu, percent = m.groups()
            if int(count) and float(total)>0:
                return to_bytes(done,du), to_bytes(total,tu)
    return None


class CountingFile(io.BufferedReader):
    def __init__(self, path, progress):
        super().__init__(io.FileIO(path, 'r'))
        self.progress = progress
    def read(self, size=-1):
        data = super().read(size)
        self.progress['bytes'] = self.tell()
        return data


def valid_link(value):
    if any(c.isspace() for c in value):
        return False
    try:
        p = urlsplit(value)
        return (p.scheme == 'https' and p.netloc.lower() in ('mega.nz', 'mega.co.nz')
                and bool(re.fullmatch(r'/(?:folder|file)/[A-Za-z0-9_-]+', p.path))
                and bool(re.fullmatch(r'[A-Za-z0-9_-]+(?:/(?:folder|file)/[A-Za-z0-9_-]+)?', p.fragment))
                and not p.query)
    except ValueError:
        return False


def extract_link(text):
    """Accept a bare link or a /download or /mega command with one link."""
    words = text.strip().split(maxsplit=1)
    if words and words[0].split('@')[0].lower() in ('/download', '/mega'):
        text = words[1].strip() if len(words) == 2 else ''
    else:
        text = text.strip()
    return text if valid_link(text) else None


def split_file(path, out, size=PART):
    """Generate raw, byte-exact parts one at a time; caller deletes each part."""
    if size <= 0:
        raise ValueError('Invalid split size')
    with path.open('rb') as src:
        index = 1
        remaining = path.stat().st_size
        width = max(3, len(str((remaining + size - 1) // size)))
        while remaining:
            target = out / f'{path.name}.{index:0{width}d}'
            count = min(size, remaining)
            with target.open('wb') as dst:
                left = count
                while left:
                    block = src.read(min(BUFFER, left))
                    if not block:
                        raise IOError('Unexpected end of source file')
                    dst.write(block)
                    left -= len(block)
            remaining -= count
            index += 1
            yield target


class APIError(Exception):
    pass


class Bot:
    def __init__(self, session):
        self.session = session
        self.token = os.environ['BOT_TOKEN']
        self.owner = int(os.environ['OWNER_ID'])
        channel = os.environ['CHANNEL_ID']
        self.channel = int(channel) if channel.lstrip('-').isdigit() else channel
        self.base = os.environ.get('BOT_API_URL', 'http://telegram-api.railway.internal:8081').rstrip('/') + '/bot' + self.token + '/'
        self.root = Path(os.environ.get('DOWNLOAD_DIR', '/tmp/mega-jobs'))
        self.root.mkdir(parents=True, exist_ok=True)
        self.timeout = int(os.environ.get('DOWNLOAD_TIMEOUT_SECONDS', '21600'))
        self.job = None
        self.state = 'Idle'
        self.status_id = None
        self.upload_progress = None
        self.cooldown_until = 0.0
        self.next_write = {}
        self.write_lock = asyncio.Lock()
        self.write_interval = 3.2
        self.retry_notice = None

    async def wait_for_slot(self, method, payload):
        if method not in WRITE_METHODS:
            return
        chat = str(payload.get('chat_id', ''))
        while True:
            async with self.write_lock:
                now = time.monotonic()
                delay = max(self.cooldown_until, self.next_write.get(chat, 0.0)) - now
                if delay <= 0:
                    self.next_write[chat] = now + self.write_interval
                    return
            await asyncio.sleep(delay)

    async def call(self, method, payload=None, file=None):
        payload = payload or {}
        while True:
            await self.wait_for_slot(method, payload)
            try:
                if file is None:
                    async with self.session.post(self.base + method, json=payload) as r:
                        http_status, retry_header = r.status, r.headers.get("Retry-After")
                        data = await r.json(content_type=None)
                else:
                    if self.upload_progress is not None:
                        self.upload_progress["bytes"] = 0
                    with (CountingFile(file, self.upload_progress) if self.upload_progress is not None else file.open('rb')) as f:
                        form = aiohttp.FormData()
                        for k, v in payload.items():
                            form.add_field(k, str(v))
                        form.add_field('document', f, filename=file.name, content_type='application/octet-stream')
                        async with self.session.post(self.base + method, data=form) as r:
                            http_status, retry_header = r.status, r.headers.get("Retry-After")
                            data = await r.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                # Do not replay ambiguous uploads/forwards: Telegram may already have accepted them.
                raise APIError(f'{method}: network or invalid response') from None
            if data.get('ok'):
                if time.monotonic() >= self.cooldown_until:
                    self.retry_notice = None
                return data['result']
            delay = flood_delay(data, http_status, retry_header)
            if delay is not None:
                self.cooldown_until = max(self.cooldown_until, time.monotonic() + delay)
                self.retry_notice = f'⏳ Telegram rate limit: {method}. Retrying automatically after {delay}s.'
                LOG.warning('Telegram rate limit on %s; waiting %ss before retry', method, delay)
                if method == 'editMessageText':
                    # Optional progress updates must not compete with real uploads.
                    raise APIError('Status update deferred due to Telegram rate limit')
                await asyncio.sleep(delay)
                continue
            description = str(data.get('description', 'Unknown API error')).replace(self.token, '[redacted]')
            raise APIError(f'{method}: {description}')

    async def say(self, text):
        return await self.call('sendMessage', {'chat_id': self.owner, 'text': str(text)[:4000]})

    async def safe_say(self, text):
        try:
            await self.say(text)
        except APIError:
            LOG.warning('Could not deliver status message')

    async def status(self, text, final=False):
        self.state = text
        if not final and self.status_id is not None and time.monotonic() < self.cooldown_until:
            return
        try:
            if self.status_id is None:
                msg = await self.say(text)
                self.status_id = msg.get('message_id') if isinstance(msg, dict) else None
            else:
                await self.call('editMessageText', {'chat_id': self.owner,
                    'message_id': self.status_id, 'text': text[:4000]})
        except APIError:
            # Status failures must not interrupt file transfers.
            if final:
                await self.safe_say(text)

    async def heading(self, title, detail=''):
        # Escape untrusted MEGA names before using Telegram HTML formatting.
        await self.call('sendMessage', {'chat_id': self.channel, 'parse_mode': 'HTML',
            'text': '<b>'+html.escape(title[:900])+'</b>'+('\n'+html.escape(detail[:300]) if detail else '')})

    async def check_channel(self, bot_id):
        chat = await self.call('getChat', {'chat_id': self.channel})
        if chat.get('type') != 'channel':
            raise APIError('CHANNEL_ID must identify a Telegram channel')
        member = await self.call('getChatMember', {'chat_id': self.channel, 'user_id': bot_id})
        if member.get('status') != 'creator' and not (member.get('status') == 'administrator' and member.get('can_post_messages')):
            raise APIError('Bot must be a channel admin with Post Messages permission')

    async def transfer_summary(self):
        """Get aggregate transfer status, never raw file paths or download links."""
        proc = await asyncio.create_subprocess_exec('mega-transfers', '--only-downloads', '--summary',
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), 8)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise
        if proc.returncode != 0:
            return ''
        # Only expose aggregate numeric fields; CLI output format varies by version.
        output = stdout.decode('utf-8', errors='replace')
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        safe = []
        for line in lines:
            if re.fullmatch(r'[0-9.\s%/kKmMgGtTpPeEbBiIsSyYtT⇓:|+-]+', line) and any(c.isdigit() for c in line):
                safe.append(line[:200])
        return '\n'.join(safe[:3])

    async def download(self, link, dest):
        # MEGAcmd handles public folder decryption and transfer; never log the link/key.
        if not shutil.which('mega-get') or not shutil.which('mega-transfers'):
            raise RuntimeError('MEGAcmd missing; deploy using the supplied Dockerfile')
        proc = await asyncio.create_subprocess_exec('mega-get', link, str(dest),
                                                   stdout=asyncio.subprocess.DEVNULL,
                                                   stderr=asyncio.subprocess.DEVNULL)
        waiter = asyncio.create_task(proc.wait())
        started = time.monotonic()
        previous = None
        try:
            while not waiter.done():
                remaining = self.timeout - (time.monotonic() - started)
                if remaining <= 0:
                    raise asyncio.TimeoutError
                done, _ = await asyncio.wait({waiter}, timeout=min(PROGRESS_INTERVAL, remaining))
                if done:
                    break
                elapsed = int(time.monotonic() - started)
                if elapsed >= self.timeout:
                    raise asyncio.TimeoutError
                try:
                    summary = await self.transfer_summary()
                except (OSError, asyncio.TimeoutError):
                    summary = ''
                if waiter.done():
                    break
                text = f'⬇️ MEGA downloading | Elapsed: {elapsed // 60}m {elapsed % 60}s'
                sample = parse_summary(summary)
                if sample:
                    done_bytes, total_bytes = sample
                    now = time.monotonic()
                    speed = None
                    if previous and previous[1] == total_bytes and done_bytes >= previous[0]:
                        speed = (done_bytes - previous[0]) / max(.001, now - previous[2])
                    previous = (done_bytes, total_bytes, now)
                    text += '\nActive MEGA transfers (total may change):\n' + progress_text(done_bytes, total_bytes, speed)
                elif summary:
                    text += '\nMEGA transfer summary:\n' + summary
                else:
                    text += '\nWaiting for MEGA byte totals…'
                await self.status(text)
            code = await waiter
        except (asyncio.TimeoutError, asyncio.CancelledError):
            if proc.returncode is None:
                proc.kill()
            await waiter
            # The MEGAcmd daemon can outlive its CLI client.
            cancel = await asyncio.create_subprocess_exec('mega-transfers', '-c', '-a', '--only-downloads',
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            try:
                await asyncio.wait_for(cancel.wait(), 20)
            except asyncio.TimeoutError:
                cancel.kill()
                await cancel.wait()
            raise
        if code:
            raise RuntimeError(f'MEGA download failed (exit {code}); check link, transfer quota and disk space')

    async def deliver(self, path, caption, label='', completed=0, total_files=1):
        total = path.stat().st_size
        self.upload_progress = {'bytes': 0}
        start = time.monotonic()
        title = f'⬆️ Uploading {completed+1}/{total_files}\n{label or path.name}\nWorker → Telegram API server'
        await self.status(title + '\n' + progress_text(0, total))
        async def report():
            while True:
                await asyncio.sleep(PROGRESS_INTERVAL)
                sent = min(total, self.upload_progress['bytes'])
                rate = sent / max(.001, time.monotonic() - start)
                text = title + '\n' + progress_text(sent, total, rate)
                if sent >= total:
                    text += '\nWaiting for Telegram to confirm upload…'
                await self.status(text)
        reporter = asyncio.create_task(report())
        try:
            sent = await self.call('sendDocument', {'chat_id': self.owner, 'caption': caption[:1000]}, file=path)
        finally:
            reporter.cancel()
            await asyncio.gather(reporter, return_exceptions=True)
            self.upload_progress = None
        await self.status(f'⬆️ Upload confirmed: {path.name} ({size_text(total)})\nForwarding to channel…')
        try:
            await self.call('forwardMessage', {'chat_id': self.channel, 'from_chat_id': self.owner,
                                               'message_id': sent['message_id']})
        except APIError as exc:
            raise APIError(f'Uploaded to private chat, but forward failed (message {sent["message_id"]}): {exc}') from None

    async def run_job(self, link):
        completed = 0
        parts = 0
        self.status_id = None
        try:
            await self.check_channel(self.bot_id)
            with tempfile.TemporaryDirectory(prefix='job-', dir=self.root) as tmp:
                job = Path(tmp)
                source = job / 'source'
                source.mkdir()
                chunks = job / 'chunks'
                chunks.mkdir()
                await self.status('⬇️ MEGA download started. Upload begins after download completes.')
                await self.download(link, source)
                groups = folder_groups(source)
                files = [p for _, paths in groups for p in paths]
                if not files:
                    raise RuntimeError('No files found in MEGA link')
                downloaded_bytes = sum(p.stat().st_size for p in files)
                await self.status(f'📂 Download complete: {len(files)} files, {size_text(downloaded_bytes)}.\nPreparing upload…')
                roots = [p for p in source.iterdir() if not p.is_symlink()]
                base = roots[0] if len(roots)==1 and roots[0].is_dir() else source
                title = base.name if base != source else (roots[0].name if len(roots)==1 else 'MEGA Collection')
                await self.heading('📚 '+title, f'{len(files)} files | {size_text(downloaded_bytes)}')
                for folder, paths in groups:
                    if folder != base:
                        label = str(folder.relative_to(base))
                        await self.heading('📁 '+label, f'{len(paths)} files | {size_text(sum(p.stat().st_size for p in paths))}')
                    for path in paths:
                        size = path.stat().st_size
                        name = str(path.relative_to(source))
                        if size <= LIMIT:
                            await self.deliver(path, name, path.name, completed, len(files))
                            parts += 1
                        else:
                            total = (size + PART - 1) // PART
                            await self.status(f'✂️ Splitting {path.name}: {total} parts (max 1.9 GB each).')
                            generator = split_file(path, chunks, PART)
                            try:
                                for n in range(1, total + 1):
                                    part = await asyncio.to_thread(next, generator)
                                    try:
                                        await self.deliver(part, f'{name}\nPart {n}/{total} — join all parts to restore original.', f'{path.name} | Part {n}/{total}', completed, len(files))
                                        parts += 1
                                    finally:
                                        part.unlink(missing_ok=True)
                            finally:
                                generator.close()
                        completed += 1
                        path.unlink()
                await self.status(f'✅ Complete!\nFiles: {completed}/{len(files)}\nForwarded documents: {parts}\nTotal: {size_text(downloaded_bytes)}', final=True)
        except asyncio.TimeoutError:
            await self.status('❌ Download timed out. Check MEGA quota or use a smaller folder.', final=True)
        except Exception as exc:
            LOG.warning('Job failed: %s', type(exc).__name__)
            await self.status(f'❌ Stopped: {str(exc).replace(self.token, "[redacted]")}\nCompleted originals: {completed}; forwarded documents: {parts}. Previously sent files remain in Telegram.', final=True)
        finally:
            self.state = 'Idle'
            self.status_id = None
            self.retry_notice = None

    async def poll(self):
        while True:
            try:
                me = await self.call('getMe')
                self.bot_id = me['id']
                await self.call('deleteWebhook', {'drop_pending_updates': False})
                await self.call('setMyCommands', {'commands': [{'command':'start','description':'Instructions'}, {'command':'download','description':'Download and forward a MEGA link'}, {'command':'status','description':'Current job status'}, {'command':'check','description':'Verify channel permissions'}]})
                break
            except APIError:
                LOG.warning('Waiting for private Telegram API service / credentials')
                await asyncio.sleep(10)
        LOG.info('Bot started')
        offset = 0
        while True:
            try:
                updates = await self.call('getUpdates', {'offset': offset, 'timeout': 30, 'allowed_updates': ['message']})
                for update in updates:
                    offset = update['update_id'] + 1
                    msg = update.get('message', {})
                    if msg.get('chat', {}).get('type') != 'private' or msg.get('from', {}).get('id') != self.owner:
                        continue
                    text = msg.get('text', '').strip()
                    cmd = text.split()[0].split('@')[0] if text else ''
                    if cmd == '/start':
                        await self.safe_say('Send a public https://mega.nz/folder/...#key or file link directly, or use /download followed by the link. Files over 2 GB are split automatically (no skipping) and forwarded to the configured channel. /status /check')
                    elif cmd == '/status':
                        await self.safe_say((self.retry_notice + '\n' if self.retry_notice else '') + self.state)
                    elif cmd == '/check':
                        try:
                            await self.check_channel(self.bot_id)
                            await self.safe_say('✅ Channel admin and posting permissions OK.')
                        except APIError as exc:
                            await self.safe_say(str(exc))
                    elif (link := extract_link(text)) is not None:
                        if self.job and not self.job.done():
                            await self.safe_say('⏳ Existing job running. Use /status and send the next link after it finishes.')
                        else:
                            self.state = 'Starting job...'
                            self.job = asyncio.create_task(self.run_job(link))
                    else:
                        await self.safe_say('Send one complete public MEGA folder/file link including its key, or /download LINK.')
            except APIError:
                LOG.warning('Polling error; retrying')
                await asyncio.sleep(5)


async def main():
    # Streaming multipart uses bounded memory; allow time for large uploads.
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=7200, connect=30)) as session:
        await Bot(session).poll()


if __name__ == '__main__':
    asyncio.run(main())
