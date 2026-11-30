import asyncio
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
PROGRESS_INTERVAL = 30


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

    async def call(self, method, payload=None, file=None):
        payload = payload or {}
        for _ in range(5):
            try:
                if file is None:
                    async with self.session.post(self.base + method, json=payload) as r:
                        data = await r.json(content_type=None)
                else:
                    with file.open('rb') as f:
                        form = aiohttp.FormData()
                        for k, v in payload.items():
                            form.add_field(k, str(v))
                        form.add_field('document', f, filename=file.name, content_type='application/octet-stream')
                        async with self.session.post(self.base + method, data=form) as r:
                            data = await r.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                # Do not replay ambiguous uploads/forwards: Telegram may already have accepted them.
                raise APIError(f'{method}: network or invalid response') from None
            if data.get('ok'):
                return data['result']
            if data.get('error_code') == 429:
                await asyncio.sleep(max(1, int(data.get('parameters', {}).get('retry_after', 5))))
                continue
            description = str(data.get('description', 'Unknown API error')).replace(self.token, '[redacted]')
            raise APIError(f'{method}: {description}')
        raise APIError(f'{method}: rate limit retry exhausted')

    async def say(self, text):
        return await self.call('sendMessage', {'chat_id': self.owner, 'text': str(text)[:4000]})

    async def safe_say(self, text):
        try:
            await self.say(text)
        except APIError:
            LOG.warning('Could not deliver status message')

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
            if re.fullmatch(r'[0-9.\s%/kKmMgGtTpPbBiIsS⇓:|+-]+', line) and any(c.isdigit() for c in line):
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
                self.state = f'⬇️ MEGA downloading | Elapsed: {elapsed // 60}m {elapsed % 60}s'
                if summary:
                    self.state += '\nMEGA transfer summary:\n' + summary
                await self.safe_say(self.state)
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

    async def deliver(self, path, caption):
        sent = await self.call('sendDocument', {'chat_id': self.owner, 'caption': caption[:1000]}, file=path)
        try:
            await self.call('forwardMessage', {'chat_id': self.channel, 'from_chat_id': self.owner,
                                               'message_id': sent['message_id']})
        except APIError as exc:
            raise APIError(f'Uploaded to private chat, but forward failed (message {sent["message_id"]}): {exc}') from None
        await asyncio.sleep(1.1)

    async def run_job(self, link):
        completed = 0
        parts = 0
        try:
            await self.check_channel(self.bot_id)
            with tempfile.TemporaryDirectory(prefix='job-', dir=self.root) as tmp:
                job = Path(tmp)
                source = job / 'source'
                source.mkdir()
                chunks = job / 'chunks'
                chunks.mkdir()
                self.state = 'Downloading MEGA folder...'
                await self.safe_say('⬇️ MEGA download started. Files will upload after the download completes.')
                await self.download(link, source)
                files = sorted(p for p in source.rglob('*') if p.is_file() and not p.is_symlink())
                if not files:
                    raise RuntimeError('No files found in MEGA link')
                downloaded_bytes = sum(p.stat().st_size for p in files)
                await self.safe_say(f'📂 Download complete: {len(files)} files, {downloaded_bytes / 1_000_000:.2f} MB.')
                for i, path in enumerate(files, 1):
                    size = path.stat().st_size
                    name = str(path.relative_to(source))
                    self.state = f'Uploading {i}/{len(files)}: {name}'
                    if size <= LIMIT:
                        await self.deliver(path, name)
                        parts += 1
                    else:
                        total = (size + PART - 1) // PART
                        await self.safe_say(f'✂️ {name}: {total} parts (max 1.9 GB each).')
                        generator = split_file(path, chunks, PART)
                        try:
                            for n in range(1, total + 1):
                                part = await asyncio.to_thread(next, generator)
                                self.state = f'Uploading {i}/{len(files)}: {name} part {n}/{total}'
                                try:
                                    await self.deliver(part, f'{name}\nPart {n}/{total} — join all parts to restore original.')
                                    parts += 1
                                finally:
                                    part.unlink(missing_ok=True)
                        finally:
                            generator.close()
                    completed += 1
                    path.unlink()
                await self.safe_say(f'✅ Done! {completed} original files; {parts} Telegram documents uploaded and forwarded.')
        except asyncio.TimeoutError:
            await self.safe_say('❌ Download timed out. Check MEGA quota or use a smaller folder.')
        except Exception as exc:
            LOG.warning('Job failed: %s', type(exc).__name__)
            await self.safe_say(f'❌ Stopped: {str(exc).replace(self.token, "[redacted]")}\nCompleted originals: {completed}; forwarded documents: {parts}. Previously sent files remain in Telegram.')
        finally:
            self.state = 'Idle'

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
                        await self.safe_say(self.state)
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
