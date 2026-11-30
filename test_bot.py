import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock
import bot

class Tests(unittest.TestCase):
    def test_links(self):
        self.assertTrue(bot.valid_link('https://mega.nz/folder/abc#def'))
        self.assertTrue(bot.valid_link('https://mega.nz/file/abc#def'))
        self.assertFalse(bot.valid_link('https://mega.nz.evil.com/folder/abc#def'))
        self.assertFalse(bot.valid_link('https://mega.nz/folder/abc'))
        self.assertFalse(bot.valid_link('https://mega.nz/folder/abc#def\nhttps://evil.test'))

    def test_download_commands(self):
        link = 'https://mega.nz/folder/abc#def'
        for text in (link, '/download '+link, '/mega '+link, '/download@mybot '+link):
            self.assertEqual(bot.extract_link(text), link)
        for text in ('/download', '/download '+link+' extra', '/mega https://evil.test'):
            self.assertIsNone(bot.extract_link(text))

    def test_download_subprocess(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as d:
                root = Path(d)
                get = root / 'mega-get'
                get.write_text('#!/bin/sh\nsleep 0.15\nprintf hello > "$2/sample.txt"\n')
                get.chmod(0o755)
                transfers = root / 'mega-transfers'
                transfers.write_text('#!/bin/sh\nprintf "1 10MB 50%%\\n"\n')
                transfers.chmod(0o755)
                dest = root / 'dest'
                dest.mkdir()
                with patch.dict(os.environ, {'PATH':d+':'+os.environ['PATH'], 'BOT_TOKEN':'fake','OWNER_ID':'123','CHANNEL_ID':'-10042','DOWNLOAD_DIR':d}), patch.object(bot,'PROGRESS_INTERVAL',0.03):
                    b = bot.Bot(None)
                    b.safe_say = AsyncMock()
                    await b.download('https://mega.nz/folder/abc#def', dest)
                    self.assertEqual((dest/'sample.txt').read_text(), 'hello')
                    self.assertTrue(b.safe_say.await_count >= 1)
                    self.assertIn('Elapsed',b.state)
                    self.assertIn('50%',b.state)
        asyncio.run(scenario())

    def test_split(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            p = root / 'sample.bin'
            data = bytes(range(251))*10
            p.write_bytes(data)
            parts = list(bot.split_file(p, root, 1000))
            self.assertEqual([x.stat().st_size for x in parts], [1000,1000,510])
            self.assertEqual(b''.join(x.read_bytes() for x in parts), data)
            self.assertEqual(parts[0].name, 'sample.bin.001')

    def test_flow(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {'BOT_TOKEN':'fake','OWNER_ID':'123','CHANNEL_ID':'-10042','DOWNLOAD_DIR':d}), patch.object(bot, 'LIMIT', 10), patch.object(bot, 'PART', 6), patch.object(bot.asyncio, 'sleep', new=AsyncMock()):
                b = bot.Bot(None)
                b.bot_id = 3
                calls = []
                async def call(method,payload=None,file=None):
                    calls.append((method,payload,file.read_bytes() if file else None))
                    if method == 'getChat': return {'type':'channel'}
                    if method == 'getChatMember': return {'status':'administrator','can_post_messages':True}
                    if method == 'sendDocument': return {'message_id':len(calls)}
                    return {}
                async def download(link,dest):
                    (dest/'a').write_bytes(b'0123456789')
                    (dest/'b').write_bytes(b'0123456789ABC')
                b.call = call
                b.download = download
                await b.run_job('https://mega.nz/folder/abc#key')
                self.assertEqual([c[2] for c in calls if c[0]=='sendDocument'], [b'0123456789',b'012345',b'6789AB',b'C'])
                self.assertEqual(len([c for c in calls if c[0]=='forwardMessage']),4)
                self.assertFalse(list(Path(d).iterdir()))
                self.assertEqual(b.state,'Idle')
        asyncio.run(scenario())

if __name__=='__main__': unittest.main()
