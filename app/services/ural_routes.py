"""One-time scoped Ural inventory. Never emit links, messages or access data."""
import hashlib
import json
import re

from sqlalchemy import text
from app.database import engine

DEST = -1004455437967


def fingerprint(link):
    value = (link or '').strip().rstrip('/').split('/')[-1].lstrip('@')
    value = value if value.startswith('+') else value.lower()
    return hashlib.sha256(value.encode()).hexdigest()[:20] if value else ''


async def inventory():
    async with engine.connect() as conn:
        await conn.execute(text('SET TRANSACTION READ ONLY'))
        await conn.execute(text("SET LOCAL statement_timeout = '4s'"))
        results = await conn.execute(text("""
            SELECT r.id, s.id, s.username, s.invite_link, s.title, r.is_active
              FROM routes r JOIN source_channels s ON r.source_id=s.id
              JOIN destination_channels d ON r.destination_id=d.id
             WHERE d.telegram_id=:dest AND r.deleted_at IS NULL
             ORDER BY r.id
        """), {'dest':DEST})
        rows = []
        for rid,sid,user,invite,title,active in results:
            label = re.sub(r'[^а-яА-ЯёЁA-Za-z0-9 ]',' ',title or '')
            label = re.sub(r'[A-Za-z0-9]{16,}', '', label)
            rows.append([rid,sid,int(active),fingerprint(user),fingerprint(invite),' '.join(label.split())[:66]])
        queue = await conn.execute(text("""
            SELECT id, link FROM join_queue WHERE dest_telegram_id=:dest AND status='pending' ORDER BY id
        """), {'dest':DEST})
        queued = [[qid, fingerprint(link)] for qid, link in queue]
    for group, items in [('routes',rows),('pending',queued)]:
        for i in range(0,len(items),10):
            print('URAL_DEC23',group,i,json.dumps(items[i:i+10],ensure_ascii=False),flush=True)
        print('URAL_DEC23',group,'count',len(items),flush=True)
